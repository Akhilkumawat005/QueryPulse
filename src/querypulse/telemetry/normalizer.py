from __future__ import annotations

import hashlib
import re
from typing import Any

from querypulse.telemetry.models import NormalizedPlan, PlanNode

STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")
NUMERIC_LITERAL_RE = re.compile(r"(?<![a-zA-Z0-9_])[-+]?\d+(?:\.\d+)?(?![a-zA-Z0-9_])")
WHITESPACE_RE = re.compile(r"\s+")

FILTER_KEYS = (
    "Index Cond",
    "Hash Cond",
    "Merge Cond",
    "Join Filter",
    "Filter",
    "Recheck Cond",
    "One-Time Filter",
)
PARALLEL_GATHER_TYPES = {"Gather", "Gather Merge"}


def _as_float(data: dict[str, Any], key: str, default: float = 0.0) -> float:
    val = data.get(key)
    if val is None:
        return default
    return float(val)


def _as_opt_float(data: dict[str, Any], key: str) -> float | None:
    val = data.get(key)
    return float(val) if val is not None else None


def _as_int(data: dict[str, Any], key: str, default: int = 0) -> int:
    val = data.get(key)
    if val is None:
        return default
    return int(val)


def _as_opt_int(data: dict[str, Any], key: str) -> int | None:
    val = data.get(key)
    return int(val) if val is not None else None


def _as_opt_str(data: dict[str, Any], key: str) -> str | None:
    val = data.get(key)
    return str(val) if val is not None else None


def sanitize_filter_expr(raw_expr: str | None) -> str | None:
    """Scrub string/numeric literals from EXPLAIN filter expressions for PII safety."""
    if not raw_expr:
        return None
    scrubbed = STRING_LITERAL_RE.sub("'$'", raw_expr)
    scrubbed = NUMERIC_LITERAL_RE.sub("#", scrubbed)
    scrubbed = WHITESPACE_RE.sub(" ", scrubbed).strip()
    return scrubbed or None


def _build_filter_fingerprint(raw: dict[str, Any]) -> str | None:
    parts: list[str] = []
    for key in FILTER_KEYS:
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            scrubbed = sanitize_filter_expr(val)
            if scrubbed:
                parts.append(f"{key}:{scrubbed}")
    return " | ".join(parts) if parts else None


def _compute_q_error(
    plan_rows: float,
    actual_rows: float | None,
    actual_loops: int,
) -> float | None:
    """Compute planner cardinality q-error; returns None for unexecuted or non-analyzed nodes."""
    if actual_rows is None or actual_loops <= 0:
        return None
    est = max(plan_rows, 1.0)
    act = max(actual_rows, 1.0)
    return round(max(act / est, est / act), 4)


def _make_node_id(path: str, node_type: str, relation: str | None, alias: str | None) -> str:
    payload = f"{path}|{node_type}|{relation or ''}|{alias or ''}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def _normalize_node(
    raw: dict[str, Any],
    *,
    path: str,
    in_parallel_subtree: bool,
) -> PlanNode:
    node_type = str(raw.get("Node Type", "Unknown"))
    relation_name = _as_opt_str(raw, "Relation Name")
    schema_name = _as_opt_str(raw, "Schema")
    alias = _as_opt_str(raw, "Alias")
    index_name = _as_opt_str(raw, "Index Name")
    join_type = _as_opt_str(raw, "Join Type")
    parent_rel = _as_opt_str(raw, "Parent Relationship")
    filter_fp = _build_filter_fingerprint(raw)

    child_parallel = in_parallel_subtree or (node_type in PARALLEL_GATHER_TYPES)
    raw_children = raw.get("Plans") or []
    children = [
        _normalize_node(child, path=f"{path}.{idx}", in_parallel_subtree=child_parallel)
        for idx, child in enumerate(raw_children)
        if isinstance(child, dict)
    ]

    # Collect target base relations bottom-up for semantic tree alignment
    relations: set[str] = set()
    if relation_name:
        relations.add(relation_name)
    for child in children:
        relations.update(child.target_relations)

    plan_rows = _as_float(raw, "Plan Rows", 0.0)
    actual_rows = _as_opt_float(raw, "Actual Rows")
    actual_loops = _as_int(raw, "Actual Loops", 0)
    actual_total_time = _as_opt_float(raw, "Actual Total Time")

    # Buffer counters in PostgreSQL JSON are already cumulative across loops & children
    shared_hit = _as_int(raw, "Shared Hit Blocks", 0)
    shared_read = _as_int(raw, "Shared Read Blocks", 0)
    shared_dirtied = _as_int(raw, "Shared Dirtied Blocks", 0)
    shared_written = _as_int(raw, "Shared Written Blocks", 0)
    local_hit = _as_int(raw, "Local Hit Blocks", 0)
    local_read = _as_int(raw, "Local Read Blocks", 0)
    temp_read = _as_int(raw, "Temp Read Blocks", 0)
    temp_written = _as_int(raw, "Temp Written Blocks", 0)

    total_buffers = (
        shared_hit + shared_read + local_hit + local_read + temp_read + temp_written
    )
    child_buffers_sum = sum(c.total_buffers for c in children)
    exclusive_buffers = max(0, total_buffers - child_buffers_sum)

    # Time normalization: multiply per-loop average by Actual Loops
    if actual_total_time is not None and actual_loops > 0:
        total_time_ms = actual_total_time * actual_loops
    else:
        total_time_ms = 0.0

    # Under Gather/Gather Merge, worker loops execute concurrently, so subtract child wall-clock
    if node_type in PARALLEL_GATHER_TYPES:
        child_time_sum = sum(
            (c.actual_total_time_ms or 0.0) for c in children
        )
    else:
        child_time_sum = sum(c.total_time_ms for c in children)
    exclusive_time_ms = round(max(0.0, total_time_ms - child_time_sum), 4)

    q_error = _compute_q_error(plan_rows, actual_rows, actual_loops)

    return PlanNode(
        node_id=_make_node_id(path, node_type, relation_name, alias),
        node_type=node_type,
        relation_name=relation_name,
        schema_name=schema_name,
        alias=alias,
        index_name=index_name,
        join_type=join_type,
        parent_relationship=parent_rel,
        filter_fingerprint=filter_fp,
        target_relations=sorted(relations),
        startup_cost=_as_float(raw, "Startup Cost", 0.0),
        total_cost=_as_float(raw, "Total Cost", 0.0),
        plan_rows=plan_rows,
        plan_width=_as_int(raw, "Plan Width", 0),
        actual_rows=actual_rows,
        actual_loops=actual_loops,
        actual_total_time_ms=actual_total_time,
        rows_removed_by_filter=_as_opt_float(raw, "Rows Removed by Filter"),
        shared_hit_blocks=shared_hit,
        shared_read_blocks=shared_read,
        shared_dirtied_blocks=shared_dirtied,
        shared_written_blocks=shared_written,
        local_hit_blocks=local_hit,
        local_read_blocks=local_read,
        temp_read_blocks=temp_read,
        temp_written_blocks=temp_written,
        index_searches=_as_opt_int(raw, "Index Searches"),
        sort_method=_as_opt_str(raw, "Sort Method"),
        sort_space_type=_as_opt_str(raw, "Sort Space Type"),
        sort_space_used_kb=_as_opt_int(raw, "Sort Space Used"),
        hash_batches=_as_opt_int(raw, "Hash Batches"),
        peak_memory_kb=_as_opt_int(raw, "Peak Memory Usage"),
        workers_launched=_as_opt_int(raw, "Workers Launched"),
        is_parallel_worker=in_parallel_subtree,
        total_time_ms=round(total_time_ms, 4),
        exclusive_time_ms=exclusive_time_ms,
        total_buffers=total_buffers,
        exclusive_buffers=exclusive_buffers,
        q_error=q_error,
        children=children,
    )


def normalize_explain_json(
    explain_payload: list[dict[str, Any]] | dict[str, Any],
    *,
    fingerprint: str,
    normalized_sql: str,
    stmt_type: str = "SELECT",
    pg_version: str = "",
    relation_pages: dict[str, int] | None = None,
) -> NormalizedPlan:
    """Transform raw PostgreSQL EXPLAIN (FORMAT JSON) output into a NormalizedPlan."""
    top = explain_payload[0] if isinstance(explain_payload, list) else explain_payload
    if not isinstance(top, dict) or "Plan" not in top:
        raise ValueError("Invalid EXPLAIN JSON payload: missing top-level 'Plan' key.")

    root_raw = top["Plan"]
    if not isinstance(root_raw, dict):
        raise ValueError("Invalid EXPLAIN JSON payload: 'Plan' is not an object.")

    root = _normalize_node(root_raw, path="0", in_parallel_subtree=False)
    all_nodes = root.iter_nodes()

    is_analyzed = any(n.actual_total_time_ms is not None for n in all_nodes)
    q_errors = [n.q_error for n in all_nodes if n.q_error is not None]
    max_q_error = max(q_errors) if q_errors else None

    planning_ms = _as_float(top, "Planning Time", 0.0)
    execution_ms = _as_float(top, "Execution Time", root.total_time_ms)
    raw_settings = top.get("Settings")
    settings = (
        {str(k): str(v) for k, v in raw_settings.items()}
        if isinstance(raw_settings, dict)
        else {}
    )

    return NormalizedPlan(
        fingerprint=fingerprint,
        normalized_sql=normalized_sql,
        stmt_type=stmt_type,
        is_analyzed=is_analyzed,
        pg_version=pg_version,
        planning_time_ms=round(planning_ms, 4),
        execution_time_ms=round(execution_ms, 4),
        total_cost=root.total_cost,
        total_buffers=root.total_buffers,
        temp_written_blocks=root.temp_written_blocks,
        max_q_error=max_q_error,
        settings=settings,
        relation_pages=dict(relation_pages or {}),
        root=root,
    )