<#
.SYNOPSIS
    One-command installer for the tokemetry collector on Windows.

.DESCRIPTION
    Installs uv (if missing) and the collector, writes the config, asks the
    server whether it accepts this machine, and starts the collector now and at
    every logon. Needs no administrator rights. Run it from a clone of the
    repository in a PowerShell session as the user who runs Claude Code (the
    collector reads that user's %USERPROFILE%\.claude).

    Re-running upgrades the collector and changes only the settings you pass.

.PARAMETER ServerUrl
    Server base URL, e.g. http://192.168.1.20:8787.

.PARAMETER Token
    API bearer token. Better: leave it out and type it when asked, or set
    TOKEMETRY_TOKEN; a parameter stays in the PowerShell history.

.PARAMETER MachineName
    Machine label in the dashboard. Defaults to this computer's name.

.PARAMETER ConfigPath
    Config file path. Defaults to %USERPROFILE%\.config\tokemetry\collector.toml.

.PARAMETER FromGit
    Install the collector from GitHub instead of from this clone.

.PARAMETER NoService
    Install and configure only; do not start it now or at logon.

.PARAMETER SkipCheck
    Go on although the server cannot be reached now; usage is queued until it can.

.PARAMETER NewToken
    Ask for a token although the config has one.

.PARAMETER Uninstall
    Stop and remove the collector; keep the config and the queue.

.EXAMPLE
    ./install.ps1 -ServerUrl "http://192.168.1.20:8787"   # asks for the token
#>
[CmdletBinding()]
param(
    [string]$ServerUrl,
    [string]$Token,
    [string]$MachineName,
    [string]$ConfigPath = (Join-Path $env:USERPROFILE '.config\tokemetry\collector.toml'),
    [switch]$FromGit,
    [switch]$NoService,
    [switch]$SkipCheck,
    [switch]$NewToken,
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$GitUrl = 'https://github.com/heffter/tokemetry.git'
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$ExampleConfig = Join-Path $RepoRoot 'deploy\collector.example.toml'
$SupervisorSource = Join-Path $PSScriptRoot 'windows\Collector-Supervisor.ps1'
$InstallDir = Join-Path $env:LOCALAPPDATA 'tokemetry'
$Supervisor = Join-Path $InstallDir 'Collector-Supervisor.ps1'
$Venv = Join-Path $InstallDir 'collector'
$Collector = Join-Path $Venv 'Scripts\tokemetry-collector.exe'
$Launcher = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\tokemetry-collector.cmd'
# The uv to install where there is none; the same as in deploy/Dockerfile.
$UvVersion = '0.11.13'
$TaskName = 'tokemetry-collector'

function Write-Step { param([string]$Message) Write-Host "`n==> $Message" }
function Write-Detail { param([string]$Message) Write-Host "  $Message" }

function Install-Uv {
    Write-Step 'Ensuring uv is installed'
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        Write-Detail "uv already present: $((Get-Command uv).Source)"
        # The lock file needs uv 0.9.17 or later; an older one cannot read it.
        # Through cmd: Windows PowerShell turns redirected errors into its own.
        & $env:ComSpec /d /c "uv tree --quiet --frozen --project `"$RepoRoot`" >nul 2>nul"
        if ($LASTEXITCODE -ne 0) {
            throw "this uv cannot read $RepoRoot\uv.lock. Most likely it is too old: run 'uv self update' (or update it the way you installed it) and re-run"
        }
        return
    }
    Write-Detail "installing uv $UvVersion from https://astral.sh/uv"
    # Windows PowerShell 5.1 may still offer older TLS versions first.
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    Invoke-RestMethod "https://astral.sh/uv/$UvVersion/install.ps1" | Invoke-Expression
    # The installer drops uv in %USERPROFILE%\.local\bin; make it visible now.
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "uv installation did not put 'uv' on PATH; open a new shell and re-run"
    }
}

function Install-Collector {
    Write-Step 'Installing the collector'
    $source = $RepoRoot
    $clone = $null
    if ($FromGit) {
        Write-Detail "source: $GitUrl"
        $clone = Join-Path ([System.IO.Path]::GetTempPath()) ([System.IO.Path]::GetRandomFileName())
        & git clone --quiet --depth 1 $GitUrl $clone
        if ($LASTEXITCODE -ne 0) { throw "cannot clone $GitUrl" }
        $source = $clone
    }
    elseif (-not (Test-Path (Join-Path $source 'apps\collector\pyproject.toml'))) {
        throw "collector package not found in $source; run from a clone or pass -FromGit"
    }
    else { Write-Detail "source: $source" }
    # From the lock file: exactly the versions that were checked for known holes,
    # with their checksums verified. Our own two packages are always built anew,
    # or uv would reuse what it built from this directory before.
    $env:UV_PROJECT_ENVIRONMENT = $Venv
    try {
        & uv sync --quiet --frozen --no-dev --no-editable --project $source --package tokemetry-collector `
            --reinstall-package tokemetry-collector --reinstall-package tokemetry-core
        if ($LASTEXITCODE -ne 0) { throw "uv sync failed (exit $LASTEXITCODE)" }
    }
    finally {
        Remove-Item env:UV_PROJECT_ENVIRONMENT
        if ($clone) { Remove-Item -LiteralPath $clone -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

function Remove-OldTool {
    # Versions before this one were installed as a uv tool.
    if (Test-Path -LiteralPath (Get-OldCollectorBin)) {
        Write-Detail 'removing the copy of an earlier version'
        & uv tool uninstall --quiet tokemetry-collector
    }
}

function Get-OldCollectorBin {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        return (Join-Path $env:USERPROFILE '.local\bin\tokemetry-collector.exe')
    }
    # uv writes UTF-8; Windows PowerShell reads it in the code page of the
    # console, which breaks the path of a user whose name has an accent.
    $encoding = [Console]::OutputEncoding
    try {
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
        $dir = & uv tool dir --bin
    }
    finally { [Console]::OutputEncoding = $encoding }
    if ($LASTEXITCODE -ne 0) { throw 'uv tool dir failed' }
    return (Join-Path $dir 'tokemetry-collector.exe')
}

function Stop-Collector {
    # Its program file is locked while it runs, so an upgrade needs it stopped.
    # Only what belongs to this install is ended.
    $programs = @($Collector, (Get-OldCollectorBin))
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        Write-Detail 'removing the Scheduled Task of an earlier install'
        try {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        }
        catch { throw "cannot remove the Scheduled Task '$TaskName' ($_). Remove it once in an elevated PowerShell: Unregister-ScheduledTask -TaskName $TaskName" }
    }
    Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains("-File `"$Supervisor`"") } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    $running = @(Get-Process -Name 'tokemetry-collector' -ErrorAction SilentlyContinue |
        Where-Object { $programs -contains $_.Path })
    if ($running.Count -gt 0) {
        Write-Detail 'stopping the running collector'
        $running | Stop-Process -Force
        $running | Wait-Process -Timeout 15 -ErrorAction SilentlyContinue
    }
}

function Test-ConfigReady {
    # Ready once the placeholder token has been replaced with a real one.
    if (-not (Test-Path -LiteralPath $ConfigPath)) { return $false }
    return -not (Select-String -LiteralPath $ConfigPath -Pattern 'tkm_replace_me|tkm_change_me' -Quiet)
}

function Read-Token {
    if (-not $script:Token) { $script:Token = Request-Token }
    # Pasting often brings a space or a line end along.
    $script:Token = "$script:Token" -replace '\s', ''
}

function Request-Token {
    if ($env:TOKEMETRY_TOKEN) { return $env:TOKEMETRY_TOKEN }
    if (((Test-ConfigReady) -and -not $NewToken) -or -not [Environment]::UserInteractive -or [Console]::IsInputRedirected) { return }
    $secure = Read-Host -AsSecureString '  API token for this machine (not shown)'
    return (New-Object System.Net.NetworkCredential('', $secure)).Password
}

function Set-ConfigValue {
    # Set a top-level key; everything else in the file stays as it is.
    param([string]$Content, [string]$Key, [string]$Value)
    if ($Value -match '["\\\r\n]') { throw "$Key must not contain quotes, backslashes or line breaks" }
    $line = "$Key = `"$Value`""
    # The top level ends at the first table header.
    $table = [regex]::Match($Content, '(?m)^[ \t]*\[')
    $end = if ($table.Success) { $table.Index } else { $Content.Length }
    $top = $Content.Substring(0, $end)
    $pattern = [regex]"(?m)^[ \t]*$Key[ \t]*=[^\r\n]*"
    if ($pattern.IsMatch($top)) {
        # A MatchEvaluator keeps '$' in the value literal.
        $top = $pattern.Replace($top, { $line }.GetNewClosure(), 1)
    }
    else { $top = $line + "`r`n" + $top }
    return $top + $Content.Substring($end)
}

function Write-Config {
    Write-Step "Writing config $ConfigPath"
    $source = $ConfigPath
    $name = $MachineName
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        if (-not (Test-Path $ExampleConfig)) {
            throw "example config not found at $ExampleConfig; run from a clone"
        }
        $source = $ExampleConfig
        # Give a new machine a real label even when -MachineName is omitted.
        if (-not $name) { $name = $env:COMPUTERNAME }
    }
    elseif (-not ($ServerUrl -or $script:Token -or $name)) {
        Write-Detail 'exists; nothing to change'
        return
    }
    $content = [System.IO.File]::ReadAllText($source)
    if ($ServerUrl)     { $content = Set-ConfigValue $content 'server_url' $ServerUrl }
    if ($script:Token)  { $content = Set-ConfigValue $content 'api_token' $script:Token }
    if ($name)          { $content = Set-ConfigValue $content 'machine_name' $name }
    New-Item -ItemType Directory -Force (Split-Path -Parent $ConfigPath) | Out-Null
    # UTF-8 WITHOUT a BOM: Python's tomllib rejects one, and Windows PowerShell
    # 5.1's `Set-Content -Encoding utf8` writes one.
    [System.IO.File]::WriteAllText($ConfigPath, $content, (New-Object System.Text.UTF8Encoding($false)))
    Write-Detail 'written'
}

function Invoke-ServerCheck {
    param([string]$Bin)
    Write-Step 'Asking the server whether it accepts this machine (uploads nothing)'
    & $Bin --config $ConfigPath --check
    if ($LASTEXITCODE -eq 0) { return }
    if ($SkipCheck) {
        Write-Warning 'the check failed; going on because of -SkipCheck. Usage is queued until the server accepts it'
        return
    }
    throw 'The collector was NOT started. Fix the problem above and re-run with the right -ServerUrl or token (or -SkipCheck to queue usage until the server is there).'
}

function Start-Collector {
    param([string]$Bin)
    Write-Step 'Starting the collector, now and at every logon'
    New-Item -ItemType Directory -Force $InstallDir | Out-Null
    Copy-Item -LiteralPath $SupervisorSource -Destination $Supervisor -Force
    # `%` starts a variable in a batch file, and cmd reads the file in the code
    # page of the system unless told otherwise.
    $command = "powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Supervisor`" -CollectorPath `"$Bin`" -ConfigPath `"$ConfigPath`""
    $lines = @(
        '@echo off'
        'chcp 65001 >nul'
        'rem tokemetry: keeps the usage collector running (deploy/collector/install.ps1).'
        'start "" /min ' + $command.Replace('%', '%%')
        ''
    )
    [System.IO.File]::WriteAllText($Launcher, ($lines -join "`r`n"), (New-Object System.Text.UTF8Encoding($false)))
    # The way logon starts it.
    Start-Process -FilePath $env:ComSpec -ArgumentList '/d', '/c', "`"$Launcher`"" -WindowStyle Hidden
    foreach ($try in 1..30) {
        Start-Sleep -Seconds 1
        if (Get-Process -Name 'tokemetry-collector' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $Bin }) {
            Write-Detail "running; its log is $(Join-Path $InstallDir 'collector.log')"
            return
        }
    }
    throw "the collector did not start; see $(Join-Path $InstallDir 'supervisor.log')"
}

function Uninstall-Collector {
    Write-Step 'Removing the collector'
    foreach ($file in $Launcher, $Supervisor) {
        if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file }
    }
    Stop-Collector
    if (Test-Path -LiteralPath $Venv) { Remove-Item -LiteralPath $Venv -Recurse -Force }
    if (Get-Command uv -ErrorAction SilentlyContinue) { Remove-OldTool }
    Write-Step "Removed. Kept: $(Split-Path -Parent $ConfigPath) (config with the token, and usage that was not uploaded yet)"
}

# --- main ---
# It is started in another directory, and .NET has its own current directory.
$ConfigPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ConfigPath)

if ($Uninstall) {
    Uninstall-Collector
    return
}

Install-Uv
Stop-Collector
Install-Collector
Remove-OldTool
$bin = $Collector
Write-Detail "collector: $bin"
Read-Token
Write-Config

if (-not (Test-ConfigReady)) {
    Write-Step 'Config needs values before the collector can run'
    Write-Detail "finish with: $PSCommandPath -ServerUrl http://YOUR-SERVER:8787"
    Write-Detail '(it asks for the token)'
    return
}

Invoke-ServerCheck -Bin $bin

if ($NoService) {
    Write-Step 'Not starting it (-NoService)'
    return
}
Start-Collector -Bin $bin
Write-Step 'Done. The collector is installed and running.'
