<#
.SYNOPSIS
    Keep the tokemetry collector running in this user session.

.DESCRIPTION
    install.ps1 copies this script to %LOCALAPPDATA%\tokemetry and starts it at
    logon from the Startup folder, which needs no administrator rights. It looks
    once a minute whether the collector runs and starts it when it does not.
    Deleting the copy (install.ps1 -Uninstall does) ends the loop.

.PARAMETER CollectorPath
    Full path to tokemetry-collector.exe.

.PARAMETER ConfigPath
    Full path to the collector TOML configuration file.

.PARAMETER PollSeconds
    Seconds between two looks.
#>
param(
    [Parameter(Mandatory = $true)][string]$CollectorPath,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [int]$PollSeconds = 60
)

$ErrorActionPreference = 'Continue'
$log = Join-Path $PSScriptRoot 'supervisor.log'
$out = Join-Path $PSScriptRoot 'collector.out.log'
$err = Join-Path $PSScriptRoot 'collector.log'

function Write-Log([string]$Message) {
    $line = '{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath $log -Value $line -Encoding utf8
}

function Test-CollectorRunning {
    $running = Get-Process -Name 'tokemetry-collector' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $CollectorPath }
    return $null -ne $running
}

# One supervisor per session: two would start two collectors on one queue.
$mutex = New-Object System.Threading.Mutex($false, 'Local\tokemetry-collector-supervisor')
try { $mine = $mutex.WaitOne(0) } catch { $mine = $true } # its holder was ended
if (-not $mine) {
    Write-Log 'another supervisor runs in this session; this one ends'
    exit 0
}

Write-Log "supervisor started for $CollectorPath"
while (Test-Path -LiteralPath $PSCommandPath) {
    if (-not (Test-CollectorRunning)) {
        # The log of the run before says why it ended.
        if (Test-Path -LiteralPath $err) {
            Move-Item -LiteralPath $err -Destination "$err.previous" -Force -ErrorAction SilentlyContinue
        }
        Write-Log 'collector not running; starting it'
        try {
            Start-Process -FilePath $CollectorPath -ArgumentList '--config', "`"$ConfigPath`"" `
                -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err -ErrorAction Stop
        }
        catch { Write-Log "could not start it: $_" }
    }
    Start-Sleep -Seconds $PollSeconds
}
