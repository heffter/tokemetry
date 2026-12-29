"""Fetch and persist Anthropic prices from LiteLLM's public price database.

The fetch is isolated here (the only network dependency of pricing) so it is
easy to mock. Parsing/transformation lives in
``tokemetry_core.pricing.litellm``; persistence in ``pricing_repo``.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

import httpx
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.pricing.litellm import price_rows_from_litellm
from tokemetry_core.pricing.sources.curated import curated_rate_cards
from tokemetry_core.pricing.sources.litellm import rate_cards_from_litellm
from tokemetry_core.pricing.sources.rate_card import RateCardRow

from tokemetry_server.db import models
from tokemetry_server.services.pricing_repo import upsert_price_rows

#: Sources of v1 price rows that come from a list and not from the owner.
_LIST_SOURCES = frozenset({"default", "litellm"})

#: Canonical raw URL of LiteLLM's machine-readable price database.
LITELLM_PRICES_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/"
    "model_prices_and_context_window.json"
)


#: Largest price database accepted, in bytes. It was 7 MB in December 2026.
MAX_PRICE_LIST_BYTES = 40_000_000


class PriceListError(Exception):
    """The price list could not be fetched, or is not one."""


async def fetch_litellm_prices(client: httpx.AsyncClient) -> dict[str, object]:
    """Fetch and parse the LiteLLM price database JSON.

    Raises:
        PriceListError: On a network failure, an error status, or a body that is
            too large or not a price list.
    """
    body = bytearray()
    try:
        async with client.stream("GET", LITELLM_PRICES_URL, timeout=60.0) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_PRICE_LIST_BYTES:
                    raise PriceListError("the price list is too large")
        data = json.loads(body)
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        raise PriceListError(f"cannot read the price list: {type(exc).__name__}") from exc
    if not isinstance(data, dict) or not data:
        raise PriceListError("the price list has an unknown form")
    return data


async def sync_anthropic_pricing(
    session: AsyncSession,
    dialect_name: str,
    data: dict[str, object],
    effective_date: date,
) -> int:
    """Transform LiteLLM data and upsert Anthropic price rows.

    Args:
        session: Active session (caller owns the transaction).
        dialect_name: Dialect for the upsert syntax.
        data: Parsed LiteLLM price database.
        effective_date: Date the synced prices become effective.

    Returns:
        Number of price rows written.
    """
    rows = price_rows_from_litellm(data, effective_date, provider="anthropic")
    count = await upsert_price_rows(session, dialect_name, rows, source="litellm")
    logger.info("synced {} Anthropic price rows from LiteLLM", count)
    return count


async def sync_anthropic_models(
    session: AsyncSession,
    data: dict[str, Any],
    names: set[str],
    first_day: date,
    today: date,
) -> None:
    """Carry changed Anthropic prices over into the v1 price table.

    That table prices v1 usage until the cost worker was there, and fills the
    price list of ``/api/v1/pricing``. The same rules as for the rate cards: a
    model's first row covers its past, a change applies from today, and a row of
    the owner stays.
    """
    if not names:
        return
    table = models.Pricing
    stored: dict[str, set[str]] = {}
    for model, source in await session.execute(
        select(table.model, table.source).where(
            table.provider == "anthropic", table.model.in_(names)
        )
    ):
        stored.setdefault(model, set()).add(source)
    listed = {name: data[name] for name in names if name in data}
    dialect = session.get_bind().dialect.name
    for day, chosen in (
        (first_day, {name for name in listed if name not in stored}),
        (today, {name for name in listed if stored.get(name, {"manual"}) <= _LIST_SOURCES}),
    ):
        rows = price_rows_from_litellm({name: listed[name] for name in chosen}, day)
        await upsert_price_rows(session, dialect, rows, source="litellm")


def import_rate_cards_from_data(
    data: dict[str, Any], effective_from: date, verified_at: datetime | None
) -> list[RateCardRow]:
    """Build the v2 rate-card import set: LiteLLM rows plus curated official rows.

    LiteLLM covers Anthropic, OpenAI, Google, Z.ai and the API providers a
    gateway reaches (Together, OpenRouter, DeepSeek, Perplexity, xAI). The
    curated official source supplies Z.ai and Amazon Ergo on Bedrock (LiteLLM
    gaps) and any hand-verified overrides at a higher priority.
    """
    rows = rate_cards_from_litellm(data, effective_from, verified_at)
    rows.extend(curated_rate_cards(effective_from, verified_at))
    return rows
