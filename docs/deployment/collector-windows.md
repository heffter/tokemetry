# Collector setup: Windows

Run one collector per Windows machine that uses Claude Code. It tails the local
transcripts under `%USERPROFILE%\.claude`, polls the subscription limit
windows, and uploads to the server over the LAN or WireGuard. It starts at logon
from the Startup folder, and a small supervisor restarts it when it ends. No
administrator rights are needed.

Run every step in a PowerShell session as the user who runs Claude Code (the
collector reads that user's `%USERPROFILE%\.claude`).

## Quick install (one command)

From a clone of the repository, one command installs uv and the collector,
writes the config, checks the connection, and starts it:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\collector\install.ps1 `
  -ServerUrl http://10.10.0.1:8787 `
  -MachineName my-desktop
```

- It asks for the token (or takes it from `TOKEMETRY_TOKEN`), and asks the
  server whether it accepts it before it starts anything.
- Re-running upgrades an existing install and changes only the settings you
  pass. It replaces the Scheduled Task of an earlier version; removing that task
  may need an elevated PowerShell once, and the installer says so.
- `-Uninstall` removes it and keeps the config and the queue.
- Add `-NoService` to install and configure only.
- `Get-Help .\deploy\collector\install.ps1 -Detailed` shows all options.

The supervisor and the logs are in `%LOCALAPPDATA%\tokemetry`. The collector
runs only while the user is logged on; for a true background service, see the
NSSM alternative in step 4 below. The rest of this page is the manual,
step-by-step path.

## 1. Install without a service

```powershell
powershell -ExecutionPolicy Bypass -File deploy\collector\install.ps1 `
  -ServerUrl http://10.10.0.1:8787 -NoService
$env:Path += ";$env:LOCALAPPDATA\tokemetry\collector\Scripts"   # for the commands below
```

It installs the library versions of this repository's lock file, which are
checked for known security holes. `pip`, `pipx` and `uv tool` would not.

## 2. Check the config

`%USERPROFILE%\.config\tokemetry\collector.toml` holds:

- `server_url` — the server's address as this machine reaches it.
- `api_token` — this machine's own token, made in the dashboard (Settings, kind
  "Collector"). Do not use the administrator token: a stolen laptop would hold
  the key to everything.
- `machine_name` — a stable name for this machine in the dashboard.

Use forward slashes or escaped backslashes in any Windows path inside the file
(for example `claude_home = "C:/Users/you/.claude"`).

## 3. Verify before running as a service

```powershell
tokemetry-collector --config "$env:USERPROFILE\.config\tokemetry\collector.toml" --dry-run
tokemetry-collector --config "$env:USERPROFILE\.config\tokemetry\collector.toml" --bootstrap --once
```

The machine should appear in the dashboard with usage.

## 4. Register the Scheduled Task

```powershell
deploy\collector\windows\Register-Collector.ps1 `
  -CollectorPath "$env:LOCALAPPDATA\tokemetry\collector\Scripts\tokemetry-collector.exe" `
  -ConfigPath   "$env:USERPROFILE\.config\tokemetry\collector.toml"
Start-ScheduledTask -TaskName tokemetry-collector
```

The task is registered with an at-logon trigger and auto-restart, running as
the current interactive user. Many machines allow this only in an elevated
PowerShell. Do not use it together with the installer: that would run two
collectors.

### Alternative: run as a Windows Service with NSSM

A Scheduled Task runs only while the user is logged on. To run the collector as
a true background service (started at boot, no login required), use
[NSSM](https://nssm.cc/):

```powershell
nssm install tokemetry-collector `
  "$env:LOCALAPPDATA\tokemetry\collector\Scripts\tokemetry-collector.exe" `
  "--config `"$env:USERPROFILE\.config\tokemetry\collector.toml`""
nssm set tokemetry-collector AppExit Default Restart
nssm start tokemetry-collector
```

Run the service under the account whose `.claude` transcripts you want to
collect (`nssm set tokemetry-collector ObjectName <user> <password>`), since the
collector reads that user's profile.

## 5. Logs and troubleshooting

```powershell
# Installed with install.ps1:
Get-Content "$env:LOCALAPPDATA\tokemetry\collector.log" -Tail 20
Get-Content "$env:LOCALAPPDATA\tokemetry\supervisor.log" -Tail 20

# Does the server accept this machine?
tokemetry-collector --config "$env:USERPROFILE\.config\tokemetry\collector.toml" --check

# Scheduled Task state and last run result:
Get-ScheduledTask -TaskName tokemetry-collector | Get-ScheduledTaskInfo

# Run one cycle in the foreground to see errors directly:
tokemetry-collector --config "$env:USERPROFILE\.config\tokemetry\collector.toml" --once
```

- **No data in the dashboard.** Confirm `server_url` is reachable over
  WireGuard and `api_token` is valid.
- **Task runs but nothing uploads.** Confirm the task's user matches the
  account that runs Claude Code; the collector reads that user's `.claude`.
- **Task does not start.** Check the last run result above; a `0x1` usually
  means a wrong `CollectorPath` or `ConfigPath`.

The collector is offline- and crash-safe: usage is queued locally in SQLite and
uploaded when the server is reachable. The server deduplicates, so re-runs
never double-count. The Anthropic OAuth token never leaves the machine; only
utilization percentages are uploaded.
