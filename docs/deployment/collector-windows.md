# Collector on Windows

Install it as described in the [collector guide](collector.md):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\collector\install.ps1 `
  -ServerUrl http://192.168.1.20:8787 `
  -MachineName my-desktop
```

This page has only what is special about Windows.

## How it runs

It starts at logon from the Startup folder. A small supervisor looks once a
minute whether the collector runs, and starts it again if it does not. No
administrator rights are needed. It runs only while you are logged on.

If an earlier version registered a Scheduled Task, the installer replaces it.
Removing that task may need an elevated PowerShell once; the installer says so.

## Restart and logs

```powershell
# After a change of the config; the supervisor starts it again within a minute:
Stop-Process -Name tokemetry-collector

Get-Content "$env:LOCALAPPDATA\tokemetry\collector.log" -Tail 20
Get-Content "$env:LOCALAPPDATA\tokemetry\supervisor.log" -Tail 20
```

## Run a command by hand

```powershell
$collector = "$env:LOCALAPPDATA\tokemetry\collector\Scripts\tokemetry-collector.exe"
$config = "$env:USERPROFILE\.config\tokemetry\collector.toml"

& $collector --config $config --check             # does the server accept me?
& $collector --config $config --dry-run           # what would be read?
& $collector --config $config --bootstrap --once  # import old daily totals, once
```

In the config file, write Windows paths with forward slashes, for example
`claude_home = "C:/Users/you/.claude"`.

## Other ways to start it

Install with `-NoService` first. Two collectors must not run at the same time.

### Scheduled Task

Many computers allow this only in an elevated PowerShell. Run it as the user who
runs your AI tools:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\collector\windows\Register-Collector.ps1 `
  -CollectorPath "$env:LOCALAPPDATA\tokemetry\collector\Scripts\tokemetry-collector.exe" `
  -ConfigPath   "$env:USERPROFILE\.config\tokemetry\collector.toml"
Start-ScheduledTask -TaskName tokemetry-collector

# State and result of the last run. 0x1 usually means a wrong path:
Get-ScheduledTask -TaskName tokemetry-collector | Get-ScheduledTaskInfo
```

### Windows service, runs without a logon

With [NSSM](https://nssm.cc/), in an elevated PowerShell:

```powershell
nssm install tokemetry-collector `
  "$env:LOCALAPPDATA\tokemetry\collector\Scripts\tokemetry-collector.exe" `
  "--config `"$env:USERPROFILE\.config\tokemetry\collector.toml`""
nssm set tokemetry-collector AppExit Default Restart
nssm set tokemetry-collector ObjectName <user> <password>
nssm start tokemetry-collector
```

`<user>` is the account whose usage you want to collect, because the collector
reads the files of that user.
