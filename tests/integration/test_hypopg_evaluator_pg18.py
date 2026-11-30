import pytest

from querypulse.config import get_settings
from querypulse.db import open_pg_session
from querypulse.evaluator import HypoPGEvaluator
from querypulse.ingestion import analyze_sql
from querypulse.synthesizer import load_database_catalog, synthesize_candidates


@pytest.mark.integration
def test_pg18_synthesizer_hypopg_evaluation_and_hide_unused_index() -> None:
    settings = get_settings()

    # Seed realistic 20,000-row table on disposable shadow DB
    with open_pg_session(settings.shadow_dsn, read_only=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS hypopg;")
                cur.execute("DROP TABLE IF EXISTS qp_stage5_orders;")
                cur.execute(
                    """
                    CREATE TABLE qp_stage5_orders (
                        id BIGSERIAL PRIMARY KEY,
                        customer_id INT NOT NULL,
                        status TEXT NOT NULL,
                        total NUMERIC(10, 2) NOT NULL,
                        region_code TEXT NOT NULL,
                        metadata JSONB NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    INSERT INTO qp_stage5_orders (
                        customer_id, status, total, region_code, metadata
                    )
                    SELECT (g % 2500) + 1,
                           CASE WHEN g % 20 = 0 THEN 'pending' ELSE 'shipped' END,
                           (g % 400)::numeric + 1.25,
                           'R' || (g % 5),
                           jsonb_build_object(
                               'tier', CASE WHEN g % 10 = 0 THEN 'vip' ELSE 'std' END
                           )
                    FROM generate_series(1, 20000) AS g;
                    """
                )
                # Plant one redundant/unused physical index on region_code
                cur.execute(
                    "CREATE INDEX idx_qp_stage5_unused_region ON qp_stage5_orders (region_code);"
                )
                cur.execute("ANALYZE qp_stage5_orders;")
            conn.commit()

            q1_sql = (
                "SELECT id, total FROM qp_stage5_orders "
                "WHERE customer_id = 42 AND status = 'pending'"
            )
            q2_sql = (
                "SELECT id FROM qp_stage5_orders "
                "WHERE metadata @> '{\"tier\": \"vip\"}'::jsonb"
            )
            q1 = analyze_sql(q1_sql, exec_count=200)
            q2 = analyze_sql(q2_sql, exec_count=50)
            overrides = {q1.fingerprint: q1_sql, q2.fingerprint: q2_sql}

            # 1. Read catalog strictly read-only & synthesize candidates
            catalog = load_database_catalog(settings.shadow_dsn, tables=["qp_stage5_orders"])
            assert "qp_stage5_orders" in catalog
            candidates = synthesize_candidates([q1, q2], catalog)
            assert any(c.eval_track == "hypopg" for c in candidates)
            assert any(c.eval_track == "shadow_physical" for c in candidates)

            # 2. Evaluate Track A candidates via pinned read-only hypopg session
            with HypoPGEvaluator(settings.shadow_dsn) as evaluator:
                _, evals = evaluator.evaluate_candidates_isolated(
                    [q1, q2], candidates, sql_overrides=overrides
                )
                assert evals, "Expected at least one Track A hypopg evaluation"
                best = evals[0]
                assert best.error is None
                assert best.est_bytes >= 8192
                assert best.cost_reduction_pct >= 80.0
                assert q1.fingerprint in best.used_by_fingerprints

                # 3. Detect unused physical index via hypopg_hide_index()
                unused = evaluator.find_unused_physical_indexes(
                    [q1, q2],
                    catalog["qp_stage5_orders"].existing_indexes,
                    sql_overrides=overrides,
                )
                assert any(u.index_name == "idx_qp_stage5_unused_region" for u in unused)
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS qp_stage5_orders;")
            conn.commit()