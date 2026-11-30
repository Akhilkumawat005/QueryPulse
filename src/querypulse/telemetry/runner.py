from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import psycopg

from querypulse.db import open_pg_session
from querypulse.ingestion.ast_analyzer import analyze_sql
from querypulse.telemetry.models import NormalizedPlan
from querypulse.telemetry.normalizer import normalize_explain_json


def _fetch_relation_pages(cur: psycopg.Cursor[dict[str, Any]]) -> dict[str, int]:
    """Fetch approximate page counts for user tables/matviews to gate Seq Scan rules."""
    cur.execute(
        """
        SELECT c.relname, c.relpages
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'm')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast');
        """
    )
    return {str(r["relname"]): int(str(r["relpages"])) for r in cur.fetchall()}


def _decode_explain_row(row: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not row:
        raise ValueError("EXPLAIN returned no rows.")
    raw = next(iter(row.values()))
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return parsed
        raise ValueError("Unexpected EXPLAIN JSON string structure.")
    if isinstance(raw, list):
        return raw
    raise ValueError(f"Unexpected EXPLAIN column type: {type(raw).__name__}")


def capture_explain_plan(
    conn: psycopg.Connection[dict[str, Any]],
    sql: str,
    *,
    analyze: bool = True,
    generic_plan: bool = False,
    read_only: bool = True,
    pg_version: str = "",
    relation_pages: dict[str, int] | None = None,
) -> tuple[NormalizedPlan, list[dict[str, Any]]]:
    """Execute EXPLAIN (FORMAT JSON) safely on one SQL statement and normalize telemetry.

    - DML statements (INSERT/UPDATE/DELETE) on read-only connections automatically fall back
      to planner-only EXPLAIN so no ReadOnlySqlTransaction error occurs.
    - DML statements on writable shadow connections execute inside a rolled-back SAVEPOINT
      so test tables are never mutated.
    """
    analyzed = analyze_sql(sql)
    is_dml = analyzed.stmt_type in {"INSERT", "UPDATE", "DELETE"}

    effective_analyze = analyze and not generic_plan
    if is_dml and read_only:
        effective_analyze = False

    options: list[str] = []
    if generic_plan:
        options.append("GENERIC_PLAN")
    elif effective_analyze:
        options.extend(["ANALYZE", "BUFFERS"])
    options.extend(["VERBOSE", "SETTINGS", "FORMAT JSON"])

    explain_sql = f"EXPLAIN ({', '.join(options)}) {sql.strip().rstrip(';')}"

    with conn.cursor() as cur:
        cur.execute("SAVEPOINT qp_explain_sp;")
        try:
            cur.execute(explain_sql)
            raw_payload = _decode_explain_row(cur.fetchone())
        finally:
            # Always roll back to savepoint so DML EXPLAIN ANALYZE never mutates data
            cur.execute("ROLLBACK TO SAVEPOINT qp_explain_sp;")
            cur.execute("RELEASE SAVEPOINT qp_explain_sp;")

    normalized = normalize_explain_json(
        raw_payload,
        fingerprint=analyzed.fingerprint,
        normalized_sql=analyzed.normalized_sql,
        stmt_type=analyzed.stmt_type,
        pg_version=pg_version,
        relation_pages=relation_pages,
    )
    return normalized, raw_payload


def capture_snapshot(
    dsn: str,
    statements: Sequence[str],
    *,
    analyze: bool = True,
    generic_plan: bool = False,
    read_only: bool = True,
    statement_timeout_ms: int = 5000,
    lock_timeout_ms: int = 1000,
) -> tuple[str, dict[str, str], list[tuple[NormalizedPlan, list[dict[str, Any]]]], list[str]]:
    """Capture normalized EXPLAIN plans for a suite of SQL statements in one session.

    Returns (pg_version, session_settings, captured_plans, error_messages).
    """
    captured: dict[str, tuple[NormalizedPlan, list[dict[str, Any]]]] = {}
    errors: list[str] = []
    pg_version = ""
    session_settings: dict[str, str] = {}

    with open_pg_session(
        dsn,
        read_only=read_only,
        statement_timeout_ms=statement_timeout_ms,
        lock_timeout_ms=lock_timeout_ms,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SHOW server_version;")
            ver_row = cur.fetchone()
            pg_version = str(ver_row["server_version"]) if ver_row else ""
            relation_pages = _fetch_relation_pages(cur)

        for idx, stmt in enumerate(statements, start=1):
            try:
                norm, raw = capture_explain_plan(
                    conn,
                    stmt,
                    analyze=analyze,
                    generic_plan=generic_plan,
                    read_only=read_only,
                    pg_version=pg_version,
                    relation_pages=relation_pages,
                )
                if not session_settings and norm.settings:
                    session_settings = dict(norm.settings)
                # Keep the capture with highest total_buffers if duplicate fingerprints appear
                prev = captured.get(norm.fingerprint)
                if prev is None or norm.total_buffers >= prev[0].total_buffers:
                    captured[norm.fingerprint] = (norm, raw)
            except Exception as exc:
                errors.append(f"Statement #{idx}: {exc}")

        conn.rollback()

    ordered = sorted(
        captured.values(),
        key=lambda item: (-item[0].total_buffers, -item[0].total_cost, item[0].fingerprint),
    )
    return pg_version, session_settings, ordered, errors