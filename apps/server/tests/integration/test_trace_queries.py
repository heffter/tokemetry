"""Trace query service: attempts, logical requests, sessions (Task 66.5)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from conftest import make_v1_event
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_server.db import models
from tokemetry_server.services.computed_costs import record_cost
from tokemetry_server.services.query_framework import QueryFilters
from tokemetry_server.services.trace_queries import (
    list_attempts,
    list_requests,
    list_sessions,
    request_detail,
    scoped_session_id,
    session_detail,
)

_TS = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
_START = datetime(2026, 7, 1, tzinfo=UTC)
_END = datetime(2026, 8, 1, tzinfo=UTC)
_NONE = QueryFilters()


def _attempt(
    session: AsyncSession, event_id: str, *, ts: datetime = _TS, sequence: int = 0,
    **fields: Any,
) -> models.UsageEventV2:
    event = make_v1_event(
        provider="anthropic", event_id=event_id, model="claude-sonnet-4-5", ts=ts, **fields
    )
    event.sequence = sequence
    session.add(event)
    return event


def _logical(
    session: AsyncSession, logical_request_id: str, **fields: Any
) -> None:
    defaults: dict[str, Any] = {
        "provider": "anthropic", "logical_request_id": logical_request_id,
        "requested_model": "claude-sonnet-4-5", "session_id": "s1",
        "attempt_count": 1, "fallback_count": 0, "ts_first": _TS, "ts_last": _TS,
    }
    defaults.update(fields)
    session.add(models.LogicalRequest(**defaults))


async def test_list_attempts_keyset_pagination(async_session: AsyncSession) -> None:
    for i in range(3):
        _attempt(async_session, f"e{i}", ts=_TS + timedelta(minutes=i))
    await async_session.commit()

    page1 = await list_attempts(async_session, _START, _END, _NONE, None, None, 2)
    assert [a.event_id for a in page1.items] == ["e2", "e1"]  # newest first
    assert page1.next_cursor is not None

    page2 = await list_attempts(async_session, _START, _END, _NONE, None, page1.next_cursor, 2)
    assert [a.event_id for a in page2.items] == ["e0"]
    assert page2.next_cursor is None


async def test_list_attempts_filter_by_logical_request(async_session: AsyncSession) -> None:
    _attempt(async_session, "e1", logical_request_id="lr1")
    _attempt(async_session, "e2", logical_request_id="lr2")
    await async_session.commit()

    page = await list_attempts(async_session, _START, _END, _NONE, "lr1", None, 50)
    assert [a.event_id for a in page.items] == ["e1"]


async def test_request_detail_orders_attempts_and_totals(
    async_session: AsyncSession,
) -> None:
    _attempt(async_session, "e2", logical_request_id="lr1", sequence=1, input_tokens=200)
    _attempt(async_session, "e1", logical_request_id="lr1", sequence=0, input_tokens=100)
    _logical(async_session, "lr1", attempt_count=2, fallback_count=1, winning_attempt_id="e2")
    await async_session.commit()

    detail = await request_detail(async_session, "anthropic", "lr1")
    assert detail is not None
    assert [a.event_id for a in detail.attempts] == ["e1", "e2"]  # by sequence
    assert detail.request.winning_attempt_id == "e2"
    assert detail.request.total_tokens == 300  # summed from attempts
    assert detail.request.fallback_count == 1


async def test_request_detail_unknown_is_none(async_session: AsyncSession) -> None:
    assert await request_detail(async_session, "anthropic", "nope") is None


async def test_list_requests_fallback_filter(async_session: AsyncSession) -> None:
    _logical(async_session, "lr-plain", fallback_count=0)
    _logical(async_session, "lr-fb", fallback_count=2)
    await async_session.commit()

    page = await list_requests(async_session, _START, _END, None, True, None, 50)
    assert [r.logical_request_id for r in page.items] == ["lr-fb"]


async def test_sessions_scoped_identity_and_detail(async_session: AsyncSession) -> None:
    _attempt(async_session, "e1", session_id="sess-9", input_tokens=100)
    _attempt(async_session, "e2", session_id="sess-9", input_tokens=50)
    await async_session.commit()

    page = await list_sessions(async_session, _START, _END, _NONE, None, 50)
    assert len(page.items) == 1
    row = page.items[0]
    assert row.session_id == "sess-9" and row.attempt_count == 2
    assert row.total_tokens == 150
    assert row.scoped_id == scoped_session_id("anthropic", "", "sess-9")

    detail = await session_detail(async_session, "anthropic", "", "sess-9")
    assert detail is not None and detail.attempt_count == 2


async def test_session_detail_unknown_is_none(async_session: AsyncSession) -> None:
    assert await session_detail(async_session, "anthropic", "", "ghost") is None


async def _cost(
    session: AsyncSession, event_id: str, *, spend: str | None = None, value: str | None = None,
    status: str = "priced", version: str = "v1",
) -> None:
    """Record an active cost: API spend, or the value of subscription usage."""
    await record_cost(
        session, "anthropic", event_id, cost_status=status, pricing_version=version,
        amount=None if spend is None else Decimal(spend),
        billing_mode="api_billed" if value is None else "subscription",
        subscription_equivalent_amount=None if value is None else Decimal(value),
    )


@contextmanager
def _statements(session: AsyncSession) -> Iterator[list[str]]:
    """Collect the SQL statements that run inside the block."""
    engine = session.get_bind()
    seen: list[str] = []

    def record(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        seen.append(statement)

    sa_event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa_event.remove(engine, "before_cursor_execute", record)


async def test_attempts_report_spend_and_subscription_value_apart(
    async_session: AsyncSession,
) -> None:
    # As v2 ingest leaves them: the old cost_usd column is empty.
    for event_id in ("api", "plan", "noprice", "pending"):
        _attempt(async_session, event_id)
    await async_session.commit()
    await _cost(async_session, "api", spend="9", version="old")  # replaced below
    await _cost(async_session, "api", spend="0.25")
    await _cost(async_session, "plan", value="1.50")
    await _cost(async_session, "noprice", status="unpriced")
    await async_session.commit()

    page = await list_attempts(async_session, _START, _END, _NONE, None, None, 50)
    seen = {
        a.event_id: (a.actual_spend_usd, a.subscription_value_usd, a.cost_status)
        for a in page.items
    }
    assert seen == {
        "api": (Decimal("0.25"), None, "priced"),
        "plan": (None, Decimal("1.50"), "priced"),
        "noprice": (None, None, "unpriced"),
        "pending": (None, None, None),
    }


async def test_requests_sum_the_costs_of_their_attempts(async_session: AsyncSession) -> None:
    for event_id in ("e1", "e2", "e3", "e4"):
        _attempt(async_session, event_id, logical_request_id="lr1", input_tokens=10)
    _attempt(async_session, "other", logical_request_id="lr2")
    _logical(async_session, "lr1", attempt_count=4)
    _logical(async_session, "lr2")
    await async_session.commit()
    await _cost(async_session, "e1", spend="0.25")
    await _cost(async_session, "e2", spend="0.50")
    await _cost(async_session, "e3", value="2")
    await _cost(async_session, "e4", status="unpriced")
    await async_session.commit()

    page = await list_requests(async_session, _START, _END, None, False, None, 50)
    by_id = {r.logical_request_id: r for r in page.items}
    first = by_id["lr1"]
    assert (first.actual_spend_usd, first.subscription_value_usd) == (
        Decimal("0.75"), Decimal("2"),
    )
    assert (first.total_tokens, first.unpriced_event_count) == (40, 1)
    assert by_id["lr2"].actual_spend_usd is None  # not calculated yet, not $0

    detail = await request_detail(async_session, "anthropic", "lr1")
    assert detail is not None and detail.request == first


async def test_sessions_sum_costs_over_projects_and_keep_the_main_project(
    async_session: AsyncSession,
) -> None:
    _attempt(async_session, "e1", session_id="s1", project="big", input_tokens=100)
    _attempt(async_session, "e2", session_id="s1", project="small", input_tokens=1)
    _attempt(async_session, "e3", session_id="s1", project="small", input_tokens=1)
    _attempt(async_session, "e4", session_id=None, input_tokens=5)
    _attempt(async_session, "late", session_id="s1", ts=_END + timedelta(days=1))
    await async_session.commit()
    await _cost(async_session, "e1", spend="0.25")
    await _cost(async_session, "e2", spend="0.50")
    await _cost(async_session, "e3", value="2")
    await _cost(async_session, "e4", spend="0.10")
    await _cost(async_session, "late", spend="100")
    await async_session.commit()

    page = await list_sessions(async_session, _START, _END, _NONE, None, 50)
    rows = {r.session_id: r for r in page.items}
    assert rows["s1"].actual_spend_usd == Decimal("0.75")
    assert rows["s1"].subscription_value_usd == Decimal("2")
    assert rows["s1"].primary_project == "big"
    assert rows[""].actual_spend_usd == Decimal("0.1")

    small = QueryFilters(project="small")
    (scoped,) = (await list_sessions(async_session, _START, _END, small, None, 50)).items
    assert scoped.actual_spend_usd == Decimal("0.5")

    detail = await session_detail(async_session, "anthropic", "", "s1")
    assert detail is not None
    assert detail.actual_spend_usd == Decimal("100.75")  # the whole session
    assert detail.primary_project == "big"


async def test_page_size_does_not_change_the_number_of_queries(
    async_session: AsyncSession,
) -> None:
    for i in range(30):
        _attempt(async_session, f"e{i}", logical_request_id=f"lr{i}", session_id=f"s{i}")
        _logical(async_session, f"lr{i}")
    await async_session.commit()

    counts = []
    for limit in (2, 30):
        with _statements(async_session) as seen:
            await list_attempts(async_session, _START, _END, _NONE, None, None, limit)
            await list_requests(async_session, _START, _END, None, False, None, limit)
            await list_sessions(async_session, _START, _END, _NONE, None, limit)
        counts.append(len(seen))
    assert counts[0] == counts[1] <= 7


async def test_request_totals_look_up_the_request_ids(async_session: AsyncSession) -> None:
    # With 150,000 events SQLite needed 48 s for one page: it walked the index of
    # all attempts for every request instead of the one of the request ids.
    _logical(async_session, "lr1")
    await async_session.commit()
    with _statements(async_session) as seen:
        await list_requests(async_session, _START, _END, None, False, None, 50)
    connection = await async_session.connection()
    if connection.dialect.name != "sqlite":
        return
    statement = next(sql for sql in seen if "computed_costs" in sql)
    parameters = ("x",) * statement.count("?")
    plan = await connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
    assert "ix_usage_events_v2_logical_request_id" in str(plan.all())
