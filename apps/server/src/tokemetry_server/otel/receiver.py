"""Parse an OTLP/HTTP JSON trace export into spans (Task 71.3).

Decodes the OTLP ``ExportTraceServiceRequest`` JSON encoding (the dependency-free
OTLP/HTTP transport) into :class:`~tokemetry_server.otel.convert.OtelSpan`
objects for the GenAI converter. A protobuf body decoder can slot in behind the
same :func:`parse_otlp_json` boundary without changing the converter or the
endpoint.

OTLP/JSON encodes attribute values as typed objects (``stringValue``,
``intValue``, ...) and trace/span ids as hex strings, which is exactly the W3C
trace-context form the ledger validates.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tokemetry_server.otel.convert import OtelSpan

#: The last nanosecond that a timestamp can hold (year 9999).
_LAST_NANO = 253_402_300_799 * 10**9


class OtlpParseError(ValueError):
    """The OTLP payload was not a well-formed trace export."""


def _attr_value(value: dict[str, Any]) -> Any:
    """Unwrap one OTLP typed attribute value to a Python scalar."""
    if "stringValue" in value:
        return value["stringValue"]
    if "intValue" in value:
        try:
            return int(value["intValue"])
        except (TypeError, ValueError):
            return value["intValue"]
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "doubleValue" in value:
        return value["doubleValue"]
    # arrayValue / kvlistValue and unknown shapes are dropped -- the GenAI
    # mapping only reads scalars, and complex values are not needed here.
    return None


def _attributes(raw: list[Any]) -> dict[str, Any]:
    """Flatten an OTLP attribute list into a ``{key: scalar}`` dict."""
    attrs: dict[str, Any] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        value = item.get("value")
        if isinstance(key, str) and isinstance(value, dict):
            scalar = _attr_value(value)
            if scalar is not None:
                attrs[key] = scalar
    return attrs


def _span(raw: Any, scope_name: str | None) -> OtelSpan:
    """Convert one span.

    Raises:
        OtlpParseError: If a required part is missing or has the wrong form.
    """
    if not isinstance(raw, dict):
        raise OtlpParseError("span is not an object")
    span_id = raw.get("spanId")
    if not isinstance(span_id, str) or not span_id:
        raise OtlpParseError("span has no spanId")
    status = raw.get("status")
    if not isinstance(status, dict):
        status = {}
    parent = raw.get("parentSpanId")
    trace_id = raw.get("traceId")
    name = raw.get("name")
    attributes = raw.get("attributes")
    return OtelSpan(
        span_id=span_id,
        name=name if isinstance(name, str) else "",
        start_unix_nano=_nanos(raw.get("startTimeUnixNano")),
        end_unix_nano=(
            _nanos(raw["endTimeUnixNano"]) if raw.get("endTimeUnixNano") is not None else None
        ),
        attributes=_attributes(attributes if isinstance(attributes, list) else []),
        trace_id=trace_id if isinstance(trace_id, str) and trace_id else None,
        parent_span_id=parent if isinstance(parent, str) and parent else None,
        status_code=status.get("code"),
        status_message=status.get("message"),
        scope_name=scope_name,
    )


def _nanos(value: Any) -> int:
    """A time in nanoseconds since 1970, which OTLP/JSON sends as text."""
    try:
        nanos = int(value) if isinstance(value, int | str) else -1
    except ValueError:
        nanos = -1
    if not 0 <= nanos <= _LAST_NANO:
        raise OtlpParseError("span has no valid time")
    return nanos


def _items(holder: Any, key: str) -> list[Any]:
    """The list under ``key``, or nothing if the export has another form there."""
    value = holder.get(key) if isinstance(holder, dict) else None
    return value if isinstance(value, list) else []


@dataclass(frozen=True)
class ParsedExport:
    """The readable spans of an export, and how many were not."""

    spans: list[OtelSpan]
    rejected: int


def parse_otlp_json(payload: dict[str, Any]) -> ParsedExport:
    """Parse an OTLP/HTTP JSON trace export into spans.

    A span that cannot be read is counted and left out; the others count.

    Raises:
        OtlpParseError: If the top-level shape is not a trace export.
    """
    if not isinstance(payload.get("resourceSpans"), list):
        raise OtlpParseError("payload has no resourceSpans list")
    spans: list[OtelSpan] = []
    rejected = 0
    for resource in _items(payload, "resourceSpans"):
        for scope in _items(resource, "scopeSpans"):
            described = scope.get("scope") if isinstance(scope, dict) else None
            name = described.get("name") if isinstance(described, dict) else None
            for raw in _items(scope, "spans"):
                try:
                    spans.append(_span(raw, name if isinstance(name, str) else None))
                except OtlpParseError:
                    rejected += 1
    return ParsedExport(spans, rejected)
