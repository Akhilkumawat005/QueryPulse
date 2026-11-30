from __future__ import annotations

import json
from typing import Any

from querypulse import __version__
from querypulse.differ.models import DiffReport

SARIF_SCHEMA = (
    "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/main/"
    "sarif-2.1/schema/sarif-schema-2.1.0.json"
)

RULE_DESCRIPTIONS: dict[str, str] = {
    "SEQ_SCAN_FLIP": "Execution plan degraded from an Index/Bitmap Scan to a Sequential Scan.",
    "NESTED_LOOP_FLIP": "Join degraded to an unindexed Nested Loop over a large row product.",
    "TEMP_SPILL": "Query introduced disk spills (external merge sort or multi-batch hash).",
    "BUFFER_EXPLOSION": "Total shared/temp buffer reads exceeded critical failure threshold.",
    "BUFFER_AMPLIFICATION": "Total buffer reads increased above warning threshold.",
    "Q_ERROR_SPIKE": "Planner cardinality estimation q-error drifted sharply from actual rows.",
    "INDEX_SEARCH_SURGE": "PostgreSQL 18 Index Searches amplified significantly vs. baseline.",
}


def render_json_report(report: DiffReport) -> str:
    """Serialize a DiffReport as formatted JSON."""
    return report.model_dump_json(indent=2)


def render_markdown_report(report: DiffReport) -> str:
    """Render a concise GitHub Pull Request Markdown summary table."""
    badge = {"PASS": "PASS", "WARN": "WARN", "FAIL": "FAIL"}[report.verdict]
    lines = [
        f"## QueryPulse Plan Regression Gate — **{badge}**",
        "",
        f"- **Baseline:** `{report.baseline_label}`",
        f"- **Candidate:** `{report.candidate_label}`",
        (
            f"- **Summary:** {report.total_queries_compared} queries compared | "
            f"**{report.regressions_count} FAIL** | "
            f"**{report.warnings_count} WARN** | "
            f"**{report.improved_count} IMPROVED**"
        ),
        "",
        "| Verdict | Fingerprint | Rule | Buffers (Base -> Cand) | Ratio | Summary |",
        "| :--- | :--- | :--- | ---: | ---: | :--- |",
    ]

    for qd in report.query_diffs:
        summary_escaped = qd.summary.replace("|", "\\|")
        lines.append(
            f"| **{qd.verdict}** | `{qd.fingerprint[:12]}` | `{qd.primary_rule}` | "
            f"{qd.baseline_buffers:,} -> {qd.candidate_buffers:,} | "
            f"{qd.buffer_ratio:.2f}x | {summary_escaped} |"
        )

    if not report.query_diffs:
        lines.append("| PASS | - | - | 0 -> 0 | 1.00x | No shared queries to compare |")

    return "\n".join(lines) + "\n"


def render_sarif_report(report: DiffReport) -> str:
    """Export FAIL and WARN findings as a SARIF 2.1.0 artifact for GitHub Code Scanning."""
    rules_seen: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for qd in report.query_diffs:
        for finding in qd.findings:
            if finding.severity == "PASS":
                continue
            if finding.rule_code not in rules_seen:
                rules_seen[finding.rule_code] = {
                    "id": finding.rule_code,
                    "shortDescription": {
                        "text": RULE_DESCRIPTIONS.get(finding.rule_code, finding.rule_code)
                    },
                }
            level = "error" if finding.severity == "FAIL" else "warning"
            results.append(
                {
                    "ruleId": finding.rule_code,
                    "level": level,
                    "message": {
                        "text": (
                            f"[{qd.fingerprint[:12]}] {finding.summary} "
                            f"(SQL: {qd.normalized_sql[:120]})"
                        )
                    },
                    "properties": {
                        "fingerprint": qd.fingerprint,
                        "buffer_ratio": qd.buffer_ratio,
                        "baseline_buffers": qd.baseline_buffers,
                        "candidate_buffers": qd.candidate_buffers,
                        "details": finding.details,
                    },
                }
            )

    sarif: dict[str, Any] = {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "QueryPulse",
                        "version": __version__,
                        "rules": list(rules_seen.values()),
                    }
                },
                "results": results,
            }
        ],
    }
    return json.dumps(sarif, indent=2)