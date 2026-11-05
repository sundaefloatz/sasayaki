<#
  overnight-run.ps1 -- Sasayaki overnight, unattended + failsafe. Runs the GPU/data jobs that are
  safe to leave running while you sleep, then the another-project battle-test self-harness. Does NOT edit live
  UI/code unsupervised. Keeps the PC awake, logs everything, ntfy at start + each stage + done.

    pwsh -ExecutionPolicy Bypass -File overnight-run.ps1
#>
$ErrorActionPreference = 'Continue'
$dir = $PSScriptRoot
$wiki = Join-Path $dir '_wiki'   # 2026-09-16: _wiki sits beside the app now (the parent was the library only pre-move)
$otherProject = "C:\Users\owner\Documents\dev\another-project"
$log = Join-Path $dir ("_jobs\overnight_{0}.log" -f (Get-Date -Format yyyyMMdd_HHmmss))
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null

function Log($m) { ("{0}  {1}" -f (Get-Date -Format HH:mm:ss), $m) | Tee-Object -FilePath $log -Append | Out-Null; Write-Host $m }
function Ntfy($m, $t) { try { & "$dir\notify.ps1" -Message $m -Title $t -Tags 'robot' | Out-Null } catch {} }
function Step($name, [scriptblock]$work, $tries = 2) {
    for ($i = 1; $i -le $tries; $i++) {
        Log "[$name] attempt $i/$tries"
        try { & $work *>&1 | Tee-Object -FilePath $log -Append | Out-Null; Log "[$name] OK"; return }
        catch { Log "[$name] error: $($_.Exception.Message)"; Start-Sleep 15 }
    }
    Log "[$name] gave up after $tries"
}

# keep the machine awake for the whole run
Add-Type @"
using System; using System.Runtime.InteropServices;
public class PwrKeep { [DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint e); }
"@
[void][PwrKeep]::SetThreadExecutionState(0x80000000 -bor 0x00000001)   # ES_CONTINUOUS | ES_SYSTEM_REQUIRED

Log "=== Sasayaki overnight start ($(Get-Date -Format 'yyyy-MM-dd HH:mm')) ==="
Ntfy "Overnight started: battle-test bake-off -> grade -> audit -> another-project self-test. You sleep; I'll report each stage." "Sasayaki overnight"

# 1. BATTLE TEST -- translation model bake-off (GPU-gated; waits for a free GPU first)
Step "battle-test (bake-off)" { python "$dir\translate_ensemble.py" --wait --files 8 --cues 16 }
$wins = ''; try { $e = Get-Content (Join-Path $wiki 'ensemble.json') -Raw | ConvertFrom-Json
    $wins = (($e.wins.PSObject.Properties | Sort-Object { - $_.Value } | ForEach-Object { "$($_.Name)=$($_.Value)" }) -join ', ') } catch {}
Ntfy "Battle test done. Per-model wins: $wins" "Sasayaki overnight"

# 2. grade the translations
Step "grade-translations" { python "$dir\grade_translations.py" }

# 3. re-audit the library (age-gate / silence)
Step "audit-streams" { python "$dir\audit_streams.py" }

# 4. another-project battle-test self-harness (the documented battle-test skill)
Step "another-project battle_test" { python "$otherProject\scripts\battle_test.py" --json }

# summary
Log "=== overnight done · bake-off wins: $wins ==="
Ntfy "Overnight COMPLETE. Bake-off wins: $wins. Full log: $(Split-Path $log -Leaf). Morning review queued." "Sasayaki overnight done"
[void][PwrKeep]::SetThreadExecutionState(0x80000000)   # release the keep-awake (ES_CONTINUOUS only)
