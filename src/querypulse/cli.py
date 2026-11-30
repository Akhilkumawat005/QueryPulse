from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.table import Table

from querypulse import __version__
from querypulse.config import get_settings, redact_dsn
from querypulse.db import probe_database
from querypulse.differ import (
    diff_snapshots,
    render_json_report,
    render_markdown_report,
    render_sarif_report,
)
from querypulse.evaluator import HypoPGEvaluator
from querypulse.ingestion import (
    aggregate_workload,
    analyze_sql,
    build_write_profiles,
    load_pg_csv_log,
    load_pg_stat_statements,
    load_sql_file,
)
from querypulse.optimizer import SolverName, solve_extend_kmn, solve_knapsack
from querypulse.storage import MetadataStore
from querypulse.synthesizer import load_database_catalog, synthesize_candidates
from querypulse.telemetry import capture_snapshot
from querypulse.verifier import verify_advice_on_shadow

app = typer.Typer(
    name="querypulse",
    help="Adaptive PostgreSQL query plan regression detector & counterfactual index advisor.",
    no_args_is_help=True,
)
console = Console()


@app.command()
def version() -> None:
    """Print the installed QueryPulse version."""
    console.print(f"querypulse {__version__}")


@app.command()
def doctor(
    dsn: Annotated[
        str | None,
        typer.Option("--dsn", help="Target PostgreSQL DSN (defaults to QUERYPULSE_TARGET_DSN)."),
    ] = None,
) -> None:
    """Verify SQLite store, PostgreSQL connection, read-only guardrails, and hypopg."""
    settings = get_settings()
    target_dsn = dsn or settings.target_dsn

    store = MetadataStore(settings.store_path)
    tables = store.list_tables()
    journal = store.journal_mode()

    table = Table(title="QueryPulse Environment Diagnostics")
    table.add_column("Check", style="bold cyan")
    table.add_column("Status")
    table.add_column("Details")

    table.add_row(
        "SQLite Metadata Store",
        "[green]OK[/green]",
        f"{settings.store_path} ({len(tables)} tables, mode={journal})",
    )
    table.add_row("Target DSN", "[cyan]INFO[/cyan]", redact_dsn(target_dsn))

    try:
        caps = probe_database(
            target_dsn,
            read_only=True,
            statement_timeout_ms=settings.statement_timeout_ms,
            lock_timeout_ms=settings.lock_timeout_ms,
        )
    except Exception as exc:
        table.add_row("PostgreSQL Connection", "[red]FAIL[/red]", str(exc))
        console.print(table)
        raise typer.Exit(code=2) from exc

    telemetry_mode = "yes" if caps.supports_pg18_telemetry else "compat"
    table.add_row(
        "PostgreSQL Server",
        "[green]OK[/green]",
        f"v{caps.server_version} (PG 18 telemetry={telemetry_mode})",
    )
    table.add_row(
        "Read-Only Guardrail",
        "[green]OK[/green]" if caps.is_read_only else "[red]FAIL[/red]",
        "transaction_read_only=on" if caps.is_read_only else "WARNING: writable session",
    )

    hypopg_details = (
        f"v{caps.hypopg_version} (hypopg_reset verified)"
        if caps.has_hypopg
        else "Not installed"
    )
    table.add_row(
        "hypopg Extension",
        "[green]OK[/green]" if caps.hypopg_smoke_ok else "[red]FAIL[/red]",
        hypopg_details,
    )

    pgss_details = (
        f"v{caps.pg_stat_statements_version}"
        if caps.has_pg_stat_statements
        else "Not installed"
    )
    table.add_row(
        "pg_stat_statements",
        "[green]OK[/green]" if caps.has_pg_stat_statements else "[yellow]WARN[/yellow]",
        pgss_details,
    )

    console.print(table)
    if not (caps.is_read_only and caps.hypopg_smoke_ok):
        raise typer.Exit(code=1)


@app.command()
def ingest(
    name: Annotated[
        str,
        typer.Option("--name", "-n", help="Logical workload name."),
    ],
    source: Annotated[
        Literal["sql_file", "log", "pg_stat"],
        typer.Option("--source", "-s", help="Workload source: sql_file, log, or pg_stat."),
    ] = "sql_file",
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="Path to .sql or PostgreSQL CSV log file."),
    ] = None,
    dsn: Annotated[
        str | None,
        typer.Option("--dsn", help="Target PostgreSQL DSN (used when --source pg_stat)."),
    ] = None,
    overwrite: Annotated[
        bool,
        typer.Option("--overwrite", help="Replace an existing workload with the same name."),
    ] = False,
) -> None:
    """Parse, fingerprint, scrub PII, and store a PostgreSQL workload."""
    settings = get_settings()
    db_version: str | None = None

    if source in {"sql_file", "log"}:
        if file is None or not file.exists():
            console.print("[red]Error:[/red] --file must point to an existing file.")
            raise typer.Exit(code=2)
        raw_entries = load_sql_file(file) if source == "sql_file" else load_pg_csv_log(file)
    else:
        target_dsn = dsn or settings.target_dsn
        caps = probe_database(
            target_dsn,
            read_only=True,
            statement_timeout_ms=settings.statement_timeout_ms,
            lock_timeout_ms=settings.lock_timeout_ms,
        )
        db_version = caps.server_version
        raw_entries = load_pg_stat_statements(
            target_dsn,
            statement_timeout_ms=settings.statement_timeout_ms,
            lock_timeout_ms=settings.lock_timeout_ms,
        )

    queries, profiles, skipped = aggregate_workload(raw_entries)
    if not queries:
        console.print("[yellow]No valid SQL statements found to ingest.[/yellow]")
        raise typer.Exit(code=1)

    store = MetadataStore(settings.store_path)
    store.save_workload(
        name=name,
        source_type=source,
        queries=queries,
        db_version=db_version,
        overwrite=overwrite,
    )

    table = Table(title=f"Ingested Workload: {name}")
    table.add_column("Fingerprint", style="cyan")
    table.add_column("Type")
    table.add_column("Execs", justify="right")
    table.add_column("Tables")
    table.add_column("Predicates", justify="right")
    table.add_column("Scrubbed SQL Preview")

    for q in queries[:15]:
        preview = q.normalized_sql.replace("\n", " ")
        if len(preview) > 60:
            preview = preview[:57] + "..."
        table.add_row(
            q.fingerprint[:12],
            q.stmt_type,
            str(q.exec_count),
            ", ".join(q.tables) or "-",
            str(len(q.predicates)),
            preview,
        )

    console.print(table)
    console.print(
        f"[green]Stored {len(queries)} unique templates[/green] "
        f"(skipped={skipped}, tracked write tables={len(profiles)})."
    )


@app.command()
def workloads() -> None:
    """List all ingested workloads in the local metadata store."""
    settings = get_settings()
    store = MetadataStore(settings.store_path)
    items = store.list_workloads()

    table = Table(title="Stored QueryPulse Workloads")
    table.add_column("Name", style="bold cyan")
    table.add_column("Source")
    table.add_column("Templates", justify="right")
    table.add_column("Total Execs", justify="right")
    table.add_column("Created At")

    for item in items:
        table.add_row(
            item.name,
            item.source_type,
            str(item.query_count),
            str(item.total_exec_count),
            item.created_at,
        )
    console.print(table)


@app.command()
def snapshot(
    label: Annotated[
        str,
        typer.Option("--label", "-l", help="Unique snapshot label (e.g., main, pr-42)."),
    ],
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="Path to concrete .sql suite for EXPLAIN ANALYZE."),
    ] = None,
    workload: Annotated[
        str | None,
        typer.Option("--workload", "-w", help="Stored workload name (uses GENERIC_PLAN)."),
    ] = None,
    dsn: Annotated[
        str | None,
        typer.Option("--dsn", help="Target PostgreSQL DSN (defaults to QUERYPULSE_TARGET_DSN)."),
    ] = None,
    git_sha: Annotated[
        str | None,
        typer.Option("--git-sha", help="Optional Git commit SHA to tag the snapshot."),
    ] = None,
    overwrite: Annotated[
        bool,
        typer.Option("--overwrite", help="Replace an existing snapshot with the same label."),
    ] = False,
) -> None:
    """Capture normalized EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) plans into a snapshot."""
    if file is None and workload is None:
        console.print("[red]Error:[/red] Provide either --file (concrete SQL) or --workload.")
        raise typer.Exit(code=2)

    settings = get_settings()
    store = MetadataStore(settings.store_path)
    target_dsn = dsn or settings.target_dsn

    workload_id: str | None = None
    generic_plan = False
    statements: list[str] = []

    if file is not None:
        if not file.exists():
            console.print(f"[red]Error:[/red] SQL file not found: {file}")
            raise typer.Exit(code=2)
        statements = [sql for sql, _, _ in load_sql_file(file)]
    elif workload is not None:
        w_summary, w_queries = store.get_workload(workload)
        workload_id = w_summary.id
        statements = [q.normalized_sql for q in w_queries]
        generic_plan = True

    pg_version, pg_settings, captured, errors = capture_snapshot(
        target_dsn,
        statements,
        analyze=not generic_plan,
        generic_plan=generic_plan,
        read_only=True,
        statement_timeout_ms=settings.statement_timeout_ms,
        lock_timeout_ms=settings.lock_timeout_ms,
    )

    if not captured:
        console.print("[red]No plans were captured.[/red]")
        for err in errors[:5]:
            console.print(f"  - {err}")
        raise typer.Exit(code=2)

    store.save_snapshot(
        label=label,
        pg_version=pg_version,
        captures=captured,
        workload_id=workload_id,
        git_sha=git_sha,
        settings=pg_settings,
        overwrite=overwrite,
    )

    table = Table(title=f"Captured Snapshot: {label} (PG {pg_version})")
    table.add_column("Fingerprint", style="cyan")
    table.add_column("Root Node")
    table.add_column("Cost", justify="right")
    table.add_column("Buffers", justify="right")
    table.add_column("Time (ms)", justify="right")
    table.add_column("Max q-err", justify="right")
    table.add_column("Temp Blks", justify="right")

    for plan, _ in captured[:20]:
        q_err = f"{plan.max_q_error:.1f}x" if plan.max_q_error is not None else "-"
        table.add_row(
            plan.fingerprint[:12],
            plan.root.node_type,
            f"{plan.total_cost:,.1f}",
            f"{plan.total_buffers:,}",
            f"{plan.execution_time_ms:.2f}",
            q_err,
            f"{plan.temp_written_blocks:,}",
        )

    console.print(table)
    if errors:
        console.print(f"[yellow]Captured {len(captured)} plans ({len(errors)} failed):[/yellow]")
        for err in errors[:5]:
            console.print(f"  - {err}")
    else:
        console.print(f"[green]Captured {len(captured)} plans into snapshot '{label}'.[/green]")


@app.command()
def snapshots() -> None:
    """List all stored plan snapshots."""
    settings = get_settings()
    store = MetadataStore(settings.store_path)
    items = store.list_snapshots()

    table = Table(title="Stored QueryPulse Snapshots")
    table.add_column("Label", style="bold cyan")
    table.add_column("PG Version")
    table.add_column("Plans", justify="right")
    table.add_column("Total Buffers", justify="right")
    table.add_column("Exec Time (ms)", justify="right")
    table.add_column("Git SHA")
    table.add_column("Created At")

    for item in items:
        table.add_row(
            item.label,
            item.pg_version,
            str(item.plan_count),
            f"{item.total_buffers:,}",
            f"{item.total_exec_ms:.2f}",
            item.git_sha or "-",
            item.created_at,
        )
    console.print(table)


@app.command()
def diff(
    baseline: Annotated[
        str,
        typer.Option("--baseline", "-b", help="Baseline snapshot label (e.g., main)."),
    ],
    candidate: Annotated[
        str,
        typer.Option("--candidate", "-c", help="Candidate snapshot label (e.g., pr-42)."),
    ],
    fmt: Annotated[
        Literal["table", "md", "json", "sarif"],
        typer.Option("--format", "-F", help="Output format: table, md, json, or sarif."),
    ] = "table",
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="Optional path to write report artifact."),
    ] = None,
) -> None:
    """Compare two plan snapshots and fail (exit 1) if critical regressions exist."""
    settings = get_settings()
    store = MetadataStore(settings.store_path)

    try:
        base_summary, base_plans = store.get_snapshot(baseline)
        cand_summary, cand_plans = store.get_snapshot(candidate)
    except KeyError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    policy = settings.diff_policy
    report = diff_snapshots(
        baseline_id=base_summary.id,
        baseline_label=base_summary.label,
        baseline_plans=base_plans,
        candidate_id=cand_summary.id,
        candidate_label=cand_summary.label,
        candidate_plans=cand_plans,
        policy=policy,
    )
    diff_id = store.save_diff_run(report, policy)
    report.diff_run_id = diff_id

    if fmt == "table":
        style_map = {"PASS": "green", "WARN": "yellow", "FAIL": "bold red"}
        title = (
            f"QueryPulse Diff: {baseline} -> {candidate} "
            f"[{style_map[report.verdict]}]{report.verdict}[/{style_map[report.verdict]}]"
        )
        table = Table(title=title)
        table.add_column("Verdict")
        table.add_column("Fingerprint", style="cyan")
        table.add_column("Rule")
        table.add_column("Buffers (Base -> Cand)", justify="right")
        table.add_column("Ratio", justify="right")
        table.add_column("Summary")

        for qd in report.query_diffs:
            st = style_map[qd.verdict]
            table.add_row(
                f"[{st}]{qd.verdict}[/{st}]",
                qd.fingerprint[:12],
                qd.primary_rule,
                f"{qd.baseline_buffers:,} -> {qd.candidate_buffers:,}",
                f"{qd.buffer_ratio:.2f}x",
                qd.summary,
            )
        console.print(table)
        console.print(
            f"Diff ID: [cyan]{diff_id}[/cyan] | Compared: {report.total_queries_compared} | "
            f"FAIL: {report.regressions_count} | WARN: {report.warnings_count} | "
            f"IMPROVED: {report.improved_count}"
        )
    else:
        rendered = (
            render_markdown_report(report)
            if fmt == "md"
            else render_json_report(report)
            if fmt == "json"
            else render_sarif_report(report)
        )
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(rendered, encoding="utf-8")
            console.print(f"[green]Wrote {fmt} diff report to {out}[/green]")
        else:
            typer.echo(rendered)

    if report.verdict == "FAIL":
        raise typer.Exit(code=1)


@app.command()
def diffs() -> None:
    """List stored plan-diff runs."""
    settings = get_settings()
    store = MetadataStore(settings.store_path)
    items = store.list_diff_runs()

    table = Table(title="Stored QueryPulse Diff Runs")
    table.add_column("Diff ID", style="cyan")
    table.add_column("Baseline")
    table.add_column("Candidate")
    table.add_column("Verdict")
    table.add_column("Regressions", justify="right")
    table.add_column("Created At")

    for item in items:
        table.add_row(
            item.id[:12],
            item.baseline_label,
            item.candidate_label,
            item.verdict,
            str(item.regressions_count),
            item.created_at,
        )
    console.print(table)


@app.command()
def advise(
    workload: Annotated[
        str,
        typer.Option("--workload", "-w", help="Stored workload name to optimize."),
    ],
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="Optional concrete .sql file for literal bindings."),
    ] = None,
    solver: Annotated[
        SolverName,
        typer.Option("--solver", "-s", help="Optimization solver: extend_kmn or knapsack."),
    ] = "extend_kmn",
    budget_mb: Annotated[
        float,
        typer.Option("--budget-mb", "-b", help="Maximum total index storage budget in MiB."),
    ] = 50.0,
    write_penalty: Annotated[
        float,
        typer.Option("--write-penalty", "-p", help="HOT/DML write penalty weight lambda."),
    ] = 0.2,
    dsn: Annotated[
        str | None,
        typer.Option("--dsn", help="Target PostgreSQL DSN (defaults to QUERYPULSE_TARGET_DSN)."),
    ] = None,
    detect_unused: Annotated[
        bool,
        typer.Option(
            "--detect-unused/--no-detect-unused",
            help="Run hypopg_hide_index bloat scan.",
        ),
    ] = True,
) -> None:
    """Synthesize and select optimal indexes under storage & write-amplification constraints."""
    settings = get_settings()
    store = MetadataStore(settings.store_path)
    target_dsn = dsn or settings.target_dsn

    try:
        w_summary, queries = store.get_workload(workload)
    except KeyError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    sql_overrides: dict[str, str] = {}
    if file is not None:
        if not file.exists():
            console.print(f"[red]Error:[/red] SQL file not found: {file}")
            raise typer.Exit(code=2)
        for raw_sql, _, _ in load_sql_file(file):
            analyzed = analyze_sql(raw_sql)
            sql_overrides.setdefault(analyzed.fingerprint, raw_sql)

    tables = sorted({t for q in queries for t in q.tables})
    catalog = load_database_catalog(
        target_dsn,
        tables=tables,
        statement_timeout_ms=settings.statement_timeout_ms,
        lock_timeout_ms=settings.lock_timeout_ms,
    )
    if not catalog:
        console.print("[yellow]No workload tables found in target database catalog.[/yellow]")
        raise typer.Exit(code=1)

    candidates = synthesize_candidates(queries, catalog)
    write_profiles = build_write_profiles(queries)
    budget_bytes = max(8192, int(budget_mb * 1024 * 1024))

    existing_indexes = [idx for cat in catalog.values() for idx in cat.existing_indexes]

    with HypoPGEvaluator(
        target_dsn,
        statement_timeout_ms=settings.statement_timeout_ms,
        lock_timeout_ms=settings.lock_timeout_ms,
    ) as evaluator:
        unused = (
            evaluator.find_unused_physical_indexes(
                queries, existing_indexes, sql_overrides=sql_overrides
            )
            if detect_unused
            else []
        )

        if solver == "knapsack":
            baseline_plans, isolated_evals = evaluator.evaluate_candidates_isolated(
                queries, candidates, sql_overrides=sql_overrides
            )
            report = solve_knapsack(
                workload_id=w_summary.id,
                workload_name=w_summary.name,
                queries=queries,
                candidates=candidates,
                baseline_plans=baseline_plans,
                isolated_evals=isolated_evals,
                write_profiles=write_profiles,
                catalog=catalog,
                budget_bytes=budget_bytes,
                write_penalty=write_penalty,
                unused_indexes=unused,
            )
        else:
            report = solve_extend_kmn(
                workload_id=w_summary.id,
                workload_name=w_summary.name,
                oracle=evaluator,
                queries=queries,
                candidates=candidates,
                write_profiles=write_profiles,
                catalog=catalog,
                budget_bytes=budget_bytes,
                write_penalty=write_penalty,
                sql_overrides=sql_overrides,
                unused_indexes=unused,
            )

    advice_id = store.save_advice_run(report)
    report.advice_run_id = advice_id

    table = Table(
        title=(
            f"QueryPulse Advice ({solver}) — Cost: {report.baseline_cost:,.1f} -> "
            f"{report.optimized_cost:,.1f} (-{report.cost_reduction_pct:.1f}%)"
        )
    )
    table.add_column("Table", style="bold cyan")
    table.add_column("Method")
    table.add_column("Est. KiB", justify="right")
    table.add_column("Net Gain", justify="right")
    table.add_column("HOT Impact")
    table.add_column("DDL")

    for rec in report.recommendations:
        hot_str = (
            f"[yellow]breaks: {', '.join(rec.breaks_hot_cols)}[/yellow]"
            if rec.breaks_hot_cols
            else "[green]HOT-safe[/green]"
        )
        table.add_row(
            rec.table_name,
            rec.access_method,
            f"{rec.est_bytes / 1024:.1f}",
            f"{rec.net_gain:,.1f}",
            hot_str,
            rec.ddl_sql,
        )

    for s_rec in report.shadow_candidates:
        table.add_row(
            s_rec.table_name,
            f"{s_rec.access_method} (shadow)",
            "-",
            "verify on shadow",
            ", ".join(s_rec.breaks_hot_cols) or "HOT-safe",
            s_rec.ddl_sql,
        )

    console.print(table)
    console.print(
        f"Advice ID: [cyan]{advice_id}[/cyan] | "
        f"Budget Used: {report.used_bytes / 1024:.1f} / {budget_bytes / 1024:.1f} KiB | "
        f"Unused Physical Indexes Found: {len(report.unused_indexes)}"
    )
    for u in report.unused_indexes:
        console.print(
            f"  [yellow]Unused Index:[/yellow] {u.index_name} ({u.size_bytes / 1024:.1f} KiB, "
            f"drift={u.cost_delta_pct:+.2f}%) -> {u.drop_ddl}"
        )


@app.command()
def advices() -> None:
    """List stored index advice runs."""
    settings = get_settings()
    store = MetadataStore(settings.store_path)
    items = store.list_advice_runs()

    table = Table(title="Stored QueryPulse Advice Runs")
    table.add_column("Advice ID", style="cyan")
    table.add_column("Workload")
    table.add_column("Solver")
    table.add_column("Indexes", justify="right")
    table.add_column("Baseline Cost", justify="right")
    table.add_column("Optimized Cost", justify="right")
    table.add_column("Created At")

    for item in items:
        table.add_row(
            item.id[:12],
            item.workload_name,
            item.solver,
            str(item.index_count),
            f"{item.baseline_cost:,.1f}",
            f"{item.optimized_cost:,.1f}",
            item.created_at,
        )
    console.print(table)


@app.command()
def verify(
    advice_id: Annotated[
        str,
        typer.Option("--advice-id", "-a", help="Advice run ID (or prefix) to verify."),
    ],
    file: Annotated[
        Path,
        typer.Option("--file", "-f", help="Concrete .sql workload to replay on shadow DB."),
    ],
    shadow_dsn: Annotated[
        str | None,
        typer.Option("--shadow-dsn", help="Writable shadow PostgreSQL DSN."),
    ] = None,
    rounds: Annotated[
        int,
        typer.Option("--rounds", "-r", help="Execution rounds for p95 latency measurement."),
    ] = 3,
    include_shadow_track: Annotated[
        bool,
        typer.Option("--include-gin/--no-include-gin", help="Also build Track B GIN indexes."),
    ] = True,
) -> None:
    """Physically build advised indexes on shadow DB and measure real p95 & buffer drops."""
    if not file.exists():
        console.print(f"[red]Error:[/red] SQL file not found: {file}")
        raise typer.Exit(code=2)

    settings = get_settings()
    store = MetadataStore(settings.store_path)

    try:
        advice = store.get_advice_run(advice_id)
    except KeyError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    recs = list(advice.recommendations)
    if include_shadow_track:
        recs.extend(advice.shadow_candidates)

    if not recs:
        console.print("[yellow]Advice run contains no index recommendations to verify.[/yellow]")
        raise typer.Exit(code=1)

    statements = [sql for sql, _, _ in load_sql_file(file)]
    target_shadow = shadow_dsn or settings.shadow_dsn

    report = verify_advice_on_shadow(
        shadow_dsn=target_shadow,
        advice_run_id=advice.advice_run_id or advice_id,
        recommendations=recs,
        statements=statements,
        rounds=rounds,
    )
    ver_id = store.save_verification_run(report)
    report.verification_id = ver_id

    table = Table(title=f"Physical Shadow Verification ({rounds} rounds)")
    table.add_column("Fingerprint", style="cyan")
    table.add_column("Plan Change")
    table.add_column("p95 (ms)", justify="right")
    table.add_column("p95 Drop", justify="right")
    table.add_column("Buffers", justify="right")
    table.add_column("Buffer Drop", justify="right")

    for d in report.query_deltas:
        table.add_row(
            d.fingerprint[:12],
            f"{d.baseline_root_type} -> {d.verified_root_type}",
            f"{d.baseline_p95_ms:.2f} -> {d.verified_p95_ms:.2f}",
            f"{d.p95_drop_pct:+.1f}%",
            f"{d.baseline_buffers:,} -> {d.verified_buffers:,}",
            f"{d.buffer_drop_pct:+.1f}%",
        )

    console.print(table)
    console.print(
        f"Verification ID: [cyan]{ver_id}[/cyan] | "
        f"Total p95 Drop: [green]{report.p95_drop_pct:+.1f}%[/green] | "
        f"Total Buffer Drop: [green]{report.buffer_drop_pct:+.1f}%[/green] | "
        f"Physical Size: {report.physical_index_bytes / 1024:.1f} KiB"
    )
    if report.failed_ddls:
        console.print("[yellow]Some DDLs failed on shadow:[/yellow]")
        for msg in report.failed_ddls:
            console.print(f"  - {msg}")

@app.command()
def ui(
    host: Annotated[
        str,
        typer.Option("--host", help="Bind address for local Explorer UI."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="Port for local Explorer UI."),
    ] = 8765,
) -> None:
    """Launch the local FastAPI + Interactive Plan-Diff & Pareto Explorer UI."""
    import uvicorn

    from querypulse.server import create_app

    settings = get_settings()
    console.print(
        f"[green]Starting QueryPulse Explorer[/green] at [cyan]http://{host}:{port}[/cyan]"
    )
    uvicorn.run(create_app(settings.store_path), host=host, port=port, log_level="warning")


@app.command()
def benchmark(
    rows: Annotated[
        int,
        typer.Option("--rows", "-r", help="Number of order rows to seed on shadow DB."),
    ] = 25_000,
    budget_mb: Annotated[
        float,
        typer.Option("--budget-mb", "-b", help="Storage budget in MiB for both solvers."),
    ] = 20.0,
    shadow_dsn: Annotated[
        str | None,
        typer.Option("--shadow-dsn", help="Writable shadow PostgreSQL DSN."),
    ] = None,
) -> None:
    """Run an end-to-end PG 18 benchmark (regression diff, solvers, shadow verify)."""
    from querypulse.benchmark import run_pg18_benchmark

    settings = get_settings()
    store = MetadataStore(settings.store_path)
    summary = run_pg18_benchmark(
        shadow_dsn=shadow_dsn or settings.shadow_dsn,
        store=store,
        rows=rows,
        budget_mb=budget_mb,
    )

    table = Table(title=f"QueryPulse PG 18 End-to-End Benchmark ({summary.rows_seeded:,} rows)")
    table.add_column("Metric", style="bold cyan")
    table.add_column("Result")

    table.add_row(
        "Injected Regression Gate",
        f"[red]{summary.regression_verdict}[/red] ({summary.regression_rule}, "
        f"{summary.regression_buffer_ratio:.2f}x buffers)",
    )
    table.add_row(
        "Solver: 0/1 Knapsack",
        f"-{summary.knapsack_cost_drop_pct:.1f}% cost ({summary.knapsack_used_kib:.1f} KiB)",
    )
    table.add_row(
        "Solver: Extend+KMN",
        f"-{summary.extend_cost_drop_pct:.1f}% cost ({summary.extend_used_kib:.1f} KiB, "
        f"{summary.extend_index_count} indexes)",
    )
    table.add_row("Unused Physical Indexes Found", str(summary.unused_indexes_detected))
    table.add_row(
        "Physical Shadow Verification",
        f"[green]-{summary.shadow_p95_drop_pct:.1f}% p95[/green] | "
        f"[green]-{summary.shadow_buffer_drop_pct:.1f}% buffers[/green] | "
        f"{summary.shadow_physical_kib:.1f} KiB physical",
    )
    console.print(table)
    console.print(
        f"Saved to SQLite -> Diff: [cyan]{summary.diff_run_id[:12]}[/cyan] | "
        f"Advice: [cyan]{summary.advice_run_id[:12]}[/cyan] | "
        f"Verify: [cyan]{summary.verification_id[:12]}[/cyan]"
    )