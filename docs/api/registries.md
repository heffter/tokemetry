# Registry API (v2)

Read-only endpoints exposing the provider and model registries. All endpoints
require a bearer token (see [ingest.md](ingest.md)). The full OpenAPI schema is
at `/openapi.json`.

## Providers

- `GET /api/v2/providers` -- every provider in the registry, ordered by id.

Each row carries the full registry metadata (FR-PROVIDER-010): `id`,
`display_name`, `aliases`, `pricing_strategy`, `limit_semantics`,
`supported_dimensions`, `windows` (the limit windows with their labels), and
`registered`. A `registered=false` row is a provider that sent usage but is not
built in (an unknown provider accepted under the default policy). Its display name
is its id.

Built-in providers:

| Id | Name | Other spellings that are accepted |
|---|---|---|
| `anthropic` | Anthropic | `claude`, `claude-code`, `claude_code` |
| `openai` | OpenAI | `codex`, `codex-cli`, `openai-codex` |
| `zai` | Z.ai | `z.ai`, `z-ai`, `z_ai` |
| `google` | Google | `gemini`, `google-gemini`, `gcp.gemini` |
| `deepseek` | DeepSeek | `deep-seek` |
| `xai` | xAI | `x.ai`, `x-ai`, `x_ai` |
| `bedrock` | Amazon Bedrock | `aws-bedrock`, `aws.bedrock` |
| `openrouter` | OpenRouter | `openrouter.ai`, `open-router` |
| `perplexity` | Perplexity | `perplexity-ai`, `perplexity.ai` |
| `together` | Together AI | `together_ai`, `together-ai`, `together.ai`, `togetherai` |
| `mistral` | Mistral AI | `mistral_ai`, `mistralai`, `mistral-ai` |
| `groq` | Groq | |
| `moonshot` | Moonshot AI | `moonshot_ai`, `moonshotai`, `kimi` |
| `cohere` | Cohere | |
| `azure` | Azure OpenAI | `azure-openai`, `azure.ai.openai`, `azure.ai.inference` |
| `vertex` | Google Vertex AI | `vertex_ai`, `vertex-ai`, `gcp.vertex_ai` |

Only Anthropic, OpenAI and Z.ai have built-in limit windows. The others are in the
list because the price list covers them.

A server that got usage of one of these before it was built in stored it as
unknown. At the next start such a provider gets its name and `registered=true`; a
name you gave it stays. An id that is already stored is never turned into another
one: if your server has a provider `gemini`, its usage stays under `gemini`.

## Models

- `GET /api/v2/models` -- model registry rows, ordered by `(provider,
  native_model_id)`.
- Filters: `provider=<id>` and `lifecycle=<active|deprecated|retired|unknown>`
  (an invalid lifecycle is rejected with `422`).

Each row returns `provider`, `native_model_id`, `lifecycle`, `capabilities`,
`first_seen`, `last_seen`, and `aliases` -- the alternate spellings that
normalize to the native id, so both the native and normalized forms are visible
(FR-MODEL-010). Models observed during ingest but not yet catalogued appear
with `lifecycle: "unknown"`.
