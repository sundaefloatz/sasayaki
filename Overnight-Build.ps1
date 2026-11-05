#Requires -Version 7.0
<#
.SYNOPSIS
    Autonomous overnight build. Waits for the audio relink pass to finish (so the
    GPU is free), then runs the full local-AI campaign: retry empty video subs,
    embed soft subs, translate titles, autonomous research + profiles, build the
    grounded wiki, Stage-2 onomatopoeia refinement, then refresh the catalog /
    stats / source-availability. Continues past any step that fails. Logs to
    overnight_run.log (the dashboard follows it).
#>
[CmdletBinding()]
param(
    [string]$Root = $(if ($env:SASAYAKI_ROOT) { $env:SASAYAKI_ROOT } else { 'D:\Resources\Media\Music\Asmr' }),
    [int]$WaitMaxMin = 300
)
$sub = $PSScriptRoot
$relinkLog = Join-Path $sub 'relink_run.log'
$log = Join-Path $sub 'overnight_run.log'
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { throw 'Python is required for the overnight build.' }
$env:SASAYAKI_ROOT = $Root
$skill = & $py (Join-Path $sub 'paths.py') wiki-skill
if ($LASTEXITCODE -ne 0) { throw 'Configure SASAYAKI_WIKI_SKILL before starting the overnight build.' }
$vidCreators = @('Creator10 クリエイター10', 'Creator30 クリエイター30', 'Creator07 クリエイター07', 'Creator11 クリエイター11', 'Creator19 クリエイター19')

function Log($m) { $line = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $m; Add-Content -LiteralPath $log -Value $line; Write-Host $line }
function Step($name, [scriptblock]$body) {
    Log "===== STEP: $name ====="
    try { & $body *>&1 | ForEach-Object { Add-Content -LiteralPath $log -Value ("    " + $_) } ; Log "  done: $name" }
    catch { Log "  ERROR in $name : $($_.Exception.Message)" }
}

"=== OVERNIGHT BUILD started $(Get-Date) ===" | Set-Content -LiteralPath $log

# 0) wait for the relink pass to finish (GPU free)
Log "waiting for relink to finish (max $WaitMaxMin min)..."
$deadline = (Get-Date).AddMinutes($WaitMaxMin)
while ((Get-Date) -lt $deadline) {
    if ((Test-Path $relinkLog) -and (Select-String -Path $relinkLog -Pattern 'ALL DONE' -Quiet -ErrorAction SilentlyContinue)) { Log 'relink finished — GPU free'; break }
    Start-Sleep -Seconds 90
}

# 1) retry empty VIDEO subtitle tracks (relink only did audio), no burning
Step 'retry-empty-video (delete tiny video subs)' { & $py (Join-Path $sub 'retry_empty_video.py') --root $Root }
foreach ($c in $vidCreators) {
    $d = Join-Path $Root $c
    if (Test-Path -LiteralPath $d) { Step "retranscribe video subs :: $c" { & (Join-Path $sub 'New-SubtitledVideo.ps1') -Path $d -Recurse -SubsOnly -NoVad } }
}

# 2) embed soft subs into the remaining video creators (and retry any that failed)
foreach ($c in $vidCreators) {
    $d = Join-Path $Root $c
    if (Test-Path -LiteralPath $d) { Step "embed-soft-subs :: $c" { & (Join-Path $sub 'Embed-SoftSubs.ps1') -Dir $d } }
}

# 3) local-AI: titles, autonomous research/profiles, grounded wiki, Stage-2 refine
Step 'translate-titles' { & $py (Join-Path $sub 'translate_titles.py') --root $Root }
Step 'research-agent (autonomous discovery profiles)' { & $py (Join-Path $skill 'research_agent.py') --root $Root --rounds 2 }
Step 'wiki build --refs (work notes + embeddings)' { & $py (Join-Path $skill 'local_wiki.py') --root $Root --refs }
Step 'stage-2 onomatopoeia refine (Creator23 + Creator07)' { & $py (Join-Path $sub 'refine_subs.py') --root $Root --creators 'Creator23 クリエイター23,Creator07 クリエイター07' }

# 4) refresh the database / stats / source availability
Step 'library-stats (+durations)' { & $py (Join-Path $sub 'library_stats.py') --root $Root --durations }
Step 'check-sources (preservation)' { & $py (Join-Path $sub 'check_sources.py') --root $Root }

Log "=== OVERNIGHT BUILD complete $(Get-Date) ==="
