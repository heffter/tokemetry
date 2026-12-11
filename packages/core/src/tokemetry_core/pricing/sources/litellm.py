"""Transform LiteLLM's price database into v2 rate-card rows (FR-PRICE-021).

LiteLLM's ``model_prices_and_context_window.json`` mirrors provider pricing as
USD *per single token*, which is exactly the ``rate_cards`` unit-price grain, so
no per-MTok scaling is needed here (unlike the v1 ``PriceRow`` transform). For
each model, only the token unit types the provider's v2 strategy actually bills
are emitted (:meth:`~tokemetry_core.interfaces.ProviderPricingStrategyV2.emitted_token_units`),
so OpenAI's cached input becomes a ``cache_read_token`` rate without inventing
Anthropic cache-write TTL tiers it never bills (FR-DIM-006).

Anthropic cache multipliers relative to base input price -- 5-minute write 1.25x,
1-hour write 2x, read 0.1x -- are applied as fallbacks when the source lacks an
explicit cache price, so a model's emitted units always carry a rate.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from tokemetry_core.pricing.sources.rate_card import RateCardRow
from tokemetry_core.pricing.strategies.defaults import default_v2_pricing_registry

#: Fallback multipliers on base input price (Anthropic-documented ratios).
_SHORT_WRITE_MULTIPLIER = Decimal("1.25")
_LONG_WRITE_MULTIPLIER = Decimal("2")
_CACHE_READ_MULTIPLIER = Decimal("0.1")

#: unit_type -> (LiteLLM source key, fallback multiplier on base input | None).
#: input/output have no fallback: a model missing either is skipped entirely.
_UNIT_SOURCE: dict[str, tuple[str, Decimal | None]] = {
    "input_token": ("input_cost_per_token", None),
    "output_token": ("output_cost_per_token", None),
    "cache_read_token": ("cache_read_input_token_cost", _CACHE_READ_MULTIPLIER),
    "cache_write_short_token": ("cache_creation_input_token_cost", _SHORT_WRITE_MULTIPLIER),
    "cache_write_long_token": (
        "cache_creation_input_token_cost_above_1hr",
        _LONG_WRITE_MULTIPLIER,
    ),
}

#: LiteLLM provider -> (Tokemetry provider, key prefix LiteLLM uses for it).
#: Gemini API and Z.ai entries are keyed ``gemini/<model>`` and ``zai/<model>``;
#: the prefix is stripped so rows carry the id clients report. Gemini maps to
#: ``google``, the provider id gateways (aiProviderProxy) report for it.
_PROVIDER_IMPORTS: dict[str, tuple[str, str]] = {
    "anthropic": ("anthropic", ""),
    "openai": ("openai", ""),
    "gemini": ("google", "gemini/"),
    "zai": ("zai", "zai/"),
}

#: LiteLLM providers this transform imports. Curated official rows (Z.ai, Amazon
#: Ergo) carry a higher priority and win at the same grain.
DEFAULT_LITELLM_PROVIDERS: tuple[str, ...] = tuple(_PROVIDER_IMPORTS)

#: A platform alias of a canonical id: a vendor or region prefix ending in a dot
#: before a letter (``anthropic.claude-...``, ``us.anthropic.claude-...``). A dot
#: inside a version number (``gpt-5.5``, ``glm-5.2``) is not one.
_PLATFORM_ALIAS = re.compile(r"^[a-z][a-z0-9-]*\.[a-z]")


def _canonical_id(model_id: str, prefix: str) -> str | None:
    """Return the provider's canonical model id, or None for a platform alias."""
    if prefix and model_id.startswith(prefix):
        model_id = model_id[len(prefix) :]
    if "/" in model_id or _PLATFORM_ALIAS.match(model_id):
        return None
    return model_id


def _per_token(value: Any) -> Decimal | None:
    """Read a per-token USD price from a source value, or None if absent."""
    if value is None:
        return None
    return Decimal(str(value))


def rate_cards_from_litellm(
    data: dict[str, Any],
    effective_from: date,
    verified_at: datetime | None = None,
    providers: Iterable[str] = DEFAULT_LITELLM_PROVIDERS,
) -> list[RateCardRow]:
    """Build ``litellm``-sourced rate-card rows from a LiteLLM price database.

    Args:
        data: Parsed ``model_prices_and_context_window.json`` content.
        effective_from: Date the resulting rows become effective.
        verified_at: When the source was fetched (stamped on every row).
        providers: LiteLLM provider ids to import.

    Returns:
        One row per (model, emitted unit type) for models that carry both an
        input and output price. Platform aliases (Bedrock ``anthropic....``,
        other platforms' ``vertex_ai/...``) are skipped; only the provider's
        canonical ids are imported, under the Tokemetry provider id.
    """
    registry = default_v2_pricing_registry()
    wanted = set(providers)
    rows: list[RateCardRow] = []
    for model_id, entry in data.items():
        if not isinstance(entry, dict):
            continue
        source_provider = entry.get("litellm_provider")
        if source_provider not in wanted or source_provider not in _PROVIDER_IMPORTS:
            continue
        provider, prefix = _PROVIDER_IMPORTS[source_provider]
        native_model = _canonical_id(model_id, prefix)
        if native_model is None:
            continue
        input_price = _per_token(entry.get("input_cost_per_token"))
        output_price = _per_token(entry.get("output_cost_per_token"))
        if input_price is None or output_price is None:
            continue
        emitted = registry.pricing_v2(provider).emitted_token_units()
        for unit_type, (source_key, multiplier) in _UNIT_SOURCE.items():
            if unit_type not in emitted:
                continue
            price = _per_token(entry.get(source_key))
            if price is None:
                if multiplier is None:
                    continue  # required base unit already validated above
                price = input_price * multiplier
            rows.append(
                RateCardRow(
                    provider=provider,
                    native_model=native_model,
                    unit_type=unit_type,
                    effective_from=effective_from,
                    unit_price=price,
                    source="litellm",
                    verified_at=verified_at,
                )
            )
    return rows
