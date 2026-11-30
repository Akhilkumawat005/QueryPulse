from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

StatementType = Literal["SELECT", "INSERT", "UPDATE", "DELETE", "OTHER"]
SourceType = Literal["pg_stat", "log", "sql_file"]


class PredicateKind(StrEnum):
    """Semantic role of a column reference for index synthesis."""

    EQUALITY = "equality"
    RANGE = "range"
    SORT = "sort"
    GROUP = "group"
    GIN = "gin"
    NULL_TEST = "null_test"
    JOIN = "join"


class ColumnPredicate(BaseModel):
    """Single extracted filter, join, or ordering predicate on a table column."""

    table: str | None = None
    column: str
    kind: PredicateKind
    operator: str
    literal_hint: str | None = None

    def dedup_key(self) -> tuple[str | None, str, PredicateKind, str, str | None]:
        return (self.table, self.column, self.kind, self.operator, self.literal_hint)


class AnalyzedQuery(BaseModel):
    """PII-scrubbed, fingerprinted SQL template with extracted AST metadata."""

    fingerprint: str
    normalized_sql: str
    stmt_type: StatementType
    tables: list[str] = Field(default_factory=list)
    predicates: list[ColumnPredicate] = Field(default_factory=list)
    projections: dict[str, list[str]] = Field(default_factory=dict)
    updated_columns: dict[str, list[str]] = Field(default_factory=dict)
    exec_count: int = Field(default=1, ge=1)
    mean_exec_ms: float = Field(default=0.0, ge=0.0)


class TableWriteProfile(BaseModel):
    """Aggregated DML churn per physical table for HOT-update breakage modeling."""

    table: str
    insert_count: int = 0
    delete_count: int = 0
    update_count: int = 0
    updated_columns: dict[str, int] = Field(default_factory=dict)

    @property
    def ins_del_count(self) -> int:
        return self.insert_count + self.delete_count


class WorkloadSummary(BaseModel):
    """Stored workload header returned by MetadataStore and CLI."""

    id: str
    name: str
    source_type: SourceType
    db_version: str | None = None
    query_count: int = 0
    total_exec_count: int = 0
    created_at: str = ""