import pytest

from querypulse.config import get_settings
from querypulse.db import open_pg_session
from querypulse.telemetry import capture_explain_plan


@pytest.mark.integration
def test_pg18_explain_analyze_buffers_index_searches_and_dml_rollback() -> None:
    settings = get_settings()
    with open_pg_session(settings.shadow_dsn, read_only=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS qp_stage3_orders;")
                cur.execute(
                    """
                    CREATE TABLE qp_stage3_orders (
                        id BIGSERIAL PRIMARY KEY,
                        customer_id INT NOT NULL,
                        status TEXT NOT NULL,
                        total NUMERIC(10, 2) NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    INSERT INTO qp_stage3_orders (customer_id, status, total)
                    SELECT (g % 500) + 1,
                           CASE WHEN g % 10 = 0 THEN 'pending' ELSE 'shipped' END,
                           (g % 200)::numeric + 1.50
                    FROM generate_series(1, 5000) AS g;
                    """
                )
                cur.execute(
                    "CREATE INDEX idx_qp_stage3_cust ON qp_stage3_orders (customer_id);"
                )
                cur.execute("ANALYZE qp_stage3_orders;")
            conn.commit()

            # 1. Indexed query -> verifies PG 18 Index Searches & buffers
            idx_plan, _ = capture_explain_plan(
                conn,
                "SELECT id, total FROM qp_stage3_orders WHERE customer_id = 42",
                analyze=True,
                read_only=False,
                pg_version="18",
            )
            assert idx_plan.is_analyzed is True
            assert idx_plan.total_buffers > 0
            nodes = idx_plan.root.iter_nodes()
            idx_nodes = [n for n in nodes if "Index" in n.node_type]
            assert idx_nodes, f"Expected an Index scan node, got {[n.node_type for n in nodes]}"
            assert any(n.index_searches is not None and n.index_searches >= 1 for n in idx_nodes)

            # 2. DML EXPLAIN ANALYZE -> verifies SAVEPOINT rollback leaves table untouched
            upd_plan, _ = capture_explain_plan(
                conn,
                "UPDATE qp_stage3_orders SET status = 'cancelled' WHERE id = 1",
                analyze=True,
                read_only=False,
                pg_version="18",
            )
            assert upd_plan.is_analyzed is True

            with conn.cursor() as cur:
                cur.execute("SELECT status FROM qp_stage3_orders WHERE id = 1;")
                row = cur.fetchone()
                assert row is not None
                assert row["status"] != "cancelled"
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS qp_stage3_orders;")
            conn.commit()