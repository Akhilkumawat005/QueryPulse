from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Literal

from querypulse.ingestion.models import AnalyzedQuery, ColumnPredicate, PredicateKind
from querypulse.synthesizer.models import (
    EvalTrack,
    ExistingIndex,
    IndexCandidate,
    TableCatalog,
)

IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
MAX_INCLUDE_COLS = 3
MAX_INCLUDE_WIDTH_BYTES = 128


def _quote_ident(name: str) -> str:
    """Safely format a PostgreSQL identifier without string-injection risk."""
    if IDENT_RE.match(name):
        return name
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def _normalize_where(predicate: str | None) -> str | None:
    if not predicate:
        return None
    cleaned = re.sub(r"\s+", " ", predicate).strip().strip("()")
    return cleaned.lower()


def _build_ddls(
    *,
    schema_name: str,
    table_name: str,
    access_method: Literal["btree", "gin"],
    key_columns: list[str],
    include_columns: list[str],
    operator_class: str | None,
    where_clause: str | None,
) -> tuple[str, str, str]:
    """Construct canonical (candidate_id, hypopg_ddl, concurrent_ddl)."""
    sig = "|".join(
        [
            schema_name,
            table_name,
            access_method,
            ",".join(key_columns),
            ",".join(include_columns),
            operator_class or "",
            where_clause or "",
        ]
    )
    cand_id = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]

    tbl_ref = (
        f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
        if schema_name and schema_name != "public"
        else _quote_ident(table_name)
    )
    if operator_class:
        key_sql = ", ".join(f"{_quote_ident(c)} {operator_class}" for c in key_columns)
    else:
        key_sql = ", ".join(_quote_ident(c) for c in key_columns)

    using_clause = f" USING {access_method}" if access_method != "btree" else ""
    include_sql = (
        f" INCLUDE ({', '.join(_quote_ident(c) for c in include_columns)})"
        if include_columns
        else ""
    )
    where_sql = f" WHERE {where_clause}" if where_clause else ""

    hypopg_ddl = f"CREATE INDEX ON {tbl_ref}{using_clause} ({key_sql}){include_sql}{where_sql}"

    idx_prefix = f"idx_qp_{table_name}_{'_'.join(key_columns[:3])}_{cand_id[:6]}"
    idx_name = _quote_ident(idx_prefix[:63])
    concurrent_ddl = (
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {idx_name} "
        f"ON {tbl_ref}{using_clause} ({key_sql}){include_sql}{where_sql};"
    )
    return cand_id, hypopg_ddl, concurrent_ddl


def _is_covered_by_existing(
    candidate: IndexCandidate,
    existing_indexes: Sequence[ExistingIndex],
) -> bool:
    """Return True if an existing physical index already satisfies this candidate."""
    cand_where = _normalize_where(candidate.where_clause)
    cand_inc = set(candidate.include_columns)

    for idx in existing_indexes:
        if idx.access_method != candidate.access_method:
            continue
        idx_where = _normalize_where(idx.predicate)
        if idx_where != cand_where:
            continue

        if candidate.access_method == "gin":
            if idx.key_columns == candidate.key_columns:
                return True
            continue

        # B-Tree leftmost-prefix check
        k = len(candidate.key_columns)
        if len(idx.key_columns) >= k and idx.key_columns[:k] == candidate.key_columns:
            covered_cols = set(idx.key_columns) | set(idx.include_columns)
            if cand_inc.issubset(covered_cols):
                return True
    return False


def _order_by_selectivity(columns: Sequence[str], table_cat: TableCatalog) -> list[str]:
    """Order equality columns from highest estimated cardinality to lowest."""
    unique_cols = list(dict.fromkeys(columns))
    return sorted(
        unique_cols,
        key=lambda c: (
            -table_cat.columns[c].estimated_cardinality(table_cat.row_estimate)
            if c in table_cat.columns
            else 0.0,
            c,
        ),
    )


def _valid_col(col: str, table_cat: TableCatalog) -> bool:
    return col in table_cat.columns


def synthesize_candidates(
    queries: Sequence[AnalyzedQuery],
    catalog: dict[str, TableCatalog],
    *,
    max_key_cols: int = 4,
    max_per_table: int = 20,
    partial_max_freq: float = 0.15,
) -> list[IndexCandidate]:
    """Synthesize deduplicated, catalog-verified index candidates across a workload."""
    pool: dict[str, IndexCandidate] = {}

    def register(
        *,
        table_cat: TableCatalog,
        access_method: Literal["btree", "gin"],
        key_columns: list[str],
        include_columns: list[str] | None = None,
        operator_class: str | None = None,
        where_clause: str | None = None,
        fingerprint: str,
        weight: int,
        rationale: str,
    ) -> None:
        if not key_columns:
            return
        if not all(_valid_col(c, table_cat) for c in key_columns):
            return
        inc = [
            c
            for c in (include_columns or [])
            if _valid_col(c, table_cat) and c not in key_columns
        ]
        cand_id, hypopg_ddl, concurrent_ddl = _build_ddls(
            schema_name=table_cat.schema_name,
            table_name=table_cat.table_name,
            access_method=access_method,
            key_columns=key_columns,
            include_columns=inc,
            operator_class=operator_class,
            where_clause=where_clause,
        )
        eval_track: EvalTrack = "shadow_physical" if access_method == "gin" else "hypopg"
        candidate = IndexCandidate(
            candidate_id=cand_id,
            schema_name=table_cat.schema_name,
            table_name=table_cat.table_name,
            access_method=access_method,
            key_columns=key_columns,
            include_columns=inc,
            operator_class=operator_class,
            where_clause=where_clause,
            eval_track=eval_track,
            hypopg_ddl=hypopg_ddl,
            concurrent_ddl=concurrent_ddl,
            supporting_fingerprints=[fingerprint],
            workload_weight=weight,
            rationale=rationale,
        )
        if _is_covered_by_existing(candidate, table_cat.existing_indexes):
            return

        existing = pool.get(cand_id)
        if existing is None:
            pool[cand_id] = candidate
        else:
            if fingerprint not in existing.supporting_fingerprints:
                existing.supporting_fingerprints.append(fingerprint)
            existing.workload_weight += weight

    for query in queries:
        # Group predicates per valid catalog table
        by_table: dict[str, list[ColumnPredicate]] = {}
        for pred in query.predicates:
            if (
                pred.table
                and pred.table in catalog
                and _valid_col(pred.column, catalog[pred.table])
            ):
                by_table.setdefault(pred.table, []).append(pred)

        for tname, preds in by_table.items():
            tcat = catalog[tname]
            weight = max(1, query.exec_count)

            eq_preds = [
                p for p in preds if p.kind in {PredicateKind.EQUALITY, PredicateKind.JOIN}
            ]
            range_preds = [p for p in preds if p.kind == PredicateKind.RANGE]
            sort_preds = [
                p for p in preds if p.kind in {PredicateKind.SORT, PredicateKind.GROUP}
            ]
            gin_preds = [p for p in preds if p.kind == PredicateKind.GIN]

            eq_cols = _order_by_selectivity([p.column for p in eq_preds], tcat)
            range_cols = list(
                dict.fromkeys(p.column for p in range_preds if p.column not in eq_cols)
            )
            sort_cols = list(
                dict.fromkeys(
                    p.column
                    for p in sort_preds
                    if p.column not in eq_cols and p.column not in range_cols
                )
            )
            trailing_cols = range_cols + sort_cols

            # 1. Single-column B-Tree candidates for equality, join, and range predicates
            for col in eq_cols:
                register(
                    table_cat=tcat,
                    access_method="btree",
                    key_columns=[col],
                    fingerprint=query.fingerprint,
                    weight=weight,
                    rationale=f"Single-column equality/join B-Tree on {tname}.{col}",
                )
            for col in range_cols:
                register(
                    table_cat=tcat,
                    access_method="btree",
                    key_columns=[col],
                    fingerprint=query.fingerprint,
                    weight=weight,
                    rationale=f"Single-column range B-Tree on {tname}.{col}",
                )

            # 2. Composite B-Tree (equality prefix ordered by selectivity + optional range/sort)
            primary_composite: list[str] = []
            if len(eq_cols) >= 2:
                primary_composite = eq_cols[:max_key_cols]
                register(
                    table_cat=tcat,
                    access_method="btree",
                    key_columns=primary_composite,
                    fingerprint=query.fingerprint,
                    weight=weight,
                    rationale=(
                        f"Composite equality B-Tree on {tname}({', '.join(primary_composite)})"
                    ),
                )

            if eq_cols and trailing_cols:
                comp_keys = (eq_cols[: max_key_cols - 1] + [trailing_cols[0]])[:max_key_cols]
                primary_composite = comp_keys
                register(
                    table_cat=tcat,
                    access_method="btree",
                    key_columns=comp_keys,
                    fingerprint=query.fingerprint,
                    weight=weight,
                    rationale=(
                        f"Equality-before-range/sort B-Tree on {tname}({', '.join(comp_keys)})"
                    ),
                )

            # 3. Covering INCLUDE B-Tree to unlock Index Only Scan
            base_keys = primary_composite or (eq_cols[:1] if eq_cols else range_cols[:1])
            proj_cols = [
                c
                for c in query.projections.get(tname, [])
                if _valid_col(c, tcat) and c not in base_keys
            ]
            if base_keys and 0 < len(proj_cols) <= MAX_INCLUDE_COLS:
                total_width = sum(tcat.columns[c].avg_width for c in proj_cols)
                if total_width <= MAX_INCLUDE_WIDTH_BYTES:
                    register(
                        table_cat=tcat,
                        access_method="btree",
                        key_columns=base_keys,
                        include_columns=proj_cols,
                        fingerprint=query.fingerprint,
                        weight=weight,
                        rationale=(
                            f"Covering Index-Only Scan B-Tree on {tname}({', '.join(base_keys)}) "
                            f"INCLUDE ({', '.join(proj_cols)})"
                        ),
                    )

            # 4. Selective Partial B-Tree indexes (WHERE col = literal, freq < partial_max_freq)
            for p in eq_preds:
                if p.kind != PredicateKind.EQUALITY or p.literal_hint is None:
                    continue
                col_stat = tcat.columns[p.column]
                freq = col_stat.mcv_frequency(p.literal_hint)
                if freq is None or freq >= partial_max_freq:
                    continue
                other_keys = [c for c in eq_cols if c != p.column]
                if not other_keys and trailing_cols:
                    other_keys = [trailing_cols[0]]
                partial_keys = other_keys[:max_key_cols] if other_keys else [p.column]
                where_expr = f"{_quote_ident(p.column)} = {p.literal_hint}"
                register(
                    table_cat=tcat,
                    access_method="btree",
                    key_columns=partial_keys,
                    fingerprint=query.fingerprint,
                    weight=weight,
                    where_clause=where_expr,
                    rationale=(
                        f"Selective partial index ({freq * 100:.1f}% est. rows) "
                        f"on {tname}({', '.join(partial_keys)}) WHERE {where_expr}"
                    ),
                )

            # 5. GIN candidates (Track B: shadow_physical)
            for gp in gin_preds:
                col_type = tcat.columns[gp.column].data_type.lower()
                op_class = (
                    "jsonb_path_ops"
                    if (col_type == "jsonb" and gp.operator == "@>")
                    else None
                )
                register(
                    table_cat=tcat,
                    access_method="gin",
                    key_columns=[gp.column],
                    operator_class=op_class,
                    fingerprint=query.fingerprint,
                    weight=weight,
                    rationale=f"GIN index for '{gp.operator}' operator on {tname}.{gp.column}",
                )

    # Enforce per-table cap keeping highest-weighted candidates deterministically
    by_tbl_cands: dict[str, list[IndexCandidate]] = {}
    for cand in pool.values():
        by_tbl_cands.setdefault(cand.table_name, []).append(cand)

    final_candidates: list[IndexCandidate] = []
    for tname in sorted(by_tbl_cands):
        ranked = sorted(
            by_tbl_cands[tname],
            key=lambda c: (-c.workload_weight, len(c.key_columns), c.candidate_id),
        )
        final_candidates.extend(ranked[:max_per_table])

    return final_candidates