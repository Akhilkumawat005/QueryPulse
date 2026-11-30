from pathlib import Path
from typing import Any

from querypulse.storage import MetadataStore
from querypulse.telemetry import normalize_explain_json, sanitize_filter_expr


def test_nested_loop_exclusive_time_and_buffer_normalization() -> None:
    """Verify per-loop time multiplication vs cumulative-buffer subtraction."""
    raw: list[dict[str, Any]] = [
        {
            "Plan": {
                "Node Type": "Nested Loop",
                "Join Type": "Inner",
                "Startup Cost": 0.43,
                "Total Cost": 250.0,
                "Plan Rows": 100,
                "Actual Rows": 100,
                "Actual Loops": 1,
                "Actual Total Time": 12.0,
                "Shared Hit Blocks": 500,
                "Shared Read Blocks": 20,
                "Plans": [
                    {
                        "Node Type": "Index Scan",
                        "Parent Relationship": "Outer",
                        "Relation Name": "orders",
                        "Alias": "o",
                        "Index Name": "idx_orders_customer",
                        "Index Cond": "(customer_id = 42)",
                        "Startup Cost": 0.29,
                        "Total Cost": 45.0,
                        "Plan Rows": 100,
                        "Actual Rows": 100,
                        "Actual Loops": 1,
                        "Actual Total Time": 1.5,
                        "Shared Hit Blocks": 100,
                        "Shared Read Blocks": 5,
                        "Index Searches": 1,
                    },
                    {
                        "Node Type": "Index Scan",
                        "Parent Relationship": "Inner",
                        "Relation Name": "order_items",
                        "Alias": "oi",
                        "Index Name": "idx_items_order",
                        "Index Cond": "(order_id = o.id)",
                        "Startup Cost": 0.14,
                        "Total Cost": 2.0,
                        "Plan Rows": 5,
                        "Actual Rows": 50,
                        "Actual Loops": 100,
                        "Actual Total Time": 0.08,
                        "Shared Hit Blocks": 400,
                        "Shared Read Blocks": 15,
                        "Index Searches": 100,
                    },
                ],
            },
            "Planning Time": 0.42,
            "Execution Time": 12.15,
            "Settings": {"random_page_cost": "1.1"},
        }
    ]

    plan = normalize_explain_json(
        raw,
        fingerprint="fp_nested_01",
        normalized_sql="SELECT * FROM orders o JOIN order_items oi ON oi.order_id = o.id",
        pg_version="18.0",
        relation_pages={"orders": 1200, "order_items": 4500},
    )

    root = plan.root
    outer, inner = root.children

    # Inner node: time multiplied by 100 loops (8.0 ms), buffers NOT multiplied (415 blocks)
    assert inner.total_time_ms == 8.0
    assert inner.total_buffers == 415
    assert inner.exclusive_buffers == 415
    assert inner.index_searches == 100
    assert inner.q_error == 10.0  # 50 actual vs 5 planned per loop

    # Root Nested Loop: exclusive time = 12.0 - (1.5 + 8.0) = 2.5 ms; exclusive buffers = 0
    assert root.total_time_ms == 12.0
    assert root.exclusive_time_ms == 2.5
    assert root.total_buffers == 520
    assert root.exclusive_buffers == 0
    assert root.target_relations == ["order_items", "orders"]

    # PII literal scrubbing on Index Cond
    assert outer.filter_fingerprint == "Index Cond:(customer_id = #)"
    assert plan.max_q_error == 10.0
    assert plan.relation_pages["orders"] == 1200


def test_parallel_gather_and_zero_loop_q_error_edge_cases() -> None:
    raw: dict[str, Any] = {
        "Plan": {
            "Node Type": "Gather",
            "Startup Cost": 1000.0,
            "Total Cost": 5000.0,
            "Plan Rows": 1000,
            "Actual Rows": 1000,
            "Actual Loops": 1,
            "Actual Total Time": 25.0,
            "Workers Launched": 2,
            "Shared Hit Blocks": 3000,
            "Plans": [
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "events",
                    "Startup Cost": 0.0,
                    "Total Cost": 3500.0,
                    "Plan Rows": 500,
                    "Actual Rows": 333.33,
                    "Actual Loops": 3,
                    "Actual Total Time": 20.0,
                    "Shared Hit Blocks": 3000,
                },
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "never_executed",
                    "Startup Cost": 0.0,
                    "Total Cost": 10.0,
                    "Plan Rows": 100,
                    "Actual Rows": 0,
                    "Actual Loops": 0,
                    "Actual Total Time": 0.0,
                },
            ],
        }
    }

    plan = normalize_explain_json(raw, fingerprint="fp_par", normalized_sql="SELECT 1")
    gather = plan.root
    worker_scan, dead_branch = gather.children

    assert worker_scan.is_parallel_worker is True
    # Gather exclusive time uses child wall-clock (20.0), not worker-summed (60.0)
    assert gather.exclusive_time_ms == 5.0
    # Unexecuted branch (Actual Loops == 0) must yield q_error=None, never divide-by-zero
    assert dead_branch.q_error is None


def test_sanitize_filter_and_snapshot_sqlite_roundtrip(tmp_path: Path) -> None:
    assert (
        sanitize_filter_expr("(email = 'alice@example.com'::text) AND (age >= 30)")
        == "(email = '$'::text) AND (age >= #)"
    )

    raw = [
        {
            "Plan": {
                "Node Type": "Sort",
                "Sort Method": "external merge",
                "Sort Space Type": "Disk",
                "Sort Space Used": 4096,
                "Startup Cost": 100.0,
                "Total Cost": 150.0,
                "Plan Rows": 1000,
                "Actual Rows": 1000,
                "Actual Loops": 1,
                "Actual Total Time": 14.5,
                "Shared Hit Blocks": 200,
                "Temp Read Blocks": 500,
                "Temp Written Blocks": 500,
            },
            "Execution Time": 14.8,
        }
    ]
    plan = normalize_explain_json(raw, fingerprint="fp_sort", normalized_sql="SELECT * FROM t")
    assert plan.temp_written_blocks == 500
    assert plan.total_buffers == 1200  # 200 hit + 500 temp read + 500 temp written

    store = MetadataStore(tmp_path / "qp.db")
    store.save_snapshot(
        label="baseline-v1",
        pg_version="18.0",
        captures=[(plan, raw)],
        git_sha="abc1234",
    )

    summary, loaded = store.get_snapshot("baseline-v1")
    assert summary.plan_count == 1
    assert summary.total_buffers == 1200
    assert loaded[0].root.sort_method == "external merge"
    assert loaded[0].temp_written_blocks == 500