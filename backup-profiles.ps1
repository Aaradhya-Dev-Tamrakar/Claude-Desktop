<#
.SYNOPSIS
    Backs up Claude Desktop profile directories (%USERPROFILE%\.claude-profiles) and profiles.json.

.USAGE
    .\backup-profiles.ps1
    .\backup-profiles.ps1 -BackupDir "F:\claude-profiles-backup" -Users user1,user2
    .\backup-profiles.ps1 -WhatIf
#>
param(
    [string]$BackupDir,
    [string[]]$Users,
    [string]$ProfilesDir = (Join-Path $env:USERPROFILE ".claude-profiles"),
    [string]$ConfigFile = (Join-Path $PSScriptRoot "profiles.json"),
    [switch]$WhatIf,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $ProfilesDir)) {
    Write-Host "[!] Profiles directory not found: '$ProfilesDir'." -ForegroundColor Red
    exit 1
}

if ([string]::IsNullOrWhiteSpace($BackupDir)) {
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $BackupDir = Join-Path $PSScriptRoot "backups\profiles-$stamp"
}

if ((Test-Path $BackupDir) -and -not $Force -and -not $WhatIf) {
    $existing = Get-ChildItem -Path $BackupDir -Force -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "[!] Backup destination '$BackupDir' already exists and is not empty. Pass -Force to overwrite." -ForegroundColor Red
        exit 1
    }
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
        Get-ChildItem -Path $ProfilesDir -Directory -Filter "user*" -ErrorAction SilentlyContinue |
            Sort-Object Name |
            Select-Object -ExpandProperty Name
    )
}

if ($WhatIf) {
    Write-Host "[WhatIf] Would create backup in '$BackupDir'" -ForegroundColor DarkCyan
    if (Test-Path $ConfigFile) {
        Write-Host "[WhatIf] Would copy '$ConfigFile' -> '$(Join-Path $BackupDir 'profiles.json')'" -ForegroundColor DarkCyan
    }
    foreach ($u in $targetUsers) {
        $src = Join-Path $ProfilesDir $u
        if (Test-Path $src) {
            Write-Host "[WhatIf] Would mirror '$src' -> '$(Join-Path $BackupDir $u)'" -ForegroundColor DarkCyan
        } else {
            Write-Warning "[WhatIf] Profile folder not found: '$src'"
        }
    }
    exit 0
}

New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null

if (Test-Path $ConfigFile) {
    Copy-Item -Path $ConfigFile -Destination (Join-Path $BackupDir "profiles.json") -Force
}

$activeFile = Join-Path $ProfilesDir ".active_profile"
if (Test-Path $activeFile) {
    Copy-Item -Path $activeFile -Destination (Join-Path $BackupDir ".active_profile") -Force
}

$backedUp = @()
foreach ($u in $targetUsers) {
    $src = Join-Path $ProfilesDir $u
    if (-not (Test-Path $src)) {
        Write-Warning "Skipping missing profile folder: '$src'"
        continue
    }
    $dst = Join-Path $BackupDir $u
    & robocopy $src $dst /MIR /R:1 /W:1 /NP /NFL /NDL | Out-Null
    $rc = $LASTEXITCODE
    if ($rc -ge 8) {
        throw "robocopy failed backing up '$u' with exit code $rc"
    }
    $backedUp += $u
}

$manifest = [ordered]@{
    created_at         = (Get-Date).ToString("o")
    source_profiles_dir = $ProfilesDir
    source_config_file = $ConfigFile
    users              = $backedUp
}
$manifest | ConvertTo-Json -Depth 4 | Set-Content -Path (Join-Path $BackupDir "backup-manifest.json") -Encoding UTF8

Write-Host "[OK] Backed up $($backedUp.Count) profile(s) ($($backedUp -join ', ')) -> '$BackupDir'" -ForegroundColor Green
exit 0
