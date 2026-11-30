from pathlib import Path

from querypulse.config import DiffPolicy, redact_dsn
from querypulse.storage import MetadataStore


def test_redact_dsn_masks_password() -> None:
    raw = "postgresql://qp_readonly:super_secret_pw@localhost:5433/querypulse_target"
    masked = redact_dsn(raw)
    assert "super_secret_pw" not in masked
    assert masked == "postgresql://qp_readonly:***@localhost:5433/querypulse_target"


def test_redact_dsn_handles_missing_password() -> None:
    raw = "postgresql://qp_readonly@localhost:5433/querypulse_target"
    assert redact_dsn(raw) == raw
    assert redact_dsn(None) == "<unset>"


def test_diff_policy_defaults() -> None:
    policy = DiffPolicy()
    assert policy.min_seq_scan_pages == 100
    assert policy.fail_buffer_ratio == 2.0


def test_metadata_store_initializes_all_tables_in_wal_mode(tmp_path: Path) -> None:
    db_file = tmp_path / "qp_test.db"
    store = MetadataStore(db_file)

    expected_tables = {
        "advice_runs",
        "diff_findings",
        "diff_runs",
        "plan_captures",
        "query_templates",
        "recommended_indexes",
        "snapshots",
        "verification_runs",
        "workloads",
    }
    assert set(store.list_tables()) == expected_tables
    assert store.journal_mode() == "wal"