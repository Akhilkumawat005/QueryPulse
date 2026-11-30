from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Protocol

from querypulse.evaluator.models import (
    CandidateEvaluation,
    HypotheticalIndexHandle,
    PlanCostResult,
    UnusedIndexFinding,
)
from querypulse.ingestion.models import AnalyzedQuery, TableWriteProfile
from querypulse.optimizer.models import (
    AdviceReport,
    FrontierPoint,
    RecommendedIndex,
)
from querypulse.optimizer.write_cost import compute_write_penalty
from querypulse.synthesizer.models import IndexCandidate, TableCatalog

KNAPSACK_BINS = 500


class HypotheticalCostOracle(Protocol):
    """Minimal pinned-session hypopg protocol satisfied by HypoPGEvaluator and unit mocks."""

    def reset_all(self) -> None: ...

    def create_hypothetical_index(
        self, candidate: IndexCandidate
    ) -> HypotheticalIndexHandle: ...

    def drop_hypothetical_index(self, indexrelid: int) -> None: ...

    def evaluate_workload_cost(
        self,
        queries: Sequence[AnalyzedQuery],
        *,
        sql_overrides: dict[str, str] | None = None,
    ) -> dict[str, PlanCostResult]: ...


def _weighted_total_cost(
    queries: Sequence[AnalyzedQuery],
    plans: dict[str, PlanCostResult],
    fallback: dict[str, PlanCostResult] | None = None,
) -> float:
    total = 0.0
    for q in queries:
        if q.stmt_type != "SELECT":
            continue
        plan = plans.get(q.fingerprint)
        if plan is None and fallback is not None:
            plan = fallback.get(q.fingerprint)
        if plan is not None:
            total += q.exec_count * plan.total_cost
    return total


def _build_shadow_recommendations(
    candidates: Sequence[IndexCandidate],
    write_profiles: dict[str, TableWriteProfile],
    catalog: dict[str, TableCatalog],
    write_penalty: float,
) -> list[RecommendedIndex]:
    """Package Track B (e.g. GIN) candidates separately for physical shadow verification."""
    recs: list[RecommendedIndex] = []
    for cand in candidates:
        if cand.eval_track != "shadow_physical":
            continue
        wp = compute_write_penalty(
            cand, write_profiles, catalog, write_penalty_lambda=write_penalty
        )
        recs.append(
            RecommendedIndex(
                candidate_id=cand.candidate_id,
                table_name=cand.table_name,
                access_method=cand.access_method,
                ddl_sql=cand.concurrent_ddl,
                est_bytes=0,
                marginal_gain=0.0,
                net_gain=0.0,
                write_penalty_score=wp.weighted_penalty_score,
                breaks_hot_cols=wp.breaks_hot_cols,
                eval_track="shadow_physical",
                rationale=cand.rationale,
            )
        )
    return recs


def solve_knapsack(
    *,
    workload_id: str,
    workload_name: str,
    queries: Sequence[AnalyzedQuery],
    candidates: Sequence[IndexCandidate],
    baseline_plans: dict[str, PlanCostResult],
    isolated_evals: Sequence[CandidateEvaluation],
    write_profiles: dict[str, TableWriteProfile],
    catalog: dict[str, TableCatalog],
    budget_bytes: int,
    write_penalty: float = 0.2,
    unused_indexes: Sequence[UnusedIndexFinding] | None = None,
) -> AdviceReport:
    """Classical 0/1 Knapsack baseline solver using isolated hypopg gains minus write penalties."""
    cand_map = {c.candidate_id: c for c in candidates}
    base_cost = _weighted_total_cost(queries, baseline_plans)

    # Filter to profitable Track A candidates that fit within total storage budget
    items: list[tuple[IndexCandidate, CandidateEvaluation, float, list[str], float]] = []
    for ev in isolated_evals:
        if ev.error is not None or ev.est_bytes <= 0 or ev.est_bytes > budget_bytes:
            continue
        cand = cand_map.get(ev.candidate_id)
        if cand is None or cand.eval_track != "hypopg":
            continue
        wp = compute_write_penalty(
            cand, write_profiles, catalog, write_penalty_lambda=write_penalty
        )
        net_gain = ev.cost_reduction - wp.weighted_penalty_score
        if net_gain > 0.0:
            items.append((cand, ev, wp.weighted_penalty_score, wp.breaks_hot_cols, net_gain))

    n = len(items)
    selected_indices: list[int] = []

    if n > 0 and budget_bytes > 0:
        unit_bytes = max(1, budget_bytes // KNAPSACK_BINS)
        cap = max(1, budget_bytes // unit_bytes)
        weights = [max(1, math.ceil(it[1].est_bytes / unit_bytes)) for it in items]

        # Standard 2D DP table for exact reconstruction
        dp: list[list[float]] = [[0.0] * (cap + 1) for _ in range(n + 1)]
        for i in range(1, n + 1):
            w_i = weights[i - 1]
            v_i = items[i - 1][4]
            prev_row = dp[i - 1]
            curr_row = dp[i]
            for b in range(cap + 1):
                best = prev_row[b]
                if w_i <= b:
                    cand_val = prev_row[b - w_i] + v_i
                    if cand_val > best:
                        best = cand_val
                curr_row[b] = best

        # Backtrack chosen items while enforcing exact unrounded byte cap
        rem = cap
        exact_used = 0
        for i in range(n, 0, -1):
            if dp[i][rem] > dp[i - 1][rem] + 1e-9:
                ev_bytes = items[i - 1][1].est_bytes
                if exact_used + ev_bytes <= budget_bytes:
                    selected_indices.append(i - 1)
                    exact_used += ev_bytes
                    rem -= weights[i - 1]
        selected_indices.reverse()

    selected_indices.sort(key=lambda idx: -items[idx][4])

    recommendations: list[RecommendedIndex] = []
    frontier: list[FrontierPoint] = [
        FrontierPoint(
            step=0,
            used_bytes=0,
            workload_cost=round(base_cost, 4),
            cumulative_write_penalty=0.0,
            net_objective=round(base_cost, 4),
        )
    ]

    used_bytes = 0
    cum_gain = 0.0
    cum_wp = 0.0
    for step, idx in enumerate(selected_indices, start=1):
        cand, ev, wp_score, hot_cols, net_gain = items[idx]
        used_bytes += ev.est_bytes
        cum_gain += ev.cost_reduction
        cum_wp += wp_score
        est_opt_cost = max(0.0, base_cost - cum_gain)

        recommendations.append(
            RecommendedIndex(
                candidate_id=cand.candidate_id,
                table_name=cand.table_name,
                access_method=cand.access_method,
                ddl_sql=cand.concurrent_ddl,
                est_bytes=ev.est_bytes,
                marginal_gain=round(ev.cost_reduction, 4),
                net_gain=round(net_gain, 4),
                write_penalty_score=round(wp_score, 4),
                breaks_hot_cols=hot_cols,
                eval_track="hypopg",
                rationale=cand.rationale,
            )
        )
        frontier.append(
            FrontierPoint(
                step=step,
                used_bytes=used_bytes,
                workload_cost=round(est_opt_cost, 4),
                cumulative_write_penalty=round(cum_wp, 4),
                net_objective=round(est_opt_cost + cum_wp, 4),
                added_candidate_id=cand.candidate_id,
            )
        )

    optimized_cost = max(0.0, base_cost - cum_gain)
    reduction_pct = ((base_cost - optimized_cost) / base_cost * 100.0) if base_cost > 0 else 0.0

    return AdviceReport(
        workload_id=workload_id,
        workload_name=workload_name,
        solver="knapsack",
        budget_bytes=budget_bytes,
        used_bytes=used_bytes,
        write_penalty=write_penalty,
        baseline_cost=round(base_cost, 4),
        optimized_cost=round(optimized_cost, 4),
        cost_reduction_pct=round(reduction_pct, 2),
        recommendations=recommendations,
        shadow_candidates=_build_shadow_recommendations(
            candidates, write_profiles, catalog, write_penalty
        ),
        unused_indexes=list(unused_indexes or []),
        frontier=frontier,
    )


def solve_extend_kmn(
    *,
    workload_id: str,
    workload_name: str,
    oracle: HypotheticalCostOracle,
    queries: Sequence[AnalyzedQuery],
    candidates: Sequence[IndexCandidate],
    write_profiles: dict[str, TableWriteProfile],
    catalog: dict[str, TableCatalog],
    budget_bytes: int,
    write_penalty: float = 0.2,
    max_indexes: int = 8,
    min_gain_ratio: float = 0.005,
    sql_overrides: dict[str, str] | None = None,
    unused_indexes: Sequence[UnusedIndexFinding] | None = None,
) -> AdviceReport:
    """Write-aware interactive Extend+KMN solver capturing multi-index planner interaction.

    At each round, keeps all previously selected indexes active in the pinned hypopg session
    and probes remaining Track A candidates to find the highest net marginal gain per byte.
    """
    read_queries = [q for q in queries if q.stmt_type == "SELECT"]
    track_a = [c for c in candidates if c.eval_track == "hypopg"]

    oracle.reset_all()
    current_plans = oracle.evaluate_workload_cost(read_queries, sql_overrides=sql_overrides)
    baseline_cost = _weighted_total_cost(read_queries, current_plans)
    current_cost = baseline_cost

    # Pre-compute write penalties for every Track A candidate
    penalties = {
        c.candidate_id: compute_write_penalty(
            c, write_profiles, catalog, write_penalty_lambda=write_penalty
        )
        for c in track_a
    }

    remaining = list(track_a)
    recommendations: list[RecommendedIndex] = []
    used_bytes = 0
    cum_wp = 0.0
    frontier: list[FrontierPoint] = [
        FrontierPoint(
            step=0,
            used_bytes=0,
            workload_cost=round(baseline_cost, 4),
            cumulative_write_penalty=0.0,
            net_objective=round(baseline_cost, 4),
        )
    ]

    try:
        for step in range(1, max_indexes + 1):
            rem_budget = budget_bytes - used_bytes
            if rem_budget <= 0 or not remaining:
                break

            best_choice: tuple[
                IndexCandidate, int, float, float, dict[str, PlanCostResult]
            ] | None = None
            best_score = 0.0
            failed_ids: set[str] = set()

            for cand in remaining:
                affected = [
                    q
                    for q in read_queries
                    if cand.table_name in q.tables and q.fingerprint in current_plans
                ]
                if not affected:
                    continue

                try:
                    handle = oracle.create_hypothetical_index(cand)
                except Exception:
                    failed_ids.add(cand.candidate_id)
                    continue

                try:
                    if handle.est_bytes > rem_budget:
                        continue
                    probed_affected = oracle.evaluate_workload_cost(
                        affected, sql_overrides=sql_overrides
                    )
                finally:
                    oracle.drop_hypothetical_index(handle.indexrelid)

                # Compute exact marginal reduction on affected queries
                prev_sub = sum(
                    q.exec_count * current_plans[q.fingerprint].total_cost for q in affected
                )
                new_sub = sum(
                    q.exec_count
                    * probed_affected.get(q.fingerprint, current_plans[q.fingerprint]).total_cost
                    for q in affected
                )
                marginal_gain = max(0.0, prev_sub - new_sub)
                wp_score = penalties[cand.candidate_id].weighted_penalty_score
                net_gain = marginal_gain - wp_score

                if baseline_cost > 0 and (net_gain / baseline_cost) < min_gain_ratio:
                    continue
                if net_gain <= 0.0:
                    continue

                # Gain-per-megabyte score balances cost drop against index footprint
                size_mb = max(handle.est_bytes / (1024.0 * 1024.0), 0.008)
                score = net_gain / size_mb
                if score > best_score:
                    best_score = score
                    best_choice = (
                        cand,
                        handle.est_bytes,
                        marginal_gain,
                        net_gain,
                        probed_affected,
                    )

            if failed_ids:
                remaining = [c for c in remaining if c.candidate_id not in failed_ids]

            if best_choice is None:
                break

            chosen, chosen_bytes, marg_gain, net_gain, affected_plans = best_choice
            # Keep the chosen index active in the pinned hypopg session for subsequent rounds
            oracle.create_hypothetical_index(chosen)
            current_plans.update(affected_plans)
            current_cost = _weighted_total_cost(read_queries, current_plans)

            used_bytes += chosen_bytes
            wp_info = penalties[chosen.candidate_id]
            cum_wp += wp_info.weighted_penalty_score

            recommendations.append(
                RecommendedIndex(
                    candidate_id=chosen.candidate_id,
                    table_name=chosen.table_name,
                    access_method=chosen.access_method,
                    ddl_sql=chosen.concurrent_ddl,
                    est_bytes=chosen_bytes,
                    marginal_gain=round(marg_gain, 4),
                    net_gain=round(net_gain, 4),
                    write_penalty_score=round(wp_info.weighted_penalty_score, 4),
                    breaks_hot_cols=wp_info.breaks_hot_cols,
                    eval_track="hypopg",
                    rationale=chosen.rationale,
                )
            )
            frontier.append(
                FrontierPoint(
                    step=step,
                    used_bytes=used_bytes,
                    workload_cost=round(current_cost, 4),
                    cumulative_write_penalty=round(cum_wp, 4),
                    net_objective=round(current_cost + cum_wp, 4),
                    added_candidate_id=chosen.candidate_id,
                )
            )
            remaining = [c for c in remaining if c.candidate_id != chosen.candidate_id]
    finally:
        oracle.reset_all()

    reduction_pct = (
        ((baseline_cost - current_cost) / baseline_cost * 100.0) if baseline_cost > 0 else 0.0
    )

    return AdviceReport(
        workload_id=workload_id,
        workload_name=workload_name,
        solver="extend_kmn",
        budget_bytes=budget_bytes,
        used_bytes=used_bytes,
        write_penalty=write_penalty,
        baseline_cost=round(baseline_cost, 4),
        optimized_cost=round(current_cost, 4),
        cost_reduction_pct=round(reduction_pct, 2),
        recommendations=recommendations,
        shadow_candidates=_build_shadow_recommendations(
            candidates, write_profiles, catalog, write_penalty
        ),
        unused_indexes=list(unused_indexes or []),
        frontier=frontier,
    )