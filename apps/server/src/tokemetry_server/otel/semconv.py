"""Pinned OpenTelemetry GenAI semantic-convention mapping (Task 71.2, D-013).

The normative mapping from OpenTelemetry generative-AI span attributes to v2
attempt-event fields, pinned to a specific semantic-conventions release so the
OTLP bridge (Tasks 71.3/71.4) is deterministic. The pinned version is stamped
onto every mapped event under ``extra.otel.semconv_version`` (FR-OTEL-006).

The mapping table lives here (not only in the doc) so the converter and its
tests consume one source of truth; ``docs/architecture/otel-mapping.md`` is the
prose companion. Content attributes are listed for *stripping*, never mapping
(FR-OTEL-002/007).
"""

from __future__ import annotations

#: Pinned OpenTelemetry semantic-conventions release implemented here. Verify
#: against the semconv release notes when bumping; the GenAI conventions were
#: still marked development upstream at this pin, so the bridge treats unknown
#: attributes leniently (kept under ``extra.otel``). They have since moved to
#: github.com/open-telemetry/semantic-conventions-genai; the names that its
#: v0.1.0 changed are accepted too, as are those of 1.30.0.
SEMCONV_VERSION = "1.41.0"

# --- Direct scalar attribute -> v2 field mappings --------------------------- #
# The provider is translated by provider_id(); the others are copied through.
#: The current name first, then the one it replaced in 1.37.0.
PROVIDER_ATTRS = ("gen_ai.provider.name", "gen_ai.system")
REQUESTED_MODEL_ATTR = "gen_ai.request.model"
RESPONSE_MODEL_ATTR = "gen_ai.response.model"
RESPONSE_ID_ATTR = "gen_ai.response.id"
OPERATION_ATTR = "gen_ai.operation.name"
ERROR_TYPE_ATTR = "error.type"

#: Well-known provider names -> the provider id usage and prices are filed
#: under, which is the one gateways report. Names that are the same are left out.
PROVIDER_IDS: dict[str, str] = {
    "aws.bedrock": "bedrock",
    "az.ai.inference": "azure",
    "az.ai.openai": "azure",
    "azure.ai.inference": "azure",
    "azure.ai.openai": "azure",
    "gcp.gemini": "google",
    "gcp.gen_ai": "google",
    "gcp.vertex_ai": "vertex",
    "gemini": "google",
    "mistral_ai": "mistral",
    # Not in the conventions, but what LiteLLM calls it.
    "together_ai": "together",
    "vertex_ai": "vertex",
    "x_ai": "xai",
}

#: Operations that are no model call of their own. An agent span repeats the
#: tokens of the model calls below it, so taking both would count them twice.
OTHER_OPERATIONS: frozenset[str] = frozenset(
    {
        "create_agent",
        "create_memory",
        "create_memory_store",
        "delete_memory",
        "delete_memory_store",
        "execute_tool",
        "fetch_response",
        "invoke_agent",
        "invoke_runner",
        "invoke_workflow",
        "plan",
        "retrieval",
        "search_memory",
        "update_memory",
        "upsert_memory",
    }
)

#: Usage attribute -> v2 token counter, copied as they are.
TOKEN_ATTR_TO_FIELD: dict[str, str] = {
    "gen_ai.usage.input_tokens": "input_tokens",
    "gen_ai.usage.output_tokens": "output_tokens",
    # Never part of the conventions; their senders count these tokens apart.
    "gen_ai.usage.cache_read_tokens": "cache_read_tokens",
    "gen_ai.usage.reasoning_tokens": "reasoning_tokens",
}

#: Usage attribute -> (v2 token counter, the counter that includes it). The
#: conventions count these tokens in the total as well, the ledger does not.
INCLUDED_TOKEN_ATTRS: dict[str, tuple[str, str]] = {
    "gen_ai.usage.cache_read.input_tokens": ("cache_read_tokens", "input_tokens"),
    "gen_ai.usage.cache_creation.input_tokens": ("cache_write_short_tokens", "input_tokens"),
    "gen_ai.usage.cache_write.input_tokens": ("cache_write_short_tokens", "input_tokens"),
    "gen_ai.usage.reasoning.output_tokens": ("reasoning_tokens", "output_tokens"),
}

#: Content-bearing attributes stripped unconditionally before any event is
#: built -- never stored (FR-OTEL-007). Matching is by exact key, with or
#: without ``_ref``, or by the two content prefixes for event bodies.
CONTENT_ATTRS: frozenset[str] = frozenset(
    {
        "gen_ai.prompt",
        "gen_ai.completion",
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.evaluation.explanation",
        "gen_ai.memory.query.text",
        "gen_ai.memory.records",
        "gen_ai.retrieval.documents",
        "gen_ai.retrieval.query.text",
        "gen_ai.system_instructions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "gen_ai.tool.definitions",
    }
)
CONTENT_ATTR_PREFIXES: tuple[str, ...] = ("gen_ai.prompt.", "gen_ai.completion.")

#: Namespaces that instrumentations fill by themselves. The privacy check refuses
#: a whole export for a key such as ``http.response.status_code``, which nobody
#: can rename, so here a key that looks like content is left out instead.
STANDARD_NAMESPACES: tuple[str, ...] = (
    "aws.", "azure.", "code.", "gen_ai.", "http.", "openai.", "rpc.", "url.",
)

#: Namespace under ``extra`` for retained-but-unmapped span attributes and the
#: recorded semconv version.
EXTRA_NAMESPACE = "otel"

#: v2 defaults for concepts a span does not carry (finality/sequence are set for
#: a single final attempt; billing mode defaults to api_billed).
SPAN_DERIVED_DEFAULTS: dict[str, object] = {
    "event_kind": "attempt",
    "finality": "final",
    "sequence": 1,
}


def is_content_attr(key: str) -> bool:
    """Whether ``key`` is a content-bearing attribute to strip."""
    return key.removesuffix("_ref") in CONTENT_ATTRS or key.startswith(
        CONTENT_ATTR_PREFIXES
    )


def provider_id(name: str) -> str:
    """The provider id for a provider name of the conventions, or of the sender."""
    cleaned = name.strip().lower()
    return PROVIDER_IDS.get(cleaned, cleaned)
