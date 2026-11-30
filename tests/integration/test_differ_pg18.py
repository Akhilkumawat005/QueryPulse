import pytest

from querypulse.config import get_settings
from querypulse.db import open_pg_session
from querypulse.differ import diff_snapshots
from querypulse.telemetry import capture_snapshot


@pytest.mark.integration
def test_pg18_detects_live_injected_seq_scan_regression() -> None:
    settings = get_settings()
    query = "SELECT id, total FROM qp_stage4_orders WHERE customer_id = 42"

    with open_pg_session(settings.shadow_dsn, read_only=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS qp_stage4_orders;")
                cur.execute(
                    """
                    CREATE TABLE qp_stage4_orders (
                        id BIGSERIAL PRIMARY KEY,
                        customer_id INT NOT NULL,
                        total NUMERIC(10, 2) NOT NULL,
                        padding TEXT NOT NULL
                    );
                    """
                )
                # ~20,000 padded rows -> >450 heap pages (well above 100-page threshold)
                cur.execute(
                    """
                    INSERT INTO qp_stage4_orders (customer_id, total, padding)
                    SELECT (g % 2000) + 1,
                           (g % 500)::numeric + 0.99,
                           repeat('x', 140)
                    FROM generate_series(1, 20000) AS g;
                    """
                )
                cur.execute(
                    "CREATE INDEX idx_qp_stage4_cust ON qp_stage4_orders (customer_id);"
                )
                cur.execute("ANALYZE qp_stage4_orders;")
            conn.commit()

            # 1. Capture healthy indexed baseline
            _, _, base_caps, base_errs = capture_snapshot(
                settings.shadow_dsn, [query], analyze=True, read_only=True
            )
            assert not base_errs and len(base_caps) == 1

            # 2. Inject real regression by dropping the index
            with conn.cursor() as cur:
                cur.execute("DROP INDEX idx_qp_stage4_cust;")
                cur.execute("ANALYZE qp_stage4_orders;")
            conn.commit()

            _, _, cand_caps, cand_errs = capture_snapshot(
                settings.shadow_dsn, [query], analyze=True, read_only=True
            )
            assert not cand_errs and len(cand_caps) == 1

            # 3. Diff snapshots and confirm deterministic FAIL verdict
            report = diff_snapshots(
                baseline_id="base",
                baseline_label="main",
                baseline_plans=[base_caps[0][0]],
                candidate_id="cand",
                candidate_label="pr-drop-idx",
                candidate_plans=[cand_caps[0][0]],
            )
            assert report.verdict == "FAIL"
            assert report.regressions_count == 1
            rules = {f.rule_code for f in report.query_diffs[0].findings}
            assert "SEQ_SCAN_FLIP" in rules
            assert report.query_diffs[0].buffer_ratio >= 2.0
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS qp_stage4_orders;")
            conn.commit()