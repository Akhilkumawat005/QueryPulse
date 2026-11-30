from __future__ import annotations

import json
import re
from collections.abc import Sequence
from types import TracebackType
from typing import Any

import psycopg
from psycopg.rows import dict_row

from querypulse.evaluator.models import (
    CandidateEvaluation,
    HypotheticalIndexHandle,
    PlanCostResult,
    UnusedIndexFinding,
)
from querypulse.ingestion.models import AnalyzedQuery
from querypulse.synthesizer.models import ExistingIndex, IndexCandidate

PARAM_REF_RE = re.compile(r"\$\d+")


def _extract_used_indexes(plan_node: dict[str, Any]) -> list[str]:
    names: list[str] = []
    idx_name = plan_node.get("Index Name")
    if isinstance(idx_name, str) and idx_name:
        names.append(idx_name)
    for child in plan_node.get("Plans") or []:
        if isinstance(child, dict):
            names.extend(_extract_used_indexes(child))
    return names


def _decode_explain_payload(row: dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        raise ValueError("EXPLAIN returned empty result.")
    raw = next(iter(row.values()))
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
        raise ValueError("Unexpected EXPLAIN JSON response format.")
    plan = parsed[0].get("Plan")
    if not isinstance(plan, dict):
        raise ValueError("EXPLAIN JSON missing 'Plan' object.")
    return plan


class HypoPGEvaluator:
    """Pinned read-only PostgreSQL session manager for zero-lock hypopg evaluation.

    Guarantees:
    - Read-only transaction mode + statement_timeout + lock_timeout.
    - Every hypopg / EXPLAIN call runs inside a SAVEPOINT so timeouts never abort the session.
    - hypopg_reset() and hypopg_unhide_all_indexes() always run on entry and exit.
    """

    def __init__(
        self,
        dsn: str,
        *,
        statement_timeout_ms: int = 5000,
        lock_timeout_ms: int = 1000,
        connect_timeout_s: int = 5,
    ) -> None:
        self.dsn = dsn
        self.statement_timeout_ms = statement_timeout_ms
        self.lock_timeout_ms = lock_timeout_ms
        self.connect_timeout_s = connect_timeout_s
        self._conn: psycopg.Connection[dict[str, Any]] | None = None

    def __enter__(self) -> HypoPGEvaluator:
        conn = psycopg.connect(
            self.dsn,
            row_factory=dict_row,
            autocommit=False,
            connect_timeout=self.connect_timeout_s,
        )
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;")
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, false);",
                    (f"{self.statement_timeout_ms}ms",),
                )
                cur.execute(
                    "SELECT set_config('lock_timeout', %s, false);",
                    (f"{self.lock_timeout_ms}ms",),
                )
            conn.commit()
            self._conn = conn
            self.reset_all()
            return self
        except Exception:
            conn.close()
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._conn is not None:
            try:
                self._conn.rollback()
                self.reset_all()
            except Exception:
                pass
            finally:
                self._conn.close()
                self._conn = None

    def _require_conn(self) -> psycopg.Connection[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HypoPGEvaluator must be used as a context manager.")
        return self._conn

    def reset_hypothetical_indexes(self) -> None:
        """Drop all session-local hypothetical indexes."""
        conn = self._require_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT hypopg_reset();")

    def unhide_all_indexes(self) -> None:
        """Restore visibility of all physical indexes hidden via hypopg_hide_index()."""
        conn = self._require_conn()
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT qp_unhide_sp;")
            try:
                cur.execute("SELECT hypopg_unhide_all_indexes();")
                cur.execute("RELEASE SAVEPOINT qp_unhide_sp;")
            except psycopg.Error:
                cur.execute("ROLLBACK TO SAVEPOINT qp_unhide_sp;")
                cur.execute("RELEASE SAVEPOINT qp_unhide_sp;")

    def reset_all(self) -> None:
        self.reset_hypothetical_indexes()
        self.unhide_all_indexes()

    def create_hypothetical_index(self, candidate: IndexCandidate) -> HypotheticalIndexHandle:
        """Create one in-memory hypothetical index and measure its estimated byte size."""
        if candidate.eval_track != "hypopg":
            raise ValueError(
                f"Candidate {candidate.candidate_id} ({candidate.access_method}) "
                f"is not supported by hypopg (eval_track={candidate.eval_track})."
            )
        conn = self._require_conn()
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT qp_hypo_create_sp;")
            try:
                cur.execute(
                    """
                    SELECT indexrelid, indexname, hypopg_relation_size(indexrelid) AS est_bytes
                    FROM hypopg_create_index(%s);
                    """,
                    (candidate.hypopg_ddl,),
                )
                row = cur.fetchone()
                cur.execute("RELEASE SAVEPOINT qp_hypo_create_sp;")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT qp_hypo_create_sp;")
                cur.execute("RELEASE SAVEPOINT qp_hypo_create_sp;")
                raise

        if not row:
            raise RuntimeError(f"hypopg_create_index returned no row for {candidate.hypopg_ddl}")
        return HypotheticalIndexHandle(
            candidate_id=candidate.candidate_id,
            indexrelid=int(str(row["indexrelid"])),
            index_name=str(row["indexname"]),
            est_bytes=max(8192, int(str(row["est_bytes"]))),
        )

    def drop_hypothetical_index(self, indexrelid: int) -> None:
        """Drop a single hypothetical index by OID without clearing the rest of the set."""
        conn = self._require_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT hypopg_drop_index(%s);", (indexrelid,))

    def plan_cost(self, sql: str, *, fingerprint: str = "") -> PlanCostResult:
        """Obtain native PostgreSQL planner cost (auto-selecting GENERIC_PLAN for $N queries)."""
        conn = self._require_conn()
        cleaned = sql.strip().rstrip(";")
        use_generic = bool(PARAM_REF_RE.search(cleaned))
        opts = "GENERIC_PLAN, FORMAT JSON" if use_generic else "FORMAT JSON"
        explain_sql = f"EXPLAIN ({opts}) {cleaned}"

        with conn.cursor() as cur:
            cur.execute("SAVEPOINT qp_plan_sp;")
            try:
                cur.execute(explain_sql)
                plan = _decode_explain_payload(cur.fetchone())
                cur.execute("RELEASE SAVEPOINT qp_plan_sp;")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT qp_plan_sp;")
                cur.execute("RELEASE SAVEPOINT qp_plan_sp;")
                raise

        return PlanCostResult(
            fingerprint=fingerprint,
            total_cost=float(plan.get("Total Cost", 0.0)),
            root_node_type=str(plan.get("Node Type", "Unknown")),
            used_indexes=_extract_used_indexes(plan),
        )

    def evaluate_workload_cost(
        self,
        queries: Sequence[AnalyzedQuery],
        *,
        sql_overrides: dict[str, str] | None = None,
    ) -> dict[str, PlanCostResult]:
        """Plan every read query under the currently active hypothetical index set."""
        results: dict[str, PlanCostResult] = {}
        overrides = sql_overrides or {}
        for q in queries:
            if q.stmt_type != "SELECT":
                continue
            target_sql = overrides.get(q.fingerprint, q.normalized_sql)
            try:
                results[q.fingerprint] = self.plan_cost(target_sql, fingerprint=q.fingerprint)
            except psycopg.Error:
                continue
        return results

    def evaluate_candidates_isolated(
        self,
        queries: Sequence[AnalyzedQuery],
        candidates: Sequence[IndexCandidate],
        *,
        sql_overrides: dict[str, str] | None = None,
    ) -> tuple[dict[str, PlanCostResult], list[CandidateEvaluation]]:
        """Measure baseline costs and isolated benefit + estimated size per Track A candidate."""
        self.reset_all()
        read_queries = [q for q in queries if q.stmt_type == "SELECT"]
        baseline = self.evaluate_workload_cost(read_queries, sql_overrides=sql_overrides)

        evaluations: list[CandidateEvaluation] = []
        for cand in candidates:
            if cand.eval_track != "hypopg":
                continue
            affected = [
                q for q in read_queries if cand.table_name in q.tables and q.fingerprint in baseline
            ]
            if not affected:
                continue

            base_weighted = sum(
                q.exec_count * baseline[q.fingerprint].total_cost for q in affected
            )
            try:
                handle = self.create_hypothetical_index(cand)
                try:
                    cand_plans = self.evaluate_workload_cost(affected, sql_overrides=sql_overrides)
                finally:
                    self.drop_hypothetical_index(handle.indexrelid)
            except psycopg.Error as exc:
                evaluations.append(
                    CandidateEvaluation(
                        candidate_id=cand.candidate_id,
                        table_name=cand.table_name,
                        est_bytes=0,
                        baseline_weighted_cost=round(base_weighted, 4),
                        candidate_weighted_cost=round(base_weighted, 4),
                        cost_reduction=0.0,
                        cost_reduction_pct=0.0,
                        error=str(exc),
                    )
                )
                continue

            cand_weighted = 0.0
            used_by: list[str] = []
            for q in affected:
                res = cand_plans.get(q.fingerprint, baseline[q.fingerprint])
                cand_weighted += q.exec_count * res.total_cost
                if handle.index_name in res.used_indexes:
                    used_by.append(q.fingerprint)

            reduction = max(0.0, base_weighted - cand_weighted)
            pct = (reduction / base_weighted * 100.0) if base_weighted > 0 else 0.0
            evaluations.append(
                CandidateEvaluation(
                    candidate_id=cand.candidate_id,
                    table_name=cand.table_name,
                    est_bytes=handle.est_bytes,
                    baseline_weighted_cost=round(base_weighted, 4),
                    candidate_weighted_cost=round(cand_weighted, 4),
                    cost_reduction=round(reduction, 4),
                    cost_reduction_pct=round(pct, 2),
                    used_by_fingerprints=used_by,
                )
            )

        evaluations.sort(key=lambda e: (-e.cost_reduction, e.est_bytes))
        return baseline, evaluations

    def find_unused_physical_indexes(
        self,
        queries: Sequence[AnalyzedQuery],
        existing_indexes: Sequence[ExistingIndex],
        *,
        max_cost_drift_pct: float = 1.0,
        sql_overrides: dict[str, str] | None = None,
    ) -> list[UnusedIndexFinding]:
        """Hide non-unique physical indexes one-by-one via hypopg_hide_index() to spot bloat."""
        self.reset_all()
        read_queries = [q for q in queries if q.stmt_type == "SELECT"]
        baseline = self.evaluate_workload_cost(read_queries, sql_overrides=sql_overrides)
        findings: list[UnusedIndexFinding] = []
        conn = self._require_conn()

        try:
            for idx in existing_indexes:
                # Never suggest dropping primary keys or unique integrity constraints
                if idx.is_primary or idx.is_unique:
                    continue
                affected = [
                    q
                    for q in read_queries
                    if idx.table_name in q.tables and q.fingerprint in baseline
                ]
                if not affected:
                    continue

                base_cost = sum(
                    q.exec_count * baseline[q.fingerprint].total_cost for q in affected
                )
                if base_cost <= 0:
                    continue

                with conn.cursor() as cur:
                    cur.execute("SAVEPOINT qp_hide_sp;")
                    try:
                        cur.execute("SELECT hypopg_hide_index(%s::oid);", (idx.oid,))
                        cur.execute("RELEASE SAVEPOINT qp_hide_sp;")
                    except psycopg.Error:
                        cur.execute("ROLLBACK TO SAVEPOINT qp_hide_sp;")
                        cur.execute("RELEASE SAVEPOINT qp_hide_sp;")
                        continue

                try:
                    hidden_plans = self.evaluate_workload_cost(
                        affected, sql_overrides=sql_overrides
                    )
                finally:
                    self.unhide_all_indexes()

                hidden_cost = sum(
                    q.exec_count
                    * hidden_plans.get(q.fingerprint, baseline[q.fingerprint]).total_cost
                    for q in affected
                )
                drift_pct = ((hidden_cost - base_cost) / base_cost) * 100.0
                if drift_pct <= max_cost_drift_pct:
                    findings.append(
                        UnusedIndexFinding(
                            index_oid=idx.oid,
                            index_name=idx.name,
                            table_name=idx.table_name,
                            size_bytes=idx.size_bytes,
                            baseline_weighted_cost=round(base_cost, 4),
                            hidden_weighted_cost=round(hidden_cost, 4),
                            cost_delta_pct=round(drift_pct, 2),
                            drop_ddl=f"DROP INDEX CONCURRENTLY IF EXISTS {idx.name};",
                        )
                    )
        finally:
            self.unhide_all_indexes()

        findings.sort(key=lambda f: -f.size_bytes)
        return findings