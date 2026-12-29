"""Convert OpenTelemetry GenAI spans to v2 attempt events (Tasks 71.3/71.4).

Implements the pinned mapping from :mod:`tokemetry_server.otel.semconv`. Content
attributes are stripped unconditionally before an event is built (FR-OTEL-007);
unmapped attributes are retained under ``extra.otel`` within the standard
metadata bounds; the pinned semconv version is recorded on every event
(FR-OTEL-006). A span that names no provider, or that is no model call, yields
``None`` (it is ignored, not an error).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tokemetry_core.usage_v2 import SourceRef, SourceType, UsageEventV2

from tokemetry_server.otel.semconv import (
    ERROR_TYPE_ATTR,
    EXTRA_NAMESPACE,
    INCLUDED_TOKEN_ATTRS,
    OPERATION_ATTR,
    OTHER_OPERATIONS,
    PROVIDER_ATTRS,
    REQUESTED_MODEL_ATTR,
    RESPONSE_ID_ATTR,
    RESPONSE_MODEL_ATTR,
    SEMCONV_VERSION,
    SPAN_DERIVED_DEFAULTS,
    STANDARD_NAMESPACES,
    TOKEN_ATTR_TO_FIELD,
    is_content_attr,
    provider_id,
)
from tokemetry_server.services.privacy import PrivacyValidator, without_content

#: Attributes consumed by explicit mapping, so they are not duplicated into
#: ``extra.otel`` as leftovers.
_MAPPED_ATTRS: frozenset[str] = frozenset(
    {REQUESTED_MODEL_ATTR, RESPONSE_MODEL_ATTR, RESPONSE_ID_ATTR, ERROR_TYPE_ATTR}
    | set(PROVIDER_ATTRS)
    | set(TOKEN_ATTR_TO_FIELD)
    | set(INCLUDED_TOKEN_ATTRS)
)

#: ``STATUS_CODE_ERROR``: OTLP/JSON sends the number, some senders the name.
_ERROR_CODES = (2, "2", "STATUS_CODE_ERROR")


@dataclass(frozen=True)
class OtelSpan:
    """A minimal parsed OTLP span (the fields the GenAI mapping needs)."""

    span_id: str
    name: str
    start_unix_nano: int
    attributes: dict[str, Any]
    end_unix_nano: int | None = None
    trace_id: str | None = None
    parent_span_id: str | None = None
    status_code: int | str | None = None
    status_message: str | None = None
    scope_name: str | None = None


def _ts(unix_nano: int | None) -> datetime | None:
    if unix_nano is None:
        return None
    return datetime.fromtimestamp(unix_nano / 1_000_000_000, tz=UTC)


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _provider_name(clean_attrs: dict[str, Any]) -> str | None:
    """The provider as the span names it, or ``None``."""
    for attr in PROVIDER_ATTRS:
        name = str(clean_attrs.get(attr) or "").strip()
        if name:
            return name
    return None


def _tokens(clean_attrs: dict[str, Any]) -> dict[str, int]:
    """The token counters, each token in only one of them."""
    tokens = {
        field_name: _int(clean_attrs[attr])
        for attr, field_name in TOKEN_ATTR_TO_FIELD.items()
        if attr in clean_attrs
    }
    parts: dict[str, dict[str, int]] = {}
    for attr, (field_name, total) in INCLUDED_TOKEN_ATTRS.items():
        if attr in clean_attrs:
            parts.setdefault(total, {})[field_name] = _int(clean_attrs[attr])
    for total, counters in parts.items():
        tokens.update(counters)
        # More parts than the total: this sender did not include them in it.
        rest = tokens.get(total, 0) - sum(counters.values())
        if rest >= 0:
            tokens[total] = rest
    return tokens


def _extra(clean_attrs: dict[str, Any], provider_name: str) -> dict[str, Any]:
    """Build the ``extra.otel`` namespace: version, operation, and leftovers."""
    leftovers = {
        key: value
        for key, value in clean_attrs.items()
        if key not in _MAPPED_ATTRS
        and (not key.startswith(STANDARD_NAMESPACES) or without_content({key: value}))
    }
    otel: dict[str, Any] = {
        "semconv_version": SEMCONV_VERSION,
        "attributes": leftovers,
        "system": provider_name,
    }
    if OPERATION_ATTR in clean_attrs:
        otel["operation"] = clean_attrs[OPERATION_ATTR]
    return {EXTRA_NAMESPACE: otel}


def _success_outcome(span: OtelSpan, clean_attrs: dict[str, Any]) -> tuple[bool, str]:
    """Derive (success, outcome) from span status and error.type."""
    errored = span.status_code in _ERROR_CODES or ERROR_TYPE_ATTR in clean_attrs
    return (not errored), ("error" if errored else "success")


def span_to_event(span: OtelSpan, *, source_name: str = "otel") -> UsageEventV2 | None:
    """Map a GenAI span to a v2 attempt event, or ``None`` if it is no model call."""
    clean_attrs = {
        key: value
        for key, value in span.attributes.items()
        if not is_content_attr(key)
    }
    provider_name = _provider_name(clean_attrs)
    if provider_name is None or clean_attrs.get(OPERATION_ATTR) in OTHER_OPERATIONS:
        return None  # not a call of a model

    native_model = (
        clean_attrs.get(RESPONSE_MODEL_ATTR)
        or clean_attrs.get(REQUESTED_MODEL_ATTR)
        or "unknown"
    )
    response_id = clean_attrs.get(RESPONSE_ID_ATTR)
    success, outcome = _success_outcome(span, clean_attrs)
    ts_completed = _ts(span.end_unix_nano)
    ts_started = _ts(span.start_unix_nano)
    latency_ms = None
    if span.end_unix_nano is not None:
        latency_ms = max(0, (span.end_unix_nano - span.start_unix_nano) // 1_000_000)

    return UsageEventV2.model_validate(
        {
            "schema_version": 2,
            "event_id": span.span_id,
            "provider": provider_id(provider_name),
            "native_model": str(native_model),
            "provider_response_id": str(response_id) if response_id else None,
            "requested_model": clean_attrs.get(REQUESTED_MODEL_ATTR),
            "ts_started": ts_started,
            "ts_completed": ts_completed,
            "latency_ms": latency_ms,
            "success": success,
            "outcome": outcome,
            "provenance": "imported",
            "trace_id": span.trace_id,
            "span_id": span.span_id,
            "parent_span_id": span.parent_span_id,
            "extra": _extra(clean_attrs, provider_name),
            "source": SourceRef(
                type=SourceType.SDK, name=source_name, version=SEMCONV_VERSION
            ),
            **SPAN_DERIVED_DEFAULTS,
            **_tokens(clean_attrs),
        }
    )


def spans_to_events(
    spans: list[OtelSpan], *, source_name: str = "otel"
) -> list[UsageEventV2]:
    """Convert every GenAI span in ``spans`` (ignoring non-GenAI ones).

    Raises:
        ValueError: If a span holds values that no event can have; see
            :func:`convert_readable` for a caller that wants the others.
    """
    events: list[UsageEventV2] = []
    for span in spans:
        event = span_to_event(span, source_name=source_name)
        if event is not None:
            events.append(event)
    return events


def convert_readable(spans: list[OtelSpan]) -> tuple[list[UsageEventV2], int]:
    """Convert the GenAI spans that make a valid event; count those that do not.

    One application with a broken counter must not cost the others in the same
    export their usage.
    """
    validator = PrivacyValidator()
    events: list[UsageEventV2] = []
    rejected = 0
    for span in spans:
        try:
            converted = spans_to_events([span])
        except (ValueError, TypeError, OverflowError):
            rejected += 1
            continue
        for event in converted:
            if validator.issues(event):
                rejected += 1
            else:
                events.append(event)
    return events, rejected
