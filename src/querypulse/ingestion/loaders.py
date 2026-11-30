from __future__ import annotations

import csv
import re
from collections.abc import Sequence
from pathlib import Path

from pglast.parser import ParseError

from querypulse.db import open_pg_session
from querypulse.ingestion.ast_analyzer import analyze_sql, split_sql_statements
from querypulse.ingestion.models import AnalyzedQuery, ColumnPredicate, TableWriteProfile

FREQ_COMMENT_RE = re.compile(r"--\s*freq\s*:\s*(\d+)", re.IGNORECASE)
LOG_DURATION_RE = re.compile(
    r"duration:\s*([0-9.]+)\s*ms\s+(?:statement|execute[^:]*):\s*(.+)",
    re.DOTALL | re.IGNORECASE,
)


def load_sql_file(path: Path) -> list[tuple[str, int, float]]:
    """Read a .sql workload file, respecting optional `-- freq: N` hints per statement."""
    text = path.read_text(encoding="utf-8-sig").lstrip("\ufeff")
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

        # Check both preceding comment block (stripped by pg_split) and inline comments
        matches = FREQ_COMMENT_RE.findall(f"{leading_gap}\n{stmt}")
        freq = int(matches[-1]) if matches else 1
        entries.append((stmt, max(1, freq), 0.0))

    return entries


def load_pg_csv_log(path: Path) -> list[tuple[str, int, float]]:
    """Extract executed SQL statements and durations from a standard PostgreSQL CSV log."""
    entries: list[tuple[str, int, float]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        for row in reader:
            # Standard PG csvlog places message text at column index 13
            if len(row) <= 13:
                continue
            message = row[13]
            match = LOG_DURATION_RE.search(message)
            if not match:
                continue
            duration_ms = float(match.group(1))
            sql = match.group(2).strip()
            if sql:
                entries.append((sql, 1, duration_ms))
    return entries


def load_pg_stat_statements(
    dsn: str,
    *,
    min_calls: int = 1,
    limit: int = 200,
    statement_timeout_ms: int = 5000,
    lock_timeout_ms: int = 1000,
) -> list[tuple[str, int, float]]:
    """Read normalized query frequencies and latencies from pg_stat_statements (read-only)."""
    sql = """
        SELECT query, calls, mean_exec_time
        FROM pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND calls >= %s
          AND query NOT ILIKE '%%pg_stat_statements%%'
          AND query NOT ILIKE '%%hypopg%%'
          AND query NOT ILIKE 'EXPLAIN%%'
          AND query NOT ILIKE 'SET %%'
          AND query NOT ILIKE 'SHOW %%'
        ORDER BY total_exec_time DESC
        LIMIT %s;
    """
    entries: list[tuple[str, int, float]] = []
    with open_pg_session(
        dsn,
        read_only=True,
        statement_timeout_ms=statement_timeout_ms,
        lock_timeout_ms=lock_timeout_ms,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (min_calls, limit))
            for row in cur.fetchall():
                query_text = str(row["query"]).strip()
                calls = int(str(row["calls"]))
                mean_ms = float(str(row["mean_exec_time"]))
                if query_text:
                    entries.append((query_text, max(1, calls), max(0.0, mean_ms)))
        conn.rollback()
    return entries


def build_write_profiles(queries: Sequence[AnalyzedQuery]) -> dict[str, TableWriteProfile]:
    """Derive per-table INSERT/DELETE/UPDATE churn and mutated columns for HOT modeling."""
    profiles: dict[str, TableWriteProfile] = {}

    for query in queries:
        if query.stmt_type == "INSERT":
            for tbl in query.tables:
                prof = profiles.setdefault(tbl, TableWriteProfile(table=tbl))
                prof.insert_count += query.exec_count
        elif query.stmt_type == "DELETE":
            for tbl in query.tables:
                prof = profiles.setdefault(tbl, TableWriteProfile(table=tbl))
                prof.delete_count += query.exec_count
        elif query.stmt_type == "UPDATE":
            for tbl, cols in query.updated_columns.items():
                prof = profiles.setdefault(tbl, TableWriteProfile(table=tbl))
                prof.update_count += query.exec_count
                for col in cols:
                    prof.updated_columns[col] = prof.updated_columns.get(col, 0) + query.exec_count

    return profiles


def aggregate_workload(
    raw_entries: Sequence[tuple[str, int, float]],
) -> tuple[list[AnalyzedQuery], dict[str, TableWriteProfile], int]:
    """Analyze, deduplicate by fingerprint, and build write profiles.

    Returns (deduplicated_queries, write_profiles, skipped_parse_errors).
    """
    grouped: dict[str, AnalyzedQuery] = {}
    skipped = 0

    for raw_sql, calls, mean_ms in raw_entries:
        try:
            analyzed = analyze_sql(raw_sql, exec_count=calls, mean_exec_ms=mean_ms)
        except (ParseError, ValueError):
            skipped += 1
            continue

        existing = grouped.get(analyzed.fingerprint)
        if existing is None:
            grouped[analyzed.fingerprint] = analyzed
            continue

        total_calls = existing.exec_count + analyzed.exec_count
        weighted_ms = (
            existing.mean_exec_ms * existing.exec_count
            + analyzed.mean_exec_ms * analyzed.exec_count
        ) / total_calls

        merged_tables = sorted(set(existing.tables) | set(analyzed.tables))

        seen_preds = {p.dedup_key() for p in existing.predicates}
        merged_preds: list[ColumnPredicate] = list(existing.predicates)
        for pred in analyzed.predicates:
            key = pred.dedup_key()
            if key not in seen_preds:
                seen_preds.add(key)
                merged_preds.append(pred)

        merged_proj = {k: set(v) for k, v in existing.projections.items()}
        for tbl, cols in analyzed.projections.items():
            merged_proj.setdefault(tbl, set()).update(cols)

        merged_upd = {k: set(v) for k, v in existing.updated_columns.items()}
        for tbl, cols in analyzed.updated_columns.items():
            merged_upd.setdefault(tbl, set()).update(cols)

        grouped[analyzed.fingerprint] = AnalyzedQuery(
            fingerprint=existing.fingerprint,
            normalized_sql=existing.normalized_sql,
            stmt_type=existing.stmt_type,
            tables=merged_tables,
            predicates=merged_preds,
            projections={k: sorted(v) for k, v in sorted(merged_proj.items())},
            updated_columns={k: sorted(v) for k, v in sorted(merged_upd.items())},
            exec_count=total_calls,
            mean_exec_ms=weighted_ms,
        )

    queries = sorted(grouped.values(), key=lambda q: (-q.exec_count, q.fingerprint))
    profiles = build_write_profiles(queries)
    return queries, profiles, skipped