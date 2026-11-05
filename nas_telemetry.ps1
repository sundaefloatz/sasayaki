<#
.SYNOPSIS
  Zettlab telemetry collector — a richer, time-series companion to nas-health.ps1. SSHes a one-shot
  probe (load, RAM/swap, CPU, temp, accelerators, docker top-consumers, disk) → appends a record to
  _wiki/nas_telemetry.jsonl and prints a snapshot + a "leverage" read (idle headroom, untapped NPU/iGPU,
  what's eating RAM). Run it on a schedule to learn the NAS's daily rhythm = where Sasayaki can offload.

  .\nas_telemetry.ps1            # one snapshot + analysis
  .\nas_telemetry.ps1 -Schedule  # every 10 min
#>
param([switch]$Schedule, [string]$Node = 'zettlab')

# 2026-08-12 app-folder consolidation: _wiki is moving from the library root to <root>\Sasayaki\.
# Same marker-gated fallback as Show-SubtitlerLog.ps1's Get-AppWikiRoot (duplicated here since this
# is a standalone script, not dot-sourced) -- inert until the migration script writes the marker.
$marker = Join-Path $PSScriptRoot '_data\.layout_migrated'
$mediaRoot = if ($env:SASAYAKI_ROOT) { $env:SASAYAKI_ROOT } else { 'D:\Resources\Media\Music\Asmr' }
$wikiRoot = if ($env:SASAYAKI_WIKI) { $env:SASAYAKI_WIKI } elseif (Test-Path -LiteralPath $marker) { Join-Path $PSScriptRoot '_wiki' } else { Join-Path $mediaRoot '_wiki' }
$jsonl = Join-Path $wikiRoot 'nas_telemetry.jsonl'

if ($Schedule) {
    $act = New-ScheduledTaskAction -Execute 'pwsh.exe' -Argument "-NoProfile -File `"$PSCommandPath`""
    $trg = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName 'Sasayaki-NAS-Telemetry' -Action $act -Trigger $trg -Force `
        -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable) | Out-Null
    Write-Host "scheduled Sasayaki-NAS-Telemetry every 10min." -ForegroundColor Green; return
}

$probe = @'
echo "LOAD::$(cat /proc/loadavg | awk '{print $1,$2,$3}')"
echo "NCPU::$(nproc)"
echo "MEM::$(free -m | awk '/Mem:/{print $2,$3,$7}')"
echo "SWAP::$(free -m | awk '/Swap:/{print $2,$3}')"
echo "CPU::$(top -bn1 | awk '/%Cpu/{print 100-$8}' | head -1)"
echo "TEMP::$(for z in /sys/class/thermal/thermal_zone*/temp; do cat $z 2>/dev/null; done | sort -rn | head -1)"
echo "UP::$(uptime -p 2>/dev/null)"
echo "ACCEL::$(ls /dev/accel/ 2>/dev/null | tr '\n' ',')|$(ls /dev/dri/ 2>/dev/null | grep -c render)"
echo "OVINO::$(python3 -c 'import openvino' 2>/dev/null && echo yes || echo no)"
echo "DOCKERN::$(docker ps -q 2>/dev/null | wc -l)"
echo "DSTATS::"; docker stats --no-stream --format '{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}' 2>/dev/null | head -8
'@

try {
    $raw = ssh -o BatchMode=yes -o ConnectTimeout=10 $Node $probe 2>&1
} catch { Write-Host "SSH failed: $_" -ForegroundColor Red; return }

$h = @{}; $dstats = @()
$inD = $false
foreach ($l in $raw) {
    if ($l -eq 'DSTATS::') { $inD = $true; continue }
    if ($inD) { if ($l -match '\|') { $p = $l -split '\|'; $dstats += [ordered]@{ name = $p[0]; cpu = $p[1]; mem = $p[2] } }; continue }
    if ($l -match '^([A-Z]+)::(.*)$') { $h[$matches[1]] = $matches[2].Trim() }
}
$load = ($h.LOAD -split '\s+'); $mem = ($h.MEM -split '\s+'); $swap = ($h.SWAP -split '\s+')
$ncpu = [double]($h.NCPU); $load1 = [double]($load[0])
$memTot = [int]($mem[0]); $memAvail = [int]($mem[2]); $tempC = if ($h.TEMP) { [math]::Round([int]$h.TEMP / 1000, 1) } else { $null }
$rec = [ordered]@{
    ts = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'); load1 = $load1; ncpu = $ncpu
    loadPct = [math]::Round($load1 / [math]::Max($ncpu, 1) * 100, 0)
    memTotalMB = $memTot; memAvailMB = $memAvail; memUsedPct = [math]::Round((1 - $memAvail / [math]::Max($memTot, 1)) * 100, 0)
    swapUsedMB = [int]($swap[1]); cpuPct = [math]::Round([double]$h.CPU, 0); tempC = $tempC
    accel = $h.ACCEL; openvino = $h.OVINO; dockerN = [int]$h.DOCKERN; topConsumers = @($dstats)
}
New-Item -ItemType Directory -Force -Path (Split-Path $jsonl) | Out-Null
($rec | ConvertTo-Json -Depth 5 -Compress) | Add-Content -LiteralPath $jsonl -Encoding utf8

# --- snapshot + leverage read ---
Write-Host ("zettlab @ {0}" -f $rec.ts) -ForegroundColor Cyan
Write-Host ("  load {0} / {1} cores ({2}%)   RAM {3}% used ({4} MB free)   swap {5} MB   {6}°C" -f `
        $rec.load1, $rec.ncpu, $rec.loadPct, $rec.memUsedPct, $rec.memAvailMB, $rec.swapUsedMB, $rec.tempC)
Write-Host ("  accel {0}   OpenVINO {1}   {2} docker services" -f $rec.accel, $rec.openvino, $rec.dockerN)
if ($rec.topConsumers) { Write-Host "  top: $(( $rec.topConsumers | Select-Object -First 4 | ForEach-Object { '{0} {1}' -f $_.name,$_.cpu }) -join ' · ')" }
Write-Host "  leverage:" -ForegroundColor Yellow
$lev = @()
if ($rec.loadPct -lt 50) { $lev += "CPU has headroom ($($rec.loadPct)% of $($rec.ncpu) cores) — safe to offload light jobs" } else { $lev += "CPU busy ($($rec.loadPct)%) — hold heavy offload" }
if ($rec.memAvailMB -lt 2000) { $lev += "RAM tight ($($rec.memAvailMB)MB free) — the real bottleneck; keep LLM off it" } else { $lev += "RAM ok ($($rec.memAvailMB)MB free)" }
if ($rec.openvino -eq 'no') { $lev += "NPU/iGPU UNTAPPED (no OpenVINO) — install it to move bge-m3 off CPU = the big win" }
$lev | ForEach-Object { Write-Host "    - $_" }
