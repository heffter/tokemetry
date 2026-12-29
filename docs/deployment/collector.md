# Deploying a collector

Run one collector per machine that uses Claude Code. It tails the local
transcripts and polls the limit endpoint, uploading to the server over
the LAN or WireGuard.

## Quick install (one command)

From a clone of the repository, a single command installs uv and the collector,
writes the config, and registers the platform service. Run it as the user who
runs Claude Code (the collector reads that user's `.claude`).

Linux / macOS:

```bash
deploy/collector/install.sh \
  --server-url http://10.10.0.1:8787 \
  --machine-name my-laptop
```

Windows (PowerShell):

```powershell
deploy\collector\install.ps1 `
  -ServerUrl http://10.10.0.1:8787 `
  -MachineName my-desktop
```

The installer asks for the token (or takes it from `TOKEMETRY_TOKEN`), asks the
server whether it accepts it, and stops with the reason if not. Re-running
upgrades an existing install and changes only the settings you pass, which is
also how you point a collector at another server. `--uninstall` / `-Uninstall`
removes it and keeps the config and the queue.

The per-platform guides — [Windows](collector-windows.md),
[Linux](collector-linux.md), [macOS](collector-macos.md) — lead with the same
installer and add platform-specific troubleshooting. The rest of this page is
the manual, step-by-step path if you would rather do it by hand.

## Install without a service

`--no-service` (`-NoService` on Windows) installs and configures the collector
and leaves starting it to you:

```bash
deploy/collector/install.sh --server-url http://10.10.0.1:8787 --no-service
```

The program is then `~/.local/share/tokemetry/collector/bin/tokemetry-collector`
(Windows: `%LOCALAPPDATA%\tokemetry\collector\Scripts\tokemetry-collector.exe`)
and its config `~/.config/tokemetry/collector.toml`. The commands below call the
program by its name; use the full path or put it on your PATH.

Please do not install the package with `pip`, `pipx` or `uv tool`. They do not
use this repository's lock file, so they fetch library versions that nobody has
checked, and `pip` and `pipx` would look for our core package on PyPI, where it
is not ours.

Ask the server whether it is reachable and accepts the token (uploads nothing):

```bash
tokemetry-collector --config ~/.config/tokemetry/collector.toml --check
```

Import history once (from Claude Code's stats cache), then run normally:

```bash
tokemetry-collector --config ~/.config/tokemetry/collector.toml --bootstrap --once
```

## Run as a service

### Linux (systemd user service)

```bash
mkdir -p ~/.config/systemd/user
cp deploy/collector/systemd/tokemetry-collector.service ~/.config/systemd/user/
# Edit the ExecStart path if your install location differs.
systemctl --user daemon-reload
systemctl --user enable --now tokemetry-collector
loginctl enable-linger "$USER"   # keep it running when logged out
```

### macOS (launchd agent)

```bash
cp deploy/collector/launchd/com.tokemetry.collector.plist ~/Library/LaunchAgents/
# Edit the CHANGE_ME paths for your user.
launchctl load ~/Library/LaunchAgents/com.tokemetry.collector.plist
```

### Windows (Scheduled Task)

`install.ps1` needs no Scheduled Task and no administrator rights. If you prefer
a task, run this in an elevated PowerShell as the user who runs Claude Code:

```powershell
deploy\collector\windows\Register-Collector.ps1 `
  -CollectorPath "$env:LOCALAPPDATA\tokemetry\collector\Scripts\tokemetry-collector.exe" `
  -ConfigPath   "$env:USERPROFILE\.config\tokemetry\collector.toml"
Start-ScheduledTask -TaskName tokemetry-collector
```

## Notes

- A relative `state_db_path` is taken from the directory of the config file.
  Earlier versions took it from the working directory of the service. After an
  upgrade such a collector starts a new state file and reads the transcripts
  again, which the server deduplicates.

- The collector is offline- and crash-safe: usage is queued locally in SQLite
  and uploaded when the server is reachable; the server deduplicates, so
  re-runs never double-count.
- Uploaded are token counts, model, time, session id, project path, git branch,
  client version, machine name and limits (for Codex with the account id); no
  prompts and no answers.
- The Anthropic OAuth token never leaves the machine; of the limits only utilization
  percentages are uploaded (see [collector overview](../collector/overview.md)).
