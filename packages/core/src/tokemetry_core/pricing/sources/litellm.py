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
explicit cache price, so a model's emitted units always carry a rate. They are
not applied to providers reached through a gateway, whose discounts differ: a
cache price the source does not state stays unpriced there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from tokemetry_core.pricing.sources.rate_card import RateCardRow
from tokemetry_core.pricing.strategies.defaults import default_v2_pricing_registry

#: Decimal places of ``rate_cards.unit_price``.
_STORED_PRECISION = Decimal("1E-10")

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


#: The fields of an entry that the import reads; everything else is ignored.
SOURCE_FIELDS: tuple[str, ...] = (
    "litellm_provider",
    *(source_key for source_key, _ in _UNIT_SOURCE.values()),
)


@dataclass(frozen=True)
class _Import:
    """How one LiteLLM provider's entries become Tokemetry rows."""

    #: The provider id Tokemetry files events under.
    provider: str
    #: The key prefix LiteLLM uses; stripped, so rows carry the id clients report.
    prefix: str = ""
    #: Model ids name their vendor (``Qwen/Qwen3.5-9B``), so a slash left after
    #: the prefix is part of the id and not another platform's prefix.
    vendor_ids: bool = False
    #: Derive a missing cache price from the input price.
    cache_fallback: bool = True
    #: The platform's own ids start with a vendor or region and a dot
    #: (``us.anthropic.claude-...``); they are the ids clients report.
    dotted_ids: bool = False


#: LiteLLM provider -> import rule. Provider ids are the ones gateways
#: (aiProviderProxy) report: ``google`` for Gemini, ``together`` for Together.
_PROVIDER_IMPORTS: dict[str, _Import] = {
    "anthropic": _Import("anthropic"),
    "openai": _Import("openai"),
    "gemini": _Import("google", "gemini/"),
    "zai": _Import("zai", "zai/"),
    "together_ai": _Import("together", "together_ai/", vendor_ids=True, cache_fallback=False),
    "openrouter": _Import("openrouter", "openrouter/", vendor_ids=True, cache_fallback=False),
    "deepseek": _Import("deepseek", "deepseek/", cache_fallback=False),
    "perplexity": _Import("perplexity", "perplexity/", vendor_ids=True, cache_fallback=False),
    "xai": _Import("xai", "xai/", cache_fallback=False),
    "mistral": _Import("mistral", "mistral/", cache_fallback=False),
    "groq": _Import("groq", "groq/", vendor_ids=True, cache_fallback=False),
    "moonshot": _Import("moonshot", "moonshot/", cache_fallback=False),
    "cohere_chat": _Import("cohere", cache_fallback=False),
    "azure": _Import("azure", "azure/", cache_fallback=False),
    "bedrock": _Import("bedrock", cache_fallback=False, dotted_ids=True),
    "bedrock_converse": _Import("bedrock", cache_fallback=False, dotted_ids=True),
    "vertex_ai": _Import("vertex", "vertex_ai/", cache_fallback=False),
    "vertex_ai-language-models": _Import("vertex", "vertex_ai/", cache_fallback=False),
    "vertex_ai-anthropic_models": _Import("vertex", "vertex_ai/", cache_fallback=False),
    "vertex_ai-mistral_models": _Import("vertex", "vertex_ai/", cache_fallback=False),
}

#: LiteLLM providers this transform imports. Curated official rows (Z.ai, Amazon
#: Ergo) carry a higher priority and win at the same grain.
DEFAULT_LITELLM_PROVIDERS: tuple[str, ...] = tuple(_PROVIDER_IMPORTS)

#: A platform alias of a canonical id: a vendor or region prefix ending in a dot
#: before a letter (``anthropic.claude-...``, ``us.anthropic.claude-...``). A dot
#: inside a version number (``gpt-5.5``, ``glm-5.2``) is not one.
_PLATFORM_ALIAS = re.compile(r"^[a-z][a-z0-9-]*\.[a-z]")


def _canonical_id(model_id: str, rule: _Import) -> str | None:
    """Return the provider's canonical model id, or None for a platform alias."""
    prefixed = bool(rule.prefix) and model_id.startswith(rule.prefix)
    if prefixed:
        model_id = model_id[len(rule.prefix) :]
        if rule.vendor_ids:
            return model_id
    if "/" in model_id:
        return None
    if _PLATFORM_ALIAS.match(model_id) and not rule.dotted_ids:
        return None
    return model_id


def _per_token(value: Any) -> Decimal | None:
    """Read a per-token USD price, or None if there is none that can be read.

    Rounded to the precision that rate cards are stored with; otherwise a listed
    price with more digits would look changed at every import.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        price = Decimal(str(value))
        return price.quantize(_STORED_PRECISION) if price.is_finite() else price
    except InvalidOperation:
        return None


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
    taken: set[tuple[str, str, str]] = set()
    for model_id, entry in data.items():
        if not isinstance(entry, dict):
            continue
        source_provider = entry.get("litellm_provider")
        if not isinstance(source_provider, str):
            continue
        if source_provider not in wanted or source_provider not in _PROVIDER_IMPORTS:
            continue
        rule = _PROVIDER_IMPORTS[source_provider]
        provider = rule.provider
        native_model = _canonical_id(model_id, rule)
        if native_model is None:
            continue
        # DeepSeek's models are listed with and without the prefix; one row each.
        if rule.prefix and model_id == native_model and f"{rule.prefix}{model_id}" in data:
            continue
        input_price = _per_token(entry.get("input_cost_per_token"))
        output_price = _per_token(entry.get("output_cost_per_token"))
        if input_price is None or output_price is None:
            continue
        if input_price == output_price == 0 and not native_model.endswith(":free"):
            continue  # the list has no price for it; it is not free
        emitted = registry.pricing_v2(provider).emitted_token_units()
        for unit_type, (source_key, multiplier) in _UNIT_SOURCE.items():
            if unit_type not in emitted:
                continue
            if (provider, native_model, unit_type) in taken:
                continue  # several entries of the list can mean the same model
            price = _per_token(entry.get(source_key))
            if price is None:
                if multiplier is None or not rule.cache_fallback:
                    continue  # base units are validated above; no price is guessed
                price = (input_price * multiplier).quantize(_STORED_PRECISION)
            taken.add((provider, native_model, unit_type))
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
