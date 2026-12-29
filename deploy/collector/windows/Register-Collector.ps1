<#
.SYNOPSIS
    Register the tokemetry collector as a Windows Scheduled Task that runs at
    logon and keeps running.

.DESCRIPTION
    An alternative to install.ps1, which needs no Scheduled Task. Registering a
    task needs an elevated PowerShell on many machines ("Access is denied").

    Creates a task that launches the installed tokemetry-collector against a
    config file. Run in a PowerShell session as the user who runs your AI tools
    (the collector reads that user's files).

.PARAMETER CollectorPath
    Full path to the tokemetry-collector executable.

.PARAMETER ConfigPath
    Full path to the collector TOML configuration file.

.EXAMPLE
    ./Register-Collector.ps1 -CollectorPath "$env:LOCALAPPDATA\tokemetry\collector\Scripts\tokemetry-collector.exe" `
        -ConfigPath "$env:USERPROFILE\.config\tokemetry\collector.toml"
#>
param(
    [Parameter(Mandatory = $true)][string]$CollectorPath,
    [Parameter(Mandatory = $true)][string]$ConfigPath
)

$ErrorActionPreference = 'Stop'
$taskName = 'tokemetry-collector'

$action = New-ScheduledTaskAction -Execute $CollectorPath -Argument "--config `"$ConfigPath`""
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
# Without these a task is ended after three days, and when a laptop is unplugged.
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable -DontStopOnIdleEnd -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force

Write-Host "Registered scheduled task '$taskName'. Start it now with: Start-ScheduledTask -TaskName $taskName"
