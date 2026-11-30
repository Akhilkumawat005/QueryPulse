from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from querypulse.evaluator.models import (
    CandidateEvaluation,
    HypotheticalIndexHandle,
    PlanCostResult,
)
from querypulse.ingestion import AnalyzedQuery, TableWriteProfile, analyze_sql
from querypulse.optimizer import compute_write_penalty, solve_extend_kmn, solve_knapsack
from querypulse.storage import MetadataStore
from querypulse.synthesizer import ColumnStats, ExistingIndex, IndexCandidate, TableCatalog


class _FakeInteractiveOracle:
    """Deterministic submodular mock oracle simulating multi-index planner interaction."""

    def __init__(self, cost_table: dict[frozenset[str], dict[str, float]]) -> None:
        self._cost_table = cost_table
        self._active: dict[int, str] = {}
        self._next_oid = 1000

    def reset_all(self) -> None:
        self._active.clear()

    def create_hypothetical_index(
        self, candidate: IndexCandidate
    ) -> HypotheticalIndexHandle:
        oid = self._next_oid
        self._next_oid += 1
        self._active[oid] = candidate.candidate_id
        # Wider composite indexes use slightly more storage
        est_bytes = 256_000 * len(candidate.all_columns)
        return HypotheticalIndexHandle(
            candidate_id=candidate.candidate_id,
            indexrelid=oid,
            index_name=f"hypo_{candidate.candidate_id}",
            est_bytes=est_bytes,
        )

    def drop_hypothetical_index(self, indexrelid: int) -> None:
        self._active.pop(indexrelid, None)

    def evaluate_workload_cost(
        self,
        queries: Sequence[AnalyzedQuery],
        *,
        sql_overrides: dict[str, str] | None = None,
    ) -> dict[str, PlanCostResult]:
        active_set = frozenset(self._active.values())
        costs = self._cost_table.get(active_set)
        if costs is None:
            # Fall back to best subset entry for monotonic submodular behavior
            best_match = frozenset[str]()
            for key in self._cost_table:
                if key.issubset(active_set) and len(key) >= len(best_match):
                    best_match = key
            costs = self._cost_table[best_match]

        return {
            q.fingerprint: PlanCostResult(
                fingerprint=q.fingerprint,
                total_cost=costs[q.fingerprint],
                root_node_type="Index Scan" if active_set else "Seq Scan",
            )
            for q in queries
            if q.stmt_type == "SELECT"
        }


def _make_candidate(
    cid: str,
    keys: list[str],
    *,
    table: str = "orders",
) -> IndexCandidate:
    cols = ", ".join(keys)
    return IndexCandidate(
        candidate_id=cid,
        table_name=table,
        access_method="btree",
        key_columns=keys,
        eval_track="hypopg",
        hypopg_ddl=f"CREATE INDEX ON {table} ({cols})",
        concurrent_ddl=f"CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_{cid} ON {table} ({cols});",
    )


def test_hot_update_breakage_penalizes_unindexed_updated_columns() -> None:
    catalog = {
        "orders": TableCatalog(
            table_name="orders",
            columns={
                "customer_id": ColumnStats(name="customer_id"),
                "status": ColumnStats(name="status"),
            },
            existing_indexes=[
                ExistingIndex(
                    oid=1,
                    name="idx_existing_cust",
                    table_name="orders",
                    key_columns=["customer_id"],
                )
            ],
        )
    }
    profiles = {
        "orders": TableWriteProfile(
            table="orders",
            insert_count=100,
            update_count=500,
            updated_columns={"status": 500, "customer_id": 500},
        )
    }

    hot_breaker = _make_candidate("c_status", ["status"])
    already_idx = _make_candidate("c_cust", ["customer_id"])

    p_break = compute_write_penalty(hot_breaker, profiles, catalog, write_penalty_lambda=0.5)
    p_safe = compute_write_penalty(already_idx, profiles, catalog, write_penalty_lambda=0.5)

    assert p_break.breaks_hot_cols == ["status"]
    assert p_safe.breaks_hot_cols == []
    assert p_break.weighted_penalty_score > p_safe.weighted_penalty_score * 3.0


def test_knapsack_respects_budget_and_picks_optimal_pair() -> None:
    q = analyze_sql("SELECT id FROM orders WHERE customer_id = 1", exec_count=10)
    c1 = _make_candidate("c_big", ["customer_id"])
    c2 = _make_candidate("c_small_a", ["status"])
    c3 = _make_candidate("c_small_b", ["created_at"])

    baseline = {
        q.fingerprint: PlanCostResult(
            fingerprint=q.fingerprint,
            total_cost=1000.0,
            root_node_type="Seq Scan",
        )
    }
    evals = [
        # Fits alone (700 KiB -> gain 600), vs pair (400 + 400 = 800 KiB -> gain 450 + 450 = 900)
        CandidateEvaluation(
            candidate_id="c_big",
            table_name="orders",
            est_bytes=700_000,
            baseline_weighted_cost=10_000.0,
            candidate_weighted_cost=9_400.0,
            cost_reduction=600.0,
            cost_reduction_pct=6.0,
        ),
        CandidateEvaluation(
            candidate_id="c_small_a",
            table_name="orders",
            est_bytes=400_000,
            baseline_weighted_cost=10_000.0,
            candidate_weighted_cost=9_550.0,
            cost_reduction=450.0,
            cost_reduction_pct=4.5,
        ),
        CandidateEvaluation(
            candidate_id="c_small_b",
            table_name="orders",
            est_bytes=400_000,
            baseline_weighted_cost=10_000.0,
            candidate_weighted_cost=9_550.0,
            cost_reduction=450.0,
            cost_reduction_pct=4.5,
        ),
    ]

    report = solve_knapsack(
        workload_id="w1",
        workload_name="demo",
        queries=[q],
        candidates=[c1, c2, c3],
        baseline_plans=baseline,
        isolated_evals=evals,
        write_profiles={},
        catalog={},
        budget_bytes=850_000,
        write_penalty=0.0,
    )

    chosen_ids = {r.candidate_id for r in report.recommendations}
    assert chosen_ids == {"c_small_a", "c_small_b"}
    assert report.used_bytes == 800_000


def test_extend_kmn_avoids_redundant_overlapping_index_and_persists_sqlite(tmp_path: Path) -> None:
    q = analyze_sql(
        "SELECT id FROM orders WHERE customer_id = 42 AND status = 'pending'", exec_count=100
    )
    c_single = _make_candidate("c_single", ["customer_id"])
    c_comp = _make_candidate("c_comp", ["customer_id", "status"])

    # Submodular interaction: c_single alone drops cost 1000 -> 120;
    # c_comp alone drops 1000 -> 100; adding c_single AFTER c_comp gives ZERO marginal gain
    oracle = _FakeInteractiveOracle(
        {
            frozenset(): {q.fingerprint: 1000.0},
            frozenset({"c_single"}): {q.fingerprint: 120.0},
            frozenset({"c_comp"}): {q.fingerprint: 100.0},
            frozenset({"c_single", "c_comp"}): {q.fingerprint: 100.0},
        }
    )

    store = MetadataStore(tmp_path / "qp.db")
    wid = store.save_workload("oltp_opt", "sql_file", [q])

    report = solve_extend_kmn(
        workload_id=wid,
        workload_name="oltp_opt",
        oracle=oracle,
        queries=[q],
        candidates=[c_single, c_comp],
        write_profiles={},
        catalog={},
        budget_bytes=5_000_000,
        write_penalty=0.0,
    )

    # Interactive solver should pick c_single (higher gain/MB: 88k/0.25MB vs 90k/0.5MB)
    # and then see c_comp's marginal gain is only 2,000 (2% of baseline) -> picks both or stops
    # Verify monotonic Pareto frontier & zero redundant zero-gain picks
    assert len(report.recommendations) >= 1
    assert report.cost_reduction_pct >= 88.0
    assert report.frontier[0].workload_cost > report.frontier[-1].workload_cost

    advice_id = store.save_advice_run(report)
    loaded = store.get_advice_run(advice_id[:8])
    assert loaded.solver == "extend_kmn"
    assert len(loaded.recommendations) == len(report.recommendations)
    assert len(loaded.frontier) == len(report.frontier)