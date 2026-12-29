# tokemetry documentation

tokemetry shows what your AI usage costs and how close you are to your limits:
every provider, every tool and every computer in one place, on your own server.

## Start here

1. **[Run the server](deployment/docker.md)** on any machine with Docker. The
   page starts with one command to try it on your computer.
2. **[Connect your AI tools](sources.md)**: which way fits which tool and
   provider.
3. **[Set up alerts](alerting.md)** by ntfy, Telegram or e-mail.

## Connect your tools

You can combine these. Usage of any provider is accepted.

- [All sources](sources.md): an overview, to choose from.
- [Collector](deployment/collector.md): a small program on each computer that
  reads local logs (today those of Claude Code) and the limits of Anthropic,
  OpenAI Codex and Z.ai plans. Step by step for
  [Windows](deployment/collector-windows.md),
  [Linux](deployment/collector-linux.md) and
  [macOS](deployment/collector-macos.md).
  [How it works inside](collector/overview.md).
- [Gateway](integrations/ai-provider-proxy.md): the contract between a gateway,
  such as aiProviderProxy, and tokemetry.
- [OpenTelemetry](integrations/opentelemetry.md): for programs that already send
  GenAI traces.
- [HTTP API](api/ingest-v2.md): send usage from your own code.

## Operate

- Other ways to run the server: [Postgres, or without
  Docker](deployment/server.md), and optionally by clicking on a
  [Synology NAS](deployment/synology.md).
- [Backup and restore](deployment/backup-restore.md)
- [Upgrade](operations/upgrade.md), [migration](operations/migration.md) and
  [rollback](operations/rollback.md)
- [Replace a token](operations/token-rotation.md)
- [How long data is kept](architecture/retention.md)
- [Runbooks and signals to watch](operations/README.md)

## Build on it

Everything the dashboard shows is also available through the API.

- [Access for other programs](deployment/api-clients.md): tokens and first calls.
- Read: [v2](api/query-v2.md), [v1](api/query.md).
- Write: [v2, any provider](api/ingest-v2.md), [v1](api/ingest.md),
  [limits from a gateway](api/gateway-limits.md).
- Manage: [sources and tokens](api/sources.md),
  [providers and models](api/registries.md).
- [Grafana](deployment/grafana.md), for a server with Postgres.

## How it works inside

- What is stored: [stored fields](architecture/stored-fields.md),
  [database](architecture/database.md).
- Usage events: [format](architecture/usage-event-v2.md),
  [storage](architecture/event-model-v2.md).
- [Prices and costs](architecture/pricing-v2.md),
  [limits](architecture/limits-v2.md),
  [providers and models](architecture/registries.md).
- [Session analytics](architecture/session-analytics.md),
  [health of sources](architecture/source-health.md),
  [OpenTelemetry mapping](architecture/otel-mapping.md).
- [Core package](architecture/core-package.md),
  [performance](architecture/performance.md),
  [v1 pricing](architecture/pricing.md),
  [the state before v2](architecture/provider-neutral-baseline.md).
