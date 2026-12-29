# Read your data from other apps

Everything the dashboard shows is available through the REST API. Use it for your
own scripts, a status bar, a home dashboard or an agent.

To send usage **to** Tokemetry, see [Connect your tools](../sources.md).

## Make a token

In the dashboard: **Settings > API tokens**, kind **Read only**. It sees
everything and changes nothing. Make one per app, so that you can revoke it
alone. The token is shown once.

Or with the API and an administrator token:

```bash
curl -s -X POST http://192.168.1.20:8787/api/v1/tokens \
  -H "Authorization: Bearer <administrator token>" \
  -H "Content-Type: application/json" \
  -d '{"label": "my-app", "scopes": ["query:read"]}'
# => {"label":"my-app","token":"tkm_...", ...}
```

Without `scopes` a token can only upload, like that of a collector.

## Use it

Send the token as a bearer header:

```bash
curl -s http://192.168.1.20:8787/api/v1/summary/now \
  -H "Authorization: Bearer tkm_..."
```

Useful addresses (the full list is in `/openapi.json`):

- `GET /api/v1/summary/now`: limits, burn rate, prediction, today.
- `GET /api/v1/usage?group_by=day&from=2026-12-01&to=2026-12-31`; `group_by` also
  takes `model`, `machine`, `project` and `session`.
- `GET /api/v1/limits/current`, `GET /api/v1/blocks`
- `GET /api/v1/sessions`, `GET /api/v1/machines`, `GET /api/v1/cost`

The newer `/api/v2` addresses use the same token. They add filters by provider,
model, source and more, paging, warnings about incomplete data, and CSV export
(`format=csv`). See the [query reference](../api/query-v2.md). The v1 addresses
keep working.

## Live stream

For updates without polling, open the WebSocket:

```
ws://192.168.1.20:8787/api/v1/stream
```

Send `{"token": "tkm_..."}` as the first message (or an Authorization header with
the handshake) and wait for `{"type": "ready"}`. Do not put the token into the
address: addresses end up in logs. You then get a JSON message for each
accepted upload of usage: `{"type": "events", "machine", "accepted"}` from a
collector, `{"type": "events_v2", "machine", "accepted", "updated"}` from a
gateway or your own code.

## Revoke

In the dashboard under **Settings > API tokens**, or:

```bash
curl -s -X DELETE http://192.168.1.20:8787/api/v1/tokens/my-app \
  -H "Authorization: Bearer <administrator token>"
```

A revoked token is refused from then on.
