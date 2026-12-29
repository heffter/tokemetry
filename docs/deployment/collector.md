# Collector

The collector is a small background program that reads usage from local files on
your computer and sends it to your Tokemetry server. Install it on every computer
whose usage you want to see.

Built in today:

- **Usage**: Claude Code, from its local transcripts.
- **Limits** (how full your subscription windows are): Anthropic, on by default;
  OpenAI Codex and the Z.ai coding plan, off by default.

It reads the logs of no other tool. For everything else (a gateway,
OpenTelemetry, your own scripts, your own source for the collector) see
[Connect your tools](../sources.md).

## Before you start

- A running [server](docker.md), and its address as this computer reaches it.
- A token for this computer: in the dashboard under **Settings > API tokens**,
  kind **Collector**. Do not use the administrator token: whoever steals the
  computer would have the key to everything.
- A clone of the repository:

  ```bash
  git clone https://github.com/heffter/tokemetry.git
  cd tokemetry
  ```

## Install

Run it as the user who runs your AI tools, because the collector reads that
user's files. No administrator rights are needed.

Linux and macOS:

```bash
deploy/collector/install.sh \
  --server-url http://192.168.1.20:8787 \
  --machine-name my-laptop
```

Windows (PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\collector\install.ps1 `
  -ServerUrl http://192.168.1.20:8787 `
  -MachineName my-desktop
```

The installer asks for the token (or takes it from `TOKEMETRY_TOKEN`), installs
[uv](https://docs.astral.sh/uv/) if it is missing, writes the config, asks the
server whether it accepts the token, and starts the collector now and at every
login. If the server does not accept it, the installer stops and says why.

The first upload sends the whole history that is still on the computer. With
thousands of files that takes a while; the collector logs its progress every half
minute (`sending: 120 batches done, 359 to go, about 6 min left`). You can switch
the computer off meanwhile: it goes on where it stopped.

| Linux, macOS | Windows | What it does |
|---|---|---|
| (run it again) | (run it again) | Upgrades the collector. Changes only the settings you pass, for example another server address. |
| `--new-token` | `-NewToken` | Asks for a new token. |
| `--no-service` | `-NoService` | Installs and configures only. You start it yourself. |
| `--skip-check` | `-SkipCheck` | Goes on when the server cannot be reached now. Usage waits in a queue. |
| `--uninstall` | `-Uninstall` | Removes the collector. Keeps the config and the queue. |

`install.sh --help` and `Get-Help .\deploy\collector\install.ps1 -Detailed` show
all options.

Service, logs and problems of each system: [Windows](collector-windows.md),
[Linux](collector-linux.md), [macOS](collector-macos.md).

Please do not install the package with `pip`, `pipx` or `uv tool`. They do not
use this repository's lock file, so they fetch library versions that nobody has
checked, and `pip` and `pipx` would look for our core package on PyPI, where we
do not publish it.

## Settings

| | Linux, macOS | Windows |
|---|---|---|
| Config | `~/.config/tokemetry/collector.toml` | `%USERPROFILE%\.config\tokemetry\collector.toml` |
| Program | `~/.local/share/tokemetry/collector/bin/tokemetry-collector` | `%LOCALAPPDATA%\tokemetry\collector\Scripts\tokemetry-collector.exe` |

The most important settings:

- `server_url`: the address of your server.
- `api_token`: the token of this computer. Keep the file private and never commit
  it.
- `machine_name`: the name of this computer in the dashboard.
- `[sources.claude_code]`: usage of Claude Code. Set `enabled = false` if you do
  not use it.
- `[limits.anthropic_oauth]`, `[limits.openai_codex]`,
  `[limits.zai_coding_plan]`: `enabled = true` or `false` for each limit.

[`collector.example.toml`](../../deploy/collector.example.toml) explains all of
them. Restart the collector after a change.

## Commands

These are for Linux and macOS. On Windows use the paths from the table above.

```bash
export PATH="$HOME/.local/share/tokemetry/collector/bin:$PATH"
CONFIG=~/.config/tokemetry/collector.toml

tokemetry-collector --config $CONFIG --check             # does the server accept me? uploads nothing
tokemetry-collector --config $CONFIG --dry-run           # what would be read? changes nothing
tokemetry-collector --config $CONFIG --once              # one round, then exit
tokemetry-collector --config $CONFIG --bootstrap --once  # also import old daily totals, once
```

`--bootstrap` reads the statistics file of Claude Code, which can go back further
than its transcripts.

## No data in the dashboard?

1. Run `--check`. It tells you whether the address and the token are right.
   The installer takes a token from the environment variable `TOKEMETRY_TOKEN`
   without asking, if there is one.
2. Run `--dry-run`. If it finds 0 files, the collector runs as another user than
   your AI tool, or the tool is not one of the built-in sources.
3. Look into the log; the page of your system says where it is.

Usage is there but without a cost: nobody has published a price for that model
yet, see [How prices are found](../sources.md#how-prices-are-found). It counts as
money spent although you have a flat subscription: see
[Subscription or pay per use](../sources.md#subscription-or-pay-per-use).

## Good to know

- **Nothing is lost or counted twice.** Usage waits in a local queue until the
  server confirms it, and the server recognizes what it already has.
- **What is uploaded:** token counts, model, time, session id, project path, git
  branch, client version, machine name and limits (for Codex with the account
  id). No prompts and no answers.
- **Your provider sign-ins stay on the computer.** Of the limits, the server gets
  how full each window is and when it resets.
- A relative `state_db_path` is taken from the directory of the config file.
  Earlier versions took it from the working directory of the service. After an
  upgrade such a collector starts a new state file and reads the transcripts
  again, which the server deduplicates.

How it works inside: [collector internals](../collector/overview.md).
