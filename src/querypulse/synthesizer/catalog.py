from __future__ import annotations

from collections.abc import Collection
from typing import Any

import psycopg

from querypulse.db import open_pg_session
from querypulse.synthesizer.models import ColumnStats, ExistingIndex, TableCatalog


def load_database_catalog_from_conn(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    tables: Collection[str] | None = None,
) -> dict[str, TableCatalog]:
    """Read table sizes, pg_stats distributions, and existing physical indexes."""
    table_filter = sorted(set(tables)) if tables else None
    catalog: dict[str, TableCatalog] = {}

    with conn.cursor() as cur:
        # 1. Tables & row/page estimates
        if table_filter is not None:
            cur.execute(
                """
                SELECT n.nspname AS schema_name, c.relname AS table_name,
                       GREATEST(c.reltuples, 0) AS row_estimate, c.relpages AS page_count
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p')
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
                  AND c.relname = ANY(%s);
                """,
                (table_filter,),
            )
        else:
            cur.execute(
                """
                SELECT n.nspname AS schema_name, c.relname AS table_name,
                       GREATEST(c.reltuples, 0) AS row_estimate, c.relpages AS page_count
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p')
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast');
                """
            )

        for row in cur.fetchall():
            tname = str(row["table_name"])
            catalog[tname] = TableCatalog(
                schema_name=str(row["schema_name"]),
                table_name=tname,
                row_estimate=float(str(row["row_estimate"])),
                page_count=int(str(row["page_count"])),
            )

        if not catalog:
            return catalog

        target_names = sorted(catalog.keys())

        # 2. Physical column names & data types from pg_attribute
        cur.execute(
            """
            SELECT c.relname AS table_name, a.attname AS col_name,
                   format_type(a.atttypid, a.atttypmod) AS data_type
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = ANY(%s)
              AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY c.relname, a.attnum;
            """,
            (target_names,),
        )
        for row in cur.fetchall():
            tname = str(row["table_name"])
            cname = str(row["col_name"])
            if tname in catalog:
                catalog[tname].columns[cname] = ColumnStats(
                    name=cname,
                    data_type=str(row["data_type"]),
                )

        # 3. Enrich with pg_stats selectivity, widths, and MCV frequencies
        cur.execute(
            """
            SELECT tablename AS table_name, attname AS col_name,
                   COALESCE(avg_width, 8) AS avg_width,
                   COALESCE(null_frac, 0.0) AS null_frac,
                   COALESCE(n_distinct, 0.0) AS n_distinct,
                   most_common_vals::text::text[] AS mcv_vals,
                   most_common_freqs::float8[] AS mcv_freqs
            FROM pg_stats
            WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
              AND tablename = ANY(%s);
            """,
            (target_names,),
        )
        for row in cur.fetchall():
            tname = str(row["table_name"])
            cname = str(row["col_name"])
            if tname in catalog and cname in catalog[tname].columns:
                col = catalog[tname].columns[cname]
                raw_vals = row["mcv_vals"]
                raw_freqs = row["mcv_freqs"]
                mcv_vals = [str(v) for v in raw_vals] if isinstance(raw_vals, list) else []
                mcv_freqs = [float(f) for f in raw_freqs] if isinstance(raw_freqs, list) else []
                catalog[tname].columns[cname] = ColumnStats(
                    name=col.name,
                    data_type=col.data_type,
                    avg_width=int(str(row["avg_width"])),
                    null_frac=float(str(row["null_frac"])),
                    n_distinct=float(str(row["n_distinct"])),
                    most_common_vals=mcv_vals,
                    most_common_freqs=mcv_freqs,
                )

        # 4. Existing physical indexes (ordered keys, INCLUDE cols, predicates, size)
        cur.execute(
            """
            SELECT ic.oid AS idx_oid,
                   ic.relname AS idx_name,
                   tc.relname AS table_name,
                   ns.nspname AS schema_name,
                   am.amname AS access_method,
                   i.indnkeyatts AS num_keys,
                   i.indisprimary AS is_primary,
                   i.indisunique AS is_unique,
                   pg_get_expr(i.indpred, i.indrelid) AS predicate,
                   pg_get_indexdef(i.indexrelid) AS definition,
                   pg_relation_size(i.indexrelid) AS size_bytes,
                   ARRAY(
                       SELECT a.attname
                       FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
                       LEFT JOIN pg_attribute a
                         ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                       ORDER BY k.ord
                   ) AS all_cols
            FROM pg_index i
            JOIN pg_class ic ON ic.oid = i.indexrelid
            JOIN pg_class tc ON tc.oid = i.indrelid
            JOIN pg_namespace ns ON ns.oid = tc.relnamespace
            JOIN pg_am am ON am.oid = ic.relam
            WHERE tc.relname = ANY(%s)
              AND ns.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
              AND i.indisvalid
              AND i.indisready;
            """,
            (target_names,),
        )
        for row in cur.fetchall():
            tname = str(row["table_name"])
            if tname not in catalog:
                continue
            raw_cols = row["all_cols"]
            cols_list = (
                [str(c) for c in raw_cols if c is not None]
                if isinstance(raw_cols, list)
                else []
            )
            num_keys = int(str(row["num_keys"]))
            catalog[tname].existing_indexes.append(
                ExistingIndex(
                    oid=int(str(row["idx_oid"])),
                    name=str(row["idx_name"]),
                    table_name=tname,
                    schema_name=str(row["schema_name"]),
                    access_method=str(row["access_method"]),
                    key_columns=cols_list[:num_keys],
                    include_columns=cols_list[num_keys:],
                    predicate=str(row["predicate"]) if row["predicate"] is not None else None,
                    is_primary=bool(row["is_primary"]),
                    is_unique=bool(row["is_unique"]),
                    size_bytes=int(str(row["size_bytes"])),
                    definition=str(row["definition"]),
                )
            )

    return catalog


def load_database_catalog(
    dsn: str,
    *,
    tables: Collection[str] | None = None,
    statement_timeout_ms: int = 5000,
    lock_timeout_ms: int = 1000,
) -> dict[str, TableCatalog]:
    """Open a read-only session and fetch catalog metadata for target tables."""
    with open_pg_session(
        dsn,
        read_only=True,
        statement_timeout_ms=statement_timeout_ms,
        lock_timeout_ms=lock_timeout_ms,
    ) as conn:
        catalog = load_database_catalog_from_conn(conn, tables=tables)
        conn.rollback()
    return catalog