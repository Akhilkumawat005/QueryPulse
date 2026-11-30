from __future__ import annotations

from pydantic import BaseModel, Field


class QueryVerificationDelta(BaseModel):
    """Before-vs-after physical execution metrics for one concrete query on shadow DB."""

    fingerprint: str
    normalized_sql: str
    baseline_p95_ms: float
    verified_p95_ms: float
    p95_drop_pct: float
    baseline_buffers: int
    verified_buffers: int
    buffer_drop_pct: float
    baseline_root_type: str
    verified_root_type: str


class VerificationReport(BaseModel):
    """End-to-end physical shadow verification result for an AdviceReport."""

    verification_id: str | None = None
    advice_run_id: str
    rounds: int
    created_indexes: list[str] = Field(default_factory=list)
    failed_ddls: list[str] = Field(default_factory=list)
    baseline_p95_ms: float
    verified_p95_ms: float
    p95_drop_pct: float
    baseline_total_buffers: int
    verified_total_buffers: int
    buffer_drop_pct: float
    physical_index_bytes: int
    query_deltas: list[QueryVerificationDelta] = Field(default_factory=list)