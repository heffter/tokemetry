"""Response schemas for the query API."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from tokemetry_server.api.serialization import UtcDatetime


class UsageBucketOut(BaseModel):
    """Aggregated usage for one group-by key."""

    key: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_short_tokens: int
    cache_write_long_tokens: int
    total_tokens: int
    cost_usd: Decimal | None
    #: Subscription-equivalent value; separate from cost_usd (D-007).
    subscription_value_usd: Decimal | None = None
    #: Part of total_tokens; 0 when grouped by session.
    reasoning_tokens: int = 0


class UsageResponse(BaseModel):
    """Grouped usage over a range."""

    group_by: str
    start: date
    end: date
    buckets: list[UsageBucketOut]


class LimitOut(BaseModel):
    """Current or historical limit utilization."""

    provider: str
    window_kind: str
    utilization_pct: float
    resets_at: UtcDatetime | None
    ts: UtcDatetime
    provenance: str
    #: Age of the underlying snapshot in seconds; large values mean the
    #: collector has not reported recently and the reading may be stale.
    age_seconds: int = 0
    #: True when ``resets_at`` was rolled forward from a stale snapshot rather
    #: than reported directly.
    derived_reset: bool = False


class PredictionOut(BaseModel):
    """The limit window, of any provider, that will run out first."""

    provider: str
    window_kind: str
    utilization_pct: float
    slope_pct_per_min: float
    predicted_exhaustion_at: UtcDatetime | None
    resets_at: UtcDatetime | None


class TodaySummary(BaseModel):
    """Today's totals and per-model breakdown."""

    total_tokens: int
    cost_usd: Decimal | None
    #: Today's subscription-equivalent value, never added to cost_usd (D-007).
    subscription_value_usd: Decimal | None = None
    by_model: list[UsageBucketOut]


class SummaryNow(BaseModel):
    """The dashboard front-page summary."""

    now: UtcDatetime
    limits: list[LimitOut]
    token_burn_rate_per_min: float
    prediction: PredictionOut | None
    today: TodaySummary


class OverviewOut(BaseModel):
    """All-time totals for the dashboard summary strip."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_short_tokens: int
    cache_write_long_tokens: int
    total_tokens: int
    #: API spend only; the subscription value stands beside it (D-007).
    cost_usd: Decimal | None
    subscription_value_usd: Decimal | None = None
    session_count: int
    machine_count: int
    first_event: UtcDatetime | None
    last_event: UtcDatetime | None


class BlockOut(BaseModel):
    """One reconstructed 5-hour usage block."""

    start: UtcDatetime
    end: UtcDatetime
    total_tokens: int
    cost_usd: Decimal | None
    peak_tokens_per_min: int
    end_utilization_pct: float | None
    #: From the computed costs, never added (D-007); cost_usd is the v1 figure.
    actual_spend_usd: Decimal | None = None
    subscription_value_usd: Decimal | None = None


class SessionOut(BaseModel):
    """Aggregated session summary."""

    session_id: str
    provider: str
    machine: str | None
    project: str | None
    started_at: UtcDatetime
    last_at: UtcDatetime
    message_count: int
    total_tokens: int
    cost_usd: Decimal | None
    #: From the computed costs, never added (D-007); cost_usd is the v1 figure.
    actual_spend_usd: Decimal | None = None
    subscription_value_usd: Decimal | None = None


class SessionEventOut(BaseModel):
    """One usage event in a session drill-down (metadata only)."""

    ts: UtcDatetime
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_short_tokens: int
    cache_write_long_tokens: int
    total_tokens: int
    cost_usd: Decimal | None
    #: From the computed costs, never added (D-007); cost_usd is the v1 figure.
    actual_spend_usd: Decimal | None = None
    subscription_value_usd: Decimal | None = None


class SessionStatsOut(BaseModel):
    """Derived efficiency signals for a session."""

    tokens_per_turn: float
    cache_hit_rate: float
    context_growth: float
    inflection_index: int | None


class SessionDetailOut(BaseModel):
    """A session's ordered event series and derived stats."""

    session_id: str
    project: str | None
    machine: str | None
    message_count: int
    total_tokens: int
    events: list[SessionEventOut]
    stats: SessionStatsOut


class MachineOut(BaseModel):
    """Fleet-view machine summary."""

    id: str
    platform: str | None
    last_seen: UtcDatetime | None
    collector_version: str | None
    total_tokens: int
    event_count: int


class PunchCell(BaseModel):
    """One weekday/hour cell of the punch card."""

    weekday: int
    hour: int
    total_tokens: int


class HeatmapResponse(BaseModel):
    """Calendar (daily) and punch-card (weekday x hour) usage."""

    calendar: list[UsageBucketOut]
    punch_card: list[PunchCell]


class CostResponse(BaseModel):
    """Cost over a range with the subscription value multiple."""

    start: date
    end: date
    total_cost_usd: Decimal
    subscription_monthly_usd: float | None
    value_multiple: float | None
    #: Subscription-equivalent value over the range (FR-COST-012) and its
    #: multiple of the prorated plan price: what the subscription was worth.
    #: Reported beside total_cost_usd, never added to it (D-007).
    subscription_value_usd: Decimal = Decimal("0")
    subscription_value_multiple: float | None = None


class PricingOut(BaseModel):
    """A pricing table row."""

    provider: str
    model: str
    effective_date: date
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cache_read_per_mtok: Decimal
    cache_write_short_per_mtok: Decimal
    cache_write_long_per_mtok: Decimal
    source: str


class PriceRowIn(BaseModel):
    """A price row to create or override."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=50)
    model: str = Field(min_length=1, max_length=200)
    effective_date: date
    input_per_mtok: Decimal = Field(ge=0)
    output_per_mtok: Decimal = Field(ge=0)
    cache_read_per_mtok: Decimal = Field(ge=0)
    cache_write_short_per_mtok: Decimal = Field(ge=0)
    cache_write_long_per_mtok: Decimal = Field(ge=0)
    source: str = Field(default="manual", max_length=50)


class RecomputeResult(BaseModel):
    """Outcome of a cost recomputation."""

    events_updated: int
    rollups_refreshed: int


class RebuildResult(BaseModel):
    """Outcome of a full rollup rebuild (project regrouping)."""

    rollups_rebuilt: int


class AnomalyOut(BaseModel):
    """One flagged session and why it stood out."""

    session_id: str
    project: str | None
    reasons: list[str]
    severity_score: float
    total_tokens: int
    cost_usd: float | None
    cache_hit_rate: float
    #: From the computed costs, never added (D-007); cost_usd is the v1 figure.
    actual_spend_usd: float | None = None
    subscription_value_usd: float | None = None


class AnomalyReportOut(BaseModel):
    """Anomaly-detection result across the account's sessions."""

    enough_data: bool
    session_count: int
    anomalies: list[AnomalyOut]


class ScorecardOut(BaseModel):
    """Global optimization scorecard."""

    model_config = ConfigDict(from_attributes=True)

    total_tokens: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    total_turns: int
    cache_hit_rate: float
    output_per_turn: float
    generation_share: float
    median_tokens_per_turn: float
    sidechain_share: float
    unattributed_share: float
    session_count: int
    machine_count: int
    top_models: list[tuple[str, float]]
    #: The costs of the range; two figures, never added (D-007).
    actual_spend_usd: Decimal
    subscription_value_usd: Decimal


class DimensionRowOut(BaseModel):
    """Per-project or per-machine optimization rollup."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    total_tokens: int
    cache_hit_rate: float
    median_tokens_per_turn: float
    output_per_turn: float
    generation_share: float
    sidechain_share: float
    session_count: int


class RecommendationOut(BaseModel):
    """One ranked optimization recommendation."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    severity: str
    evidence: str
    affected: list[str]
    impact_tokens: int | None
    effort: str


class ReportOut(BaseModel):
    """The full optimization report over a range."""

    model_config = ConfigDict(from_attributes=True)

    start: date
    end: date
    scorecard: ScorecardOut
    projects: list[DimensionRowOut]
    machines: list[DimensionRowOut]
    trend: list[tuple[str, int]]
    recommendations: list[RecommendationOut]


class SyncResult(BaseModel):
    """Outcome of a LiteLLM price sync."""

    synced: int


class TokenCreateRequest(BaseModel):
    """Request to mint an API token.

    ``scopes`` default to those of a collector, ``ingest:events`` and
    ``ingest:limits``; ``source_allowlist`` optionally restricts which reporting
    sources the token may ingest for.
    """

    label: str
    scopes: list[str] | None = Field(default=None, min_length=1)
    source_allowlist: list[str] | None = Field(default=None, min_length=1)


class TokenCreatedOut(BaseModel):
    """A newly created token; the secret appears only here."""

    label: str
    token: str
    created_at: UtcDatetime
    scopes: list[str]


class TokenInfoOut(BaseModel):
    """Stored token metadata (never the secret)."""

    label: str
    created_at: UtcDatetime
    last_used: UtcDatetime | None
    revoked: bool
    scopes: list[str]
    source_allowlist: list[str] | None
