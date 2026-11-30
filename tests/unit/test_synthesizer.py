from querypulse.ingestion import analyze_sql
from querypulse.synthesizer import (
    ColumnStats,
    ExistingIndex,
    TableCatalog,
    synthesize_candidates,
)


def _sample_catalog() -> dict[str, TableCatalog]:
    return {
        "orders": TableCatalog(
            table_name="orders",
            row_estimate=100_000,
            page_count=1200,
            columns={
                "id": ColumnStats(name="id", data_type="bigint", avg_width=8, n_distinct=-1.0),
                "customer_id": ColumnStats(
                    name="customer_id", data_type="integer", avg_width=4, n_distinct=10_000
                ),
                "status": ColumnStats(
                    name="status",
                    data_type="text",
                    avg_width=8,
                    n_distinct=4,
                    most_common_vals=["shipped", "delivered", "pending", "cancelled"],
                    most_common_freqs=[0.60, 0.30, 0.06, 0.04],
                ),
                "created_at": ColumnStats(
                    name="created_at", data_type="timestamp", avg_width=8, n_distinct=50_000
                ),
                "total": ColumnStats(
                    name="total", data_type="numeric", avg_width=8, n_distinct=900
                ),
                "metadata": ColumnStats(
                    name="metadata", data_type="jsonb", avg_width=120, n_distinct=-0.5
                ),
            },
            existing_indexes=[
                ExistingIndex(
                    oid=101,
                    name="orders_pkey",
                    table_name="orders",
                    key_columns=["id"],
                    is_primary=True,
                    is_unique=True,
                ),
                ExistingIndex(
                    oid=102,
                    name="idx_orders_existing_cust",
                    table_name="orders",
                    key_columns=["customer_id"],
                ),
            ],
        )
    }


def test_synthesizer_orders_equality_by_selectivity_and_skips_covered_existing_index() -> None:
    cat = _sample_catalog()
    q = analyze_sql(
        "SELECT id, total FROM orders "
        "WHERE status = 'shipped' AND customer_id = 42 AND created_at > '2026-01-01'",
        exec_count=200,
    )
    candidates = synthesize_candidates([q], cat)

    # Single-column (customer_id) already exists -> must be pruned
    assert not any(
        c.key_columns == ["customer_id"] and not c.include_columns and c.where_clause is None
        for c in candidates
    )

    # Composite equality orders customer_id (10,000 distinct) BEFORE status (4 distinct)
    assert any(
        c.key_columns == ["customer_id", "status"] and c.where_clause is None
        for c in candidates
    )
    # Equality-before-range composite places created_at trailing
    assert any(
        c.key_columns == ["customer_id", "status", "created_at"]
        for c in candidates
    )
    # Covering INCLUDE candidate carries projected columns id, total
    assert any(
        c.key_columns == ["customer_id", "status", "created_at"]
        and c.include_columns == ["id", "total"]
        for c in candidates
    )
    # 'shipped' has MCV frequency 0.60 (>= 0.15) -> must NOT synthesize partial index
    assert not any(c.where_clause is not None for c in candidates)


def test_synthesizer_generates_selective_partial_and_track_b_gin_indexes() -> None:
    cat = _sample_catalog()
    q_partial = analyze_sql(
        "SELECT id, total FROM orders WHERE customer_id = 7 AND status = 'pending'",
        exec_count=150,
    )
    q_gin = analyze_sql(
        "SELECT id FROM orders WHERE metadata @> '{\"priority\": true}'::jsonb",
        exec_count=80,
    )

    candidates = synthesize_candidates([q_partial, q_gin], cat)

    # 'pending' has MCV frequency 0.06 (< 0.15) -> selective partial index generated
    partials = [c for c in candidates if c.where_clause == "status = 'pending'"]
    assert len(partials) == 1
    assert partials[0].key_columns == ["customer_id"]
    assert partials[0].eval_track == "hypopg"
    assert "WHERE status = 'pending'" in partials[0].concurrent_ddl

    # JSONB @> -> GIN with jsonb_path_ops routed to shadow_physical (Track B)
    gins = [c for c in candidates if c.access_method == "gin"]
    assert len(gins) == 1
    assert gins[0].key_columns == ["metadata"]
    assert gins[0].operator_class == "jsonb_path_ops"
    assert gins[0].eval_track == "shadow_physical"
    assert "USING gin (metadata jsonb_path_ops)" in gins[0].concurrent_ddl