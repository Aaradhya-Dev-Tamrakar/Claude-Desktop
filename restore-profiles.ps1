<#
.SYNOPSIS
    Restores Claude Desktop profile directories (and optionally profiles.json) from a backup.

.USAGE
    .\restore-profiles.ps1
    .\restore-profiles.ps1 -BackupDir "F:\claude-profiles-backup-folder" -Users user3,user4
    .\restore-profiles.ps1 -BackupDir "F:\claude-profiles-backup-folder" -RestoreConfig -WhatIf
#>
param(
    [string]$BackupDir,
    [string[]]$Users,
    [string]$ProfilesDir = (Join-Path $env:USERPROFILE ".claude-profiles"),
    [string]$ConfigFile = (Join-Path $PSScriptRoot "profiles.json"),
    [switch]$RestoreConfig,
    [switch]$NoBackup,
    [switch]$NoStop,
    [switch]$WhatIf
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($BackupDir)) {
    $backupsRoot = Join-Path $PSScriptRoot "backups"
    if (Test-Path $backupsRoot) {
        $latest = Get-ChildItem -Path $backupsRoot -Directory -Filter "profiles-*" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending |
            Select-Object -First 1
        if ($latest) {
            $BackupDir = $latest.FullName
        }
    }
}

if ([string]::IsNullOrWhiteSpace($BackupDir) -or -not (Test-Path $BackupDir)) {
    Write-Host "[!] Backup directory not found: '$BackupDir'. Pass -BackupDir <path>." -ForegroundColor Red
    exit 1
}

$targetUsers = @()
if ($Users -and $Users.Count -gt 0) {
    foreach ($u in $Users) {
        foreach ($part in ($u -split ",")) {
            $trimmed = $part.Trim()
            if ($trimmed) { $targetUsers += $trimmed }
        }
    }
} else {
    $targetUsers = @(
        Get-ChildItem -Path $BackupDir -Directory -Filter "user*" -ErrorAction SilentlyContinue |
            Sort-Object Name |
            Select-Object -ExpandProperty Name
    )
}

if ($targetUsers.Count -eq 0) {
    Write-Host "[!] No user* profile directories found in '$BackupDir'." -ForegroundColor Red
    exit 1
}

if ($WhatIf) {
    if (-not $NoStop) {
        Write-Host "[WhatIf] Would stop running claude processes before restoring." -ForegroundColor DarkCyan
    }
    if (-not $NoBackup -and (Test-Path $ProfilesDir)) {
        Write-Host "[WhatIf] Would create pre-restore safety backup of '$ProfilesDir'." -ForegroundColor DarkCyan
    }
    foreach ($u in $targetUsers) {
        $src = Join-Path $BackupDir $u
        if (Test-Path $src) {
            Write-Host "[WhatIf] Would mirror '$src' -> '$(Join-Path $ProfilesDir $u)'" -ForegroundColor DarkCyan
        } else {
            Write-Warning "[WhatIf] Missing in backup: '$src'"
        }
    }
    if ($RestoreConfig) {
        $bakCfg = Join-Path $BackupDir "profiles.json"
        if (Test-Path $bakCfg) {
            Write-Host "[WhatIf] Would restore '$bakCfg' -> '$ConfigFile'" -ForegroundColor DarkCyan
        }
    }
    exit 0
}

if (-not $NoStop) {
    $procs = Get-Process -Name "claude" -ErrorAction SilentlyContinue
    if ($procs) {
        $procs | Stop-Process -Force
        Start-Sleep -Seconds 2
        Write-Host "[+] Stopped $($procs.Count) running claude process(es)." -ForegroundColor Cyan
    }
}

if (-not $NoBackup -and (Test-Path $ProfilesDir)) {
    $safetyDir = Join-Path $PSScriptRoot ("backups\pre-restore-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
    $backupScript = Join-Path $PSScriptRoot "backup-profiles.ps1"
    if (Test-Path $backupScript) {
        & $backupScript -BackupDir $safetyDir -ProfilesDir $ProfilesDir -ConfigFile $ConfigFile -Force
        if ($LASTEXITCODE -ne 0) {
            throw "Pre-restore safety backup failed with exit code $LASTEXITCODE"
        }
    } else {
        & robocopy $ProfilesDir $safetyDir /E /R:1 /W:1 /NP /NFL /NDL | Out-Null
        if ($LASTEXITCODE -ge 8) {
            throw "Pre-restore safety robocopy failed with exit code $LASTEXITCODE"
        }
    }
}

New-Item -ItemType Directory -Force -Path $ProfilesDir | Out-Null

$restored = @()
foreach ($u in $targetUsers) {
    $src = Join-Path $BackupDir $u
    if (-not (Test-Path $src)) {
        Write-Warning "Skipping missing profile in backup: '$src'"
        continue
    }
    $dst = Join-Path $ProfilesDir $u
    & robocopy $src $dst /MIR /R:1 /W:1 /NP /NFL /NDL | Out-Null
    $rc = $LASTEXITCODE
    if ($rc -ge 8) {
        throw "robocopy failed restoring '$u' with exit code $rc"
    }
    $restored += $u
}

if ($RestoreConfig) {
    $bakCfg = Join-Path $BackupDir "profiles.json"
    if (Test-Path $bakCfg) {
        Copy-Item -Path $bakCfg -Destination $ConfigFile -Force
    }
    $bakActive = Join-Path $BackupDir ".active_profile"
    if (Test-Path $bakActive) {
        Copy-Item -Path $bakActive -Destination (Join-Path $ProfilesDir ".active_profile") -Force
    }
}

Write-Host "[OK] Restored $($restored.Count) profile(s) ($($restored -join ', ')) from '$BackupDir'" -ForegroundColor Green
exit 0
