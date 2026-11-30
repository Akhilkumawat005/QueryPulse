from __future__ import annotations

import re
from typing import Any

from pglast import ast, parse_sql
from pglast.parser import fingerprint as pg_fingerprint
from pglast.parser import split as pg_split
from pglast.stream import RawStream

from querypulse.ingestion.models import (
    AnalyzedQuery,
    ColumnPredicate,
    PredicateKind,
    StatementType,
)

EQUALITY_OPS = {"=", "IS"}
RANGE_OPS = {"<", "<=", ">", ">="}
GIN_OPS = {"@>", "<@", "?", "?&", "?|", "&&", "@@"}
FLIPPED_OP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "=": "="}
SAFE_ENUM_RE = re.compile(r"^[a-zA-Z0-9_-]{1,24}$")


def split_sql_statements(sql_blob: str) -> list[str]:
    """Split a multi-statement SQL script using PostgreSQL's real parser."""
    cleaned = sql_blob.lstrip("\ufeff").strip()
    if not cleaned:
        return []
    stmts = pg_split(cleaned)
    return [s.strip() for s in stmts if s.strip()]


def _unwrap_cast(node: Any) -> Any:
    """Strip TypeCast wrappers (e.g., 'pending'::text or col::date)."""
    while isinstance(node, ast.TypeCast):
        node = node.arg
    return node


def _extract_col_ref(node: Any) -> tuple[str | None, str] | None:
    """Extract (qualifier_or_None, column_name) from an ast.ColumnRef."""
    node = _unwrap_cast(node)
    if not isinstance(node, ast.ColumnRef) or not node.fields:
        return None
    parts: list[str] = []
    for field in node.fields:
        if isinstance(field, ast.A_Star):
            return None
        sval = getattr(field, "sval", None)
        if isinstance(sval, str):
            parts.append(sval)
    if not parts:
        return None
    if len(parts) == 1:
        return (None, parts[0])
    return (parts[-2], parts[-1])


def _extract_safe_literal_hint(node: Any) -> str | None:
    """Return a non-PII enum/bool/small-int hint for partial-index synthesis, else None."""
    node = _unwrap_cast(node)
    if not isinstance(node, ast.A_Const) or getattr(node, "isnull", False):
        return None
    val = getattr(node, "val", None)
    if isinstance(val, ast.Boolean) and val.boolval is not None:
        return "true" if val.boolval else "false"
    if isinstance(val, ast.Integer) and val.ival is not None:
        ival = int(val.ival)
        return str(ival) if -10_000 <= ival <= 10_000 else None
    if isinstance(val, ast.String) and val.sval is not None:
        sval = str(val.sval)
        if SAFE_ENUM_RE.match(sval) and not sval.isdigit():
            return f"'{sval}'"
    return None


def _is_constant_or_param(node: Any) -> bool:
    """Return True if expression is a constant, bind param, array literal, or tuple of constants."""
    node = _unwrap_cast(node)
    if isinstance(node, (ast.A_Const, ast.ParamRef)):
        return True
    if isinstance(node, ast.A_ArrayExpr):
        elems = getattr(node, "elements", None)
        return (
            isinstance(elems, (tuple, list))
            and bool(elems)
            and all(_is_constant_or_param(item) for item in elems)
        )
    if isinstance(node, (tuple, list)):
        return bool(node) and all(_is_constant_or_param(item) for item in node)
    return False


def _stmt_type_of(stmt: Any) -> StatementType:
    name = type(stmt).__name__
    mapping: dict[str, StatementType] = {
        "SelectStmt": "SELECT",
        "InsertStmt": "INSERT",
        "UpdateStmt": "UPDATE",
        "DeleteStmt": "DELETE",
    }
    return mapping.get(name, "OTHER")


def _scrub_node(node: Any, counter: list[int], *, inside_sort_or_group: bool = False) -> Any:
    """Replace A_Const literals with $1, $2... ParamRefs in-place to eliminate PII."""
    if isinstance(node, ast.A_Const):
        if getattr(node, "isnull", False):
            return node
        # Keep positional ordinals like ORDER BY 1 / GROUP BY 2 intact
        if inside_sort_or_group and isinstance(getattr(node, "val", None), ast.Integer):
            return node
        counter[0] += 1
        return ast.ParamRef(number=counter[0])

    if isinstance(node, tuple):
        return tuple(
            _scrub_node(item, counter, inside_sort_or_group=inside_sort_or_group)
            for item in node
        )

    if isinstance(node, ast.Node):
        is_ord_ctx = inside_sort_or_group or isinstance(node, ast.SortBy)
        for attr in node:
            val = getattr(node, attr)
            if val is None or isinstance(val, (str, int, float, bool)):
                continue
            child_ctx = is_ord_ctx or attr == "groupClause"
            new_val = _scrub_node(val, counter, inside_sort_or_group=child_ctx)
            if new_val is not val:
                setattr(node, attr, new_val)
    return node


def _scrub_sql_tree(tree: tuple[Any, ...]) -> str:
    counter = [0]
    for raw_stmt in tree:
        _scrub_node(raw_stmt, counter)
    return str(RawStream()(tree)).strip()


class _ScopedExtractor:
    """Scoped recursive extractor for physical tables, predicates, projections, and writes."""

    def __init__(self) -> None:
        self.tables: set[str] = set()
        self.predicates: list[ColumnPredicate] = []
        self.projections: dict[str, set[str]] = {}
        self.updated_columns: dict[str, set[str]] = {}

    def walk_stmt(self, stmt: Any, cte_names: frozenset[str] = frozenset()) -> None:
        if stmt is None:
            return
        local_ctes = set(cte_names)
        with_clause = getattr(stmt, "withClause", None)
        if isinstance(with_clause, ast.WithClause) and with_clause.ctes:
            for cte in with_clause.ctes:
                if isinstance(cte, ast.CommonTableExpr) and cte.ctename:
                    local_ctes.add(str(cte.ctename))
                    self.walk_stmt(cte.ctequery, frozenset(local_ctes))

        scoped_ctes = frozenset(local_ctes)
        if isinstance(stmt, ast.SelectStmt):
            self._walk_select(stmt, scoped_ctes)
        elif isinstance(stmt, ast.UpdateStmt):
            self._walk_update(stmt, scoped_ctes)
        elif isinstance(stmt, ast.InsertStmt):
            self._walk_insert(stmt, scoped_ctes)
        elif isinstance(stmt, ast.DeleteStmt):
            self._walk_delete(stmt, scoped_ctes)

    def _collect_from_item(
        self,
        item: Any,
        alias_map: dict[str, str],
        cte_names: frozenset[str],
    ) -> list[Any]:
        """Collect RangeVars into alias_map and return any JOIN ON quals to inspect."""
        quals: list[Any] = []
        if isinstance(item, ast.RangeVar):
            rel = str(item.relname)
            alias = str(item.alias.aliasname) if item.alias and item.alias.aliasname else rel
            if rel not in cte_names:
                self.tables.add(rel)
                alias_map[alias] = rel
                alias_map.setdefault(rel, rel)
        elif isinstance(item, ast.JoinExpr):
            quals.extend(self._collect_from_item(item.larg, alias_map, cte_names))
            quals.extend(self._collect_from_item(item.rarg, alias_map, cte_names))
            if item.quals is not None:
                quals.append(item.quals)
        elif isinstance(item, ast.RangeSubselect) and item.subquery is not None:
            self.walk_stmt(item.subquery, cte_names)
        return quals

    def _resolve_table(self, qualifier: str | None, alias_map: dict[str, str]) -> str | None:
        if qualifier is not None:
            return alias_map.get(qualifier)
        unique_tables = set(alias_map.values())
        if len(unique_tables) == 1:
            return next(iter(unique_tables))
        return None

    def _walk_select(self, stmt: ast.SelectStmt, cte_names: frozenset[str]) -> None:
        # Handle UNION / INTERSECT / EXCEPT branches
        if stmt.larg is not None or stmt.rarg is not None:
            if stmt.larg is not None:
                self._walk_select(stmt.larg, cte_names)
            if stmt.rarg is not None:
                self._walk_select(stmt.rarg, cte_names)
            return

        alias_map: dict[str, str] = {}
        join_quals: list[Any] = []
        for from_item in stmt.fromClause or ():
            join_quals.extend(self._collect_from_item(from_item, alias_map, cte_names))

        for qual in join_quals:
            self._walk_expr(qual, alias_map, cte_names, in_join=True)

        if stmt.whereClause is not None:
            self._walk_expr(stmt.whereClause, alias_map, cte_names, in_join=False)

        for target in stmt.targetList or ():
            if isinstance(target, ast.ResTarget):
                col_ref = _extract_col_ref(target.val)
                if col_ref is not None:
                    tbl = self._resolve_table(col_ref[0], alias_map)
                    if tbl is not None:
                        self.projections.setdefault(tbl, set()).add(col_ref[1])
                else:
                    self._walk_sublinks(target.val, cte_names)

        for grp in stmt.groupClause or ():
            col_ref = _extract_col_ref(grp)
            if col_ref is not None:
                tbl = self._resolve_table(col_ref[0], alias_map)
                self.predicates.append(
                    ColumnPredicate(
                        table=tbl, column=col_ref[1], kind=PredicateKind.GROUP, operator="GROUP"
                    )
                )

        for sort in stmt.sortClause or ():
            if isinstance(sort, ast.SortBy):
                col_ref = _extract_col_ref(sort.node)
                if col_ref is not None:
                    tbl = self._resolve_table(col_ref[0], alias_map)
                    self.predicates.append(
                        ColumnPredicate(
                            table=tbl, column=col_ref[1], kind=PredicateKind.SORT, operator="ORDER"
                        )
                    )

    def _walk_update(self, stmt: ast.UpdateStmt, cte_names: frozenset[str]) -> None:
        alias_map: dict[str, str] = {}
        target_table: str | None = None
        if isinstance(stmt.relation, ast.RangeVar):
            target_table = str(stmt.relation.relname)
            self._collect_from_item(stmt.relation, alias_map, cte_names)

        for from_item in stmt.fromClause or ():
            self._collect_from_item(from_item, alias_map, cte_names)

        if target_table is not None:
            for target in stmt.targetList or ():
                if isinstance(target, ast.ResTarget) and target.name:
                    self.updated_columns.setdefault(target_table, set()).add(str(target.name))

        if stmt.whereClause is not None:
            self._walk_expr(stmt.whereClause, alias_map, cte_names, in_join=False)

    def _walk_insert(self, stmt: ast.InsertStmt, cte_names: frozenset[str]) -> None:
        if isinstance(stmt.relation, ast.RangeVar):
            rel = str(stmt.relation.relname)
            if rel not in cte_names:
                self.tables.add(rel)
        if stmt.selectStmt is not None:
            self.walk_stmt(stmt.selectStmt, cte_names)

    def _walk_delete(self, stmt: ast.DeleteStmt, cte_names: frozenset[str]) -> None:
        alias_map: dict[str, str] = {}
        if isinstance(stmt.relation, ast.RangeVar):
            self._collect_from_item(stmt.relation, alias_map, cte_names)
        for using_item in stmt.usingClause or ():
            self._collect_from_item(using_item, alias_map, cte_names)
        if stmt.whereClause is not None:
            self._walk_expr(stmt.whereClause, alias_map, cte_names, in_join=False)

    def _walk_sublinks(self, node: Any, cte_names: frozenset[str]) -> None:
        if isinstance(node, ast.SubLink) and node.subselect is not None:
            self.walk_stmt(node.subselect, cte_names)
        elif isinstance(node, tuple):
            for item in node:
                self._walk_sublinks(item, cte_names)
        elif isinstance(node, ast.Node):
            for attr in node:
                val = getattr(node, attr)
                if isinstance(val, (ast.Node, tuple)):
                    self._walk_sublinks(val, cte_names)

    def _walk_expr(
        self,
        node: Any,
        alias_map: dict[str, str],
        cte_names: frozenset[str],
        *,
        in_join: bool,
    ) -> None:
        if node is None:
            return
        if isinstance(node, ast.BoolExpr):
            for arg in node.args or ():
                self._walk_expr(arg, alias_map, cte_names, in_join=in_join)
            return
        if isinstance(node, ast.SubLink):
            if node.testexpr is not None:
                col_ref = _extract_col_ref(node.testexpr)
                if col_ref is not None:
                    tbl = self._resolve_table(col_ref[0], alias_map)
                    self.predicates.append(
                        ColumnPredicate(
                            table=tbl,
                            column=col_ref[1],
                            kind=PredicateKind.EQUALITY,
                            operator="IN",
                        )
                    )
            if node.subselect is not None:
                self.walk_stmt(node.subselect, cte_names)
            return
        if isinstance(node, ast.NullTest):
            col_ref = _extract_col_ref(node.arg)
            if col_ref is not None:
                nt_name = getattr(node.nulltesttype, "name", "IS_NULL")
                tbl = self._resolve_table(col_ref[0], alias_map)
                self.predicates.append(
                    ColumnPredicate(
                        table=tbl,
                        column=col_ref[1],
                        kind=PredicateKind.NULL_TEST,
                        operator=str(nt_name),
                    )
                )
            return
        if isinstance(node, ast.A_Expr):
            self._handle_a_expr(node, alias_map, in_join=in_join)
            return
        if isinstance(node, ast.FuncCall):
            for arg in node.args or ():
                self._walk_expr(arg, alias_map, cte_names, in_join=in_join)

    def _handle_a_expr(
        self,
        node: ast.A_Expr,
        alias_map: dict[str, str],
        *,
        in_join: bool,
    ) -> None:
        kind_name = str(getattr(node.kind, "name", ""))
        op = "".join(
            str(n.sval) for n in (node.name or ()) if isinstance(n, ast.String)
        )
        left_col = _extract_col_ref(node.lexpr)
        right_col = _extract_col_ref(node.rexpr)

        # Case 1: Join predicate (col_a = col_b)
        if left_col is not None and right_col is not None:
            pred_kind = PredicateKind.JOIN if op == "=" else PredicateKind.RANGE
            for qual, col in (left_col, right_col):
                self.predicates.append(
                    ColumnPredicate(
                        table=self._resolve_table(qual, alias_map),
                        column=col,
                        kind=pred_kind,
                        operator=op or "=",
                    )
                )
            return

        # Case 2: BETWEEN / NOT BETWEEN
        if kind_name in {"AEXPR_BETWEEN", "AEXPR_BETWEEN_SYM"} and left_col is not None:
            self.predicates.append(
                ColumnPredicate(
                    table=self._resolve_table(left_col[0], alias_map),
                    column=left_col[1],
                    kind=PredicateKind.RANGE,
                    operator="BETWEEN",
                )
            )
            return

        # Case 3: IN (...)
        if kind_name == "AEXPR_IN" and left_col is not None and op == "=":
            self.predicates.append(
                ColumnPredicate(
                    table=self._resolve_table(left_col[0], alias_map),
                    column=left_col[1],
                    kind=PredicateKind.EQUALITY,
                    operator="IN",
                )
            )
            return

        # Case 4: Standard column <op> const/param (or flipped const/param <op> column)
        target_col: tuple[str | None, str] | None = None
        other_expr: Any = None
        eff_op = op

        if left_col is not None and _is_constant_or_param(node.rexpr):
            target_col = left_col
            other_expr = node.rexpr
        elif right_col is not None and _is_constant_or_param(node.lexpr):
            target_col = right_col
            other_expr = node.lexpr
            eff_op = FLIPPED_OP.get(op, op)

        if target_col is None:
            return

        tbl = self._resolve_table(target_col[0], alias_map)
        if eff_op in GIN_OPS:
            self.predicates.append(
                ColumnPredicate(
                    table=tbl, column=target_col[1], kind=PredicateKind.GIN, operator=eff_op
                )
            )
        elif eff_op in EQUALITY_OPS:
            hint = _extract_safe_literal_hint(other_expr)
            self.predicates.append(
                ColumnPredicate(
                    table=tbl,
                    column=target_col[1],
                    kind=PredicateKind.JOIN if in_join else PredicateKind.EQUALITY,
                    operator="=",
                    literal_hint=hint,
                )
            )
        elif eff_op in RANGE_OPS:
            self.predicates.append(
                ColumnPredicate(
                    table=tbl, column=target_col[1], kind=PredicateKind.RANGE, operator=eff_op
                )
            )


def analyze_sql(
    raw_sql: str,
    *,
    exec_count: int = 1,
    mean_exec_ms: float = 0.0,
) -> AnalyzedQuery:
    """Parse, fingerprint, scrub PII literals, and extract AST metadata for one SQL statement."""
    cleaned = raw_sql.lstrip("\ufeff").strip()
    tree = parse_sql(cleaned)
    if not tree:
        raise ValueError("Empty SQL statement cannot be analyzed.")

    stmt = tree[0].stmt
    stmt_type = _stmt_type_of(stmt)
    fp = str(pg_fingerprint(cleaned))

    extractor = _ScopedExtractor()
    extractor.walk_stmt(stmt)

    # Deduplicate predicates deterministically
    seen: set[tuple[str | None, str, PredicateKind, str, str | None]] = set()
    unique_preds: list[ColumnPredicate] = []
    for pred in extractor.predicates:
        key = pred.dedup_key()
        if key not in seen:
            seen.add(key)
            unique_preds.append(pred)

    normalized_sql = _scrub_sql_tree(tree)

    return AnalyzedQuery(
        fingerprint=fp,
        normalized_sql=normalized_sql,
        stmt_type=stmt_type,
        tables=sorted(extractor.tables),
        predicates=unique_preds,
        projections={k: sorted(v) for k, v in sorted(extractor.projections.items())},
        updated_columns={k: sorted(v) for k, v in sorted(extractor.updated_columns.items())},
        exec_count=max(1, exec_count),
        mean_exec_ms=max(0.0, mean_exec_ms),
    )