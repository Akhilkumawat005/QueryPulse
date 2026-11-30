from __future__ import annotations

from collections.abc import Callable, Sequence

from querypulse.config import DiffPolicy
from querypulse.differ.models import (
    AlignmentStatus,
    DiffFinding,
    DiffReport,
    NodeAlignment,
    QueryPlanDiff,
    Severity,
)
from querypulse.telemetry.models import NormalizedPlan, PlanNode

INDEX_SCAN_TYPES = {
    "Index Scan",
    "Index Only Scan",
    "Bitmap Heap Scan",
    "Bitmap Index Scan",
}
SCAN_TYPES = INDEX_SCAN_TYPES | {"Seq Scan", "Tid Scan", "Tid Range Scan"}
JOIN_TYPES = {"Nested Loop", "Hash Join", "Merge Join"}
HASH_OR_MERGE_JOINS = {"Hash Join", "Merge Join"}
SORT_TYPES = {"Sort", "Incremental Sort"}
AGG_TYPES = {"Aggregate", "HashAggregate", "GroupAggregate"}

SEVERITY_RANK: dict[Severity, int] = {"PASS": 0, "WARN": 1, "FAIL": 2}
RULE_PRIORITY: dict[str, int] = {
    "SEQ_SCAN_FLIP": 0,
    "NESTED_LOOP_FLIP": 1,
    "TEMP_SPILL": 2,
    "BUFFER_EXPLOSION": 3,
    "INDEX_SEARCH_SURGE": 4,
    "Q_ERROR_SPIKE": 5,
    "BUFFER_AMPLIFICATION": 6,
}


def _node_category(node: PlanNode) -> str:
    if node.node_type in SCAN_TYPES:
        return "scan"
    if node.node_type in JOIN_TYPES:
        return "join"
    if node.node_type in SORT_TYPES:
        return "sort"
    if node.node_type in AGG_TYPES:
        return "agg"
    return f"other:{node.node_type}"


def _effective_rows(node: PlanNode) -> float:
    if node.actual_rows is not None and node.actual_loops > 0:
        return node.actual_rows * node.actual_loops
    return max(node.plan_rows, 0.0)


def _subtree_uses_index(node: PlanNode) -> bool:
    return any(n.node_type in INDEX_SCAN_TYPES for n in node.iter_nodes())


def _align_trees(
    base_root: PlanNode,
    cand_root: PlanNode,
) -> tuple[list[NodeAlignment], list[tuple[PlanNode, PlanNode]], list[PlanNode]]:
    """Align baseline and candidate PlanNodes semantically across tiered signature passes.

    Returns (alignments, matched_node_pairs, added_candidate_nodes).
    """
    base_nodes = base_root.iter_nodes()
    cand_nodes = cand_root.iter_nodes()

    matched_base: set[int] = set()
    matched_cand: set[int] = set()
    pairs: list[tuple[PlanNode, PlanNode]] = []

    # Ordered from strictest semantic signature to broadest structural fallback
    key_extractors: list[Callable[[PlanNode], tuple[object, ...]]] = [
        lambda n: (
            _node_category(n),
            tuple(n.target_relations),
            n.relation_name or "",
            n.alias or "",
            n.parent_relationship or "",
            n.filter_fingerprint or "",
        ),
        lambda n: (
            _node_category(n),
            tuple(n.target_relations),
            n.relation_name or "",
            n.alias or "",
            n.parent_relationship or "",
        ),
        lambda n: (
            _node_category(n),
            tuple(n.target_relations),
            n.relation_name or "",
            n.alias or "",
        ),
        lambda n: (
            _node_category(n),
            tuple(n.target_relations),
        ),
    ]

    for extractor in key_extractors:
        cand_buckets: dict[tuple[object, ...], list[int]] = {}
        for c_idx, c_node in enumerate(cand_nodes):
            if c_idx in matched_cand:
                continue
            cand_buckets.setdefault(extractor(c_node), []).append(c_idx)

        for b_idx, b_node in enumerate(base_nodes):
            if b_idx in matched_base:
                continue
            key = extractor(b_node)
            bucket = cand_buckets.get(key)
            if not bucket:
                continue
            # Prefer same node_type within bucket when multiple candidates share signature
            chosen_pos = 0
            for pos, c_idx in enumerate(bucket):
                if cand_nodes[c_idx].node_type == b_node.node_type:
                    chosen_pos = pos
                    break
            c_idx = bucket.pop(chosen_pos)
            matched_base.add(b_idx)
            matched_cand.add(c_idx)
            pairs.append((b_node, cand_nodes[c_idx]))

    alignments: list[NodeAlignment] = []
    for b_node, c_node in pairs:
        status: AlignmentStatus = (
            "MATCHED" if b_node.node_type == c_node.node_type else "CHANGED"
        )
        alignments.append(
            NodeAlignment(
                baseline_node_id=b_node.node_id,
                candidate_node_id=c_node.node_id,
                status=status,
                baseline_node_type=b_node.node_type,
                candidate_node_type=c_node.node_type,
                relation_name=c_node.relation_name or b_node.relation_name,
                target_relations=c_node.target_relations or b_node.target_relations,
                baseline_exclusive_buffers=b_node.exclusive_buffers,
                candidate_exclusive_buffers=c_node.exclusive_buffers,
                baseline_q_error=b_node.q_error,
                candidate_q_error=c_node.q_error,
                baseline_index_searches=b_node.index_searches,
                candidate_index_searches=c_node.index_searches,
            )
        )

    for b_idx, b_node in enumerate(base_nodes):
        if b_idx not in matched_base:
            alignments.append(
                NodeAlignment(
                    baseline_node_id=b_node.node_id,
                    candidate_node_id=None,
                    status="REMOVED",
                    baseline_node_type=b_node.node_type,
                    relation_name=b_node.relation_name,
                    target_relations=b_node.target_relations,
                    baseline_exclusive_buffers=b_node.exclusive_buffers,
                    baseline_q_error=b_node.q_error,
                    baseline_index_searches=b_node.index_searches,
                )
            )

    added_nodes: list[PlanNode] = []
    for c_idx, c_node in enumerate(cand_nodes):
        if c_idx not in matched_cand:
            added_nodes.append(c_node)
            alignments.append(
                NodeAlignment(
                    baseline_node_id=None,
                    candidate_node_id=c_node.node_id,
                    status="ADDED",
                    candidate_node_type=c_node.node_type,
                    relation_name=c_node.relation_name,
                    target_relations=c_node.target_relations,
                    candidate_exclusive_buffers=c_node.exclusive_buffers,
                    candidate_q_error=c_node.q_error,
                    candidate_index_searches=c_node.index_searches,
                )
            )

    return alignments, pairs, added_nodes


def _highest_severity(findings: Sequence[DiffFinding]) -> Severity:
    verdict: Severity = "PASS"
    for f in findings:
        if SEVERITY_RANK[f.severity] > SEVERITY_RANK[verdict]:
            verdict = f.severity
    return verdict


def _lookup_relpages(
    relation: str | None,
    baseline: NormalizedPlan,
    candidate: NormalizedPlan,
) -> int | None:
    if not relation:
        return None
    if relation in candidate.relation_pages:
        return candidate.relation_pages[relation]
    if relation in baseline.relation_pages:
        return baseline.relation_pages[relation]
    return None


def diff_plans(
    baseline: NormalizedPlan,
    candidate: NormalizedPlan,
    *,
    policy: DiffPolicy | None = None,
) -> QueryPlanDiff:
    """Compute a deterministic structural + buffer regression diff for one query."""
    pol = policy or DiffPolicy()
    alignments, pairs, added_nodes = _align_trees(baseline.root, candidate.root)
    findings: list[DiffFinding] = []

    # 1. Node-level structural & telemetry rules
    for b_node, c_node in pairs:
        rel = c_node.relation_name or b_node.relation_name

        # Rule: SEQ_SCAN_FLIP (Index/Bitmap Scan -> Seq Scan on non-trivial table)
        if b_node.node_type in INDEX_SCAN_TYPES and c_node.node_type == "Seq Scan":
            rel_pages = _lookup_relpages(rel, baseline, candidate)
            if rel_pages is None or rel_pages >= pol.min_seq_scan_pages:
                pages_msg = f"{rel_pages} pages" if rel_pages is not None else "unknown size"
                findings.append(
                    DiffFinding(
                        rule_code="SEQ_SCAN_FLIP",
                        severity="FAIL",
                        node_id=c_node.node_id,
                        relation_name=rel,
                        summary=(
                            f"Scan regression on '{rel or '?'}' ({pages_msg}): "
                            f"{b_node.node_type} -> Seq Scan"
                        ),
                        details={
                            "baseline_node": b_node.node_type,
                            "candidate_node": c_node.node_type,
                            "relpages": rel_pages,
                        },
                    )
                )

        # Rule: NESTED_LOOP_FLIP (Hash/Merge Join -> unindexed quadratic Nested Loop)
        if (
            b_node.node_type in HASH_OR_MERGE_JOINS
            and c_node.node_type == "Nested Loop"
            and len(c_node.children) >= 2
        ):
            outer_child = next(
                (ch for ch in c_node.children if ch.parent_relationship == "Outer"),
                c_node.children[0],
            )
            inner_child = next(
                (ch for ch in c_node.children if ch.parent_relationship == "Inner"),
                c_node.children[1],
            )
            row_product = _effective_rows(outer_child) * _effective_rows(inner_child)
            if not _subtree_uses_index(inner_child) and row_product > 10_000:
                findings.append(
                    DiffFinding(
                        rule_code="NESTED_LOOP_FLIP",
                        severity="FAIL",
                        node_id=c_node.node_id,
                        relation_name=",".join(c_node.target_relations) or None,
                        summary=(
                            f"Join regression ({b_node.node_type} -> Nested Loop) "
                            f"with unindexed inner scan (~{int(row_product):,} pairs)"
                        ),
                        details={
                            "baseline_join": b_node.node_type,
                            "row_product": round(row_product, 1),
                        },
                    )
                )

        # Rule: Q_ERROR_SPIKE (Cardinality estimate drift)
        if c_node.q_error is not None and c_node.q_error >= pol.warn_q_error_threshold:
            base_q = b_node.q_error if b_node.q_error is not None else 1.0
            q_mult = c_node.q_error / max(base_q, 1.0)
            if q_mult >= pol.warn_q_error_multiplier:
                findings.append(
                    DiffFinding(
                        rule_code="Q_ERROR_SPIKE",
                        severity="WARN",
                        node_id=c_node.node_id,
                        relation_name=rel,
                        summary=(
                            f"Cardinality drift on {c_node.node_type} ({rel or '?'}): "
                            f"q-error {base_q:.1f}x -> {c_node.q_error:.1f}x"
                        ),
                        details={
                            "baseline_q_error": base_q,
                            "candidate_q_error": c_node.q_error,
                            "multiplier": round(q_mult, 2),
                        },
                    )
                )

        # Rule: INDEX_SEARCH_SURGE (PostgreSQL 18 index lookup amplification)
        if b_node.index_searches is not None and c_node.index_searches is not None:
            search_delta = c_node.index_searches - b_node.index_searches
            search_mult = c_node.index_searches / max(b_node.index_searches, 1)
            if search_mult >= pol.warn_index_search_multiplier and search_delta >= 10:
                findings.append(
                    DiffFinding(
                        rule_code="INDEX_SEARCH_SURGE",
                        severity="WARN",
                        node_id=c_node.node_id,
                        relation_name=rel,
                        summary=(
                            f"Index search surge on '{rel or '?'}': "
                            f"{b_node.index_searches:,} -> {c_node.index_searches:,} searches"
                        ),
                        details={
                            "baseline_searches": b_node.index_searches,
                            "candidate_searches": c_node.index_searches,
                            "multiplier": round(search_mult, 2),
                        },
                    )
                )

    # 2. Rule: TEMP_SPILL (New disk sort spill or multi-batch hash spill)
    base_max_batches = max(
        (n.hash_batches or 1 for n in baseline.root.iter_nodes()),
        default=1,
    )
    cand_spill_nodes = [
        n
        for n in candidate.root.iter_nodes()
        if (n.temp_written_blocks > 0) or (n.hash_batches is not None and n.hash_batches > 1)
    ]
    new_temp_spill = baseline.temp_written_blocks == 0 and candidate.temp_written_blocks > 0
    new_hash_spill = base_max_batches <= 1 and any(
        n.hash_batches is not None and n.hash_batches > 1 for n in cand_spill_nodes
    )
    if new_temp_spill or new_hash_spill:
        lead = cand_spill_nodes[0] if cand_spill_nodes else candidate.root
        findings.append(
            DiffFinding(
                rule_code="TEMP_SPILL",
                severity="FAIL",
                node_id=lead.node_id,
                relation_name=lead.relation_name,
                summary=(
                    f"New disk spill in {lead.node_type}: "
                    f"{candidate.temp_written_blocks:,} temp blocks written"
                ),
                details={
                    "baseline_temp_blocks": baseline.temp_written_blocks,
                    "candidate_temp_blocks": candidate.temp_written_blocks,
                    "sort_method": lead.sort_method,
                    "hash_batches": lead.hash_batches,
                },
            )
        )

    # Check if an added Sort node introduced external disk merge without temp counters
    for added in added_nodes:
        if added.sort_space_type == "Disk" and not any(
            f.rule_code == "TEMP_SPILL" for f in findings
        ):
            findings.append(
                DiffFinding(
                    rule_code="TEMP_SPILL",
                    severity="FAIL",
                    node_id=added.node_id,
                    summary=f"Added disk Sort ({added.sort_method or 'external'})",
                    details={"sort_space_kb": added.sort_space_used_kb},
                )
            )

    # 3. Root buffer amplification rules (hardware-invariant)
    base_buf = baseline.total_buffers
    cand_buf = candidate.total_buffers
    buf_delta = cand_buf - base_buf
    buf_ratio = round(cand_buf / max(base_buf, 1), 3) if cand_buf > 0 else 0.0

    if buf_ratio >= pol.fail_buffer_ratio and buf_delta >= pol.fail_buffer_delta:
        findings.append(
            DiffFinding(
                rule_code="BUFFER_EXPLOSION",
                severity="FAIL",
                node_id=candidate.root.node_id,
                summary=(
                    f"Buffer explosion: {base_buf:,} -> {cand_buf:,} blocks "
                    f"({buf_ratio:.2f}x, +{buf_delta:,})"
                ),
                details={
                    "baseline_buffers": base_buf,
                    "candidate_buffers": cand_buf,
                    "ratio": buf_ratio,
                },
            )
        )
    elif buf_ratio >= pol.warn_buffer_ratio and buf_delta >= pol.warn_buffer_delta:
        findings.append(
            DiffFinding(
                rule_code="BUFFER_AMPLIFICATION",
                severity="WARN",
                node_id=candidate.root.node_id,
                summary=(
                    f"Buffer amplification: {base_buf:,} -> {cand_buf:,} blocks "
                    f"({buf_ratio:.2f}x, +{buf_delta:,})"
                ),
                details={
                    "baseline_buffers": base_buf,
                    "candidate_buffers": cand_buf,
                    "ratio": buf_ratio,
                },
            )
        )

    verdict = _highest_severity(findings)
    improved = verdict == "PASS" and base_buf > 0 and buf_ratio <= 0.75 and (-buf_delta) >= 20

    # Rank findings by severity desc, then structural root-cause priority
    findings.sort(
        key=lambda f: (
            -SEVERITY_RANK[f.severity],
            RULE_PRIORITY.get(f.rule_code, 99),
            f.rule_code,
        )
    )
    primary_rule = findings[0].rule_code if findings else ("IMPROVED" if improved else "OK")
    if findings:
        summary = "; ".join(f.summary for f in findings[:2])
    elif improved:
        summary = f"Improved buffers: {base_buf:,} -> {cand_buf:,} blocks ({buf_ratio:.2f}x)"
    else:
        summary = f"Plan stable ({base_buf:,} -> {cand_buf:,} blocks)"

    return QueryPlanDiff(
        fingerprint=candidate.fingerprint,
        normalized_sql=candidate.normalized_sql,
        verdict=verdict,
        primary_rule=primary_rule,
        baseline_root_type=baseline.root.node_type,
        candidate_root_type=candidate.root.node_type,
        baseline_buffers=base_buf,
        candidate_buffers=cand_buf,
        buffer_delta=buf_delta,
        buffer_ratio=buf_ratio,
        baseline_cost=baseline.total_cost,
        candidate_cost=candidate.total_cost,
        baseline_time_ms=baseline.execution_time_ms,
        candidate_time_ms=candidate.execution_time_ms,
        baseline_temp_blocks=baseline.temp_written_blocks,
        candidate_temp_blocks=candidate.temp_written_blocks,
        improved=improved,
        summary=summary,
        alignments=alignments,
        findings=findings,
    )


def diff_snapshots(
    *,
    baseline_id: str,
    baseline_label: str,
    baseline_plans: Sequence[NormalizedPlan],
    candidate_id: str,
    candidate_label: str,
    candidate_plans: Sequence[NormalizedPlan],
    policy: DiffPolicy | None = None,
) -> DiffReport:
    """Compare all shared query fingerprints across two snapshots."""
    pol = policy or DiffPolicy()
    base_map = {p.fingerprint: p for p in baseline_plans}
    cand_map = {p.fingerprint: p for p in candidate_plans}

    shared_fps = sorted(set(base_map) & set(cand_map))
    only_base = sorted(set(base_map) - set(cand_map))
    only_cand = sorted(set(cand_map) - set(base_map))

    q_diffs = [diff_plans(base_map[fp], cand_map[fp], policy=pol) for fp in shared_fps]
    q_diffs.sort(key=lambda d: (-SEVERITY_RANK[d.verdict], -d.buffer_ratio, d.fingerprint))

    regressions = sum(1 for d in q_diffs if d.verdict == "FAIL")
    warnings = sum(1 for d in q_diffs if d.verdict == "WARN")
    improved = sum(1 for d in q_diffs if d.improved)

    overall: Severity = "PASS"
    if regressions > 0:
        overall = "FAIL"
    elif warnings > 0:
        overall = "WARN"

    return DiffReport(
        baseline_snapshot_id=baseline_id,
        baseline_label=baseline_label,
        candidate_snapshot_id=candidate_id,
        candidate_label=candidate_label,
        verdict=overall,
        total_queries_compared=len(q_diffs),
        regressions_count=regressions,
        warnings_count=warnings,
        improved_count=improved,
        only_in_baseline=only_base,
        only_in_candidate=only_cand,
        query_diffs=q_diffs,
    )