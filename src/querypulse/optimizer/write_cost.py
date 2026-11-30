from __future__ import annotations

from querypulse.ingestion.models import TableWriteProfile
from querypulse.optimizer.models import WritePenaltyBreakdown
from querypulse.synthesizer.models import IndexCandidate, TableCatalog

# Relative PostgreSQL planner-cost units per DML write operation on an added index
BASE_INS_DEL_UNIT_COST = 0.25
HOT_BREAK_UNIT_COST = 1.50
ALREADY_INDEXED_UPDATE_UNIT_COST = 0.35
GIN_WRITE_MULTIPLIER = 2.5


def compute_write_penalty(
    candidate: IndexCandidate,
    write_profiles: dict[str, TableWriteProfile],
    catalog: dict[str, TableCatalog],
    *,
    write_penalty_lambda: float = 0.2,
) -> WritePenaltyBreakdown:
    """Estimate write amplification and PostgreSQL HOT-update breakage penalty.

    An UPDATE that modifies a column not covered by any existing index can normally execute
    as a Heap-Only Tuple (HOT) update without touching index pages. Adding an index on that
    column permanently disables HOT for those updates, so those columns carry a 1.5x penalty.
    """
    profile = write_profiles.get(candidate.table_name)
    if profile is None or write_penalty_lambda <= 0.0:
        return WritePenaltyBreakdown(
            candidate_id=candidate.candidate_id,
            table_name=candidate.table_name,
        )

    table_cat = catalog.get(candidate.table_name)
    already_indexed = table_cat.indexed_columns() if table_cat is not None else set()

    ins_del_ops = profile.ins_del_count
    hot_breaking_ops = 0
    existing_idx_update_ops = 0
    breaks_hot_cols: list[str] = []

    for col in candidate.all_columns:
        upd_freq = profile.updated_columns.get(col, 0)
        if upd_freq <= 0:
            continue
        if col not in already_indexed:
            breaks_hot_cols.append(col)
            hot_breaking_ops += upd_freq
        else:
            existing_idx_update_ops += upd_freq

    # Slight width scaling for wider composite/INCLUDE indexes
    width_factor = 1.0 + 0.15 * max(0, len(candidate.all_columns) - 1)
    am_factor = GIN_WRITE_MULTIPLIER if candidate.access_method == "gin" else 1.0

    raw_score = (
        ins_del_ops * BASE_INS_DEL_UNIT_COST
        + hot_breaking_ops * HOT_BREAK_UNIT_COST
        + existing_idx_update_ops * ALREADY_INDEXED_UPDATE_UNIT_COST
    ) * width_factor * am_factor

    weighted = raw_score * write_penalty_lambda

    return WritePenaltyBreakdown(
        candidate_id=candidate.candidate_id,
        table_name=candidate.table_name,
        ins_del_ops=ins_del_ops,
        hot_breaking_update_ops=hot_breaking_ops,
        existing_indexed_update_ops=existing_idx_update_ops,
        breaks_hot_cols=sorted(breaks_hot_cols),
        raw_penalty_score=round(raw_score, 4),
        weighted_penalty_score=round(weighted, 4),
    )