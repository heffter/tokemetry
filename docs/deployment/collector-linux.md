# Collector setup: Linux

Run one collector per Linux machine that uses Claude Code. It tails the local
transcripts under `~/.claude`, polls the subscription limit windows, and
uploads to the server over the LAN or WireGuard. It runs as a **systemd user service** so
it starts at login and survives crashes.

## Quick install (one command)

From a clone of the repository, one command installs uv and the collector,
writes the config, checks the connection, and registers the systemd user
service:

```bash
deploy/collector/install.sh \
  --server-url http://10.10.0.1:8787 \
  --machine-name my-laptop
```

- It asks for the token (or takes it from `TOKEMETRY_TOKEN`), and asks the
  server whether it accepts it before it registers anything.
- Re-running upgrades an existing install, restarts it, and changes only the
  settings you pass.
- `--uninstall` removes it and keeps the config and the queue.
- Add `--no-service` to install and configure only (no systemd unit).
- `install.sh --help` shows all options.

The installer also runs `loginctl enable-linger` so the service keeps running
when you are logged out (it prints a `sudo` hint if that needs privileges). The
rest of this page is the manual, step-by-step path.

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
# Parse and report what would upload, changing nothing:
tokemetry-collector --config ~/.config/tokemetry/collector.toml --dry-run

# One-time historical import, then a single real cycle:
tokemetry-collector --config ~/.config/tokemetry/collector.toml --bootstrap --once
```

Open the dashboard; this machine should now appear with usage.

## 4. Register the systemd user service

```bash
mkdir -p ~/.config/systemd/user
cp deploy/collector/systemd/tokemetry-collector.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tokemetry-collector

# Keep the service running when you are logged out:
loginctl enable-linger "$USER"
```

## 5. Logs and troubleshooting

```bash
# Live logs:
journalctl --user -u tokemetry-collector -f

# Status:
systemctl --user status tokemetry-collector

# Restart after a config change:
systemctl --user restart tokemetry-collector
```

- **No data in the dashboard.** Confirm `server_url` is reachable over
  WireGuard (`curl $server_url/api/v1/summary/overview -H "Authorization:
  Bearer <token>"`) and that `api_token` is valid.
- **Service not running after logout.** Ensure `loginctl enable-linger` was
  run for your user.
- **Permission errors reading transcripts.** The service runs as *your* user;
  confirm you are the account that runs Claude Code.

The collector is offline- and crash-safe: usage is queued locally in SQLite and
uploaded when the server is reachable. The server deduplicates, so re-runs
never double-count. The Anthropic OAuth token never leaves the machine; only
utilization percentages are uploaded.
