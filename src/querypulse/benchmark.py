from __future__ import annotations

from pydantic import BaseModel

from querypulse.config import DiffPolicy
from querypulse.db import open_pg_session
from querypulse.differ import diff_snapshots
from querypulse.evaluator import HypoPGEvaluator
from querypulse.ingestion import aggregate_workload, analyze_sql
from querypulse.optimizer import solve_extend_kmn, solve_knapsack
from querypulse.storage import MetadataStore
from querypulse.synthesizer import load_database_catalog, synthesize_candidates
from querypulse.telemetry import capture_snapshot
from querypulse.verifier import verify_advice_on_shadow


class BenchmarkSummary(BaseModel):
    """End-to-end PG 18 benchmark scorecard comparing solvers and shadow verification."""

    rows_seeded: int
    regression_verdict: str
    regression_rule: str
    regression_buffer_ratio: float
    knapsack_cost_drop_pct: float
    knapsack_used_kib: float
    extend_cost_drop_pct: float
    extend_used_kib: float
    extend_index_count: int
    unused_indexes_detected: int
    shadow_p95_drop_pct: float
    shadow_buffer_drop_pct: float
    shadow_physical_kib: float
    diff_run_id: str
    advice_run_id: str
    verification_id: str


def run_pg18_benchmark(
    *,
    shadow_dsn: str,
    store: MetadataStore,
    rows: int = 25_000,
    budget_mb: float = 20.0,
    write_penalty: float = 0.2,
    rounds: int = 3,
) -> BenchmarkSummary:
    """Seed a multi-table schema on shadow DB and run the complete QueryPulse pipeline."""
    q1 = (
        "SELECT o.id, o.total FROM qp_bench_orders o "
        "WHERE o.customer_id = 42 AND o.status = 'pending' "
        "ORDER BY o.created_at DESC LIMIT 20"
    )
    q2 = (
        "SELECT o.id, i.sku, i.qty FROM qp_bench_orders o "
        "JOIN qp_bench_items i ON i.order_id = o.id "
        "WHERE o.customer_id = 42"
    )
    q3 = (
        "SELECT id, total FROM qp_bench_orders "
        "WHERE status = 'pending' AND total > 250.00"
    )
    upd = "UPDATE qp_bench_orders SET status = 'shipped' WHERE id = 10"
    read_stmts = [q1, q2, q3]

    with open_pg_session(shadow_dsn, read_only=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS hypopg;")
                cur.execute("DROP TABLE IF EXISTS qp_bench_items;")
                cur.execute("DROP TABLE IF EXISTS qp_bench_orders;")
                cur.execute(
                    """
                    CREATE TABLE qp_bench_orders (
                        id BIGSERIAL PRIMARY KEY,
                        customer_id INT NOT NULL,
                        status TEXT NOT NULL,
                        total NUMERIC(10, 2) NOT NULL,
                        region TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        notes TEXT NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE qp_bench_items (
                        id BIGSERIAL PRIMARY KEY,
                        order_id BIGINT NOT NULL REFERENCES qp_bench_orders(id),
                        sku TEXT NOT NULL,
                        qty INT NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    INSERT INTO qp_bench_orders (
                        customer_id, status, total, region, created_at, notes
                    )
                    SELECT (g %% 2500) + 1,
                           CASE WHEN g %% 20 = 0 THEN 'pending' ELSE 'shipped' END,
                           (g %% 400)::numeric + 1.25,
                           'R' || (g %% 6),
                           TIMESTAMPTZ '2026-01-01 00:00:00Z' + (g * INTERVAL '1 minute'),
                           repeat('n', 110)
                    FROM generate_series(1, %s) AS g;
                    """,
                    (rows,),
                )
                cur.execute(
                    """
                    INSERT INTO qp_bench_items (order_id, sku, qty)
                    SELECT ((g - 1) %% %s) + 1,
                           'SKU-' || (g %% 500),
                           (g %% 5) + 1
                    FROM generate_series(1, %s) AS g;
                    """,
                    (rows, rows * 2),
                )
                cur.execute(
                    "CREATE INDEX idx_qp_bench_cust ON qp_bench_orders (customer_id);"
                )
                cur.execute(
                    "CREATE INDEX idx_qp_bench_unused_region ON qp_bench_orders (region);"
                )
                cur.execute("ANALYZE qp_bench_orders;")
                cur.execute("ANALYZE qp_bench_items;")
            conn.commit()

            # 1. Capture healthy snapshot, drop index to inject regression, and diff
            pg_ver, pg_set, base_caps, _ = capture_snapshot(
                shadow_dsn, read_stmts, analyze=True, read_only=True
            )
            base_sid = store.save_snapshot(
                "bench-baseline", pg_ver, base_caps, settings=pg_set, overwrite=True
            )

            with conn.cursor() as cur:
                cur.execute("DROP INDEX idx_qp_bench_cust;")
                cur.execute("ANALYZE qp_bench_orders;")
            conn.commit()

            _, _, reg_caps, _ = capture_snapshot(
                shadow_dsn, read_stmts, analyze=True, read_only=True
            )
            cand_sid = store.save_snapshot(
                "bench-regressed", pg_ver, reg_caps, settings=pg_set, overwrite=True
            )

            diff_rep = diff_snapshots(
                baseline_id=base_sid,
                baseline_label="bench-baseline",
                baseline_plans=[p for p, _ in base_caps],
                candidate_id=cand_sid,
                candidate_label="bench-regressed",
                candidate_plans=[p for p, _ in reg_caps],
            )
            diff_id = store.save_diff_run(diff_rep, DiffPolicy())

            # 2. Ingest workload & synthesize candidates against unindexed regressed DB
            queries, write_profiles, _ = aggregate_workload(
                [(q1, 300, 12.0), (q2, 200, 15.0), (q3, 150, 9.0), (upd, 80, 1.0)]
            )
            wid = store.save_workload(
                "bench_ecommerce", "sql_file", queries, db_version=pg_ver, overwrite=True
            )
            overrides = {analyze_sql(raw_q).fingerprint: raw_q for raw_q in read_stmts}

            catalog = load_database_catalog(
                shadow_dsn, tables=["qp_bench_orders", "qp_bench_items"]
            )
            candidates = synthesize_candidates(queries, catalog)
            existing = [idx for cat in catalog.values() for idx in cat.existing_indexes]
            budget_bytes = int(budget_mb * 1024 * 1024)

            # 3. Compare Knapsack vs. Write-Aware Extend+KMN + Unused Index scan
            with HypoPGEvaluator(shadow_dsn) as evaluator:
                unused = evaluator.find_unused_physical_indexes(
                    queries, existing, sql_overrides=overrides
                )
                base_plans, iso_evals = evaluator.evaluate_candidates_isolated(
                    queries, candidates, sql_overrides=overrides
                )
                knap_rep = solve_knapsack(
                    workload_id=wid,
                    workload_name="bench_ecommerce",
                    queries=queries,
                    candidates=candidates,
                    baseline_plans=base_plans,
                    isolated_evals=iso_evals,
                    write_profiles=write_profiles,
                    catalog=catalog,
                    budget_bytes=budget_bytes,
                    write_penalty=write_penalty,
                    unused_indexes=unused,
                )
                ext_rep = solve_extend_kmn(
                    workload_id=wid,
                    workload_name="bench_ecommerce",
                    oracle=evaluator,
                    queries=queries,
                    candidates=candidates,
                    write_profiles=write_profiles,
                    catalog=catalog,
                    budget_bytes=budget_bytes,
                    write_penalty=write_penalty,
                    sql_overrides=overrides,
                    unused_indexes=unused,
                )

            store.save_advice_run(knap_rep)
            ext_aid = store.save_advice_run(ext_rep)

            # 4. Physical shadow verification of Extend+KMN recommendations
            ver_rep = verify_advice_on_shadow(
                shadow_dsn=shadow_dsn,
                advice_run_id=ext_aid,
                recommendations=ext_rep.recommendations,
                statements=read_stmts,
                rounds=rounds,
            )
            ver_id = store.save_verification_run(ver_rep)

            worst_diff = diff_rep.query_diffs[0]
            return BenchmarkSummary(
                rows_seeded=rows,
                regression_verdict=diff_rep.verdict,
                regression_rule=worst_diff.primary_rule,
                regression_buffer_ratio=worst_diff.buffer_ratio,
                knapsack_cost_drop_pct=knap_rep.cost_reduction_pct,
                knapsack_used_kib=round(knap_rep.used_bytes / 1024.0, 1),
                extend_cost_drop_pct=ext_rep.cost_reduction_pct,
                extend_used_kib=round(ext_rep.used_bytes / 1024.0, 1),
                extend_index_count=len(ext_rep.recommendations),
                unused_indexes_detected=len(unused),
                shadow_p95_drop_pct=ver_rep.p95_drop_pct,
                shadow_buffer_drop_pct=ver_rep.buffer_drop_pct,
                shadow_physical_kib=round(ver_rep.physical_index_bytes / 1024.0, 1),
                diff_run_id=diff_id,
                advice_run_id=ext_aid,
                verification_id=ver_id,
            )
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS qp_bench_items;")
                cur.execute("DROP TABLE IF EXISTS qp_bench_orders;")
            conn.commit()