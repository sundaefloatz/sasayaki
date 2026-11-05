<#
  backup-state.ps1 -- snapshots Sasayaki's "database" into a timestamped zip under _data\backups.
  Immich-style: ORIGINALS (the audio) are never touched; only DERIVED state is backed up, and
  REGENERABLE caches (thumbs, the _tr translation cache) are excluded since they rebuild from source.
  Backs up: the JSON indexes in _wiki (audio_index/tags/grades/stats/title_translations/ensemble/eta),
  the local-AI wiki notes (.md) + DLsite metadata, and cluster/job state in _jobs. Optional NAS copy.

    pwsh -File backup-state.ps1                 # local snapshot, keep last 12
    pwsh -File backup-state.ps1 -ToNas          # also copy to the NAS
#>
param([int]$Keep = 12, [switch]$ToNas, [string]$NasPath = '\\192.168.1.10\personal_folder\Backup\Sasayaki')
$ErrorActionPreference = 'Continue'
$sub = $PSScriptRoot
# 2026-09-10: the app lives outside the library now; _data/_wiki sit beside this script.
# (Before, this resolved to <library>\_data\backups, which is why the library root kept sprouting
# zips after the Aug-12 consolidation.)
$asmr = $sub
$wiki = Join-Path $asmr '_wiki'
$bkDir = Join-Path $asmr '_data\backups'
New-Item -ItemType Directory -Force $bkDir | Out-Null
$stamp = Get-Date -Format yyyyMMdd_HHmmss
$staging = Join-Path $env:TEMP "sasa-bk-$stamp"
New-Item -ItemType Directory -Force $staging | Out-Null

# 1. JSON indexes at the _wiki root (the core "database")
Copy-Item (Join-Path $wiki '*.json') $staging -Force -ErrorAction SilentlyContinue
Get-ChildItem $wiki -Filter '.lang_audit.json' -Force -ErrorAction SilentlyContinue | Copy-Item -Destination $staging -Force -ErrorAction SilentlyContinue
# 2. wiki note subfolders (.md research + DLsite metadata) — preserve structure, skip the regenerable thumbs cache
$wnotes = Join-Path $staging 'wiki'
Get-ChildItem $wiki -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -ne 'thumbs' } | ForEach-Object {
    $d = Join-Path $wnotes $_.Name; New-Item -ItemType Directory -Force $d | Out-Null
    Copy-Item (Join-Path $_.FullName '*') $d -Recurse -Force -ErrorAction SilentlyContinue
}
# 3. cluster/job state
$jobs = Join-Path $sub '_jobs'
if (Test-Path $jobs) {
    $jd = Join-Path $staging 'jobs'; New-Item -ItemType Directory -Force $jd | Out-Null
    Copy-Item (Join-Path $jobs '*.json') $jd -Force -ErrorAction SilentlyContinue
    Copy-Item (Join-Path $jobs '*.txt') $jd -Force -ErrorAction SilentlyContinue
}

$zip = Join-Path $bkDir "sasayaki-state-$stamp.zip"
Compress-Archive -Path (Join-Path $staging '*') -DestinationPath $zip -Force
Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue
$mb = [math]::Round((Get-Item $zip).Length / 1MB, 2)
Write-Host "backup -> $zip ($mb MB)"

# prune to the last $Keep
Get-ChildItem $bkDir -Filter 'sasayaki-state-*.zip' | Sort-Object LastWriteTime -Descending | Select-Object -Skip $Keep | Remove-Item -Force -ErrorAction SilentlyContinue

if ($ToNas) {
    try { New-Item -ItemType Directory -Force $NasPath -ErrorAction Stop | Out-Null; Copy-Item $zip $NasPath -Force; Write-Host "copied to NAS: $NasPath" }
    catch { Write-Host "NAS copy failed (is the share mounted?): $($_.Exception.Message)" }
}
