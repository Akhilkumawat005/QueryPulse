from __future__ import annotations

from pydantic import BaseModel, Field


class HypotheticalIndexHandle(BaseModel):
    """Session-local handle returned by hypopg_create_index()."""

    candidate_id: str
    indexrelid: int
    index_name: str
    est_bytes: int


class PlanCostResult(BaseModel):
    """Planner cost and hypothetical-index usage extracted from EXPLAIN (FORMAT JSON)."""

    fingerprint: str
    total_cost: float
    root_node_type: str
    used_indexes: list[str] = Field(default_factory=list)


class CandidateEvaluation(BaseModel):
    """Isolated hypopg evaluation result for one candidate index."""

    candidate_id: str
    table_name: str
    est_bytes: int
    baseline_weighted_cost: float
    candidate_weighted_cost: float
    cost_reduction: float
    cost_reduction_pct: float
    used_by_fingerprints: list[str] = Field(default_factory=list)
    error: str | None = None


class UnusedIndexFinding(BaseModel):
    """Existing physical index whose hypothetical removal causes negligible cost drift."""

    index_oid: int
    index_name: str
    table_name: str
    size_bytes: int
    baseline_weighted_cost: float
    hidden_weighted_cost: float
    cost_delta_pct: float
    drop_ddl: str