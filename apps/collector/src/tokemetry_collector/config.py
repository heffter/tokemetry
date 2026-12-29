"""Collector configuration loaded from a TOML file.

A single TOML file describes where to send data, which machine this is, how
often to poll, and which sources/limits are enabled. Source-specific options
are kept as raw dicts here and interpreted when sources are constructed, so
adding a provider needs no change to this schema.
"""

from __future__ import annotations

import platform
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SourceConfig(BaseModel):
    """Per-source enable flag plus arbitrary source-specific options."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = True


class CollectorConfig(BaseModel):
    """Top-level collector configuration."""

    # An error message must not quote the input: it can be the token.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    server_url: str = Field(min_length=1)
    api_token: str = Field(min_length=1)
    # Defaults to this host's network name so an unset config does not produce a
    # placeholder machine label; set it explicitly to override.
    machine_name: str = Field(default_factory=platform.node)
    machine_platform: str = Field(default_factory=platform.system)
    poll_interval_seconds: float = Field(default=60.0, gt=0)
    limits_poll_interval_seconds: float = Field(default=120.0, gt=0)
    upload_batch_size: int = Field(default=500, gt=0)
    state_db_path: Path = Field(default=Path("tokemetry-collector-state.sqlite3"))
    sources: dict[str, SourceConfig] = Field(default_factory=dict)
    limits: dict[str, SourceConfig] = Field(default_factory=dict)

    @field_validator("api_token")
    @classmethod
    def _plain_token(cls, value: str) -> str:
        """Drop what pasting brings along, and refuse what cannot be a header.

        An HTTP library puts a malformed header into its error message, and with
        it the token into the log.
        """
        token = value.strip()
        if not token or not (token.isascii() and token.isprintable()) or " " in token:
            raise ValueError("api_token contains characters that no token has")
        return token

    def enabled_sources(self) -> list[str]:
        """Names of enabled usage sources."""
        return [name for name, cfg in self.sources.items() if cfg.enabled]

    def enabled_limits(self) -> list[str]:
        """Names of enabled limit sources."""
        return [name for name, cfg in self.limits.items() if cfg.enabled]


def load_config(path: Path) -> CollectorConfig:
    """Load and validate collector configuration from a TOML file.

    A relative ``state_db_path`` is taken from the directory of the file. The
    working directory differs per service manager (``/`` under launchd, the
    Windows directory under Task Scheduler) and is often not writable.

    Raises:
        FileNotFoundError: If ``path`` does not exist.
        ValueError: If the TOML is malformed or fails validation.
    """
    raw: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    config = CollectorConfig.model_validate(raw)
    config.state_db_path = path.resolve().parent / config.state_db_path.expanduser()
    return config
