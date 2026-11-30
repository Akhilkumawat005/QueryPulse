from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg.rows import dict_row


@dataclass(frozen=True)
class DatabaseCapabilities:
    """Measured runtime capabilities of a target PostgreSQL instance."""

    server_version: str
    major_version: int
    is_read_only: bool
    has_hypopg: bool
    hypopg_version: str | None
    has_pg_stat_statements: bool
    pg_stat_statements_version: str | None
    supports_pg18_telemetry: bool
    hypopg_smoke_ok: bool


@contextmanager
def open_pg_session(
    dsn: str,
    *,
    read_only: bool = True,
    statement_timeout_ms: int = 5000,
    lock_timeout_ms: int = 1000,
    connect_timeout_s: int = 5,
) -> Iterator[psycopg.Connection[dict[str, object]]]:
    """Open a PostgreSQL connection with strict safety guardrails."""
    conn = psycopg.connect(
        dsn,
        row_factory=dict_row,
        autocommit=False,
        connect_timeout=connect_timeout_s,
    )
    try:
        with conn.cursor() as cur:
            if read_only:
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;")
            cur.execute(
                "SELECT set_config('statement_timeout', %s, false);",
                (f"{statement_timeout_ms}ms",),
            )
            cur.execute(
                "SELECT set_config('lock_timeout', %s, false);",
                (f"{lock_timeout_ms}ms",),
            )
        conn.commit()
        yield conn
    finally:
        conn.close()


def probe_database(
    dsn: str,
    *,
    read_only: bool = True,
    statement_timeout_ms: int = 5000,
    lock_timeout_ms: int = 1000,
    connect_timeout_s: int = 5,
) -> DatabaseCapabilities:
    """Inspect server version, read-only guardrail, extensions, and live hypopg hooks."""
    with open_pg_session(
        dsn,
        read_only=read_only,
        statement_timeout_ms=statement_timeout_ms,
        lock_timeout_ms=lock_timeout_ms,
        connect_timeout_s=connect_timeout_s,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SHOW server_version;")
            ver_row = cur.fetchone()
            server_version = str(ver_row["server_version"]) if ver_row else "0"

            cur.execute("SHOW server_version_num;")
            num_row = cur.fetchone()
            major_version = int(str(num_row["server_version_num"])) // 10000 if num_row else 0

            cur.execute("SHOW transaction_read_only;")
            ro_row = cur.fetchone()
            is_read_only = (
                str(ro_row["transaction_read_only"]).lower() == "on" if ro_row else False
            )

            cur.execute(
                "SELECT extname, extversion FROM pg_extension "
                "WHERE extname IN ('hypopg', 'pg_stat_statements');"
            )
            exts = {str(r["extname"]): str(r["extversion"]) for r in cur.fetchall()}

            hypopg_smoke_ok = False
            if "hypopg" in exts:
                cur.execute("SELECT hypopg_reset();")
                hypopg_smoke_ok = True

        conn.rollback()

    return DatabaseCapabilities(
        server_version=server_version,
        major_version=major_version,
        is_read_only=is_read_only,
        has_hypopg="hypopg" in exts,
        hypopg_version=exts.get("hypopg"),
        has_pg_stat_statements="pg_stat_statements" in exts,
        pg_stat_statements_version=exts.get("pg_stat_statements"),
        supports_pg18_telemetry=major_version >= 18,
        hypopg_smoke_ok=hypopg_smoke_ok,
    )