<#
  overnight_pipeline.ps1 -- A5/H1.6: the overnight-arc orchestrator. Reuses the proven harness
  pieces (keep-awake, _jobs tee-log, ntfy) but REPLACES overnight-run.ps1's failure model:
  Step() there retries twice, logs "gave up", and CONTINUES -- fatal when stage N+1 consumes
  stage N's output. Here every stage declares its dependency and an ACCEPTANCE check; a failed
  stage aborts everything downstream of it (independent stages still run) and pings ntfy.

  Safety model (roadmap standing rules):
    - REFUSES to run with uncommitted load-bearing code; logs the git SHA it runs from.
    - Pre-flight: newest-backup age check; GPU-free wait; pauses Sasayaki-EveningParallel +
      Sasayaki-FleetBrain-Nightly for the window (resumed at the end, even on failure).
    - Per-stage done-state in _jobs/overnight_state.json -> kill+restart resumes with zero
      duplicate GPU work (stages already accepted are skipped).
    - Stages write derived artifacts only; the redo stages back up before overwrite themselves.

    pwsh -File overnight_pipeline.ps1                 # run the arc (resumable)
    pwsh -File overnight_pipeline.ps1 -Fresh          # ignore done-state, start over
    pwsh -File overnight_pipeline.ps1 -DryRun         # print the plan + pre-flight only
    pwsh -File overnight_pipeline.ps1 -SelfTest       # injected-failure + resume harness test
#>
[CmdletBinding()]
param([switch]$Fresh, [switch]$DryRun, [switch]$SelfTest)

$ErrorActionPreference = 'Continue'
$dir = $PSScriptRoot
$data = if ($env:SASAYAKI_DATA) { $env:SASAYAKI_DATA } else { Join-Path $dir '_data' }
$jobs = Join-Path $dir '_jobs'
New-Item -ItemType Directory -Force $jobs | Out-Null
$stamp = Get-Date -Format yyyyMMdd_HHmmss
$log = Join-Path $jobs "overnight_pipeline_$stamp.log"
$stateFile = Join-Path $jobs 'overnight_state.json'
$py = (Get-Command python -ErrorAction SilentlyContinue).Source

function Log($m) { ("{0}  {1}" -f (Get-Date -Format HH:mm:ss), $m) | Tee-Object -FilePath $log -Append }
function Ntfy($m, $t) { try { & (Join-Path $dir 'notify.ps1') -Message $m -Title $t -Tags 'robot' | Out-Null } catch {} }

# ── state: per-stage done markers (resume support) ─────────────────────────────
function Get-State { if ((-not $Fresh) -and (Test-Path $stateFile)) { try { Get-Content $stateFile -Raw | ConvertFrom-Json -AsHashtable } catch { @{} } } else { @{} } }
function Save-State($s) { $s | ConvertTo-Json | Set-Content $stateFile }

# ── stage runner: dependency + acceptance + abort-downstream ───────────────────
$script:failed = [System.Collections.Generic.HashSet[string]]::new()
function Invoke-Stage {
    param([string]$Name, [string[]]$DependsOn = @(), [scriptblock]$Work, [scriptblock]$Accept)
    $state = Get-State
    if ($state[$Name] -eq 'done') { Log "[$Name] already done (resume) -- skip"; return }
    foreach ($d in $DependsOn) {
        if ($script:failed.Contains($d)) {
            Log "[$Name] SKIPPED -- upstream '$d' failed (abort-downstream)"
            [void]$script:failed.Add($Name)     # propagate so transitive dependents also skip
            return
        }
        $st = (Get-State)[$d]
        if ($st -ne 'done') { Log "[$Name] SKIPPED -- dependency '$d' not done"; [void]$script:failed.Add($Name); return }
    }
    Log "===== STAGE: $Name ====="
    $okRun = $true
    try { & $Work *>&1 | ForEach-Object { Add-Content -LiteralPath $log -Value ("    " + $_) } }
    catch { Log "  [$Name] threw: $($_.Exception.Message)"; $okRun = $false }
    $okAccept = $false
    if ($okRun) {
        try { $okAccept = [bool](& $Accept) } catch { Log "  [$Name] acceptance threw: $($_.Exception.Message)" }
    }
    if ($okAccept) {
        $state = Get-State; $state[$Name] = 'done'; Save-State $state
        Log "  [$Name] ACCEPTED"
    } else {
        [void]$script:failed.Add($Name)
        Log "  [$Name] FAILED acceptance -- downstream stages will be aborted"
        Ntfy "Overnight stage FAILED: $Name -- dependents aborted; independent stages continue. Log: $log" 'Sasayaki overnight'
    }
}

# ── self-test: injected failure must abort dependents; resume must skip done ───
if ($SelfTest) {
    $script:origState = $stateFile
    $stateFile = Join-Path $env:TEMP "ovp_selftest_state.json"
    Remove-Item $stateFile -ErrorAction SilentlyContinue
    $order = [System.Collections.Generic.List[string]]::new()
    Invoke-Stage -Name 'a-ok'   -Work { $order.Add('a') } -Accept { $true }
    Invoke-Stage -Name 'b-fail' -Work { $order.Add('b') } -Accept { $false }
    Invoke-Stage -Name 'c-dep'  -DependsOn @('b-fail') -Work { $order.Add('c') } -Accept { $true }
    Invoke-Stage -Name 'd-indep' -DependsOn @('a-ok') -Work { $order.Add('d') } -Accept { $true }
    Invoke-Stage -Name 'e-transitive' -DependsOn @('c-dep') -Work { $order.Add('e') } -Accept { $true }
    $s1 = Get-Content $stateFile -Raw | ConvertFrom-Json -AsHashtable
    $pass1 = ($order -join ',') -eq 'a,b,d' -and $s1['a-ok'] -eq 'done' -and $s1['d-indep'] -eq 'done' -and -not $s1['b-fail'] -and -not $s1['c-dep'] -and -not $s1['e-transitive']
    # resume: re-run -- done stages skip, failed stage retries
    $script:failed.Clear(); $order.Clear()
    Invoke-Stage -Name 'a-ok'   -Work { $order.Add('a') } -Accept { $true }
    Invoke-Stage -Name 'b-fail' -Work { $order.Add('b') } -Accept { $true }   # "fixed" now
    Invoke-Stage -Name 'c-dep'  -DependsOn @('b-fail') -Work { $order.Add('c') } -Accept { $true }
    $pass2 = ($order -join ',') -eq 'b,c'
    Remove-Item $stateFile -ErrorAction SilentlyContinue
    Write-Output ("selftest: run1={0} (expect a,b,d + abort c,e) resume={1} (expect b,c only)  {2}" -f
        $pass1, $pass2, $(if ($pass1 -and $pass2) { 'PASS' } else { 'FAIL' }))
    exit $(if ($pass1 -and $pass2) { 0 } else { 1 })
}

# ── pre-flight ─────────────────────────────────────────────────────────────────
Log "=== OVERNIGHT PIPELINE $stamp ==="
# 1. no unattended run executes uncommitted load-bearing code
Push-Location $dir
$dirty = git status --porcelain 2>$null | Where-Object { $_ -match '\.(py|ps1)$' -and $_ -notmatch 'Show-SubtitlerLog' }
$sha = git rev-parse --short HEAD 2>$null
Pop-Location
Log "git SHA: $sha"
if ($dirty) { Log "REFUSING to run: uncommitted pipeline code:`n$($dirty -join "`n")"; Ntfy 'Overnight REFUSED: uncommitted pipeline code' 'Sasayaki overnight'; exit 2 }
# 2. newest backup age
$bk = Get-ChildItem (Join-Path $data 'backups') -Filter 'sasayaki-state-*.zip' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$bkAge = if ($bk) { ((Get-Date) - $bk.LastWriteTime).TotalHours } else { 999 }
Log ("newest backup: {0} ({1:n1}h old)" -f $(if ($bk) { $bk.Name } else { 'NONE' }), $bkAge)
if ($bkAge -gt 30) { Log "REFUSING: newest backup older than 30h (or missing) -- run backup-state.ps1 first"; Ntfy 'Overnight REFUSED: stale backup' 'Sasayaki overnight'; exit 3 }
# 3. pause competing scheduled tasks for the window
$paused = @()
foreach ($t in 'Sasayaki-EveningParallel', 'Sasayaki-FleetBrain-Nightly') {
    $task = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
    if ($task -and $task.State -ne 'Disabled') { Disable-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue | Out-Null; $paused += $t; Log "paused: $t" }
}
# 4. GPU-free wait (don't start heavy stages against a busy 3090)
function Wait-GpuFree([int]$MaxMin = 60) {
    # memory.used alone is unreliable on this box: idle desktop apps (browser HW video decode,
    # Discord, iCUE, DaVinci Resolve holding buffers) permanently hold 7-11GB even with nothing
    # actually computing -- observed all of 2026-07-02 night, never once dropping under 6000 MiB
    # regardless of real GPU load. utilization.gpu is the trustworthy signal for "is something
    # actually crunching": real ASR/render work drives sustained high %, idle desktop overhead
    # sits under ~25% in brief blips. Free = low utilization, OR memory legitimately low too.
    $deadline = (Get-Date).AddMinutes($MaxMin)
    while ((Get-Date) -lt $deadline) {
        $q = & nvidia-smi --query-gpu=memory.used,utilization.gpu --format=csv,noheader,nounits 2>$null | Select-Object -First 1
        $parts = $q -split ',\s*'
        $used = $parts[0] -as [int]; $util = $parts[1] -as [int]
        if ($used -lt 6000 -or $util -lt 25) { Log "GPU free ($used MiB used, $util% util)"; return $true }
        Log "GPU busy ($used MiB, $util% util) -- waiting..."; Start-Sleep 120
    }
    return $false
}
if ($DryRun) { Log 'DRY-RUN: pre-flight complete; stages not executed.'; foreach ($t in $paused) { Enable-ScheduledTask -TaskName $t | Out-Null }; exit 0 }

# keep the machine awake for the run
Add-Type @"
using System; using System.Runtime.InteropServices;
public class PwrKeep2 { [DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint e); }
"@
$ES_CONTINUOUS = [uint32]2147483648   # 0x80000000 -- PowerShell parses hex literals at signed
$ES_SYSTEM_REQUIRED = [uint32]1       # Int32 width, so 0x80000000 itself is already -2147483648
[void][PwrKeep2]::SetThreadExecutionState($ES_CONTINUOUS -bor $ES_SYSTEM_REQUIRED)
Ntfy "Overnight pipeline started (SHA $sha). Stages: audit -> redo(unattended lane) -> translate -> regen -> report." 'Sasayaki overnight'

# ── stages (H1.8 UNATTENDED LANE ONLY: Creator31=en, a creator=ja, Nene bilingual; Creator04 & quiet works
#    stay behind triage + the VAD canary per the two-lane split) ─────────────────────────────────
if (-not (Wait-GpuFree)) { Log 'GPU never freed; aborting.'; Ntfy 'Overnight aborted: GPU busy 60min' 'Sasayaki overnight'; exit 4 }

Invoke-Stage -Name 'audit-refresh' -Work {
    & $py (Join-Path $dir 'lang_audit_audio.py')
} -Accept {
    $t = Get-Content (Join-Path $data 'language_audit.json') -Raw | ConvertFrom-Json
    $t.count -ge 400    # table intact (work-count invariant)
}

Invoke-Stage -Name 'redo-Creator31-en' -DependsOn @('audit-refresh') -Work {
    & $py (Join-Path $dir 'redo_language.py') --creator 'Creator31 クリエイター31' --language en
} -Accept {
    & $py (Join-Path $dir 'redo_language.py') --creator 'Creator31 クリエイター31' --language en --verify-only
    $LASTEXITCODE -eq 0
}

Invoke-Stage -Name 'redo-creator-ja' -DependsOn @('audit-refresh') -Work {
    & $py (Join-Path $dir 'redo_language.py') --creator 'Creator11 クリエイター11' --language ja --gaps-only
} -Accept {
    & $py (Join-Path $dir 'redo_language.py') --creator 'Creator11 クリエイター11' --language ja --verify-only
    $LASTEXITCODE -eq 0
}

Invoke-Stage -Name 'translate-mashiro' -DependsOn @('redo-creator-ja') -Work {
    & $py (Join-Path $dir 'redo_translate_stage.py') --creator 'Creator11 クリエイター11' --run
} -Accept {
    & $py (Join-Path $dir 'redo_translate_stage.py') --creator 'Creator11 クリエイター11' --verify-only
    $LASTEXITCODE -eq 0
}

Invoke-Stage -Name 'audit-post' -DependsOn @('redo-Creator31-en', 'redo-creator-ja') -Work {
    & $py (Join-Path $dir 'lang_audit_audio.py')
} -Accept {
    $t = Get-Content (Join-Path $data 'language_audit.json') -Raw | ConvertFrom-Json
    ($t.count -ge 400) -and ((($t.by_creator.'Creator31 クリエイター31'.mismatch) -eq $null) -or ($t.by_creator.'Creator31 クリエイター31'.mismatch -eq 0))
}

Invoke-Stage -Name 'dataset-dryrun-report' -DependsOn @('audit-post') -Work {
    & $py (Join-Path $dir 'build_asr_dataset.py')      # DRY-RUN counts land in the log; emission stays gated
} -Accept { $true }

# ── wrap ───────────────────────────────────────────────────────────────────────
foreach ($t in $paused) { Enable-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue | Out-Null; Log "resumed: $t" }
$state = Get-State
$done = ($state.Keys | Where-Object { $state[$_] -eq 'done' }) -join ', '
$fail = ($script:failed) -join ', '
Log "=== DONE. accepted: [$done]  failed/aborted: [$fail] ==="
Ntfy "Overnight pipeline finished. Accepted: [$done]. Failed/aborted: [$fail]. Log: $(Split-Path $log -Leaf)" 'Sasayaki overnight'
