"""Attempt, logical-request, and session read queries (TOK-7, FR-TRACE-006..012).

The trace surface of the v2 read API: keyset-paginated raw attempt listing
(FR-QUERY-003), logical requests joined with their attempt aggregates and an
ordered-attempt drilldown for the fallback-chain UI (FR-TRACE-006/007/012), and
session rollups keyed by the scoped identity ``(provider, source, session_id)``
(FR-TRACE-010/011). Token and cost totals are computed from attempt events only,
never from logical-request summaries.

Costs come from the active ``computed_costs`` row of each attempt and always as
two figures, API spend and subscription value, which are never added together
(D-007). ``cost_usd`` is the old v1 column of the event; it is empty for events
that came in through v2 and stays only for clients that already read it.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tokemetry_server.db import models
from tokemetry_server.services.billing_mode import SUBSCRIPTION
from tokemetry_server.services.cost_queries import (
    CostSums,
    active_cost_join,
    as_money,
    cost_sum_columns,
    read_cost_sums,
)
from tokemetry_server.services.query_framework import (
    Page,
    QueryFilters,
    QueryParamError,
    build_page,
    decode_cursor,
    encode_cursor,
    keyset_condition,
)
from tokemetry_server.services.source_merge import contributing_sources

_ATTEMPT = (models.UsageEventV2.event_kind == "attempt", models.UsageEventV2.finality == "final")

#: The same condition, written so that no index applies to it. Without table
#: statistics SQLite picks the (event_kind, finality, ...) index, which matches
#: nearly every event, over the index of the ids that were asked for.
_ATTEMPT_BY_ID = (
    func.coalesce(models.UsageEventV2.event_kind, "") == "attempt",
    func.coalesce(models.UsageEventV2.finality, "") == "final",
)


@dataclass(frozen=True)
class AttemptRow:
    """One final attempt event with its lifecycle and usage fields."""

    event_id: str
    provider: str
    native_model: str
    requested_model: str | None
    routed_model: str | None
    ts_started: datetime
    ts_completed: datetime | None
    latency_ms: int | None
    success: bool
    logical_request_id: str | None
    session_id: str | None
    source: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_short_tokens: int
    cache_write_long_tokens: int
    reasoning_tokens: int
    cost_usd: Decimal | None
    trace_id: str | None
    span_id: str | None
    parent_span_id: str | None
    agent_id: str | None
    #: Names of every source that reported this event id, sorted (OQ-001): two
    #: when a gateway and the transcript collector reports were merged into the
    #: row. ``source`` is the one whose token numbers the row carries.
    sources: tuple[str, ...] = ()
    #: Money out for this attempt; ``None`` when it is not billed per token.
    actual_spend_usd: Decimal | None = None
    #: What the attempt would have cost at API rates on a subscription.
    subscription_value_usd: Decimal | None = None
    #: ``priced``, ``unpriced``, ...; ``None`` until the cost worker has run.
    cost_status: str | None = None


@dataclass(frozen=True)
class RequestRow:
    """A logical request with its attempt-chain aggregates."""

    provider: str
    logical_request_id: str
    requested_model: str | None
    session_id: str | None
    routing_policy: str | None
    routing_reason: str | None
    attempt_count: int
    fallback_count: int
    winning_attempt_id: str | None
    ts_first: datetime | None
    ts_last: datetime | None
    total_tokens: int
    cost_usd: Decimal | None
    actual_spend_usd: Decimal | None = None
    subscription_value_usd: Decimal | None = None
    #: Attempts without a known price, missing from both sums.
    unpriced_event_count: int = 0


@dataclass(frozen=True)
class RequestDetail:
    """A logical request plus its ordered attempts (winning one marked)."""

    request: RequestRow
    attempts: list[AttemptRow]


@dataclass(frozen=True)
class SessionRow:
    """A session rollup keyed by the scoped identity (provider, source, session)."""

    scoped_id: str
    provider: str
    source: str
    session_id: str
    attempt_count: int
    total_tokens: int
    cost_usd: Decimal | None
    ts_first: datetime | None
    ts_last: datetime | None
    #: The project that contributed the most tokens to this session (a session
    #: may span several projects); ``None`` when unattributed.
    primary_project: str | None
    actual_spend_usd: Decimal | None = None
    subscription_value_usd: Decimal | None = None
    #: Attempts without a known price, missing from both sums.
    unpriced_event_count: int = 0


def scoped_session_id(provider: str, source: str, session_id: str) -> str:
    """Encode a session's scoped identity into one opaque URL-safe token."""
    payload = json.dumps([provider, source, session_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_scoped_session_id(scoped_id: str) -> tuple[str, str, str]:
    """Decode a scoped session id; raise :class:`QueryParamError` if malformed."""
    try:
        payload = base64.urlsafe_b64decode(scoped_id.encode("ascii"))
        provider, source, session_id = json.loads(payload)
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise QueryParamError("invalid scoped session id") from exc
    return str(provider), str(source), str(session_id)


def _apply_attempt_filters(statement: Any, filters: QueryFilters) -> Any:
    """Apply dimension filters common to attempt-backed queries.

    Callers that filter by ``source`` must have joined :class:`models.Source`
    (both :func:`list_attempts` and :func:`list_sessions` do); ``project`` and
    the rest are plain event columns.
    """
    event = models.UsageEventV2
    pairs = {
        event.provider: filters.provider,
        event.native_model: filters.native_model,
        event.machine: filters.machine,
        event.project: filters.project,
        event.session_id: filters.session_id,
        event.trace_id: filters.trace_id,
    }
    for column, value in pairs.items():
        if value is not None:
            statement = statement.where(column == value)
    if filters.source is not None:
        statement = statement.where(models.Source.name == filters.source)
    if filters.outcome is not None:
        statement = statement.where(event.success.is_(filters.outcome == "success"))
    return statement


async def list_attempts(
    session: AsyncSession,
    start: datetime,
    end: datetime,
    filters: QueryFilters,
    logical_request_id: str | None,
    cursor: str | None,
    limit: int,
) -> Page:
    """Keyset-paginated newest-first listing of final attempt events."""
    event = models.UsageEventV2
    src = models.Source
    statement = (
        select(event, func.coalesce(src.name, "").label("source"))
        .join(src, src.id == event.source_id, isouter=True)
        .where(*_ATTEMPT, event.ts_started >= start, event.ts_started <= end)
    )
    statement = _apply_attempt_filters(statement, filters)
    if logical_request_id is not None:
        statement = statement.where(event.logical_request_id == logical_request_id)
    if cursor is not None:
        value, row_id = decode_cursor(cursor)
        statement = statement.where(
            keyset_condition(
                event.ts_started, event.event_id,
                datetime.fromisoformat(str(value)), row_id, descending=True,
            )
        )
    statement = statement.order_by(event.ts_started.desc(), event.event_id.desc()).limit(
        limit + 1
    )
    rows = await _attempt_rows(session, (await session.execute(statement)).all())
    return build_page(rows, limit, lambda r: encode_cursor(r.ts_started, r.event_id))


async def _attempt_rows(session: AsyncSession, raw: Sequence[Any]) -> list[AttemptRow]:
    """Build attempt rows from ``(event, source_name)`` results, with provenance.

    Two extra queries per page resolve every contributing source id to its name
    and load the costs.
    """
    events: list[models.UsageEventV2] = [r[0] for r in raw]
    ids = {
        source_id
        for event in events
        for source_id in contributing_sources(event.source_ids, event.source_id)
    }
    names: dict[int, str] = {}
    if ids:
        result = await session.execute(
            select(models.Source.id, models.Source.name).where(models.Source.id.in_(ids))
        )
        names = {int(source_id): str(name) for source_id, name in result.all()}
    costs = await _active_costs(session, events)
    return [
        _attempt_row(
            r[0],
            r[1],
            costs.get((r[0].provider, r[0].event_id)),
            tuple(
                sorted(
                    {
                        names[source_id]
                        for source_id in contributing_sources(r[0].source_ids, r[0].source_id)
                        if source_id in names
                    }
                )
            ),
        )
        for r in raw
    ]


async def _active_costs(
    session: AsyncSession, events: Sequence[models.UsageEventV2]
) -> dict[tuple[str, str], models.ComputedCost]:
    """The active cost row of each event, in one query."""
    if not events:
        return {}
    cost = models.ComputedCost
    # The provider condition lets the (provider, event_id) index do the work.
    statement = select(cost).where(
        cost.provider.in_({event.provider for event in events}),
        cost.event_id.in_([event.event_id for event in events]),
        cost.active.is_(True),
    )
    rows = (await session.execute(statement)).scalars()
    return {(row.provider, row.event_id): row for row in rows}


def _attempt_row(
    event: models.UsageEventV2,
    source: str,
    cost: models.ComputedCost | None,
    sources: tuple[str, ...],
) -> AttemptRow:
    subscription = cost is not None and cost.billing_mode == SUBSCRIPTION
    return AttemptRow(
        event_id=event.event_id, provider=event.provider, native_model=event.native_model,
        requested_model=event.requested_model, routed_model=event.routed_model,
        ts_started=event.ts_started, ts_completed=event.ts_completed,
        latency_ms=event.latency_ms, success=event.success,
        logical_request_id=event.logical_request_id, session_id=event.session_id,
        source=source, input_tokens=event.input_tokens, output_tokens=event.output_tokens,
        cache_read_tokens=event.cache_read_tokens,
        cache_write_short_tokens=event.cache_write_short_tokens,
        cache_write_long_tokens=event.cache_write_long_tokens,
        reasoning_tokens=event.reasoning_tokens, cost_usd=event.cost_usd,
        trace_id=event.trace_id, span_id=event.span_id,
        parent_span_id=event.parent_span_id, agent_id=event.agent_id,
        sources=sources,
        actual_spend_usd=None if cost is None or subscription else cost.amount,
        subscription_value_usd=(
            cost.subscription_equivalent_amount if cost is not None and subscription else None
        ),
        cost_status=None if cost is None else cost.cost_status,
    )


def _token_total() -> Any:
    """All six token counters of an attempt."""
    event = models.UsageEventV2
    return (
        event.input_tokens + event.output_tokens + event.cache_read_tokens
        + event.cache_write_short_tokens + event.cache_write_long_tokens
        + event.reasoning_tokens
    )


async def _request_rows(
    session: AsyncSession, requests: Sequence[models.LogicalRequest]
) -> list[RequestRow]:
    """Build request rows, summing the attempts of all of them in one query."""
    if not requests:
        return []
    event = models.UsageEventV2
    statement = (
        select(
            event.provider, event.logical_request_id,
            func.coalesce(func.sum(_token_total()), 0), func.sum(event.cost_usd),
            *cost_sum_columns(),
        )
        .join(models.ComputedCost, active_cost_join(models.UsageEventV2), isouter=True)
        .where(
            *_ATTEMPT_BY_ID,
            event.logical_request_id.in_([r.logical_request_id for r in requests]),
        )
        .group_by(event.provider, event.logical_request_id)
    )
    totals = {(str(r[0]), str(r[1])): r for r in (await session.execute(statement)).all()}
    return [
        _request_row(request, totals.get((request.provider, request.logical_request_id)))
        for request in requests
    ]


async def list_requests(
    session: AsyncSession,
    start: datetime,
    end: datetime,
    routing_policy: str | None,
    fallback_only: bool,
    cursor: str | None,
    limit: int,
) -> Page:
    """Keyset-paginated logical requests with attempt-chain aggregates."""
    lr = models.LogicalRequest
    statement = select(lr).where(lr.ts_last >= start, lr.ts_last <= end)
    if routing_policy is not None:
        statement = statement.where(lr.routing_policy == routing_policy)
    if fallback_only:
        statement = statement.where(lr.fallback_count > 0)
    if cursor is not None:
        value, row_id = decode_cursor(cursor)
        statement = statement.where(
            keyset_condition(
                lr.ts_last, lr.logical_request_id,
                datetime.fromisoformat(str(value)), row_id, descending=True,
            )
        )
    statement = statement.order_by(lr.ts_last.desc(), lr.logical_request_id.desc()).limit(
        limit + 1
    )
    requests = (await session.execute(statement)).scalars().all()
    rows = await _request_rows(session, requests)
    return build_page(
        rows, limit, lambda r: encode_cursor(r.ts_last, r.logical_request_id)
    )


def _request_row(request: models.LogicalRequest, totals: Any | None) -> RequestRow:
    costs = CostSums() if totals is None else read_cost_sums(totals[4:7])
    return RequestRow(
        provider=request.provider, logical_request_id=request.logical_request_id,
        requested_model=request.requested_model, session_id=request.session_id,
        routing_policy=request.routing_policy, routing_reason=request.routing_reason,
        attempt_count=request.attempt_count, fallback_count=request.fallback_count,
        winning_attempt_id=request.winning_attempt_id, ts_first=request.ts_first,
        ts_last=request.ts_last,
        total_tokens=0 if totals is None else int(totals[2] or 0),
        cost_usd=None if totals is None else as_money(totals[3]),
        actual_spend_usd=costs.actual_spend_usd,
        subscription_value_usd=costs.subscription_value_usd,
        unpriced_event_count=costs.unpriced_event_count,
    )


async def request_detail(
    session: AsyncSession, provider: str, logical_request_id: str
) -> RequestDetail | None:
    """A logical request with its attempts ordered by sequence for the drilldown."""
    request = await session.get(models.LogicalRequest, (provider, logical_request_id))
    if request is None:
        return None
    event = models.UsageEventV2
    src = models.Source
    statement = (
        select(event, func.coalesce(src.name, "").label("source"))
        .join(src, src.id == event.source_id, isouter=True)
        .where(
            event.provider == provider,
            event.logical_request_id == logical_request_id,
            event.event_kind == "attempt",
            event.finality == "final",
        )
        .order_by(event.sequence.asc(), event.ts_started.asc())
    )
    attempts = await _attempt_rows(session, (await session.execute(statement)).all())
    (row,) = await _request_rows(session, [request])
    return RequestDetail(request=row, attempts=attempts)


async def list_sessions(
    session: AsyncSession,
    start: datetime,
    end: datetime,
    filters: QueryFilters,
    cursor: str | None,
    limit: int,
) -> Page:
    """Keyset-paginated session rollups by scoped identity (provider, source, session)."""
    event = models.UsageEventV2
    src = models.Source
    source_name = func.coalesce(src.name, "").label("source")
    session_key = func.coalesce(event.session_id, "").label("session")
    total = _token_total()
    statement = (
        select(
            event.provider, source_name, session_key,
            func.count(), func.coalesce(func.sum(total), 0), func.sum(event.cost_usd),
            func.min(event.ts_started), func.max(event.ts_started),
        )
        .join(src, src.id == event.source_id, isouter=True)
        .where(*_ATTEMPT, event.ts_started >= start, event.ts_started <= end)
    )
    statement = _apply_attempt_filters(statement, filters)
    statement = statement.group_by(event.provider, source_name, session_key)
    # Grouped sessions have no stable keyset, so paginate by offset (the range is
    # bounded); the cursor carries the next offset.
    offset = _cursor_offset(cursor)
    statement = (
        statement.order_by(event.provider, source_name, session_key)
        .offset(offset)
        .limit(limit + 1)
    )
    raw = (await session.execute(statement)).all()
    in_range = _apply_attempt_filters(
        select().where(*_ATTEMPT, event.ts_started >= start, event.ts_started <= end),
        filters,
    ).whereclause
    details = await _session_details(session, in_range, [str(r[2]) for r in raw])
    rows = [
        SessionRow(
            scoped_id=scoped_session_id(str(r[0]), str(r[1]), str(r[2])),
            provider=str(r[0]), source=str(r[1]), session_id=str(r[2]),
            attempt_count=int(r[3] or 0), total_tokens=int(r[4] or 0),
            cost_usd=as_money(r[5]),
            ts_first=r[6], ts_last=r[7],
            primary_project=detail.primary_project,
            actual_spend_usd=detail.costs.actual_spend_usd,
            subscription_value_usd=detail.costs.subscription_value_usd,
            unpriced_event_count=detail.costs.unpriced_event_count,
        )
        for r in raw
        for detail in [details.get((str(r[0]), str(r[1]), str(r[2])), _SessionDetail())]
    ]
    return build_page(rows, limit, lambda r: encode_cursor("", offset + limit))


@dataclass(frozen=True)
class _SessionDetail:
    """What a session row needs beyond its token totals."""

    primary_project: str | None = None
    costs: CostSums = field(default_factory=CostSums)


async def _session_details(
    session: AsyncSession, condition: Any, session_ids: Sequence[str]
) -> dict[tuple[str, str, str], _SessionDetail]:
    """Costs and dominant project (most tokens) of the given sessions.

    One aggregate for the whole page, limited to its ``session_ids`` so that only
    their attempts are joined to the costs. ``condition`` is the filter the page
    itself used. A session with no attributed project maps to ``None``, and so
    does the group of attempts without a session id.
    """
    if not session_ids:
        return {}
    event = models.UsageEventV2
    src = models.Source
    source_name = func.coalesce(src.name, "")
    session_key = func.coalesce(event.session_id, "")
    named: Any = event.session_id.in_([key for key in session_ids if key])
    if "" in session_ids:
        named = or_(named, event.session_id.is_(None), event.session_id == "")
    statement = (
        select(
            event.provider, source_name, session_key, event.project,
            func.coalesce(func.sum(_token_total()), 0), *cost_sum_columns(),
        )
        .join(src, src.id == event.source_id, isouter=True)
        .join(models.ComputedCost, active_cost_join(models.UsageEventV2), isouter=True)
        .where(condition, named)
        .group_by(event.provider, source_name, session_key, event.project)
    )
    best: dict[tuple[str, str, str], int] = {}
    details: dict[tuple[str, str, str], _SessionDetail] = {}
    for row in (await session.execute(statement)).all():
        key = (str(row[0]), str(row[1]), str(row[2]))
        tokens = int(row[4] or 0)
        known = details.get(key, _SessionDetail())
        project = known.primary_project
        if key not in best or tokens > best[key]:
            best[key] = tokens
            project = (row[3] or None) if key[2] else None
        details[key] = _SessionDetail(project, known.costs.plus(read_cost_sums(row[5:8])))
    return details


def _cursor_offset(cursor: str | None) -> int:
    """Decode an offset cursor (0 when absent or malformed value)."""
    if cursor is None:
        return 0
    _, offset = decode_cursor(cursor)
    return offset if isinstance(offset, int) else 0


async def session_detail(
    session: AsyncSession, provider: str, source: str, session_id: str
) -> SessionRow | None:
    """One session rollup by its scoped identity, or None if it has no attempts."""
    event = models.UsageEventV2
    src = models.Source
    total = _token_total()
    row = (
        await session.execute(
            select(
                func.count(), func.coalesce(func.sum(total), 0), func.sum(event.cost_usd),
                func.min(event.ts_started), func.max(event.ts_started),
            )
            .join(src, src.id == event.source_id, isouter=True)
            .where(
                *_ATTEMPT, event.provider == provider,
                func.coalesce(event.session_id, "") == session_id,
                func.coalesce(src.name, "") == source,
            )
        )
    ).one()
    if not row[0]:
        return None
    condition = and_(
        *_ATTEMPT_BY_ID, event.provider == provider, func.coalesce(src.name, "") == source
    )
    details = await _session_details(session, condition, [session_id])
    detail = details.get((provider, source, session_id), _SessionDetail())
    return SessionRow(
        scoped_id=scoped_session_id(provider, source, session_id),
        provider=provider, source=source, session_id=session_id,
        attempt_count=int(row[0]), total_tokens=int(row[1] or 0),
        cost_usd=as_money(row[2]),
        ts_first=row[3], ts_last=row[4],
        primary_project=detail.primary_project,
        actual_spend_usd=detail.costs.actual_spend_usd,
        subscription_value_usd=detail.costs.subscription_value_usd,
        unpriced_event_count=detail.costs.unpriced_event_count,
    )
