from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

EvalTrack = Literal["hypopg", "shadow_physical"]


class ColumnStats(BaseModel):
    """Column-level PostgreSQL catalog and pg_stats metadata."""

    name: str
    data_type: str = "unknown"
    avg_width: int = 8
    null_frac: float = 0.0
    n_distinct: float = 0.0
    most_common_vals: list[str] = Field(default_factory=list)
    most_common_freqs: list[float] = Field(default_factory=list)

    def estimated_cardinality(self, table_rows: float) -> float:
        """Convert PostgreSQL n_distinct (positive count or negative fraction) into row count."""
        rows = max(table_rows, 1.0)
        if self.n_distinct > 0:
            return self.n_distinct
        if self.n_distinct < 0:
            return max(1.0, abs(self.n_distinct) * rows)
        return 1.0

    def mcv_frequency(self, literal_hint: str) -> float | None:
        """Return estimated selectivity of a constant literal using pg_stats MCV arrays."""
        cleaned = literal_hint.strip()
        if cleaned.startswith("'") and cleaned.endswith("'") and len(cleaned) >= 2:
            cleaned = cleaned[1:-1]

        for val, freq in zip(self.most_common_vals, self.most_common_freqs, strict=False):
            if str(val) == cleaned:
                return float(freq)

        # If MCV list exists and covers significant mass, an unlisted value is rare
        if self.most_common_freqs:
            mcv_sum = sum(self.most_common_freqs)
            remaining_mass = max(0.0, 1.0 - self.null_frac - mcv_sum)
            return remaining_mass
        return None


class ExistingIndex(BaseModel):
    """Existing physical index discovered in pg_index."""

    oid: int
    name: str
    table_name: str
    schema_name: str = "public"
    access_method: str = "btree"
    key_columns: list[str] = Field(default_factory=list)
    include_columns: list[str] = Field(default_factory=list)
    predicate: str | None = None
    is_primary: bool = False
    is_unique: bool = False
    size_bytes: int = 0
    definition: str = ""


class TableCatalog(BaseModel):
    """Schema, row/page estimates, column stats, and existing indexes for one physical table."""

    schema_name: str = "public"
    table_name: str
    row_estimate: float = 0.0
    page_count: int = 0
    columns: dict[str, ColumnStats] = Field(default_factory=dict)
    existing_indexes: list[ExistingIndex] = Field(default_factory=list)

    def indexed_columns(self) -> set[str]:
        """Return all columns currently referenced by any physical index (key or INCLUDE)."""
        cols: set[str] = set()
        for idx in self.existing_indexes:
            cols.update(idx.key_columns)
            cols.update(idx.include_columns)
        return cols


class IndexCandidate(BaseModel):
    """Canonical synthesized index candidate ready for hypopg or shadow evaluation."""

    candidate_id: str
    schema_name: str = "public"
    table_name: str
    access_method: Literal["btree", "gin"] = "btree"
    key_columns: list[str] = Field(default_factory=list)
    include_columns: list[str] = Field(default_factory=list)
    operator_class: str | None = None
    where_clause: str | None = None
    eval_track: EvalTrack = "hypopg"
    hypopg_ddl: str
    concurrent_ddl: str
    supporting_fingerprints: list[str] = Field(default_factory=list)
    workload_weight: int = 0
    rationale: str = ""

    @property
    def all_columns(self) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for col in [*self.key_columns, *self.include_columns]:
            if col not in seen:
                seen.add(col)
                ordered.append(col)
        return ordered