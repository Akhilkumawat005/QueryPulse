import psycopg
import pytest

from querypulse.config import get_settings
from querypulse.db import open_pg_session, probe_database


@pytest.mark.integration
def test_pg18_target_capabilities() -> None:
    settings = get_settings()
    caps = probe_database(settings.target_dsn)

    assert caps.major_version >= 18
    assert caps.is_read_only is True
    assert caps.has_hypopg is True
    assert caps.hypopg_smoke_ok is True
    assert caps.has_pg_stat_statements is True


@pytest.mark.integration
def test_read_only_guardrail_blocks_ddl() -> None:
    settings = get_settings()
    with (
        open_pg_session(settings.target_dsn, read_only=True) as conn,
        pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
        conn.cursor() as cur,
    ):
        cur.execute("CREATE TABLE should_fail (id int);")