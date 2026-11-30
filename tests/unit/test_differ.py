from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from querypulse.config import DiffPolicy
from querypulse.differ import (
    diff_plans,
    diff_snapshots,
    render_markdown_report,
    render_sarif_report,
)
from querypulse.storage import MetadataStore
from querypulse.telemetry import NormalizedPlan, normalize_explain_json


def _make_plan(
    raw_plan: dict[str, Any],
    *,
    fp: str = "fp_01",
    sql: str = "SELECT * FROM orders WHERE customer_id = $1",
    relation_pages: dict[str, int] | None = None,
) -> NormalizedPlan:
    return normalize_explain_json(
        [{"Plan": raw_plan, "Execution Time": 5.0}],
        fingerprint=fp,
        normalized_sql=sql,
        pg_version="18.0",
        relation_pages=relation_pages or {"orders": 500, "order_items": 1500},
    )


def test_seq_scan_flip_fails_on_large_table_and_ignores_tiny_table() -> None:
    idx_node = {
        "Node Type": "Index Scan",
        "Relation Name": "orders",
        "Alias": "o",
        "Plan Rows": 10,
        "Actual Rows": 10,
        "Actual Loops": 1,
        "Actual Total Time": 0.5,
        "Shared Hit Blocks": 12,
    }
    seq_node = {
        "Node Type": "Seq Scan",
        "Relation Name": "orders",
        "Alias": "o",
        "Plan Rows": 10,
        "Actual Rows": 10,
        "Actual Loops": 1,
        "Actual Total Time": 12.0,
        "Shared Hit Blocks": 600,
    }

    # Large table (500 pages >= 100) -> FAIL on SEQ_SCAN_FLIP + BUFFER_EXPLOSION
    large_diff = diff_plans(
        _make_plan(idx_node, relation_pages={"orders": 500}),
        _make_plan(seq_node, relation_pages={"orders": 500}),
    )
    assert large_diff.verdict == "FAIL"
    rules = {f.rule_code for f in large_diff.findings}
    assert "SEQ_SCAN_FLIP" in rules
    assert "BUFFER_EXPLOSION" in rules

    # Tiny lookup table (8 pages < 100, small buffer delta) -> PASS
    tiny_seq = {**seq_node, "Shared Hit Blocks": 20}
    tiny_diff = diff_plans(
        _make_plan(idx_node, relation_pages={"orders": 8}),
        _make_plan(tiny_seq, relation_pages={"orders": 8}),
    )
    assert tiny_diff.verdict == "PASS"


def test_nested_loop_flip_and_temp_spill_detection() -> None:
    hash_join = {
        "Node Type": "Hash Join",
        "Join Type": "Inner",
        "Plan Rows": 500,
        "Actual Rows": 500,
        "Actual Loops": 1,
        "Actual Total Time": 8.0,
        "Shared Hit Blocks": 300,
        "Plans": [
            {
                "Node Type": "Seq Scan",
                "Parent Relationship": "Outer",
                "Relation Name": "orders",
                "Plan Rows": 500,
                "Actual Rows": 500,
                "Actual Loops": 1,
                "Shared Hit Blocks": 100,
            },
            {
                "Node Type": "Seq Scan",
                "Parent Relationship": "Inner",
                "Relation Name": "order_items",
                "Plan Rows": 500,
                "Actual Rows": 500,
                "Actual Loops": 1,
                "Shared Hit Blocks": 200,
            },
        ],
    }
    bad_nested = {
        "Node Type": "Nested Loop",
        "Join Type": "Inner",
        "Plan Rows": 500,
        "Actual Rows": 500,
        "Actual Loops": 1,
        "Actual Total Time": 95.0,
        "Shared Hit Blocks": 400,
        "Temp Written Blocks": 250,
        "Temp Read Blocks": 250,
        "Plans": hash_join["Plans"],
    }

    qd = diff_plans(_make_plan(hash_join), _make_plan(bad_nested))
    rules = {f.rule_code for f in qd.findings}
    assert qd.verdict == "FAIL"
    assert "NESTED_LOOP_FLIP" in rules
    assert "TEMP_SPILL" in rules


def test_q_error_spike_and_pg18_index_search_surge_warnings() -> None:
    base_node = {
        "Node Type": "Index Scan",
        "Relation Name": "orders",
        "Plan Rows": 10,
        "Actual Rows": 12,
        "Actual Loops": 1,
        "Actual Total Time": 0.4,
        "Shared Hit Blocks": 40,
        "Index Searches": 1,
    }
    drifted_node = {
        "Node Type": "Index Scan",
        "Relation Name": "orders",
        "Plan Rows": 10,
        "Actual Rows": 250,
        "Actual Loops": 1,
        "Actual Total Time": 2.1,
        "Shared Hit Blocks": 90,
        "Index Searches": 45,
    }

    qd = diff_plans(_make_plan(base_node), _make_plan(drifted_node))
    rules = {f.rule_code for f in qd.findings}
    assert qd.verdict == "WARN"
    assert "Q_ERROR_SPIKE" in rules
    assert "INDEX_SEARCH_SURGE" in rules


def test_fault_injection_precision_and_recall_exceeds_95_percent() -> None:
    """Verify >95% precision and recall across 20 labeled regression vs. benign pairs."""
    tp = fp = fn = tn = 0

    for i in range(10):
        # 10 True Regressions (5 Seq Scan flips, 3 Temp Spills, 2 Buffer Explosions)
        base = _make_plan(
            {
                "Node Type": "Index Scan",
                "Relation Name": "orders",
                "Plan Rows": 20,
                "Actual Rows": 20,
                "Actual Loops": 1,
                "Shared Hit Blocks": 30 + i,
            },
            fp=f"reg_{i}",
        )
        if i < 5:
            cand_raw = {
                "Node Type": "Seq Scan",
                "Relation Name": "orders",
                "Plan Rows": 20,
                "Actual Rows": 20,
                "Actual Loops": 1,
                "Shared Hit Blocks": 650 + i * 20,
            }
        elif i < 8:
            cand_raw = {
                "Node Type": "Sort",
                "Sort Method": "external merge",
                "Sort Space Type": "Disk",
                "Plan Rows": 20,
                "Actual Rows": 20,
                "Actual Loops": 1,
                "Shared Hit Blocks": 50,
                "Temp Written Blocks": 120 + i * 10,
            }
        else:
            cand_raw = {
                "Node Type": "Index Scan",
                "Relation Name": "orders",
                "Plan Rows": 20,
                "Actual Rows": 20,
                "Actual Loops": 1,
                "Shared Hit Blocks": 900 + i * 50,
            }
        res = diff_plans(base, _make_plan(cand_raw, fp=f"reg_{i}"))
        if res.verdict == "FAIL":
            tp += 1
        else:
            fn += 1

    for i in range(10):
        # 10 Benign Changes (minor buffer jitter, improvements, tiny-table seq scan)
        base = _make_plan(
            {
                "Node Type": "Index Scan",
                "Relation Name": "tiny_cfg",
                "Plan Rows": 10,
                "Actual Rows": 10,
                "Actual Loops": 1,
                "Shared Hit Blocks": 40,
            },
            fp=f"ok_{i}",
            relation_pages={"tiny_cfg": 5},
        )
        cand_raw = {
            "Node Type": "Seq Scan" if i < 3 else "Index Scan",
            "Relation Name": "tiny_cfg",
            "Plan Rows": 10,
            "Actual Rows": 10,
            "Actual Loops": 1,
            "Shared Hit Blocks": 15 if i >= 7 else 45,
        }
        res = diff_plans(base, _make_plan(cand_raw, fp=f"ok_{i}", relation_pages={"tiny_cfg": 5}))
        if res.verdict == "FAIL":
            fp += 1
        else:
            tn += 1

    precision = tp / max(tp + fp, 1)
    recall = tp / max(tp + fn, 1)
    assert precision >= 0.95
    assert recall >= 0.95
    assert tn == 10


def test_reporters_and_sqlite_diff_roundtrip(tmp_path: Path) -> None:
    base_plan = _make_plan(
        {
            "Node Type": "Index Scan",
            "Relation Name": "orders",
            "Plan Rows": 10,
            "Actual Rows": 10,
            "Actual Loops": 1,
            "Shared Hit Blocks": 15,
        },
        fp="fp_roundtrip",
    )
    cand_plan = _make_plan(
        {
            "Node Type": "Seq Scan",
            "Relation Name": "orders",
            "Plan Rows": 10,
            "Actual Rows": 10,
            "Actual Loops": 1,
            "Shared Hit Blocks": 800,
        },
        fp="fp_roundtrip",
    )

    store = MetadataStore(tmp_path / "qp.db")
    base_id = store.save_snapshot("main", "18.7", [(base_plan, [{"Plan": {}}])])
    cand_id = store.save_snapshot("pr-1", "18.7", [(cand_plan, [{"Plan": {}}])])

    report = diff_snapshots(
        baseline_id=base_id,
        baseline_label="main",
        baseline_plans=[base_plan],
        candidate_id=cand_id,
        candidate_label="pr-1",
        candidate_plans=[cand_plan],
    )
    diff_id = store.save_diff_run(report, DiffPolicy())

    loaded = store.get_diff_run(diff_id)
    assert loaded.verdict == "FAIL"
    assert loaded.regressions_count == 1
    assert loaded.query_diffs[0].primary_rule == "SEQ_SCAN_FLIP"

    md = render_markdown_report(loaded)
    assert "QueryPulse Plan Regression Gate" in md
    assert "SEQ_SCAN_FLIP" in md

    sarif = json.loads(render_sarif_report(loaded))
    assert sarif["version"] == "2.1.0"
    assert len(sarif["runs"][0]["results"]) >= 1
    assert sarif["runs"][0]["results"][0]["level"] == "error"