"""Unit tests for the cross-source merge policy (OQ-001)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tokemetry_server.services.source_merge import (
    Report,
    incoming_is_primary,
    merge_rows,
)

_GATEWAY = frozenset({"gateway"})
_COLLECTOR = frozenset({"collector"})


def _row(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "provider": "anthropic",
        "event_id": "req_1",
        "finality": "final",
        "sequence": 0,
        "native_model": "claude-haiku-4-5",
        "input_tokens": 10,
        "output_tokens": 100,
        "cache_read_tokens": 0,
        "success": True,
        "source_id": 1,
        "logical_request_id": None,
        "requested_model": None,
        "routed_model": None,
        "project": None,
        "session_id": None,
        "latency_ms": None,
        "service_tier": None,
        "ts_completed": None,
        "dimensions": {},
        "extra": {},
    }
    base.update(fields)
    return base


def _report(types: frozenset[str], **fields: Any) -> Report:
    primary_type = next(iter(types))
    return Report(row=_row(**fields), source_types=types, primary_type=primary_type)


class TestCoalesce:
    def test_null_on_primary_is_filled_from_other(self) -> None:
        primary = _report(_COLLECTOR, session_id="s1")
        other = _report(_GATEWAY, logical_request_id="lr1", latency_ms=900)
        merged = merge_rows(primary, other)
        assert merged["logical_request_id"] == "lr1"
        assert merged["latency_ms"] == 900
        assert merged["session_id"] == "s1"

    def test_null_on_other_never_erases_primary(self) -> None:
        primary = _report(_GATEWAY, routed_model="m1")
        other = _report(_COLLECTOR, routed_model=None)
        assert merge_rows(primary, other)["routed_model"] == "m1"

    def test_token_columns_always_come_from_primary(self) -> None:
        primary = _report(_COLLECTOR, input_tokens=10, cache_read_tokens=0)
        other = _report(_GATEWAY, input_tokens=99, cache_read_tokens=500)
        merged = merge_rows(primary, other)
        assert merged["input_tokens"] == 10
        assert merged["cache_read_tokens"] == 0
        assert merged["source_id"] == primary.row["source_id"]

    def test_dict_columns_union_keys_primary_wins(self) -> None:
        primary = _report(_COLLECTOR, extra={"_v1": {"source": "collector"}, "k": 1})
        other = _report(_GATEWAY, extra={"gateway": {"x": 1}, "k": 2})
        merged = merge_rows(primary, other)
        assert merged["extra"] == {"_v1": {"source": "collector"}, "gateway": {"x": 1}, "k": 1}


class TestConflictPrecedence:
    def test_upstream_dimension_prefers_gateway_when_collector_primary(self) -> None:
        primary = _report(_COLLECTOR, native_model="claude-haiku-4-5-20251001")
        other = _report(_GATEWAY, native_model="claude-haiku-4-5")
        assert merge_rows(primary, other)["native_model"] == "claude-haiku-4-5"

    def test_upstream_dimension_prefers_gateway_when_gateway_primary(self) -> None:
        primary = _report(_GATEWAY, service_tier="priority")
        other = _report(_COLLECTOR, service_tier="standard")
        assert merge_rows(primary, other)["service_tier"] == "priority"

    def test_user_facing_dimension_prefers_collector(self) -> None:
        primary = _report(_GATEWAY, project="gw", session_id="gw-s", requested_model="alias")
        other = _report(_COLLECTOR, project="repo", session_id="cc-s", requested_model="haiku")
        merged = merge_rows(primary, other)
        assert merged["project"] == "repo"
        assert merged["session_id"] == "cc-s"
        assert merged["requested_model"] == "haiku"

    def test_neutral_dimension_conflict_keeps_primary(self) -> None:
        early = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
        late = datetime(2026, 12, 11, 10, 1, tzinfo=UTC)
        primary = _report(_COLLECTOR, ts_completed=early)
        other = _report(_GATEWAY, ts_completed=late)
        assert merge_rows(primary, other)["ts_completed"] == early

    def test_no_preferred_source_keeps_primary(self) -> None:
        primary = _report(frozenset({"sdk"}), routed_model="a")
        other = _report(frozenset({"importer"}), routed_model="b")
        assert merge_rows(primary, other)["routed_model"] == "a"

    def test_naive_and_aware_equal_instants_are_not_a_conflict(self) -> None:
        aware = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
        naive = datetime(2026, 12, 11, 10, 0)
        primary = _report(_COLLECTOR, ts_completed=naive)
        other = _report(_GATEWAY, ts_completed=aware)
        assert merge_rows(primary, other)["ts_completed"] == naive


class TestPrimarySelection:
    def test_final_beats_snapshot(self) -> None:
        incoming = _report(_GATEWAY, finality="snapshot", output_tokens=900)
        existing = _report(_COLLECTOR, finality="final", output_tokens=10)
        assert not incoming_is_primary(incoming, existing)
        assert incoming_is_primary(existing, incoming)

    def test_more_output_wins(self) -> None:
        incoming = _report(_GATEWAY, output_tokens=101)
        existing = _report(_COLLECTOR, output_tokens=100)
        assert incoming_is_primary(incoming, existing)

    def test_tie_prefers_collector_in_either_order(self) -> None:
        gateway = _report(_GATEWAY, output_tokens=100)
        collector = _report(_COLLECTOR, output_tokens=100)
        assert not incoming_is_primary(gateway, collector)
        assert incoming_is_primary(collector, gateway)

    def test_tie_between_same_types_keeps_incumbent(self) -> None:
        incoming = _report(_GATEWAY, output_tokens=100)
        existing = _report(_GATEWAY, output_tokens=100)
        assert not incoming_is_primary(incoming, existing)


class TestReplayIdempotence:
    def test_replaying_either_source_changes_nothing(self) -> None:
        gateway = _report(
            _GATEWAY, source_id=1, logical_request_id="lr1", native_model="h",
            session_id="gw", latency_ms=5, extra={"gateway": {}},
        )
        collector = _report(
            _COLLECTOR, source_id=2, native_model="h-dated", session_id="cc",
            project="repo", extra={"_v1": {}},
        )
        first = merge_rows(collector, gateway)
        assert first["native_model"] == "h"
        assert first["session_id"] == "cc"
        merged_existing = Report(
            row=first, source_types=_GATEWAY | _COLLECTOR, primary_type="collector"
        )
        # Replaying either source against the merged row changes nothing.
        assert merge_rows(merged_existing, gateway) == first
        assert merge_rows(collector, merged_existing) == first
