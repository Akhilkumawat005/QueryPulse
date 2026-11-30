from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from querypulse import __version__
from querypulse.config import DiffPolicy, get_settings
from querypulse.differ.engine import diff_snapshots
from querypulse.differ.models import DiffReport, DiffRunSummary
from querypulse.differ.reporters import render_markdown_report, render_sarif_report
from querypulse.ingestion.ast_analyzer import analyze_sql, split_sql_statements
from querypulse.ingestion.loaders import FREQ_COMMENT_RE, aggregate_workload
from querypulse.ingestion.models import WorkloadSummary
from querypulse.optimizer.models import AdviceReport, AdviceRunSummary
from querypulse.server.ui import DASHBOARD_HTML
from querypulse.storage import MetadataStore
from querypulse.telemetry.models import SnapshotSummary
from querypulse.telemetry.normalizer import normalize_explain_json
from querypulse.verifier.models import VerificationReport


class SqlPlaygroundRequest(BaseModel):
    """Payload for live SQL AST fingerprinting, PII scrubbing, and HOT profiling."""

    sql: str = Field(..., min_length=1, max_length=50_000)


class ExplainDiffPlaygroundRequest(BaseModel):
    """Payload for live EXPLAIN (FORMAT JSON) plan-tree regression diffing."""

    sql: str = Field(
        default="SELECT id, total FROM orders WHERE customer_id = 42;",
        max_length=10_000,
    )
    baseline_json: str = Field(..., min_length=2, max_length=500_000)
    candidate_json: str = Field(..., min_length=2, max_length=500_000)
    relation_pages: dict[str, int] = Field(default_factory=dict)


def _parse_sql_blob(sql_blob: str) -> list[tuple[str, int, float]]:
    text = sql_blob.lstrip("\ufeff")
    statements = split_sql_statements(text)
    entries: list[tuple[str, int, float]] = []
    cursor = 0
    for stmt in statements:
        idx = text.find(stmt, cursor)
        if idx != -1:
            leading_gap = text[cursor:idx]
            cursor = idx + len(stmt)
        else:
            leading_gap = ""
        matches = FREQ_COMMENT_RE.findall(f"{leading_gap}\n{stmt}")
        freq = int(matches[-1]) if matches else 1
        entries.append((stmt, max(1, freq), 0.0))
    return entries


def create_app(store_path: Path | None = None) -> FastAPI:
    """Create the QueryPulse FastAPI server bound to SQLite storage."""
    resolved_path = store_path or get_settings().store_path
    store = MetadataStore(resolved_path)

    api = FastAPI(
        title="QueryPulse Explorer API",
        version=__version__,
        description="PostgreSQL plan regression diff & counterfactual index advisor API.",
    )

    @api.get("/", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(content=DASHBOARD_HTML)

    @api.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "store_path": str(resolved_path),
            "journal_mode": store.journal_mode(),
            "tables": len(store.list_tables()),
        }

    @api.get("/api/workloads", response_model=list[WorkloadSummary])
    def list_workloads() -> list[WorkloadSummary]:
        return store.list_workloads()

    @api.get("/api/workloads/{name}")
    def get_workload(name: str) -> dict[str, Any]:
        try:
            summary, queries = store.get_workload(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "summary": summary.model_dump(mode="json"),
            "queries": [q.model_dump(mode="json") for q in queries],
        }

    @api.get("/api/snapshots", response_model=list[SnapshotSummary])
    def list_snapshots() -> list[SnapshotSummary]:
        return store.list_snapshots()

    @api.get("/api/snapshots/{label}")
    def get_snapshot(label: str) -> dict[str, Any]:
        try:
            summary, plans = store.get_snapshot(label)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "summary": summary.model_dump(mode="json"),
            "plans": [p.model_dump(mode="json") for p in plans],
        }

    @api.get("/api/diffs", response_model=list[DiffRunSummary])
    def list_diffs() -> list[DiffRunSummary]:
        return store.list_diff_runs()

    @api.get("/api/diffs/{diff_id}", response_model=DiffReport)
    def get_diff(diff_id: str) -> DiffReport:
        try:
            return store.get_diff_run(diff_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.get("/api/advices", response_model=list[AdviceRunSummary])
    def list_advices() -> list[AdviceRunSummary]:
        return store.list_advice_runs()

    @api.get("/api/advices/{advice_id}", response_model=AdviceReport)
    def get_advice(advice_id: str) -> AdviceReport:
        try:
            return store.get_advice_run(advice_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.get("/api/verifications", response_model=list[VerificationReport])
    def list_verifications() -> list[VerificationReport]:
        return store.list_verification_runs()

    @api.get("/api/verifications/{verification_id}", response_model=VerificationReport)
    def get_verification(verification_id: str) -> VerificationReport:
        try:
            return store.get_verification_run(verification_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.post("/api/playground/analyze-sql")
    def playground_analyze_sql(payload: SqlPlaygroundRequest) -> dict[str, Any]:
        try:
            raw_entries = _parse_sql_blob(payload.sql)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"SQL parse error: {exc}") from exc

        queries, write_profiles, skipped = aggregate_workload(raw_entries)
        if not queries:
            raise HTTPException(status_code=400, detail="No valid SQL statements found.")
        return {
            "queries": [q.model_dump(mode="json") for q in queries],
            "write_profiles": {
                k: v.model_dump(mode="json") for k, v in sorted(write_profiles.items())
            },
            "skipped": skipped,
        }

    @api.post("/api/playground/diff-explain")
    def playground_diff_explain(payload: ExplainDiffPlaygroundRequest) -> dict[str, Any]:
        try:
            base_raw = json.loads(payload.baseline_json)
            cand_raw = json.loads(payload.candidate_json)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        fp = "playground_01"
        norm_sql = payload.sql.strip()
        stmt_type = "SELECT"
        if norm_sql:
            try:
                analyzed = analyze_sql(norm_sql)
                fp = analyzed.fingerprint
                norm_sql = analyzed.normalized_sql
                stmt_type = analyzed.stmt_type
            except Exception:
                pass

        try:
            base_plan = normalize_explain_json(
                base_raw,
                fingerprint=fp,
                normalized_sql=norm_sql,
                stmt_type=stmt_type,
                pg_version="18",
                relation_pages=payload.relation_pages or None,
            )
            cand_plan = normalize_explain_json(
                cand_raw,
                fingerprint=fp,
                normalized_sql=norm_sql,
                stmt_type=stmt_type,
                pg_version="18",
                relation_pages=payload.relation_pages or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        report = diff_snapshots(
            baseline_id="playground-base",
            baseline_label="baseline",
            baseline_plans=[base_plan],
            candidate_id="playground-cand",
            candidate_label="candidate",
            candidate_plans=[cand_plan],
            policy=DiffPolicy(),
        )
        return {
            "report": report.model_dump(mode="json"),
            "markdown": render_markdown_report(report),
            "sarif": render_sarif_report(report),
        }

    return api