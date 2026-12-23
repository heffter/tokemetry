"""Rate-card price source transforms: LiteLLM and curated official (Task 64.9)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from tokemetry_core.pricing.sources.curated import OFFICIAL_PRIORITY, curated_rate_cards
from tokemetry_core.pricing.sources.litellm import rate_cards_from_litellm
from tokemetry_core.pricing.sources.rate_card import RateCardRow

_EFFECTIVE = date(2026, 7, 1)
_VERIFIED = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)

_FIXTURE: dict[str, Any] = {
    "claude-opus-4-5": {
        "litellm_provider": "anthropic",
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
    },
    "claude-fable-5": {  # no cache prices -> fallback multipliers
        "litellm_provider": "anthropic",
        "input_cost_per_token": 7e-06,
        "output_cost_per_token": 3.5e-05,
    },
    "gpt-5": {
        "litellm_provider": "openai",
        "input_cost_per_token": 1e-06,
        "output_cost_per_token": 4e-06,
    },
    "anthropic.claude-opus-4-5-v1:0": {  # Bedrock alias -> skipped (dot in id)
        "litellm_provider": "anthropic",
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
    },
    "half-priced": {  # missing output price -> skipped
        "litellm_provider": "anthropic",
        "input_cost_per_token": 1e-06,
    },
    "sample_spec": "not-a-model-entry",  # non-dict -> skipped
}

#: Entries shaped like the 2026-12 LiteLLM database: dotted version numbers in
#: canonical ids, and Gemini / Z.ai keyed under their provider prefix.
_CURRENT: dict[str, Any] = {
    "gpt-5.5": {
        "litellm_provider": "openai",
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 3e-05,
        "cache_read_input_token_cost": 5e-07,
    },
    "gemini/gemini-3-flash-preview": {
        "litellm_provider": "gemini",
        "input_cost_per_token": 5e-07,
        "output_cost_per_token": 3e-06,
        "cache_read_input_token_cost": 5e-08,
    },
    "zai/glm-5.2": {
        "litellm_provider": "zai",
        "input_cost_per_token": 1.4e-06,
        "output_cost_per_token": 4.4e-06,
        "cache_read_input_token_cost": 2.6e-07,
    },
    "vertex_ai/gemini-3-flash-preview": {  # another platform -> skipped
        "litellm_provider": "vertex_ai",
        "input_cost_per_token": 5e-07,
        "output_cost_per_token": 3e-06,
    },
    "us.anthropic.claude-opus-5-5": {  # Bedrock inference profile -> skipped
        "litellm_provider": "anthropic",
        "input_cost_per_token": 4e-06,
        "output_cost_per_token": 2e-05,
    },
}


def _price(rows: list[RateCardRow], model: str, unit_type: str) -> Decimal:
    return next(r.unit_price for r in rows if r.native_model == model and r.unit_type == unit_type)


def _units(rows: list[RateCardRow], model: str) -> set[str]:
    return {r.unit_type for r in rows if r.native_model == model}


def test_anthropic_emits_five_units_with_cache_and_fallbacks() -> None:
    rows = rate_cards_from_litellm(_FIXTURE, _EFFECTIVE, _VERIFIED)
    assert _units(rows, "claude-opus-4-5") == {
        "input_token",
        "output_token",
        "cache_read_token",
        "cache_write_short_token",
        "cache_write_long_token",
    }
    assert _price(rows, "claude-opus-4-5", "input_token") == Decimal("0.000005")
    assert _price(rows, "claude-opus-4-5", "cache_read_token") == Decimal("0.0000005")
    assert _price(rows, "claude-opus-4-5", "cache_write_short_token") == Decimal("0.00000625")
    # long write absent in source -> fallback 2x base input
    assert _price(rows, "claude-opus-4-5", "cache_write_long_token") == Decimal("0.00001")


def test_missing_cache_prices_use_fallback_multipliers() -> None:
    rows = rate_cards_from_litellm(_FIXTURE, _EFFECTIVE, _VERIFIED)
    base = Decimal("0.000007")
    assert _price(rows, "claude-fable-5", "cache_read_token") == base * Decimal("0.1")
    assert _price(rows, "claude-fable-5", "cache_write_short_token") == base * Decimal("1.25")
    assert _price(rows, "claude-fable-5", "cache_write_long_token") == base * Decimal("2")


def test_openai_has_no_cache_write_tiers() -> None:
    rows = rate_cards_from_litellm(_FIXTURE, _EFFECTIVE, _VERIFIED)
    # OpenAI bills input/output/cached-input only; no TTL cache-write tiers.
    assert _units(rows, "gpt-5") == {"input_token", "output_token", "cache_read_token"}
    assert _price(rows, "gpt-5", "cache_read_token") == Decimal("0.0000001")  # fallback


def test_prefixed_and_incomplete_and_nondict_entries_are_skipped() -> None:
    rows = rate_cards_from_litellm(_FIXTURE, _EFFECTIVE, _VERIFIED)
    models = {r.native_model for r in rows}
    assert models == {"claude-opus-4-5", "claude-fable-5", "gpt-5"}


def test_rows_carry_litellm_source_and_verified_at() -> None:
    rows = rate_cards_from_litellm(_FIXTURE, _EFFECTIVE, _VERIFIED)
    assert all(r.source == "litellm" and r.priority == 0 for r in rows)
    assert all(r.verified_at == _VERIFIED and r.effective_from == _EFFECTIVE for r in rows)


def test_dotted_version_ids_are_imported() -> None:
    # gpt-5.5, glm-5.2 and gemini-3.1-* carry a dot in the version; only a
    # vendor prefix such as "anthropic." or "us.anthropic." marks an alias.
    rows = rate_cards_from_litellm(_CURRENT, _EFFECTIVE, _VERIFIED)
    assert _price(rows, "gpt-5.5", "input_token") == Decimal("0.000005")
    assert _price(rows, "gpt-5.5", "cache_read_token") == Decimal("5E-7")


def test_gemini_and_zai_are_imported_under_their_canonical_ids() -> None:
    rows = rate_cards_from_litellm(_CURRENT, _EFFECTIVE, _VERIFIED)
    by_model = {(r.provider, r.native_model) for r in rows}
    assert ("google", "gemini-3-flash-preview") in by_model
    assert ("zai", "glm-5.2") in by_model
    assert _price(rows, "glm-5.2", "output_token") == Decimal("0.0000044")
    # The Gemini row is the Gemini API's, not Vertex AI's.
    assert not any("/" in r.native_model for r in rows)


def test_other_platforms_and_inference_profiles_are_skipped() -> None:
    rows = rate_cards_from_litellm(_CURRENT, _EFFECTIVE, _VERIFIED)
    assert {r.native_model for r in rows} == {
        "gpt-5.5",
        "gemini-3-flash-preview",
        "glm-5.2",
    }


#: Providers a gateway reaches, keyed as LiteLLM keys them (2026-12).
_GATEWAY: dict[str, Any] = {
    key: {
        "litellm_provider": provider,
        "input_cost_per_token": 1e-06,
        "output_cost_per_token": 2e-06,
        **extra,
    }
    for key, provider, extra in [
        ("together_ai/Qwen/Qwen3.5-9B", "together_ai", {}),
        ("openrouter/openai/gpt-5-mini", "openrouter", {}),
        ("perplexity/sonar", "perplexity", {}),
        ("perplexity/openai/gpt-5", "perplexity", {}),
        ("xai/grok-4.3", "xai", {"cache_read_input_token_cost": 3e-07}),
        ("deepseek/deepseek-chat", "deepseek", {}),
        ("deepseek-chat", "deepseek", {"input_cost_per_token": 9e-06}),
        ("deepseek-flash", "deepseek", {}),
        ("gemini/other/gemini-3-flash", "gemini", {}),
    ]
}


def test_gateway_providers_are_imported_under_the_ids_the_gateway_reports() -> None:
    rows = rate_cards_from_litellm(_GATEWAY, _EFFECTIVE, _VERIFIED)
    assert {(r.provider, r.native_model) for r in rows} == {
        ("together", "Qwen/Qwen3.5-9B"),
        ("openrouter", "openai/gpt-5-mini"),
        ("perplexity", "sonar"),
        ("perplexity", "openai/gpt-5"),
        ("xai", "grok-4.3"),
        ("deepseek", "deepseek-chat"),
        ("deepseek", "deepseek-flash"),
        # A slash left in a Gemini key is still another platform's.
    }


def test_a_model_listed_with_and_without_its_prefix_gives_one_row_per_unit() -> None:
    rows = rate_cards_from_litellm(_GATEWAY, _EFFECTIVE, _VERIFIED)
    grain = [(r.provider, r.native_model, r.unit_type) for r in rows]
    assert len(grain) == len(set(grain))
    assert _price(rows, "deepseek-chat", "input_token") == Decimal("0.000001")


def test_no_cache_price_is_guessed_for_a_gateway_provider() -> None:
    rows = rate_cards_from_litellm(_GATEWAY, _EFFECTIVE, _VERIFIED)
    assert _units(rows, "Qwen/Qwen3.5-9B") == {"input_token", "output_token"}
    assert _units(rows, "grok-4.3") == {"input_token", "output_token", "cache_read_token"}
    assert _price(rows, "grok-4.3", "cache_read_token") == Decimal("3E-7")


def test_curated_supplies_zai_official_rows_at_higher_priority() -> None:
    rows = curated_rate_cards(_EFFECTIVE, _VERIFIED)
    assert {r.provider for r in rows} == {"zai", "bedrock"}
    assert all(r.source == "official" and r.priority == OFFICIAL_PRIORITY for r in rows)
    assert _units(rows, "glm-4.6") == {"input_token", "output_token", "cache_read_token"}
    assert _price(rows, "glm-4.6", "input_token") == Decimal("0.0000006")


def test_curated_supplies_amazon_ergo_on_bedrock() -> None:
    """Ergo is reached only through Bedrock inference profiles (model card).

    Per 1M tokens: US $1.10 in, $3.30 out, $0.033 cache read; global $1.00,
    $3.00, $0.03. Bedrock's OpenAI-compatible API reports no cache writes, so
    no cache-write unit is priced.
    """
    rows = curated_rate_cards(_EFFECTIVE, _VERIFIED)
    for model in ("us.amazon.ergo-1.0", "global.amazon.ergo-1.0"):
        assert _units(rows, model) == {"input_token", "output_token", "cache_read_token"}
        assert {r.provider for r in rows if r.native_model == model} == {"bedrock"}
    assert _price(rows, "us.amazon.ergo-1.0", "input_token") == Decimal("0.0000011")
    assert _price(rows, "us.amazon.ergo-1.0", "output_token") == Decimal("0.0000033")
    assert _price(rows, "us.amazon.ergo-1.0", "cache_read_token") == Decimal("0.000000033")
    assert _price(rows, "global.amazon.ergo-1.0", "input_token") == Decimal("0.000001")
    assert _price(rows, "global.amazon.ergo-1.0", "output_token") == Decimal("0.000003")
    assert _price(rows, "global.amazon.ergo-1.0", "cache_read_token") == Decimal("0.00000003")
