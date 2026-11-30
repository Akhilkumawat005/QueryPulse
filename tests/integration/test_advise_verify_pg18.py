from pathlib import Path

import pytest

from querypulse.config import get_settings
from querypulse.db import open_pg_session
from querypulse.evaluator import HypoPGEvaluator
from querypulse.ingestion import aggregate_workload
from querypulse.optimizer import solve_extend_kmn
from querypulse.storage import MetadataStore
from querypulse.synthesizer import load_database_catalog, synthesize_candidates
from querypulse.verifier import verify_advice_on_shadow


@pytest.mark.integration
def test_pg18_end_to_end_advise_and_physical_shadow_verification(tmp_path: Path) -> None:
    settings = get_settings()

    with open_pg_session(settings.shadow_dsn, read_only=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS hypopg;")
                cur.execute("DROP TABLE IF EXISTS qp_stage6_orders;")
                cur.execute(
                    """
                    CREATE TABLE qp_stage6_orders (
                        id BIGSERIAL PRIMARY KEY,
                        customer_id INT NOT NULL,
                        status TEXT NOT NULL,
                        total NUMERIC(10, 2) NOT NULL,
                        payload TEXT NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    INSERT INTO qp_stage6_orders (customer_id, status, total, payload)
                    SELECT (g % 3000) + 1,
                           CASE WHEN g % 25 = 0 THEN 'pending' ELSE 'shipped' END,
                           (g % 500)::numeric + 0.50,
                           repeat('p', 120)
                    FROM generate_series(1, 25000) AS g;
                    """
                )
                cur.execute("ANALYZE qp_stage6_orders;")
            conn.commit()

            q1_sql = (
                "SELECT id, total FROM qp_stage6_orders "
                "WHERE customer_id = 42 AND status = 'pending'"
            )
            upd_sql = "UPDATE qp_stage6_orders SET status = 'shipped' WHERE id = 1"

            queries, write_profiles, skipped = aggregate_workload(
                [(q1_sql, 200, 10.0), (upd_sql, 50, 1.0)]
            )
            assert skipped == 0
            select_q = next(q for q in queries if q.stmt_type == "SELECT")
            overrides = {select_q.fingerprint: q1_sql}

            store = MetadataStore(tmp_path / "qp.db")
            wid = store.save_workload("stage6_e2e", "sql_file", queries)

            # 1. Synthesize + Optimize via live pinned-session hypopg Extend+KMN
            catalog = load_database_catalog(settings.shadow_dsn, tables=["qp_stage6_orders"])
            candidates = synthesize_candidates(queries, catalog)

            with HypoPGEvaluator(settings.shadow_dsn) as evaluator:
                advice = solve_extend_kmn(
                    workload_id=wid,
                    workload_name="stage6_e2e",
                    oracle=evaluator,
                    queries=queries,
                    candidates=candidates,
                    write_profiles=write_profiles,
                    catalog=catalog,
                    budget_bytes=20 * 1024 * 1024,
                    write_penalty=0.2,
                    sql_overrides=overrides,
                )

            assert advice.recommendations, "Expected at least one advised index"
            assert advice.cost_reduction_pct >= 80.0
            advice_id = store.save_advice_run(advice)

            # 2. Physically verify on shadow PG 18 & confirm real buffer + latency drop
            ver = verify_advice_on_shadow(
                shadow_dsn=settings.shadow_dsn,
                advice_run_id=advice_id,
                recommendations=advice.recommendations,
                statements=[q1_sql],
                rounds=3,
            )
            assert not ver.failed_ddls
            assert ver.physical_index_bytes > 0
            assert ver.buffer_drop_pct >= 70.0
            assert ver.p95_drop_pct > 0.0

            ver_id = store.save_verification_run(ver)
            loaded_ver = store.get_verification_run(ver_id)
            assert loaded_ver.buffer_drop_pct == ver.buffer_drop_pct

            # 3. Confirm shadow cleanup dropped all temporary test indexes
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT indexname FROM pg_indexes
                    WHERE tablename = 'qp_stage6_orders' AND indexname LIKE 'idx_qp_%';
                    """
                )
                assert cur.fetchall() == []
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS qp_stage6_orders;")
            conn.commit()