<#
.SYNOPSIS
    Registers or removes a current-user Windows logon Scheduled Task for the Claude-Desktop broker daemon.
.USAGE
    .\scripts\install_broker_autostart.ps1
    .\scripts\install_broker_autostart.ps1 -Uninstall
#>
param(
    [switch]$Uninstall,
    [string]$TaskName = "ClaudeDesktopBrokerDaemon"
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[+] Removed scheduled task '$TaskName'." -ForegroundColor Green
    } else {
        Write-Host "[i] Scheduled task '$TaskName' is not installed." -ForegroundColor Gray
    }
    exit 0
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Pythonw = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $Pythonw)) {
    $Pythonw = "pythonw.exe"
}
$DaemonScript = Join-Path $RepoRoot "mcp-servers\broker\daemon.py"
if (-not (Test-Path $DaemonScript)) {
    throw "Daemon script not found at '$DaemonScript'"
}

$Action = New-ScheduledTaskAction -Execute $Pythonw -Argument "`"$DaemonScript`"" -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 0)
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Force | Out-Null
Write-Host "[+] Installed current-user logon task '$TaskName' ($Pythonw $DaemonScript)." -ForegroundColor Green
