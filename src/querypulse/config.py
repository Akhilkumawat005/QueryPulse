from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def redact_dsn(dsn: str | None) -> str:
    """Mask password credentials in PostgreSQL DSNs before logging or display."""
    if not dsn:
        return "<unset>"
    try:
        parts = urlsplit(dsn)
        if not parts.scheme or parts.password is None:
            return dsn
        user = parts.username or ""
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        netloc = f"{user}:***@{host}{port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except ValueError:
        return "<invalid-dsn>"


class DiffPolicy(BaseModel):
    """Configurable thresholds governing deterministic CI regression verdicts."""

    min_seq_scan_pages: int = Field(default=100, ge=1)
    fail_buffer_ratio: float = Field(default=2.0, gt=1.0)
    fail_buffer_delta: int = Field(default=500, ge=0)
    warn_buffer_ratio: float = Field(default=1.35, gt=1.0)
    warn_buffer_delta: int = Field(default=200, ge=0)
    warn_q_error_threshold: float = Field(default=10.0, gt=1.0)
    warn_q_error_multiplier: float = Field(default=5.0, gt=1.0)
    warn_index_search_multiplier: float = Field(default=3.0, gt=1.0)


class Settings(BaseSettings):
    """Global runtime configuration loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_prefix="QUERYPULSE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    target_dsn: str = Field(
        default="postgresql://qp_readonly:qp_readonly_pass@localhost:5433/querypulse_target"
    )
    shadow_dsn: str = Field(
        default="postgresql://qp_admin:qp_admin_pass@localhost:5434/querypulse_shadow"
    )
    store_path: Path = Field(default=Path(".querypulse/store.db"))
    statement_timeout_ms: int = Field(default=5000, ge=100)
    lock_timeout_ms: int = Field(default=1000, ge=50)
    diff_policy: DiffPolicy = Field(default_factory=DiffPolicy)


def get_settings() -> Settings:
    """Return validated runtime settings."""
    return Settings()