"""The plan that a sign-in names, and servers that do not know it yet (Task 85)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from tokemetry_collector import limits_anthropic, limits_openai
from tokemetry_collector.uploader import Uploader
from tokemetry_collector.wire import account_fingerprint, limit_to_wire_v2


def _claude(home: Path, **login: Any) -> tuple[str | None, str | None]:
    credentials = {"claudeAiOauth": {"accessToken": "secret", **login}}
    (home / ".credentials.json").write_text(json.dumps(credentials), encoding="utf-8")
    return limits_anthropic.read_plan(home)


def test_the_size_of_the_max_plan_is_told_apart(tmp_path: Path) -> None:
    plan, account = _claude(
        tmp_path, subscriptionType="max", rateLimitTier="default_claude_max_20x",
        accountUuid="1234",
    )
    assert plan == "default_claude_max_20x"
    assert account == account_fingerprint("1234") and "1234" not in str(account)
    assert _claude(tmp_path, subscriptionType="pro", rateLimitTier="default")[0] == "pro"
    assert _claude(tmp_path, subscriptionType="max")[0] == "max"


@pytest.mark.parametrize("login", [{}, {"subscriptionType": 5}, {"subscriptionType": None}])
def test_an_unexpected_sign_in_names_no_plan(tmp_path: Path, login: dict[str, Any]) -> None:
    assert _claude(tmp_path, **login) == (None, None)


def test_no_sign_in_is_no_error(tmp_path: Path) -> None:
    assert limits_anthropic.read_plan(tmp_path) == (None, None)
    assert limits_openai.read_plan(tmp_path) is None
    (tmp_path / ".credentials.json").write_text("[]", encoding="utf-8")
    assert limits_anthropic.read_plan(tmp_path) == (None, None)


def test_codex_names_its_plan_in_the_id_token(tmp_path: Path) -> None:
    def token(claims: object) -> str:
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"x.{body}.y"

    def plan(value: str) -> str | None:
        auth = {"tokens": {"id_token": value, "access_token": "secret"}}
        (tmp_path / "auth.json").write_text(json.dumps(auth), encoding="utf-8")
        return limits_openai.read_plan(tmp_path)

    assert plan(token({"https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}})) == "plus"
    for broken in ("x", "x.%%%.y", token([]), token({}), token({"https://api.openai.com/auth": 1})):
        assert plan(broken) is None


def test_the_plan_travels_only_when_there_is_one(tmp_path: Path) -> None:
    source = limits_anthropic.AnthropicOAuthLimitsSource(tmp_path)
    payload = {"five_hour": {"utilization": 5}}
    (without,) = source._to_snapshots(payload)
    assert "plan" not in limit_to_wire_v2(without, "pc", {})
    _claude(tmp_path, subscriptionType="pro", accountUuid="1")
    (named,) = source._to_snapshots(payload)
    wire = limit_to_wire_v2(named, "pc", {})
    assert (wire["plan"], wire["plan_account"]) == ("pro", account_fingerprint("1"))


def test_a_server_that_does_not_know_plans_still_gets_the_limits() -> None:
    received: list[dict[str, Any]] = []

    def older(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        received.append(body)
        unknown = any("plan" in item for item in body["snapshots"])
        return httpx.Response(422 if unknown else 200, json={})

    client = httpx.Client(transport=httpx.MockTransport(older))
    uploader = Uploader("http://server", "tkm", client=client)
    snapshot = {"provider": "anthropic", "utilization_pct": 5}
    batch = {"schema_version": 2, "snapshots": [{**snapshot, "plan": "pro", "plan_account": "a"}]}
    assert uploader.send("limits", batch)
    assert received[-1] == {"schema_version": 2, "snapshots": [snapshot]}
    # Refused for another reason: no second try, and no endless one.
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(422)))
    assert not Uploader("http://server", "tkm", client=client).send("limits", batch)
