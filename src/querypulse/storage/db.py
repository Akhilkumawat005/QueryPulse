from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, cast

from querypulse.config import DiffPolicy
from querypulse.differ.models import DiffReport, DiffRunSummary, QueryPlanDiff, Severity
from querypulse.ingestion.models import (
    AnalyzedQuery,
    ColumnPredicate,
    SourceType,
    StatementType,
    WorkloadSummary,
)
from querypulse.optimizer.models import (
    AdviceReport,
    AdviceRunSummary,
    FrontierPoint,
    RecommendedIndex,
    SolverName,
)
from querypulse.synthesizer.models import EvalTrack
from querypulse.telemetry.models import NormalizedPlan, SnapshotSummary
from querypulse.verifier.models import VerificationReport

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS workloads (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    source_type TEXT NOT NULL CHECK (source_type IN ('pg_stat', 'log', 'sql_file')),
    db_version TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS query_templates (
    workload_id TEXT NOT NULL REFERENCES workloads(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    normalized_sql TEXT NOT NULL,
    stmt_type TEXT NOT NULL,
    exec_count INTEGER NOT NULL DEFAULT 1,
    mean_exec_ms REAL NOT NULL DEFAULT 0.0,
    tables_json TEXT NOT NULL DEFAULT '[]',
    predicates_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (workload_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY,
    workload_id TEXT REFERENCES workloads(id) ON DELETE SET NULL,
    label TEXT NOT NULL UNIQUE,
    git_sha TEXT,
    pg_version TEXT NOT NULL,
    settings_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS plan_captures (
    id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    raw_explain_json TEXT NOT NULL,
    normalized_tree_json TEXT NOT NULL,
    total_cost REAL NOT NULL,
    total_buffers INTEGER NOT NULL,
    exec_time_ms REAL NOT NULL,
    max_q_error REAL,
    UNIQUE (snapshot_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS diff_runs (
    id TEXT PRIMARY KEY,
    baseline_snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    candidate_snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    policy_json TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'WARN', 'FAIL')),
    regressions_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS diff_findings (
    id TEXT PRIMARY KEY,
    diff_run_id TEXT NOT NULL REFERENCES diff_runs(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('PASS', 'WARN', 'FAIL')),
    rule_code TEXT NOT NULL,
    buffer_ratio REAL NOT NULL,
    node_diff_json TEXT NOT NULL,
    summary TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS advice_runs (
    id TEXT PRIMARY KEY,
    workload_id TEXT NOT NULL REFERENCES workloads(id) ON DELETE CASCADE,
    solver TEXT NOT NULL CHECK (solver IN ('knapsack', 'extend_kmn')),
    budget_bytes INTEGER NOT NULL,
    write_penalty REAL NOT NULL,
    baseline_cost REAL NOT NULL,
    optimized_cost REAL NOT NULL,
    frontier_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS recommended_indexes (
    id TEXT PRIMARY KEY,
    advice_run_id TEXT NOT NULL REFERENCES advice_runs(id) ON DELETE CASCADE,
    table_name TEXT NOT NULL,
    access_method TEXT NOT NULL,
    ddl_sql TEXT NOT NULL,
    est_bytes INTEGER NOT NULL,
    marginal_gain REAL NOT NULL,
    write_penalty_score REAL NOT NULL DEFAULT 0.0,
    breaks_hot_cols_json TEXT NOT NULL DEFAULT '[]',
    eval_track TEXT NOT NULL CHECK (eval_track IN ('hypopg', 'shadow_physical'))
);

CREATE TABLE IF NOT EXISTS verification_runs (
    id TEXT PRIMARY KEY,
    advice_run_id TEXT NOT NULL REFERENCES advice_runs(id) ON DELETE CASCADE,
    baseline_p95_ms REAL NOT NULL,
    verified_p95_ms REAL NOT NULL,
    p95_drop_pct REAL NOT NULL,
    buffer_drop_pct REAL NOT NULL,
    physical_index_bytes INTEGER NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_plan_captures_snapshot ON plan_captures(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_diff_findings_run ON diff_findings(diff_run_id);
CREATE INDEX IF NOT EXISTS idx_recommended_indexes_advice ON recommended_indexes(advice_run_id);
"""


class MetadataStore:
    """Local SQLite WAL persistence layer for QueryPulse snapshots, diffs, and advice."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self.connection() as conn:
            conn.executescript(SCHEMA_SQL)

    def list_tables(self) -> list[str]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
        return [str(row["name"]) for row in rows]

    def journal_mode(self) -> str:
        with self.connection() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row else "unknown"

    # ---------------- Workloads ----------------

    def save_workload(
        self,
        name: str,
        source_type: SourceType,
        queries: Sequence[AnalyzedQuery],
        *,
        db_version: str | None = None,
        overwrite: bool = False,
    ) -> str:
        """Persist a normalized workload and its templates atomically."""
        workload_id = str(uuid.uuid4())
        with self.connection() as conn:
            if overwrite:
                conn.execute("DELETE FROM workloads WHERE name = ?;", (name,))
            conn.execute(
                "INSERT INTO workloads (id, name, source_type, db_version) VALUES (?, ?, ?, ?);",
                (workload_id, name, source_type, db_version),
            )
            for q in queries:
                metadata_blob = {
                    "predicates": [p.model_dump(mode="json") for p in q.predicates],
                    "projections": q.projections,
                    "updated_columns": q.updated_columns,
                }
                conn.execute(
                    """
                    INSERT INTO query_templates (
                        workload_id, fingerprint, normalized_sql, stmt_type,
                        exec_count, mean_exec_ms, tables_json, predicates_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        workload_id,
                        q.fingerprint,
                        q.normalized_sql,
                        q.stmt_type,
                        q.exec_count,
                        q.mean_exec_ms,
                        json.dumps(q.tables),
                        json.dumps(metadata_blob),
                    ),
                )
        return workload_id

    def get_workload(self, name: str) -> tuple[WorkloadSummary, list[AnalyzedQuery]]:
        """Load a stored workload and reconstruct its AnalyzedQuery templates."""
        with self.connection() as conn:
            w_row = conn.execute(
                "SELECT id, name, source_type, db_version, created_at "
                "FROM workloads WHERE name = ?;",
                (name,),
            ).fetchone()
            if w_row is None:
                raise KeyError(f"Workload '{name}' not found.")

            t_rows = conn.execute(
                """
                SELECT fingerprint, normalized_sql, stmt_type, exec_count,
                       mean_exec_ms, tables_json, predicates_json
                FROM query_templates
                WHERE workload_id = ?
                ORDER BY exec_count DESC, fingerprint ASC;
                """,
                (w_row["id"],),
            ).fetchall()

        queries: list[AnalyzedQuery] = []
        total_execs = 0
        for row in t_rows:
            blob = json.loads(str(row["predicates_json"]))
            preds = [ColumnPredicate.model_validate(p) for p in blob.get("predicates", [])]
            exec_cnt = int(row["exec_count"])
            total_execs += exec_cnt
            queries.append(
                AnalyzedQuery(
                    fingerprint=str(row["fingerprint"]),
                    normalized_sql=str(row["normalized_sql"]),
                    stmt_type=cast(StatementType, str(row["stmt_type"])),
                    tables=[str(t) for t in json.loads(str(row["tables_json"]))],
                    predicates=preds,
                    projections=blob.get("projections", {}),
                    updated_columns=blob.get("updated_columns", {}),
                    exec_count=exec_cnt,
                    mean_exec_ms=float(row["mean_exec_ms"]),
                )
            )

        summary = WorkloadSummary(
            id=str(w_row["id"]),
            name=str(w_row["name"]),
            source_type=cast(SourceType, str(w_row["source_type"])),
            db_version=str(w_row["db_version"]) if w_row["db_version"] is not None else None,
            query_count=len(queries),
            total_exec_count=total_execs,
            created_at=str(w_row["created_at"]),
        )
        return summary, queries

    def list_workloads(self) -> list[WorkloadSummary]:
        """List all stored workloads with template and execution totals."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT w.id, w.name, w.source_type, w.db_version, w.created_at,
                       COUNT(q.fingerprint) AS query_count,
                       COALESCE(SUM(q.exec_count), 0) AS total_exec_count
                FROM workloads w
                LEFT JOIN query_templates q ON q.workload_id = w.id
                GROUP BY w.id
                ORDER BY w.created_at DESC;
                """
            ).fetchall()
        return [
            WorkloadSummary(
                id=str(r["id"]),
                name=str(r["name"]),
                source_type=cast(SourceType, str(r["source_type"])),
                db_version=str(r["db_version"]) if r["db_version"] is not None else None,
                query_count=int(r["query_count"]),
                total_exec_count=int(r["total_exec_count"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    # ---------------- Snapshots & Plan Captures ----------------

    def save_snapshot(
        self,
        label: str,
        pg_version: str,
        captures: Sequence[tuple[NormalizedPlan, list[dict[str, Any]]]],
        *,
        workload_id: str | None = None,
        git_sha: str | None = None,
        settings: dict[str, str] | None = None,
        overwrite: bool = False,
    ) -> str:
        """Persist a point-in-time snapshot of normalized execution plans."""
        snapshot_id = str(uuid.uuid4())
        with self.connection() as conn:
            if overwrite:
                conn.execute("DELETE FROM snapshots WHERE label = ?;", (label,))
            conn.execute(
                """
                INSERT INTO snapshots (id, workload_id, label, git_sha, pg_version, settings_json)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (
                    snapshot_id,
                    workload_id,
                    label,
                    git_sha,
                    pg_version,
                    json.dumps(settings or {}),
                ),
            )
            for plan, raw_payload in captures:
                conn.execute(
                    """
                    INSERT INTO plan_captures (
                        id, snapshot_id, fingerprint, raw_explain_json,
                        normalized_tree_json, total_cost, total_buffers,
                        exec_time_ms, max_q_error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(uuid.uuid4()),
                        snapshot_id,
                        plan.fingerprint,
                        json.dumps(raw_payload),
                        plan.model_dump_json(),
                        plan.total_cost,
                        plan.total_buffers,
                        plan.execution_time_ms,
                        plan.max_q_error,
                    ),
                )
        return snapshot_id

    def get_snapshot(self, label: str) -> tuple[SnapshotSummary, list[NormalizedPlan]]:
        """Retrieve a snapshot and all its normalized execution plans by label."""
        with self.connection() as conn:
            s_row = conn.execute(
                """
                SELECT id, workload_id, label, git_sha, pg_version, created_at
                FROM snapshots WHERE label = ?;
                """,
                (label,),
            ).fetchone()
            if s_row is None:
                raise KeyError(f"Snapshot '{label}' not found.")

            p_rows = conn.execute(
                """
                SELECT normalized_tree_json
                FROM plan_captures
                WHERE snapshot_id = ?
                ORDER BY total_buffers DESC, total_cost DESC;
                """,
                (s_row["id"],),
            ).fetchall()

        plans = [
            NormalizedPlan.model_validate_json(str(r["normalized_tree_json"]))
            for r in p_rows
        ]
        summary = SnapshotSummary(
            id=str(s_row["id"]),
            label=str(s_row["label"]),
            workload_id=str(s_row["workload_id"]) if s_row["workload_id"] is not None else None,
            git_sha=str(s_row["git_sha"]) if s_row["git_sha"] is not None else None,
            pg_version=str(s_row["pg_version"]),
            plan_count=len(plans),
            total_buffers=sum(p.total_buffers for p in plans),
            total_exec_ms=round(sum(p.execution_time_ms for p in plans), 4),
            created_at=str(s_row["created_at"]),
        )
        return summary, plans

    def list_snapshots(self) -> list[SnapshotSummary]:
        """List all stored snapshots with aggregate buffer and latency metrics."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT s.id, s.workload_id, s.label, s.git_sha, s.pg_version, s.created_at,
                       COUNT(p.id) AS plan_count,
                       COALESCE(SUM(p.total_buffers), 0) AS total_buffers,
                       COALESCE(SUM(p.exec_time_ms), 0.0) AS total_exec_ms
                FROM snapshots s
                LEFT JOIN plan_captures p ON p.snapshot_id = s.id
                GROUP BY s.id
                ORDER BY s.created_at DESC;
                """
            ).fetchall()
        return [
            SnapshotSummary(
                id=str(r["id"]),
                label=str(r["label"]),
                workload_id=str(r["workload_id"]) if r["workload_id"] is not None else None,
                git_sha=str(r["git_sha"]) if r["git_sha"] is not None else None,
                pg_version=str(r["pg_version"]),
                plan_count=int(r["plan_count"]),
                total_buffers=int(r["total_buffers"]),
                total_exec_ms=round(float(r["total_exec_ms"]), 4),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    # ---------------- Diff Runs & Findings ----------------

    def save_diff_run(self, report: DiffReport, policy: DiffPolicy) -> str:
        """Persist a DiffReport and per-query diff findings atomically."""
        diff_id = str(uuid.uuid4())
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO diff_runs (
                    id, baseline_snapshot_id, candidate_snapshot_id,
                    policy_json, verdict, regressions_count
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (
                    diff_id,
                    report.baseline_snapshot_id,
                    report.candidate_snapshot_id,
                    policy.model_dump_json(),
                    report.verdict,
                    report.regressions_count,
                ),
            )
            for qd in report.query_diffs:
                conn.execute(
                    """
                    INSERT INTO diff_findings (
                        id, diff_run_id, fingerprint, severity,
                        rule_code, buffer_ratio, node_diff_json, summary
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(uuid.uuid4()),
                        diff_id,
                        qd.fingerprint,
                        qd.verdict,
                        qd.primary_rule,
                        qd.buffer_ratio,
                        qd.model_dump_json(),
                        qd.summary,
                    ),
                )
        return diff_id

    def get_diff_run(self, diff_id: str) -> DiffReport:
        """Reconstruct a full DiffReport from SQLite by diff_run_id."""
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT d.id, d.baseline_snapshot_id, d.candidate_snapshot_id,
                       d.verdict, d.regressions_count,
                       sb.label AS baseline_label, sc.label AS candidate_label
                FROM diff_runs d
                JOIN snapshots sb ON sb.id = d.baseline_snapshot_id
                JOIN snapshots sc ON sc.id = d.candidate_snapshot_id
                WHERE d.id = ?;
                """,
                (diff_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Diff run '{diff_id}' not found.")

            f_rows = conn.execute(
                """
                SELECT node_diff_json
                FROM diff_findings
                WHERE diff_run_id = ?
                ORDER BY buffer_ratio DESC;
                """,
                (diff_id,),
            ).fetchall()

        q_diffs = [
            QueryPlanDiff.model_validate_json(str(r["node_diff_json"])) for r in f_rows
        ]
        warnings = sum(1 for d in q_diffs if d.verdict == "WARN")
        improved = sum(1 for d in q_diffs if d.improved)
        return DiffReport(
            diff_run_id=str(row["id"]),
            baseline_snapshot_id=str(row["baseline_snapshot_id"]),
            baseline_label=str(row["baseline_label"]),
            candidate_snapshot_id=str(row["candidate_snapshot_id"]),
            candidate_label=str(row["candidate_label"]),
            verdict=cast(Severity, str(row["verdict"])),
            total_queries_compared=len(q_diffs),
            regressions_count=int(row["regressions_count"]),
            warnings_count=warnings,
            improved_count=improved,
            query_diffs=q_diffs,
        )

    def list_diff_runs(self) -> list[DiffRunSummary]:
        """List stored plan-diff runs newest first."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT d.id, sb.label AS baseline_label, sc.label AS candidate_label,
                       d.verdict, d.regressions_count, d.created_at
                FROM diff_runs d
                JOIN snapshots sb ON sb.id = d.baseline_snapshot_id
                JOIN snapshots sc ON sc.id = d.candidate_snapshot_id
                ORDER BY d.created_at DESC;
                """
            ).fetchall()
        return [
            DiffRunSummary(
                id=str(r["id"]),
                baseline_label=str(r["baseline_label"]),
                candidate_label=str(r["candidate_label"]),
                verdict=cast(Severity, str(r["verdict"])),
                regressions_count=int(r["regressions_count"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    # ---------------- Advice & Verification Runs ----------------

    def save_advice_run(self, report: AdviceReport) -> str:
        """Persist an AdviceReport, Pareto frontier, and recommended indexes."""
        advice_id = str(uuid.uuid4())
        frontier_json = json.dumps([pt.model_dump(mode="json") for pt in report.frontier])
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO advice_runs (
                    id, workload_id, solver, budget_bytes, write_penalty,
                    baseline_cost, optimized_cost, frontier_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    advice_id,
                    report.workload_id,
                    report.solver,
                    report.budget_bytes,
                    report.write_penalty,
                    report.baseline_cost,
                    report.optimized_cost,
                    frontier_json,
                ),
            )
            for rec in [*report.recommendations, *report.shadow_candidates]:
                conn.execute(
                    """
                    INSERT INTO recommended_indexes (
                        id, advice_run_id, table_name, access_method, ddl_sql,
                        est_bytes, marginal_gain, write_penalty_score,
                        breaks_hot_cols_json, eval_track
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(uuid.uuid4()),
                        advice_id,
                        rec.table_name,
                        rec.access_method,
                        rec.ddl_sql,
                        rec.est_bytes,
                        rec.marginal_gain,
                        rec.write_penalty_score,
                        json.dumps(rec.breaks_hot_cols),
                        rec.eval_track,
                    ),
                )
        return advice_id

    def get_advice_run(self, advice_id: str) -> AdviceReport:
        """Load an AdviceReport by full UUID or unambiguous prefix."""
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT a.id, a.workload_id, w.name AS workload_name, a.solver,
                       a.budget_bytes, a.write_penalty, a.baseline_cost,
                       a.optimized_cost, a.frontier_json
                FROM advice_runs a
                JOIN workloads w ON w.id = a.workload_id
                WHERE a.id = ? OR a.id LIKE ?
                ORDER BY a.created_at DESC
                LIMIT 1;
                """,
                (advice_id, f"{advice_id}%"),
            ).fetchone()
            if row is None:
                raise KeyError(f"Advice run '{advice_id}' not found.")

            idx_rows = conn.execute(
                """
                SELECT id, table_name, access_method, ddl_sql, est_bytes,
                       marginal_gain, write_penalty_score, breaks_hot_cols_json, eval_track
                FROM recommended_indexes
                WHERE advice_run_id = ?
                ORDER BY marginal_gain DESC;
                """,
                (row["id"],),
            ).fetchall()

        recs: list[RecommendedIndex] = []
        shadows: list[RecommendedIndex] = []
        for r in idx_rows:
            marg = float(r["marginal_gain"])
            wp = float(r["write_penalty_score"])
            item = RecommendedIndex(
                candidate_id=str(r["id"])[:12],
                table_name=str(r["table_name"]),
                access_method=cast(Literal["btree", "gin"], str(r["access_method"])),
                ddl_sql=str(r["ddl_sql"]),
                est_bytes=int(r["est_bytes"]),
                marginal_gain=marg,
                net_gain=round(marg - wp, 4),
                write_penalty_score=wp,
                breaks_hot_cols=[str(c) for c in json.loads(str(r["breaks_hot_cols_json"]))],
                eval_track=cast(EvalTrack, str(r["eval_track"])),
            )
            if item.eval_track == "shadow_physical":
                shadows.append(item)
            else:
                recs.append(item)

        base_cost = float(row["baseline_cost"])
        opt_cost = float(row["optimized_cost"])
        red_pct = ((base_cost - opt_cost) / base_cost * 100.0) if base_cost > 0 else 0.0
        frontier = [
            FrontierPoint.model_validate(pt) for pt in json.loads(str(row["frontier_json"]))
        ]

        return AdviceReport(
            advice_run_id=str(row["id"]),
            workload_id=str(row["workload_id"]),
            workload_name=str(row["workload_name"]),
            solver=cast(SolverName, str(row["solver"])),
            budget_bytes=int(row["budget_bytes"]),
            used_bytes=sum(i.est_bytes for i in recs),
            write_penalty=float(row["write_penalty"]),
            baseline_cost=base_cost,
            optimized_cost=opt_cost,
            cost_reduction_pct=round(red_pct, 2),
            recommendations=recs,
            shadow_candidates=shadows,
            frontier=frontier,
        )

    def list_advice_runs(self) -> list[AdviceRunSummary]:
        """List stored index advice runs newest first."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT a.id, w.name AS workload_name, a.solver, a.budget_bytes,
                       a.write_penalty, a.baseline_cost, a.optimized_cost, a.created_at,
                       COUNT(r.id) AS index_count
                FROM advice_runs a
                JOIN workloads w ON w.id = a.workload_id
                LEFT JOIN recommended_indexes r
                  ON r.advice_run_id = a.id AND r.eval_track = 'hypopg'
                GROUP BY a.id
                ORDER BY a.created_at DESC;
                """
            ).fetchall()
        return [
            AdviceRunSummary(
                id=str(r["id"]),
                workload_name=str(r["workload_name"]),
                solver=cast(SolverName, str(r["solver"])),
                budget_bytes=int(r["budget_bytes"]),
                write_penalty=float(r["write_penalty"]),
                baseline_cost=float(r["baseline_cost"]),
                optimized_cost=float(r["optimized_cost"]),
                index_count=int(r["index_count"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def save_verification_run(self, report: VerificationReport) -> str:
        """Persist a physical shadow verification run linked to an advice run."""
        ver_id = str(uuid.uuid4())
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO verification_runs (
                    id, advice_run_id, baseline_p95_ms, verified_p95_ms,
                    p95_drop_pct, buffer_drop_pct, physical_index_bytes, report_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ver_id,
                    report.advice_run_id,
                    report.baseline_p95_ms,
                    report.verified_p95_ms,
                    report.p95_drop_pct,
                    report.buffer_drop_pct,
                    report.physical_index_bytes,
                    report.model_dump_json(),
                ),
            )
        return ver_id

    def get_verification_run(self, verification_id: str) -> VerificationReport:
        """Retrieve a stored VerificationReport by ID or prefix."""
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT id, report_json
                FROM verification_runs
                WHERE id = ? OR id LIKE ?
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (verification_id, f"{verification_id}%"),
            ).fetchone()
            if row is None:
                raise KeyError(f"Verification run '{verification_id}' not found.")
        rep = VerificationReport.model_validate_json(str(row["report_json"]))
        rep.verification_id = str(row["id"])
        return rep

    def list_verification_runs(self) -> list[VerificationReport]:
        """List stored physical shadow verification runs newest first."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, report_json
                FROM verification_runs
                ORDER BY created_at DESC;
                """
            ).fetchall()
        reports: list[VerificationReport] = []
        for row in rows:
            rep = VerificationReport.model_validate_json(str(row["report_json"]))
            rep.verification_id = str(row["id"])
            reports.append(rep)
        return reports