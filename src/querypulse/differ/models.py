from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["PASS", "WARN", "FAIL"]
AlignmentStatus = Literal["MATCHED", "CHANGED", "ADDED", "REMOVED"]


class NodeAlignment(BaseModel):
    """Semantic pairing between a baseline PlanNode and a candidate PlanNode."""

    baseline_node_id: str | None = None
    candidate_node_id: str | None = None
    status: AlignmentStatus
    baseline_node_type: str | None = None
    candidate_node_type: str | None = None
    relation_name: str | None = None
    target_relations: list[str] = Field(default_factory=list)
    baseline_exclusive_buffers: int = 0
    candidate_exclusive_buffers: int = 0
    baseline_q_error: float | None = None
    candidate_q_error: float | None = None
    baseline_index_searches: int | None = None
    candidate_index_searches: int | None = None


class DiffFinding(BaseModel):
    """Single deterministic regression or warning rule violation."""

    rule_code: str
    severity: Severity
    node_id: str | None = None
    relation_name: str | None = None
    summary: str
    details: dict[str, float | int | str | None] = Field(default_factory=dict)


class QueryPlanDiff(BaseModel):
    """Complete structural and telemetry diff for one query fingerprint."""

    fingerprint: str
    normalized_sql: str
    verdict: Severity
    primary_rule: str = "OK"
    baseline_root_type: str
    candidate_root_type: str
    baseline_buffers: int
    candidate_buffers: int
    buffer_delta: int
    buffer_ratio: float
    baseline_cost: float
    candidate_cost: float
    baseline_time_ms: float
    candidate_time_ms: float
    baseline_temp_blocks: int = 0
    candidate_temp_blocks: int = 0
    improved: bool = False
    summary: str
    alignments: list[NodeAlignment] = Field(default_factory=list)
    findings: list[DiffFinding] = Field(default_factory=list)


class DiffReport(BaseModel):
    """Top-level diff report comparing two snapshots across all shared queries."""

    diff_run_id: str | None = None
    baseline_snapshot_id: str
    baseline_label: str
    candidate_snapshot_id: str
    candidate_label: str
    verdict: Severity
    total_queries_compared: int
    regressions_count: int
    warnings_count: int
    improved_count: int
    only_in_baseline: list[str] = Field(default_factory=list)
    only_in_candidate: list[str] = Field(default_factory=list)
    query_diffs: list[QueryPlanDiff] = Field(default_factory=list)


class DiffRunSummary(BaseModel):
    """Persisted diff_runs header row returned by MetadataStore and CLI."""

    id: str
    baseline_label: str
    candidate_label: str
    verdict: Severity
    regressions_count: int
    created_at: str