"""Statistical anomaly detection over sessions.

Flags sessions that deviate from the account's *own* baseline rather than any
absolute threshold: unusually large, expensive, or poorly-cached sessions, and
a composite "cost-inefficient" case (above-average cost with below-average
cache reuse). Anomalies rank by ``cost * (1 - cache_hit_rate)`` so the
expensive-and-poorly-cached sessions surface first. Metadata only.

A session has two cost figures, API spend and subscription value, which are never
added (D-007). Each is compared with the sessions that have the same kind of cost,
and the larger one ranks the session.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.projects import DEFAULT_ROOTS, project_group

from tokemetry_server.db import models
from tokemetry_server.services.cost_queries import CostSums
from tokemetry_server.services.queries import session_costs

#: Minimum sessions before a baseline is statistically meaningful.
MIN_SESSIONS = 20

#: Sessions below this token count are too small to flag on size/cache.
MIN_TOKEN_FLOOR = 50_000

#: Standard-deviation multiple that defines an outlier.
_SIGMA = 2.0


@dataclass(frozen=True)
class SessionAgg:
    """Per-session aggregate used as anomaly-detector input."""

    session_id: str
    project: str | None
    total_tokens: int
    cost_usd: float | None
    cache_read_tokens: int
    input_tokens: int
    actual_spend_usd: float | None = None
    subscription_value_usd: float | None = None

    @property
    def costs(self) -> tuple[float | None, float | None]:
        """API spend and subscription value.

        The v1 cost stands in for the spend until the costs are worked out.
        """
        if self.actual_spend_usd is None and self.subscription_value_usd is None:
            return self.cost_usd, None
        return self.actual_spend_usd, self.subscription_value_usd

    @property
    def cache_hit_rate(self) -> float:
        """Cache-read share of prompt tokens (read / (read + input))."""
        prompt = self.cache_read_tokens + self.input_tokens
        return self.cache_read_tokens / prompt if prompt else 0.0


@dataclass(frozen=True)
class Anomaly:
    """A flagged session with the reasons it stood out."""

    session_id: str
    project: str | None
    reasons: list[str]
    severity_score: float
    total_tokens: int
    cost_usd: float | None
    cache_hit_rate: float
    actual_spend_usd: float | None = None
    subscription_value_usd: float | None = None


@dataclass(frozen=True)
class AnomalyReport:
    """Anomaly-detection result over the account's sessions."""

    enough_data: bool
    session_count: int
    anomalies: list[Anomaly] = field(default_factory=list)


def classify_anomalies(
    sessions: Sequence[SessionAgg],
    min_sessions: int = MIN_SESSIONS,
    floor: int = MIN_TOKEN_FLOOR,
) -> AnomalyReport:
    """Flag outlier sessions against the population's own mean +/- 2 sigma.

    Returns an empty report with ``enough_data=False`` when there are fewer
    than ``min_sessions`` sessions to form a baseline.
    """
    if len(sessions) < min_sessions:
        return AnomalyReport(enough_data=False, session_count=len(sessions))

    tokens = [s.total_tokens for s in sessions]
    hit_rates = [s.cache_hit_rate for s in sessions]

    mean_tokens = statistics.fmean(tokens)
    std_tokens = statistics.pstdev(tokens)
    # One baseline per kind of cost: a plan's value says nothing about a bill.
    baselines: list[tuple[float, float]] = []
    for kind in (0, 1):
        known = [cost for s in sessions if (cost := s.costs[kind]) is not None]
        baselines.append(
            (
                statistics.fmean(known) if known else 0.0,
                statistics.pstdev(known) if len(known) > 1 else 0.0,
            )
        )
    mean_hit = statistics.fmean(hit_rates)
    std_hit = statistics.pstdev(hit_rates)

    anomalies: list[Anomaly] = []
    for agg in sessions:
        reasons: list[str] = []
        costs = [
            (cost, mean, std)
            for cost, (mean, std) in zip(agg.costs, baselines, strict=True)
            if cost is not None
        ]
        big_enough = agg.total_tokens >= floor
        if big_enough and std_tokens > 0 and agg.total_tokens > mean_tokens + _SIGMA * std_tokens:
            reasons.append("high tokens")
        if any(std > 0 and cost > mean + _SIGMA * std for cost, mean, std in costs):
            reasons.append("high cost")
        if big_enough and std_hit > 0 and agg.cache_hit_rate < mean_hit - _SIGMA * std_hit:
            reasons.append("low cache reuse")
        if (
            any(cost > mean for cost, mean, _ in costs)
            and agg.cache_hit_rate < mean_hit
            and big_enough
        ):
            reasons.append("cost-inefficient")

        if reasons:
            severity = max((cost for cost, _, _ in costs), default=0.0) * (1.0 - agg.cache_hit_rate)
            anomalies.append(
                Anomaly(
                    session_id=agg.session_id,
                    project=agg.project,
                    reasons=reasons,
                    severity_score=severity,
                    total_tokens=agg.total_tokens,
                    cost_usd=agg.cost_usd,
                    cache_hit_rate=agg.cache_hit_rate,
                    actual_spend_usd=agg.actual_spend_usd,
                    subscription_value_usd=agg.subscription_value_usd,
                )
            )

    anomalies.sort(key=lambda a: a.severity_score, reverse=True)
    return AnomalyReport(
        enough_data=True, session_count=len(sessions), anomalies=anomalies
    )


def _as_float(value: Decimal | float | None) -> float | None:
    return None if value is None else float(value)


async def detect_anomalies(
    session: AsyncSession, roots: Sequence[str] = DEFAULT_ROOTS
) -> AnomalyReport:
    """Aggregate per-session usage and classify anomalies against the baseline."""
    event = models.UsageEvent
    total = (
        event.input_tokens
        + event.output_tokens
        + event.cache_read_tokens
        + event.cache_write_short_tokens
        + event.cache_write_long_tokens
    )
    rows = (
        await session.execute(
            select(
                event.session_id,
                func.min(event.project),
                func.coalesce(func.sum(event.input_tokens), 0),
                func.coalesce(func.sum(event.cache_read_tokens), 0),
                func.coalesce(func.sum(total), 0),
                func.sum(event.cost_usd),
            )
            .where(event.session_id.is_not(None))
            .group_by(event.session_id)
        )
    ).all()

    costs = await session_costs(session)
    aggs = [
        SessionAgg(
            session_id=str(row[0]),
            project=project_group(row[1], roots),
            input_tokens=int(row[2] or 0),
            cache_read_tokens=int(row[3] or 0),
            total_tokens=int(row[4] or 0),
            cost_usd=_as_float(row[5]),
            actual_spend_usd=_as_float(cost.actual_spend_usd),
            subscription_value_usd=_as_float(cost.subscription_value_usd),
        )
        for row in rows
        for cost in [costs.get(str(row[0]), CostSums())]
    ]
    return classify_anomalies(aggs)
