<#
.SYNOPSIS
  Sync the source collection D: -> zettlab (NAS) as a true MIRROR: additions, changes AND deletions
  from D: propagate to the backup (so your manual sorting in D: is reflected). Built to be safe:

  GUARDS (so a mirror can never wipe the backup by accident):
    1. abort if the source path is missing
    2. abort if the source has fewer than -Floor files (D: unmounted / wrong drive)
    3. abort if another robocopy is already running (e.g. the initial backup)
    4. preview the delete blast-radius first; if it would PURGE more than -PurgeLimit files,
       abort and ask for -Force (catches "D: got wiped -> don't mirror-delete the backup")

.EXAMPLE
  .\sync-collection.ps1 -Preview      # show what would be added / deleted, change nothing
  .\sync-collection.ps1               # do the mirror (guarded)
  .\sync-collection.ps1 -Force        # allow a large purge (you really did delete a lot)
  .\sync-collection.ps1 -Schedule     # register a daily 4:30am guarded auto-sync
#>
param(
  [switch]$Preview,
  [switch]$Force,
  [switch]$Schedule,
  [int]$PurgeLimit = 300,
  [int]$Floor = 1000
)

$Src = 'D:\Resources\Media\Music\Asmr'
$Dst = '\\192.168.1.10\personal_folder\Backup\Sasayaki-Collection'
$Excl = @((Join-Path $Src '_data\_trash'), '__pycache__', '.git')
$Log = Join-Path $PSScriptRoot ('_jobs\sync_collection_{0}.log' -f (Get-Date -Format yyyyMMdd_HHmmss))

function Notify($msg) {
  try { $n = Join-Path $PSScriptRoot 'notify.ps1'; if (Test-Path $n) { & $n $msg } } catch {}
}

if ($Schedule) {
  $act = New-ScheduledTaskAction -Execute 'pwsh.exe' -Argument "-NoProfile -File `"$PSCommandPath`""
  $trg = New-ScheduledTaskTrigger -Daily -At 4:30am
  Register-ScheduledTask -TaskName 'Sasayaki-Sync-Collection' -Action $act -Trigger $trg -Force `
    -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd) | Out-Null
  Write-Host "Scheduled: Sasayaki-Sync-Collection daily 4:30am (guarded mirror)." -ForegroundColor Green
  return
}

# --- guard 1+2: source health (the rail that stops a wipe) ---
if (-not (Test-Path -LiteralPath $Src)) { Write-Host "ABORT: source missing ($Src) — refusing to mirror." -ForegroundColor Red; Notify 'sync ABORT: source missing'; exit 1 }
$srcCount = (Get-ChildItem -LiteralPath $Src -Recurse -File -ErrorAction SilentlyContinue).Count
if ($srcCount -lt $Floor) { Write-Host "ABORT: source has only $srcCount files (< $Floor) — looks unmounted/wrong. Protecting the backup." -ForegroundColor Red; Notify "sync ABORT: only $srcCount source files"; exit 1 }

# --- guard 3: don't collide with another copy job ---
if (Get-Process robocopy -ErrorAction SilentlyContinue) { Write-Host "ABORT: a robocopy is already running (initial backup?). Try again once it finishes." -ForegroundColor Yellow; exit 1 }

# --- dest reachable ---
if (-not (Test-Path -LiteralPath $Dst)) { try { New-Item -ItemType Directory -Force -Path $Dst | Out-Null } catch { Write-Host "ABORT: destination unreachable ($Dst)." -ForegroundColor Red; Notify 'sync ABORT: NAS unreachable'; exit 1 } }

$common = @('/MIR', '/COPY:DAT', '/DCOPY:DAT', '/R:2', '/W:5', '/XD') + $Excl + @('/NP', '/NDL', '/NFL')

# --- guard 4: preview the purge blast-radius before mirroring ---
$prev = & robocopy $Src $Dst @common '/L' '/NJH' '/NJS' 2>$null
$extras = @($prev | Select-String -SimpleMatch '*EXTRA').Count
$newer = @($prev | Select-String -SimpleMatch 'New File').Count

if ($Preview) {
  Write-Host "PREVIEW (nothing changed):" -ForegroundColor Cyan
  Write-Host ("  source : {0} files" -f $srcCount)
  Write-Host ("  to copy : {0} new/changed" -f $newer)
  Write-Host ("  to DELETE on backup (purge) : {0}" -f $extras) -ForegroundColor $(if ($extras -gt $PurgeLimit) { 'Red' } else { 'Yellow' })
  if ($extras -gt $PurgeLimit) { Write-Host "  ^ exceeds -PurgeLimit ($PurgeLimit); a real run would abort without -Force." -ForegroundColor Red }
  return
}

if ($extras -gt $PurgeLimit -and -not $Force) {
  Write-Host "ABORT: mirror would DELETE $extras files on the backup (> -PurgeLimit $PurgeLimit)." -ForegroundColor Red
  Write-Host "If that's intentional (you really did remove a lot from D:), re-run with -Force." -ForegroundColor Yellow
  Notify "sync ABORT: would purge $extras files (use -Force)"
  exit 1
}

Write-Host "Mirroring D: -> NAS  ($newer to copy, $extras to purge)…" -ForegroundColor Green
& robocopy $Src $Dst @common '/MT:16' '/Z' '/TEE' "/LOG:$Log" | Out-Null
$rc = $LASTEXITCODE
Write-Host ("done (robocopy exit {0}). log: {1}" -f $rc, $Log) -ForegroundColor Green
Notify "sync done: +$newer / -$extras (rc=$rc)"
# robocopy exit < 8 = success (bit flags); >=8 = at least one failure
if ($rc -ge 8) { exit 1 }
