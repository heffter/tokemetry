"""Server configuration loaded from the environment.

Settings come from ``TOKEMETRY_``-prefixed environment variables (or an
``.env`` file for development). The database URL uses an async driver; the
sync variant needed by Alembic is derived on demand.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: Maps async SQLAlchemy drivers to the sync driver Alembic runs with.
_ASYNC_TO_SYNC_DRIVER = {
    "postgresql+asyncpg": "postgresql+psycopg",
    "sqlite+aiosqlite": "sqlite",
}


class Settings(BaseSettings):
    """Runtime configuration for the tokemetry server."""

    model_config = SettingsConfigDict(
        env_prefix="TOKEMETRY_",
        env_file=".env",
        extra="ignore",
        # Compose passes an unset variable as an empty one.
        env_ignore_empty=True,
    )

    #: Async SQLAlchemy database URL. Defaults to a local SQLite file so the
    #: server and tests run without a Postgres instance; production sets a
    #: ``postgresql+asyncpg://`` URL.
    database_url: str = Field(default="sqlite+aiosqlite:///./tokemetry.db")

    #: Interface the API binds to. In production this is the WireGuard
    #: address so the service is never exposed on the public interface.
    bind_host: str = Field(default="127.0.0.1")
    bind_port: int = Field(default=8787, ge=1, le=65535)

    #: Optional bootstrap bearer token accepted in addition to database
    #: tokens, so the first collector can authenticate before any token has
    #: been minted through the API. Leave unset in steady state.
    api_bootstrap_token: str | None = Field(default=None)

    #: Serve the interactive API pages ``/docs`` and ``/redoc``. They load scripts
    #: from a CDN into the origin whose storage holds the dashboard's token.
    api_docs_enabled: bool = Field(default=False)

    #: Run Alembic migrations to head on startup. Convenient for a
    #: single-node deployment; disable to manage migrations out of band.
    auto_migrate: bool = Field(default=True)

    #: Directory of the built dashboard SPA to serve at the site root. When
    #: unset the server is API-only (the dashboard runs from Vite in dev).
    static_dir: Path | None = Field(default=None)

    #: Monthly subscription price in USD, used to show the "value multiple"
    #: (equivalent API cost vs what the subscription costs). None hides it.
    subscription_monthly_usd: float | None = Field(default=None)

    #: Run the background cost worker that prices uncosted events (task 64.6),
    #: keeping ingest latency independent of pricing (FR-COST-009).
    cost_worker_enabled: bool = Field(default=True)
    #: Seconds between cost-worker sweeps.
    cost_worker_interval_seconds: float = Field(default=30.0, gt=0)
    #: Maximum events priced per cost-worker sweep.
    cost_worker_batch_size: int = Field(default=500, ge=1)

    #: Run the periodic alert evaluation loop in the background.
    alerts_enabled: bool = Field(default=True)
    #: Seconds between background alert evaluations.
    alerts_interval_seconds: float = Field(default=60.0, gt=0)
    #: Seed a default alert-rule set on first run when the table is empty.
    seed_default_alerts: bool = Field(default=True)

    #: Run the background retention worker that deletes rows past their policy
    #: retention (Task 70.2), keeping the deletion sweep off the request path.
    #: Disabled by default so retention never runs without an explicit opt-in.
    retention_worker_enabled: bool = Field(default=False)
    #: Seconds between retention-worker sweeps (default hourly).
    retention_worker_interval_seconds: float = Field(default=3600.0, gt=0)
    #: Maximum rows deleted per category per retention sweep.
    retention_worker_batch_size: int = Field(default=5000, ge=1)

    #: Keep the prices current: load the shipped list into a new server, and fetch
    #: the public one (LiteLLM's, from GitHub) regularly. Off, prices only change
    #: by hand, and the server makes no connection for them.
    price_updates_enabled: bool = Field(default=True)
    #: Hours between two checks of the public price list.
    price_updates_interval_hours: float = Field(default=24.0, ge=1)

    #: Directory for scheduled copies of a SQLite database; unset disables them.
    #: Postgres deployments back up with ``deploy/backup.sh`` instead.
    backup_dir: Path | None = Field(default=None)
    #: Hours between scheduled backups.
    backup_interval_hours: float = Field(default=24.0, gt=0)
    #: Number of scheduled backups kept; older ones are deleted.
    backup_keep: int = Field(default=7, ge=1)

    #: IANA timezone name used to evaluate alert quiet hours (e.g.
    #: "Europe/Budapest"). Defaults to UTC; an unknown name falls back to UTC.
    timezone: str = Field(default="UTC")

    #: Comma-separated development-root markers for project grouping: the path
    #: segment after one of these is the project name (e.g. "devel,src,repos").
    project_roots: str = Field(default="devel")

    #: How ingest treats an event whose provider is not a known/registered one
    #: (FR-PROVIDER-005). "accept" stores the event and records the provider as
    #: unregistered; "reject" refuses the batch. Default accepts so a new
    #: provider is never silently lost before its adapter is registered.
    registry_unknown_provider_policy: Literal["accept", "reject"] = Field(default="accept")

    #: Window over which repeated data-quality anomalies of the same kind and
    #: subject collapse onto a single open record (seconds). Larger values mean
    #: fewer rows for a persistent issue; the default is one hour.
    data_quality_dedup_window_seconds: float = Field(default=3600.0, gt=0)

    #: Maximum events accepted in one v2 ingest batch (FR-INGEST-005).
    ingest_max_events: int = Field(default=1000, ge=1)
    #: Maximum decompressed byte size of a v2 ingest batch body (FR-INGEST-005).
    ingest_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1)

    #: v2 privacy policy knobs (task 62.2; D-004/D-005). ``strip`` removes
    #: content-like keys instead of rejecting the batch.
    privacy_mode: Literal["reject", "strip"] = Field(default="reject")
    #: Accept the optional tool-name histogram (default off, D-005).
    privacy_tool_names_enabled: bool = Field(default=False)
    #: Maximum serialized size of a single v2 event in bytes (FR-EVENT-028).
    privacy_max_event_bytes: int = Field(default=32 * 1024, ge=1)
    #: Maximum JSON nesting depth of a single v2 event (NFR-SEC-004).
    privacy_max_json_depth: int = Field(default=8, ge=1)
    #: Comma-separated allowlist of permitted dimension keys (D-004).
    privacy_dimension_allowlist: str = Field(default="team,cost_center,environment")

    #: In-process rate-limit buckets, separate for ingest and query traffic
    #: (FR-INGEST-015). ``capacity`` is the burst size; ``per_second`` refills.
    #: A simple token bucket; hardened in Task 70.
    ingest_rate_capacity: float = Field(default=240.0, gt=0)
    ingest_rate_per_second: float = Field(default=120.0, gt=0)
    query_rate_capacity: float = Field(default=240.0, gt=0)
    query_rate_per_second: float = Field(default=120.0, gt=0)

    #: Transport hardening (Task 70.5). ``cors_allow_origins`` is a
    #: comma-separated allowlist of browser origins permitted cross-origin
    #: requests; empty means same-origin only (the dashboard is served from the
    #: same origin, so no cross-origin access is granted by default, NFR-SEC-007).
    cors_allow_origins: str = Field(default="")
    #: Reject any request whose body exceeds this many bytes with 413, across
    #: every endpoint (NFR-SEC-004). Default 4 MiB comfortably covers max batches.
    max_request_bytes: int = Field(default=4 * 1024 * 1024, ge=1)
    #: Emit a Strict-Transport-Security header (enable only behind TLS,
    #: NFR-SEC-006). Other secure headers are always sent.
    enable_hsts: bool = Field(default=False)
    #: Maximum concurrent WebSocket connections per token (NFR-SEC-003).
    ws_max_connections_per_token: int = Field(default=8, ge=1)
    #: How often an open WebSocket re-checks that its token is still valid, so a
    #: revoked token is disconnected in-flight within this window (NFR-SEC-008).
    ws_reauth_interval_seconds: float = Field(default=30.0, gt=0)

    #: Enable the OTLP/HTTP trace receiver that converts GenAI spans into v2
    #: attempt events (Epic TOK-11). Disabled by default (D-009); core ingest
    #: never depends on it (FR-OTEL-004).
    otel_receiver_enabled: bool = Field(default=False)

    @field_validator("api_bootstrap_token")
    @classmethod
    def _refuse_example_token(cls, value: str | None) -> str | None:
        """Refuse the placeholders of the example files, which anyone can read."""
        if value is not None and value.strip().startswith(("tkm_change_me", "tkm_replace_me")):
            raise ValueError("replace the example token by a long random one")
        return value

    @property
    def cors_allow_origin_list(self) -> list[str]:
        """Parse ``cors_allow_origins`` into a trimmed, non-empty origin list."""
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    #: Source-health thresholds (task 63.2, FR-SOURCE-005/006). A source is
    #: stale when its last successful ingest is older than the per-type
    #: threshold; the error window bounds the recent-error rolling count; a
    #: clock skew beyond the warn threshold records a data-quality event.
    source_stale_collector_seconds: float = Field(default=1800.0, gt=0)
    source_stale_gateway_seconds: float = Field(default=600.0, gt=0)
    source_stale_default_seconds: float = Field(default=1800.0, gt=0)
    source_error_window_seconds: float = Field(default=3600.0, gt=0)
    source_clock_skew_warn_seconds: float = Field(default=300.0, gt=0)

    #: Flood control for limit-snapshot ingest (FR-LIMIT-010): accept at most
    #: one snapshot per source per window kind per this many seconds, so a
    #: high-traffic gateway reporting rate-limit headers does not flood the
    #: table. 0 disables it (the default; enable it for gateway deployments).
    limit_snapshot_min_interval_seconds: float = Field(default=0.0, ge=0)

    #: Account-level billing-mode overrides (D-007, FR-COST-011), as a
    #: comma-separated ``machine=mode`` list (mode is ``api_billed`` or
    #: ``subscription``). Covers usage whose source keeps the default mode --
    #: notably v1 collector events from a subscription (Max) machine. Example:
    #: ``"maxbook=subscription"``.
    billing_mode_overrides: str = Field(default="")

    #: Maximum span (days) for a raw event-level v2 query (NFR-PERF-004). Grouped
    #: rollup queries are not bound by this. Default one year plus a day.
    query_max_range_days: int = Field(default=366, gt=0)

    @property
    def billing_mode_override_map(self) -> dict[str, str]:
        """Parse :attr:`billing_mode_overrides` into a machine -> mode dict.

        Raises:
            ValueError: On a malformed entry or an unknown billing mode.
        """
        from tokemetry_server.services.billing_mode import BILLING_MODES

        result: dict[str, str] = {}
        for part in self.billing_mode_overrides.split(","):
            entry = part.strip()
            if not entry:
                continue
            machine, sep, mode = entry.partition("=")
            machine, mode = machine.strip(), mode.strip()
            if not sep or not machine or mode not in BILLING_MODES:
                raise ValueError(f"invalid billing_mode override: {entry!r}")
            result[machine] = mode
        return result

    @property
    def project_root_markers(self) -> tuple[str, ...]:
        """Parse :attr:`project_roots` into a tuple of marker segments."""
        return tuple(part.strip() for part in self.project_roots.split(",") if part.strip())

    @property
    def privacy_dimension_allowlist_set(self) -> frozenset[str]:
        """Parse :attr:`privacy_dimension_allowlist` into a set of keys."""
        return frozenset(
            part.strip()
            for part in self.privacy_dimension_allowlist.split(",")
            if part.strip()
        )

    # --- Notification channel settings (all optional; a channel is only
    # available when its required settings are present). These are the
    # environment defaults; the UI can override any of them via the
    # ``app_settings`` table (a non-empty stored value wins, blank falls back
    # here). Channel secrets are still never stored on alert_rules rows --
    # rules reference channels by name only. ---
    ntfy_url: str = Field(default="https://ntfy.sh")
    ntfy_topic: str | None = Field(default=None)
    #: Dashboard base URL added as an ntfy Click action so a tapped
    #: notification opens the app (e.g. "http://10.0.0.1:8790").
    dashboard_url: str | None = Field(default=None)
    telegram_bot_token: str | None = Field(default=None)
    telegram_chat_id: str | None = Field(default=None)
    smtp_host: str | None = Field(default=None)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_user: str | None = Field(default=None)
    smtp_password: str | None = Field(default=None)
    smtp_from: str | None = Field(default=None)
    smtp_to: str | None = Field(default=None)
    smtp_use_tls: bool = Field(default=True)

    @property
    def sync_database_url(self) -> str:
        """Return the database URL with a synchronous driver for Alembic."""
        for async_driver, sync_driver in _ASYNC_TO_SYNC_DRIVER.items():
            if self.database_url.startswith(async_driver + ":"):
                return sync_driver + self.database_url[len(async_driver) :]
        return self.database_url


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings singleton."""
    return Settings()
