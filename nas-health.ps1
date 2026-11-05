<#
  nas-health.ps1 -- gentle, READ-ONLY health watchdog for the Zettlab NAS (your nasuser box).
  The NAS runs other services and is memory-starved
  with an NVMe swap partition behind zram -- so heavy load risks SSD-swap wear or OOM-killing a service.
  This SSHes in read-only, computes a verdict, writes _wiki\nas_health.json for the dashboard + the
  dispatch guardrail, and ntfy-alerts when something's off. It NEVER kills or changes anything on the NAS.

    pwsh -File nas-health.ps1            # one check
    pwsh -File nas-health.ps1 -Loop      # watch every 2 min
#>
param(
  [string]$Node = 'zettlab', [switch]$Loop, [int]$IntervalSec = 120,
  [int]$FreeMinMB = 900, [int]$NvmeSwapWarnMB = 1200, [int]$TempWarnC = 84
)
$ErrorActionPreference = 'Continue'
$dir = $PSScriptRoot
$out = Join-Path $dir '_wiki\nas_health.json'   # 2026-09-16: _wiki sits beside the app now (the parent was the library only pre-move)
$remote = @'
echo "freeMB=$(free -m | awk "/^Mem:/{print \$7}")"
echo "memPct=$(free | awk "/^Mem:/{printf \"%d\", \$3/\$2*100}")"
echo "zramMB=$(awk "/zram/{print int(\$4/1024)}" /proc/swaps | head -1)"
echo "nvmeSwapMB=$(awk "/nvme/{print int(\$4/1024)}" /proc/swaps | head -1)"
echo "load1=$(cut -d" " -f1 /proc/loadavg)"
echo "cpus=$(nproc)"
echo "tempC=$(for t in /sys/class/thermal/thermal_zone*/temp; do awk "{print int(\$1/1000)}" $t; done 2>/dev/null | sort -n | tail -1)"
echo "diskPct=$(df / | awk "NR==2{print \$5}" | tr -d %)"
echo "dockerTotal=$(docker ps -q 2>/dev/null | wc -l)"
echo "dockerUnhealthy=$(docker ps --filter health=unhealthy -q 2>/dev/null | wc -l)"
echo "ips=$(hostname -I 2>/dev/null)"
'@

function Check {
  $raw = ssh -o BatchMode=yes -o ConnectTimeout=8 $Node $remote 2>$null
  if (-not $raw) {
    $h = [ordered]@{ ok = $false; reachable = $false; verdict = 'unreachable'; safeToUse = $false; updated = (Get-Date -Format o) }
    $h | ConvertTo-Json | Set-Content -LiteralPath $out -Encoding utf8; return $h
  }
  $m = @{}; foreach ($l in $raw) { if ($l -match '^(\w+)=(.*)$') { $m[$matches[1]] = $matches[2].Trim() } }
  $freeMB = [int]($m['freeMB']); $nvme = [int]($m['nvmeSwapMB']); $temp = [int]($m['tempC']); $unhealthy = [int]($m['dockerUnhealthy'])
  $warn = @()
  if ($freeMB -lt $FreeMinMB) { $warn += "low memory (${freeMB}MB free)" }
  if ($nvme -gt $NvmeSwapWarnMB) { $warn += "SSD swap in use (${nvme}MB on nvme — wear risk)" }
  if ($temp -gt $TempWarnC) { $warn += "hot (${temp}C)" }
  if ($unhealthy -gt 0) { $warn += "$unhealthy unhealthy container(s)" }
  $verdict = if ($warn.Count -eq 0) { 'ok' } elseif ($freeMB -lt 350 -or $unhealthy -gt 0 -or $temp -gt 90) { 'critical' } else { 'degraded' }
  $safe = ($verdict -eq 'ok')   # the dispatch guardrail: only send the NAS light work when fully healthy
  $ips = @(($m['ips'] -split '\s+') | Where-Object { $_ })
  try {   # add the NAS's tailscale 100.x IP (host-side view) — discovery usually lists it via the tailnet
    $ts = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
    if (-not $ts -and (Test-Path 'C:\Program Files\Tailscale\tailscale.exe')) { $ts = 'C:\Program Files\Tailscale\tailscale.exe' }
    if ($ts) { $tsip = (& $ts status 2>$null | Select-String -Pattern $Node | ForEach-Object { ($_ -split '\s+')[0] } | Where-Object { $_ -like '100.*' } | Select-Object -First 1); if ($tsip) { $ips += $tsip } }
  } catch {}
  $h = [ordered]@{
    ok = $true; reachable = $true; host = $Node
    freeMB = $freeMB; memPct = [int]($m['memPct']); zramMB = [int]($m['zramMB']); nvmeSwapMB = $nvme
    load1 = [double]($m['load1']); cpus = [int]($m['cpus']); tempC = $temp; diskPct = [int]($m['diskPct'])
    dockerTotal = [int]($m['dockerTotal']); dockerUnhealthy = $unhealthy
    ips = @($ips)
    verdict = $verdict; warnings = @($warn); safeToUse = $safe; tier = 'efficient'; updated = (Get-Date -Format o)
  }
  $h | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $out -Encoding utf8
  Write-Host ("[nas {0}] {1} · free={2}MB · nvme-swap={3}MB · load={4}/{5} · {6}C · docker {7} ({8} bad){9}" -f `
    (Get-Date -Format HH:mm:ss), $verdict.ToUpper(), $freeMB, $nvme, $h.load1, $h.cpus, $temp, $h.dockerTotal, $unhealthy,
    $(if ($warn) { " · " + ($warn -join '; ') } else { '' }))
  # alert on trouble (best-effort)
  if ($verdict -ne 'ok' -and (Test-Path "$dir\notify.ps1")) {
    try { & "$dir\notify.ps1" -Message ("NAS ${verdict}: " + ($warn -join '; ')) -Title 'Sasayaki NAS watch' -Tags 'warning' | Out-Null } catch {}
  }
  return $h
}

do { Check | Out-Null; if ($Loop) { Start-Sleep -Seconds $IntervalSec } } while ($Loop)
