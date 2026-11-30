from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

import psycopg

from querypulse.db import open_pg_session
from querypulse.ingestion.ast_analyzer import analyze_sql
from querypulse.optimizer.models import RecommendedIndex
from querypulse.telemetry.runner import capture_explain_plan
from querypulse.verifier.models import QueryVerificationDelta, VerificationReport

CONCURRENTLY_RE = re.compile(r"\bCONCURRENTLY\s+", re.IGNORECASE)
INDEX_NAME_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(\"[^\"]+\"|[a-zA-Z_][a-zA-Z0-9_$]*)",
    re.IGNORECASE,
)


def _percentile_95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 4)


def _to_shadow_ddl(concurrent_ddl: str) -> tuple[str, str | None]:
    """Strip CONCURRENTLY for fast shadow build and extract the created index name."""
    shadow_ddl = CONCURRENTLY_RE.sub("", concurrent_ddl).strip()
    match = INDEX_NAME_RE.search(shadow_ddl)
    idx_name = match.group(1) if match else None
    return shadow_ddl, idx_name


def _measure_queries(
    conn: psycopg.Connection[dict[str, Any]],
    statements: Sequence[str],
    *,
    rounds: int,
    pg_version: str,
) -> dict[str, tuple[str, list[float], int, str]]:
    """Run EXPLAIN (ANALYZE, BUFFERS) across `rounds` for each SELECT statement.

    Returns {fingerprint: (normalized_sql, exec_times_ms, median_buffers, root_node_type)}.
    """
    samples: dict[str, list[tuple[str, float, int, str]]] = {}

    for _ in range(max(1, rounds)):
        for stmt in statements:
            analyzed = analyze_sql(stmt)
            if analyzed.stmt_type != "SELECT":
                continue
            plan, _ = capture_explain_plan(
                conn,
                stmt,
                analyze=True,
                read_only=False,
                pg_version=pg_version,
            )
            samples.setdefault(plan.fingerprint, []).append(
                (
                    plan.normalized_sql,
                    plan.execution_time_ms,
                    plan.total_buffers,
                    plan.root.node_type,
                )
            )

    summary: dict[str, tuple[str, list[float], int, str]] = {}
    for fp, items in samples.items():
        norm_sql = items[0][0]
        times = [t for _, t, _, _ in items]
        buffers = sorted(b for _, _, b, _ in items)[len(items) // 2]
        root_type = items[-1][3]
        summary[fp] = (norm_sql, times, buffers, root_type)
    return summary


def verify_advice_on_shadow(
    *,
    shadow_dsn: str,
    advice_run_id: str,
    recommendations: Sequence[RecommendedIndex],
    statements: Sequence[str],
    rounds: int = 3,
    keep_indexes: bool = False,
    statement_timeout_ms: int = 15000,
    lock_timeout_ms: int = 5000,
) -> VerificationReport:
    """Physically build recommended indexes on shadow DB, measure p95 & buffers, then clean up."""
    created_names: list[str] = []
    failed_ddls: list[str] = []
    affected_tables: set[str] = set()
    physical_bytes = 0

    with open_pg_session(
        shadow_dsn,
        read_only=False,
        statement_timeout_ms=statement_timeout_ms,
        lock_timeout_ms=lock_timeout_ms,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SHOW server_version;")
            ver_row = cur.fetchone()
            pg_version = str(ver_row["server_version"]) if ver_row else ""

        try:
            # 1. Measure physical baseline before creating any indexes
            baseline = _measure_queries(conn, statements, rounds=rounds, pg_version=pg_version)
            conn.rollback()

            # 2. Materialize recommended indexes physically on shadow DB
            for rec in recommendations:
                shadow_ddl, idx_name = _to_shadow_ddl(rec.ddl_sql)
                with conn.cursor() as cur:
                    try:
                        cur.execute(shadow_ddl)
                        conn.commit()
                        affected_tables.add(rec.table_name)
                        if idx_name:
                            created_names.append(idx_name)
                            cur.execute(
                                "SELECT pg_relation_size(%s::regclass) AS sz;",
                                (idx_name,),
                            )
                            sz_row = cur.fetchone()
                            if sz_row and sz_row["sz"] is not None:
                                physical_bytes += int(str(sz_row["sz"]))
                    except psycopg.Error as exc:
                        conn.rollback()
                        failed_ddls.append(f"{shadow_ddl} -> {exc}")

            # 3. Refresh planner statistics so PostgreSQL sees exact index structure
            for tbl in sorted(affected_tables):
                with conn.cursor() as cur:
                    cur.execute(f"ANALYZE {tbl};")
                conn.commit()

            # 4. Measure verified post-index performance
            verified = _measure_queries(conn, statements, rounds=rounds, pg_version=pg_version)
            conn.rollback()
        finally:
            if not keep_indexes and created_names:
                conn.rollback()
                with conn.cursor() as cur:
                    for idx_name in created_names:
                        cur.execute(f"DROP INDEX IF EXISTS {idx_name};")
                    for tbl in sorted(affected_tables):
                        cur.execute(f"ANALYZE {tbl};")
                conn.commit()

    deltas: list[QueryVerificationDelta] = []
    all_base_p95: list[float] = []
    all_ver_p95: list[float] = []
    base_buf_sum = 0
    ver_buf_sum = 0

    for fp in sorted(set(baseline) & set(verified)):
        norm_sql, b_times, b_buf, b_root = baseline[fp]
        _, v_times, v_buf, v_root = verified[fp]
        b_p95 = _percentile_95(b_times)
        v_p95 = _percentile_95(v_times)
        p95_drop = ((b_p95 - v_p95) / b_p95 * 100.0) if b_p95 > 0 else 0.0
        buf_drop = ((b_buf - v_buf) / b_buf * 100.0) if b_buf > 0 else 0.0

        all_base_p95.append(b_p95)
        all_ver_p95.append(v_p95)
        base_buf_sum += b_buf
        ver_buf_sum += v_buf

        deltas.append(
            QueryVerificationDelta(
                fingerprint=fp,
                normalized_sql=norm_sql,
                baseline_p95_ms=b_p95,
                verified_p95_ms=v_p95,
                p95_drop_pct=round(p95_drop, 2),
                baseline_buffers=b_buf,
                verified_buffers=v_buf,
                buffer_drop_pct=round(buf_drop, 2),
                baseline_root_type=b_root,
                verified_root_type=v_root,
            )
        )

    agg_base_p95 = round(sum(all_base_p95), 4)
    agg_ver_p95 = round(sum(all_ver_p95), 4)
    agg_p95_drop = (
        ((agg_base_p95 - agg_ver_p95) / agg_base_p95 * 100.0) if agg_base_p95 > 0 else 0.0
    )
    agg_buf_drop = (
        ((base_buf_sum - ver_buf_sum) / base_buf_sum * 100.0) if base_buf_sum > 0 else 0.0
    )

    return VerificationReport(
        advice_run_id=advice_run_id,
        rounds=max(1, rounds),
        created_indexes=created_names,
        failed_ddls=failed_ddls,
        baseline_p95_ms=agg_base_p95,
        verified_p95_ms=agg_ver_p95,
        p95_drop_pct=round(agg_p95_drop, 2),
        baseline_total_buffers=base_buf_sum,
        verified_total_buffers=ver_buf_sum,
        buffer_drop_pct=round(agg_buf_drop, 2),
        physical_index_bytes=physical_bytes,
        query_deltas=deltas,
    )