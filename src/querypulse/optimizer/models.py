from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from querypulse.evaluator.models import UnusedIndexFinding
from querypulse.synthesizer.models import EvalTrack

SolverName = Literal["knapsack", "extend_kmn"]


class WritePenaltyBreakdown(BaseModel):
    """DML write amplification and HOT-update breakage breakdown for one candidate."""

    candidate_id: str
    table_name: str
    ins_del_ops: int = 0
    hot_breaking_update_ops: int = 0
    existing_indexed_update_ops: int = 0
    breaks_hot_cols: list[str] = Field(default_factory=list)
    raw_penalty_score: float = 0.0
    weighted_penalty_score: float = 0.0


class RecommendedIndex(BaseModel):
    """Single selected index recommendation with marginal benefit and HOT impact."""

    candidate_id: str
    table_name: str
    access_method: Literal["btree", "gin"] = "btree"
    ddl_sql: str
    est_bytes: int
    marginal_gain: float
    net_gain: float
    write_penalty_score: float = 0.0
    breaks_hot_cols: list[str] = Field(default_factory=list)
    eval_track: EvalTrack = "hypopg"
    rationale: str = ""


class FrontierPoint(BaseModel):
    """One step along the storage-budget vs. workload-cost Pareto frontier."""

    step: int
    used_bytes: int
    workload_cost: float
    cumulative_write_penalty: float
    net_objective: float
    added_candidate_id: str | None = None


class AdviceReport(BaseModel):
    """Complete output of an optimization run ready for CLI, SQLite, and Web UI."""

    advice_run_id: str | None = None
    workload_id: str
    workload_name: str
    solver: SolverName
    budget_bytes: int
    used_bytes: int
    write_penalty: float
    baseline_cost: float
    optimized_cost: float
    cost_reduction_pct: float
    recommendations: list[RecommendedIndex] = Field(default_factory=list)
    shadow_candidates: list[RecommendedIndex] = Field(default_factory=list)
    unused_indexes: list[UnusedIndexFinding] = Field(default_factory=list)
    frontier: list[FrontierPoint] = Field(default_factory=list)


class AdviceRunSummary(BaseModel):
    """Persisted advice_runs header returned by MetadataStore and CLI."""

    id: str
    workload_name: str
    solver: SolverName
    budget_bytes: int
    write_penalty: float
    baseline_cost: float
    optimized_cost: float
    index_count: int
    created_at: str