<#
.SYNOPSIS
  Track the external Sasayaki NVMe (the portable worker / full-studio drive) and keep its code in sync
  with the main tree as we add tools. Detects the drive by marker, reports presence + drift, and on
  -Sync mirrors the CODE (scripts/pages/recipes) onto it. NEVER copies _secrets (cookies stay off a
  portable drive) or the big _data/library — code + small state only, so the drive is a current,
  runnable Sasayaki you can carry anywhere.

  Two SEPARATE things live on the same stick, always as siblings, never nested:
    <drive>\Sasayaki-Worker\   flat worker-bootstrap bundle (JACK-IN.bat + worker-core.ps1 et al) --
                                pushed by -Worker (when the stick is plugged in HERE), or self-pulled
                                by update-worker.ps1 once JACK-IN.bat has run at least once on the box.
    <drive>\Sasayaki\          full pipeline code mirror -- pushed by -Sync, unrelated to the worker role.

  .\sync-worker-drive.ps1            # detect + report drift (no writes)
  .\sync-worker-drive.ps1 -Sync      # push the latest pipeline code onto the drive
  .\sync-worker-drive.ps1 -Worker    # push the flat worker-bootstrap bundle (the JACK-IN.bat chicken-
                                      # and-egg fix: use this once on a stick that doesn't have it yet)
  .\sync-worker-drive.ps1 -Schedule  # auto-sync whenever the drive appears (every 15 min, guarded)
#>
param([switch]$Sync, [switch]$Worker, [switch]$Schedule)

$Src = "C:\Users\owner\Documents\dev\sasayaki"
$Markers = @('Sasayaki-Worker', 'START-WORKER.bat', 'Sasayaki', '.sasayaki-worker')
$ExclDirs = @('_secrets', '_jobs', '__pycache__', '.git', 'fonts', '_remote', '.venv', 'venv', 'node_modules')   # secrets/logs/models/junk never travel — code only
$Stamp = Join-Path $Src '_data\worker_drive.json'

# Mirrors $script:WorkerFiles in Show-SubtitlerLog.ps1 (the HTTP-pull manifest) -- same bundle,
# pushed locally instead of pulled remotely. Keep both lists in sync when the bundle changes.
$WorkerBundle = @(
    '_remote\JACK-IN.bat', '_remote\worker-core.ps1', '_remote\node-info-server.ps1',
    '_remote\worker-register.ps1', '_remote\update-worker.ps1',
    'asr_worker.py', 'fw_transcribe.py', 'ai_candidate_receipts.py', 'dispatch_translate.py', 'translate_subs.py',
    'verify_translations.py', 'eta.py',
    '_deploy\docker-compose.asr.yml', '_deploy\Dockerfile.asr', 'requirements-worker.txt'
)

if ($Schedule) {
    $act = New-ScheduledTaskAction -Execute 'pwsh.exe' -Argument "-NoProfile -File `"$PSCommandPath`" -Sync"
    $trg = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(3) -RepetitionInterval (New-TimeSpan -Minutes 15)
    Register-ScheduledTask -TaskName 'Sasayaki-WorkerDrive-Sync' -Action $act -Trigger $trg -Force `
        -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable) | Out-Null
    Write-Host 'scheduled Sasayaki-WorkerDrive-Sync (auto-syncs when the drive is present).' -ForegroundColor Green; return
}

# --- detect the drive ---
$found = $null
foreach ($d in (Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue | Where-Object { $_.Name -notin @('C', 'D') -and $_.Root })) {
    foreach ($m in $Markers) { if (Test-Path -LiteralPath (Join-Path $d.Root $m)) { $found = $d; $marker = $m; break } }
    if ($found) { break }
}

if (-not $found) {
    $present = (Get-PSDrive -PSProvider FileSystem -EA SilentlyContinue | Where-Object Name -notin 'C', 'D').Name -join ','
    $rec = @{ connected = $false; checked = (Get-Date -Format 'yyyy-MM-dd HH:mm'); otherDrives = $present }
    New-Item -ItemType Directory -Force -Path (Split-Path $Stamp) | Out-Null
    ($rec | ConvertTo-Json) | Set-Content -LiteralPath $Stamp -Encoding utf8
    Write-Host "worker NVMe: NOT CONNECTED  (other drives: $present)" -ForegroundColor Yellow
    Write-Host "  plug it in and re-run; or -Schedule to auto-sync when it appears." -ForegroundColor DarkGray
    return
}

$root = $found.Root.TrimEnd('\')
$free = [math]::Round($found.Free / 1GB, 1)
Write-Host "worker NVMe: CONNECTED at $root (marker '$marker', $free GB free)" -ForegroundColor Green

if ($Worker) {
    # Flat push into Sasayaki-Worker\ -- fixes a stick that predates JACK-IN.bat (bootstrapped via
    # one of the retired START-WORKER*.bat scripts) and so can never self-update via update-worker.ps1,
    # since that script itself has to already be on the stick to pull anything, JACK-IN.bat included.
    $wdst = Join-Path $root 'Sasayaki-Worker'
    New-Item -ItemType Directory -Force -Path $wdst | Out-Null
    $n = 0
    foreach ($rel in $WorkerBundle) {
        $s = Join-Path $Src $rel
        if (-not (Test-Path -LiteralPath $s)) { Write-Host "  ! missing source: $rel" -ForegroundColor Yellow; continue }
        Copy-Item -LiteralPath $s -Destination (Join-Path $wdst (Split-Path $rel -Leaf)) -Force
        $n++
    }
    Write-Host "  worker bundle -> $wdst ($n file(s), flat)" -ForegroundColor Green
    Write-Host "  next: plug this stick into the worker PC and double-click JACK-IN.bat there." -ForegroundColor DarkGray
    return
}

# Always a SIBLING of Sasayaki-Worker, never nested inside it: Sasayaki-Worker\ is the flat
# worker-bootstrap folder (worker-core.ps1 et al -- $HERE = $PSScriptRoot expects nothing else
# in there), the full pipeline mirror is a separate concern one level up on the same drive.
$Dst = Join-Path $root 'Sasayaki'

# ALLOWLIST the code file-types at the root (no /E recursion) -> the tools, not the data/model/backup dirs
$common = @('*.py', '*.ps1', '*.html', '*.bat', '*.md', '*.css', '*.js', '*.txt') + @('/XO', '/COPY:DAT', '/R:1', '/W:2', '/NDL', '/NP')
$prev = & robocopy $Src $Dst @common '/L' '/NJH' '/NJS' 2>$null
$new = @($prev | Select-String -SimpleMatch 'New File').Count
$chg = @($prev | Select-String -SimpleMatch 'Newer').Count

if (-not $Sync) {
    Write-Host ("  drift: {0} new + {1} changed code files would sync.  Run with -Sync to push." -f $new, $chg) -ForegroundColor Cyan
    $rec = @{ connected = $true; root = $root; freeGB = $free; pendingNew = $new; pendingChanged = $chg; checked = (Get-Date -Format 'yyyy-MM-dd HH:mm') }
    ($rec | ConvertTo-Json) | Set-Content -LiteralPath $Stamp -Encoding utf8
    return
}

Write-Host "  syncing code -> $Dst ..." -ForegroundColor Green
$log = Join-Path $Src ('_jobs\worker_sync_{0}.log' -f (Get-Date -Format yyyyMMdd_HHmmss))
& robocopy $Src $Dst @common '/MT:8' '/TEE' "/LOG:$log" | Out-Null
$rc = $LASTEXITCODE
Write-Host ("  done (robocopy rc {0}). {1} new + {2} changed synced." -f $rc, $new, $chg) -ForegroundColor Green
$rec = @{ connected = $true; root = $root; freeGB = $free; lastSync = (Get-Date -Format 'yyyy-MM-dd HH:mm'); syncedNew = $new; syncedChanged = $chg }
($rec | ConvertTo-Json) | Set-Content -LiteralPath $Stamp -Encoding utf8
