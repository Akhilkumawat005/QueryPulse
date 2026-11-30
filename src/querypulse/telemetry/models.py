from __future__ import annotations

from pydantic import BaseModel, Field


class PlanNode(BaseModel):
    """Normalized PostgreSQL execution plan node with exclusive & semantic metrics."""

    node_id: str
    node_type: str
    relation_name: str | None = None
    schema_name: str | None = None
    alias: str | None = None
    index_name: str | None = None
    join_type: str | None = None
    parent_relationship: str | None = None
    filter_fingerprint: str | None = None
    target_relations: list[str] = Field(default_factory=list)

    # Planner & executor raw counters
    startup_cost: float = 0.0
    total_cost: float = 0.0
    plan_rows: float = 0.0
    plan_width: int = 0
    actual_rows: float | None = None
    actual_loops: int = 0
    actual_total_time_ms: float | None = None
    rows_removed_by_filter: float | None = None

    # Cumulative buffer counters (already summed across loops & children by PG)
    shared_hit_blocks: int = 0
    shared_read_blocks: int = 0
    shared_dirtied_blocks: int = 0
    shared_written_blocks: int = 0
    local_hit_blocks: int = 0
    local_read_blocks: int = 0
    temp_read_blocks: int = 0
    temp_written_blocks: int = 0

    # PG 18 & operator-specific telemetry
    index_searches: int | None = None
    sort_method: str | None = None
    sort_space_type: str | None = None
    sort_space_used_kb: int | None = None
    hash_batches: int | None = None
    peak_memory_kb: int | None = None
    workers_launched: int | None = None
    is_parallel_worker: bool = False

    # Derived normalized metrics
    total_time_ms: float = 0.0
    exclusive_time_ms: float = 0.0
    total_buffers: int = 0
    exclusive_buffers: int = 0
    q_error: float | None = None

    children: list[PlanNode] = Field(default_factory=list)

    def iter_nodes(self) -> list[PlanNode]:
        """Return all nodes in pre-order traversal."""
        result = [self]
        for child in self.children:
            result.extend(child.iter_nodes())
        return result


class NormalizedPlan(BaseModel):
    """Complete normalized EXPLAIN payload persisted for one query fingerprint."""

    fingerprint: str
    normalized_sql: str
    stmt_type: str = "SELECT"
    is_analyzed: bool = True
    pg_version: str = ""
    planning_time_ms: float = 0.0
    execution_time_ms: float = 0.0
    total_cost: float = 0.0
    total_buffers: int = 0
    temp_written_blocks: int = 0
    max_q_error: float | None = None
    settings: dict[str, str] = Field(default_factory=dict)
    relation_pages: dict[str, int] = Field(default_factory=dict)
    root: PlanNode


class SnapshotSummary(BaseModel):
    """Stored snapshot header returned by MetadataStore and CLI."""

    id: str
    label: str
    workload_id: str | None = None
    git_sha: str | None = None
    pg_version: str
    plan_count: int = 0
    total_buffers: int = 0
    total_exec_ms: float = 0.0
    created_at: str = ""