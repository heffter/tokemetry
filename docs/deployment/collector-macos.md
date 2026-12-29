# Collector setup: macOS

Run one collector per Mac that uses Claude Code. It tails the local transcripts
under `~/.claude`, polls the subscription limit windows, and uploads to the
server over the LAN or WireGuard. It runs as a **launchd agent** so it starts at login and
restarts on crash.

## Quick install (one command)

From a clone of the repository, one command installs uv and the collector,
writes the config, checks the connection, and loads the launchd agent:

```bash
deploy/collector/install.sh \
  --server-url http://10.10.0.1:8787 \
  --machine-name my-mac
```

- It asks for the token (or takes it from `TOKEMETRY_TOKEN`), and asks the
  server whether it accepts it before it registers anything.
- Re-running upgrades an existing install, restarts it, and changes only the
  settings you pass.
- `--uninstall` removes it and keeps the config and the queue.
- Add `--no-service` to install and configure only (no launchd agent).
- `install.sh --help` shows all options.

If your transcripts live under a protected location, you may still need to grant
Full Disk Access (see step 5). The rest of this page is the manual,
step-by-step path.

## 1. Install without a service

```bash
deploy/collector/install.sh --server-url http://10.10.0.1:8787 --no-service
export PATH="$HOME/.local/share/tokemetry/collector/bin:$PATH"   # for the commands below
```

It installs the library versions of this repository's lock file, which are
checked for known security holes. `pip`, `pipx` and `uv tool` would not.

## 2. Check the config

`~/.config/tokemetry/collector.toml` holds:

- `server_url` — the server's address as this machine reaches it.
- `api_token` — this machine's own token, made in the dashboard (Settings, kind
  "Collector"). Do not use the administrator token: a stolen laptop would hold
  the key to everything.
- `machine_name` — a stable name for this machine in the dashboard.

The file holds a token; keep it `chmod 600` and never commit it.

## 3. Verify before running as a service

```bash
tokemetry-collector --config ~/.config/tokemetry/collector.toml --dry-run
tokemetry-collector --config ~/.config/tokemetry/collector.toml --bootstrap --once
```

The machine should appear in the dashboard with usage.

## 4. Register the launchd agent

```bash
cp deploy/collector/launchd/com.tokemetry.collector.plist ~/Library/LaunchAgents/
```

Edit `~/Library/LaunchAgents/com.tokemetry.collector.plist` and replace every
`CHANGE_ME` with your macOS username (three paths: the executable, the config,
and the log file). Then load it:

```bash
launchctl load ~/Library/LaunchAgents/com.tokemetry.collector.plist
```

To apply a later change to the plist, unload then load again:

```bash
launchctl unload ~/Library/LaunchAgents/com.tokemetry.collector.plist
launchctl load   ~/Library/LaunchAgents/com.tokemetry.collector.plist
```

## 5. Logs and troubleshooting

```bash
# The plist writes stdout/stderr here:
tail -f ~/Library/Logs/tokemetry-collector.log

# Confirm the agent is loaded:
launchctl list | grep tokemetry
```

- **`Operation not permitted` reading `~/.claude`.** Grant the terminal (or the
  collector binary) Full Disk Access under System Settings > Privacy &
  Security if your transcripts live under a protected location.
- **`limits for anthropic unavailable: no OAuth token`.** Claude Code keeps its
  sign-in in the macOS keychain, where the collector does not look. Usage is
  uploaded all the same; limits belong to the account, so another machine on the
  same account can report them.
- **No data in the dashboard.** Confirm `server_url` is reachable over
  WireGuard and `api_token` is valid.
- **Agent not starting at login.** Re-check the `ProgramArguments` paths in the
  plist match the actual install location from step 1.

The collector is offline- and crash-safe: usage is queued locally in SQLite and
uploaded when the server is reachable. The server deduplicates, so re-runs
never double-count. The Anthropic OAuth token never leaves the machine; only
utilization percentages are uploaded.
