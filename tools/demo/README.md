# Demo data

`seed.py` fills an empty Tokemetry server with **invented** usage, so you can
look around the dashboard before you connect your own tools. Every computer,
project, session and number in it is made up. The pictures in
[`assets/screenshots`](../../assets/screenshots) show this data.

Use a throwaway server. There is no command that takes the demo data out again.

## Run it

You need Python 3.11 or newer, nothing else, and the administrator token of the
server.

```sh
python tools/demo/seed.py http://localhost:8787
```

The script asks for the token (the input stays hidden), or takes it from the
environment variable `TOKEMETRY_TOKEN`. It stops if the server already has usage.

| Option | What it does |
|---|---|
| `--live` | After filling the server, sends a new call and fresh limit readings every 20 seconds until you press Ctrl+C. Without it, the limits on the Now page are marked as old after ten minutes. |
| `--force` | Also fills a server that already has usage. |

The server works out the costs in the background.
With about 10,000 events, all costs are there after a few minutes.

If the server has no price for a model, the script names it, and its cost stays
empty.

## Show a subscription too

By default all usage counts as API spend. To count the usage of one computer as
subscription value, set this on the server **before** you fill it:

```sh
TOKEMETRY_BILLING_MODE_OVERRIDES=workstation=subscription
TOKEMETRY_SUBSCRIPTION_MONTHLY_USD=100
```

## What is in it

- About 60 days of calls to models of Anthropic, OpenAI, Google, DeepSeek, Z.ai
  and xAI.
- Four sources: a collector on two computers, a gateway, and an application that
  reports its own calls.
- Five projects, sessions with sub-agents, failed calls, and fallbacks to another
  model.
- Limit readings of the last 24 hours for Anthropic, OpenAI and Z.ai.

The random numbers have a fixed seed. The data ends at the moment you run the
script, so its days and times, and the calls of the current day, differ from run
to run.
All events have ids that start with `demo-`, the source version `demo` and the
environment `demo`.
