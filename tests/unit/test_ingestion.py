from pathlib import Path

from querypulse.ingestion import (
    PredicateKind,
    aggregate_workload,
    analyze_sql,
    load_sql_file,
)
from querypulse.storage import MetadataStore


def test_fingerprint_and_pii_literal_scrubbing() -> None:
    q1 = analyze_sql(
        "SELECT u.id, u.email FROM users u "
        "WHERE u.email = 'alice@example.com' AND u.age > 25"
    )
    q2 = analyze_sql(
        "SELECT u.id, u.email FROM users u "
        "WHERE u.email = 'bob@company.org' AND u.age > 42"
    )

    assert q1.fingerprint == q2.fingerprint
    assert "alice@example.com" not in q1.normalized_sql
    assert "$1" in q1.normalized_sql and "$2" in q1.normalized_sql
    assert q1.tables == ["users"]
    assert q1.projections == {"users": ["email", "id"]}

    # Email must NEVER leak into literal_hint
    email_pred = next(p for p in q1.predicates if p.column == "email")
    assert email_pred.kind == PredicateKind.EQUALITY
    assert email_pred.literal_hint is None


def test_flipped_predicates_in_between_null_and_order_by() -> None:
    sql = (
        "SELECT o.id, o.total FROM orders o "
        "WHERE 'pending' = o.status "
        "AND 100 < o.total "
        "AND o.customer_id IN (10, 20, 30) "
        "AND o.created_at BETWEEN '2026-01-01' AND '2026-06-01' "
        "AND o.deleted_at IS NULL "
        "ORDER BY o.created_at DESC"
    )
    q = analyze_sql(sql)

    by_col = {(p.column, p.kind): p for p in q.predicates}
    assert by_col[("status", PredicateKind.EQUALITY)].literal_hint == "'pending'"
    assert by_col[("total", PredicateKind.RANGE)].operator == ">"
    assert by_col[("customer_id", PredicateKind.EQUALITY)].operator == "IN"
    assert by_col[("created_at", PredicateKind.RANGE)].operator == "BETWEEN"
    assert by_col[("deleted_at", PredicateKind.NULL_TEST)].operator == "IS_NULL"
    assert by_col[("created_at", PredicateKind.SORT)].operator == "ORDER"
    assert "pending" not in q.normalized_sql


def test_gin_jsonb_array_and_cte_exclusion() -> None:
    sql = """
    WITH active_items AS (
        SELECT id, payload FROM items WHERE payload @> '{"featured": true}'::jsonb
    )
    SELECT a.id FROM active_items a JOIN orders o ON o.item_id = a.id
    WHERE o.tags && ARRAY['promo', 'vip']
    """
    q = analyze_sql(sql)

    # CTE name 'active_items' must NOT appear in physical tables
    assert q.tables == ["items", "orders"]
    gin_preds = [p for p in q.predicates if p.kind == PredicateKind.GIN]
    assert {p.column for p in gin_preds} == {"payload", "tags"}
    assert "promo" not in q.normalized_sql
    join_preds = [p for p in q.predicates if p.kind == PredicateKind.JOIN]
    assert any(p.table == "orders" and p.column == "item_id" for p in join_preds)


def test_write_profile_and_hot_update_column_tracking() -> None:
    raw = [
        ("INSERT INTO orders (customer_id, status) VALUES (1, 'pending')", 50, 1.2),
        ("UPDATE orders SET status = 'shipped', updated_at = NOW() WHERE id = 10", 80, 0.8),
        ("UPDATE orders SET status = 'delivered' WHERE id = 11", 20, 1.0),
        ("DELETE FROM orders WHERE id = 99", 5, 0.5),
    ]
    queries, profiles, skipped = aggregate_workload(raw)

    assert skipped == 0
    assert len(queries) == 4
    prof = profiles["orders"]
    assert prof.insert_count == 50
    assert prof.delete_count == 5
    assert prof.update_count == 100
    assert prof.updated_columns == {"status": 100, "updated_at": 80}


def test_sql_file_loader_bom_and_sqlite_roundtrip(tmp_path: Path) -> None:
    sql_file = tmp_path / "sample_workload.sql"
    # Explicitly write with UTF-8 BOM to verify Windows PowerShell resilience
    sql_file.write_text(
        "-- freq: 250\n"
        "SELECT id, total FROM orders WHERE customer_id = 42 AND status = 'pending';\n"
        "-- freq: 100\n"
        "SELECT id, total FROM orders WHERE customer_id = 99 AND status = 'shipped';\n"
        "-- freq: 40\n"
        "UPDATE orders SET status = 'paid' WHERE id = 1;\n",
        encoding="utf-8-sig",
    )

    entries = load_sql_file(sql_file)
    queries, _, skipped = aggregate_workload(entries)
    assert skipped == 0
    # Two SELECT queries share the exact same fingerprint -> merged to 350 execs
    assert len(queries) == 2
    assert queries[0].exec_count == 350

    store = MetadataStore(tmp_path / "qp.db")
    store.save_workload("oltp_demo", "sql_file", queries)

    summary, loaded = store.get_workload("oltp_demo")
    assert summary.query_count == 2
    assert summary.total_exec_count == 390
    assert loaded[0].fingerprint == queries[0].fingerprint
    assert loaded[1].updated_columns == {"orders": ["status"]}