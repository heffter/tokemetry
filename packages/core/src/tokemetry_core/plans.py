"""Subscription plans that tools name in their local sign-in.

Prices are the public monthly list prices in USD (checked 2026-12-29). They are
suggestions: what somebody pays can differ by tax, currency or a yearly term. A
plan sold at several prices has none here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Plan:
    """One plan of a provider."""

    provider: str
    name: str
    price_monthly_usd: Decimal | None
    #: What the tools of the provider call it, in lower case.
    labels: tuple[str, ...]


KNOWN_PLANS: tuple[Plan, ...] = (
    Plan("anthropic", "Claude Pro", Decimal(20), ("pro", "default_claude_pro")),
    Plan("anthropic", "Claude Max 5x", Decimal(100), ("default_claude_max_5x",)),
    Plan("anthropic", "Claude Max 20x", Decimal(200), ("default_claude_max_20x",)),
    Plan("openai", "ChatGPT Plus", Decimal(20), ("plus",)),
    Plan("openai", "ChatGPT Pro", None, ("pro",)),
    Plan("openai", "ChatGPT Business", None, ("team", "business")),
    Plan("zai", "GLM Coding Lite", Decimal(18), ("lite",)),
    Plan("zai", "GLM Coding Pro", Decimal(80), ("pro",)),
    Plan("zai", "GLM Coding Max", Decimal(168), ("max",)),
)

#: Labels that say that there is no paid plan.
_NO_PLAN = frozenset({"", "free", "none", "guest", "api"})


def plan_from_label(provider: str, label: str) -> Plan | None:
    """The plan a tool means; None when it says that there is none.

    A plan that is not known here keeps the label as its name, without a price.
    """
    wanted = label.strip().lower()
    if wanted in _NO_PLAN:
        return None
    for plan in KNOWN_PLANS:
        if plan.provider == provider and wanted in plan.labels:
            return plan
    return Plan(provider, label.strip(), None, (wanted,))
