#requires -Version 7.0
<#
.SYNOPSIS
  Sasayaki build-progress dashboard — overall % + per-phase bars, grounded in ROADMAP.md.

.DESCRIPTION
  Milestone tracker for the whole build. Each phase carries weighted tasks with a status
  (done / partial / todo). Phase % is derived from its tasks; the overall % is the
  phase-weighted average. Edit the $Phases table as work lands and the bars move.

.EXAMPLE
  .\Show-BuildProgress.ps1            # overall + per-phase bars
  .\Show-BuildProgress.ps1 -Detailed  # also list every task with its status
  .\Show-BuildProgress.ps1 -NoColor   # plain (logs / non-ANSI terminals)
#>
[CmdletBinding()]
param(
    [switch]$Detailed,
    [switch]$NoColor
)

# ── status → score ────────────────────────────────────────────────────────────
$Score = @{ done = 1.0; partial = 0.5; todo = 0.0 }

# ── the build, per ROADMAP.md (weight = share of total effort; sums to 100) ─────
$Phases = @(
    @{ Name = 'Phase 0 · Foundation'; Tag = 'built'; Weight = 15; Tasks = @(
        @{ T = 'ASR anime-whisper CT2 (98-100% coverage)';      S = 'done' }
        @{ T = 'Local-LLM JA→EN + Stage-2 onomatopoeia';        S = 'done' }
        @{ T = 'Self-grade + LLM-judge + AI reviewer';          S = 'done' }
        @{ T = 'Roster source discovery';                       S = 'done' }
        @{ T = 'Dashboard + AI console + /debug';               S = 'done' }
        @{ T = 'Downloaders: Twitcasting/YouTube/Niconico';     S = 'done' }
        @{ T = 'Swap LM Studio → fast Ollama CJK model';        S = 'partial' }
    )}
    @{ Name = 'Phase 1 · Auto-pilot'; Tag = 'link a folder → does everything'; Weight = 15; Tasks = @(
        @{ T = 'Library scan → per-file state';                 S = 'done' }
        @{ T = 'Smart defaults / auto language+engine';         S = 'partial' }
        @{ T = 'Queue + process whats missing (autopilot.py)';  S = 'partial' }
        @{ T = 'Watch folder for new drops (*arr import)';      S = 'todo' }
        @{ T = 'Self-healing: reviewer "redo" auto-rerun';      S = 'partial' }
    )}
    @{ Name = 'Phase 2 · Cross-platform + Docker'; Tag = 'all-distro enabler'; Weight = 18; Tasks = @(
        @{ T = 'Port PowerShell layer → Python/FastAPI';        S = 'partial' }
        @{ T = 'DPAPI cookies → --cookies-from-browser';        S = 'todo' }
        @{ T = 'pathlib everywhere (no \ literals)';            S = 'partial' }
        @{ T = 'One CUDA Docker image + ollama';                S = 'todo' }
        @{ T = 'NVIDIA toolkit GPU + CPU fallback';             S = 'partial' }
    )}
    @{ Name = 'Phase 3 · Distributed / hot-plug GPU'; Tag = 'the Immich split'; Weight = 15; Tasks = @(
        @{ T = 'core (NAS) + worker (GPU) role split';          S = 'partial' }
        @{ T = 'LLM offload (remote Ollama)';                   S = 'done' }
        @{ T = 'ASR worker HTTP service (:8009)';               S = 'done' }
        @{ T = 'Job dispatch + discovery (cluster_map)';        S = 'done' }
        @{ T = 'Heartbeat + re-queue on worker loss';           S = 'partial' }
        @{ T = 'Workers mount NAS share';                       S = 'partial' }
        @{ T = 'Portable hot-plug worker on a stick';           S = 'partial' }
    )}
    @{ Name = 'Phase 4 · Consumption (player)'; Tag = 'something you use'; Weight = 17; Tasks = @(
        @{ T = 'Built-in web player (asmr.one-style)';          S = 'todo' }
        @{ T = 'Synced bilingual subs (karaoke/seek) + PWA';    S = 'todo' }
        @{ T = '.lrc / .vtt / .srt sidecars + tags/cover';      S = 'partial' }
        @{ T = 'Subsonic-compatible API';                       S = 'todo' }
        @{ T = 'Semantic search over transcripts';              S = 'partial' }
    )}
    @{ Name = 'Phase 5 · Acquisition (archivist)'; Tag = 'your access, your archive'; Weight = 12; Tasks = @(
        @{ T = 'Authed connectors: Twitcasting member grab';    S = 'done' }
        @{ T = 'Connectors: ci-en / Fanbox / Fantia / DLsite';  S = 'partial' }
        @{ T = 'Pluggable connector system (auth→list→dl)';     S = 'todo' }
        @{ T = 'Monitor + auto-grab new releases';              S = 'partial' }
        @{ T = 'Metadata layer (cover/dates/tags) cards';       S = 'partial' }
    )}
    @{ Name = 'Track · Getting smarter (RAG)'; Tag = 'runs alongside'; Weight = 8; Tasks = @(
        @{ T = 'Grounding/RAG corpus (wiki.db embeddings)';     S = 'partial' }
        @{ T = 'Per-creator glossary + translation memory';     S = 'partial' }
        @{ T = 'Calibration: grade roster → best settings';     S = 'partial' }
        @{ T = 'Depth: chapters / diarization / emotion';       S = 'todo' }
        @{ T = 'Fine-tuning (anime-whisper / ZH ASR)';          S = 'todo' }
    )}
)

# ── ANSI helpers ───────────────────────────────────────────────────────────────
$e = [char]27
function C([string]$s, [string]$code) { if ($NoColor) { $s } else { "$e[${code}m$s$e[0m" } }
function TierColor([double]$p) { if ($p -ge 0.80) { '92' } elseif ($p -ge 0.40) { '93' } else { '91' } }  # green / yellow / red

function Bar([double]$pct, [int]$width = 34) {
    $fill = [math]::Round($pct * $width)
    $bar  = ('█' * $fill) + ('░' * ($width - $fill))
    C $bar (TierColor $pct)
}

# ── compute ────────────────────────────────────────────────────────────────────
$overallNum = 0.0; $overallDen = 0.0
foreach ($ph in $Phases) {
    $scores = $ph.Tasks | ForEach-Object { $Score[$_.S] }
    $ph.Pct = ($scores | Measure-Object -Average).Average
    $overallNum += $ph.Weight * $ph.Pct
    $overallDen += $ph.Weight
}
$overall = $overallNum / $overallDen

# ── render ───────────────────────────────────────────────────────────────────
$W = 64
Write-Host ''
Write-Host (C ('  ╔' + ('═' * $W) + '╗') '96')
Write-Host (C ('  ║') '96') (C '  囁き · SASAYAKI — BUILD PROGRESS' '1;96') -NoNewline
Write-Host ((' ' * ($W - 35)) + (C '║' '96'))
Write-Host (C ('  ╚' + ('═' * $W) + '╝') '96')
Write-Host ''
$opc = '{0,3:N0}%' -f ($overall * 100)
Write-Host '   OVERALL   ' -NoNewline
Write-Host (Bar $overall 40) -NoNewline
Write-Host (C "  $opc" '1;97')
Write-Host ''

foreach ($ph in $Phases) {
    $pc  = '{0,3:N0}%' -f ($ph.Pct * 100)
    $nm  = $ph.Name.PadRight(37)
    Write-Host ('   ' + $nm) -NoNewline
    Write-Host (Bar $ph.Pct 24) -NoNewline
    Write-Host (C "  $pc" (TierColor $ph.Pct)) -NoNewline
    Write-Host (C "  $($ph.Tag)" '90')
    if ($Detailed) {
        foreach ($t in $ph.Tasks) {
            $mark = switch ($t.S) { 'done' { C '✔' '92' } 'partial' { C '◐' '93' } default { C '·' '90' } }
            Write-Host ('       ' + $mark + ' ' + (C $t.T '37'))
        }
        Write-Host ''
    }
}

Write-Host ''
Write-Host (C '   legend  ' '90') -NoNewline
Write-Host (C '█ done  ' '92') -NoNewline
Write-Host (C '█ in progress  ' '93') -NoNewline
Write-Host (C '░ todo' '91')
Write-Host (C "   updated $(Get-Date -Format 'yyyy-MM-dd')  ·  -Detailed for tasks  ·  edit `$Phases to move bars" '90')
Write-Host ''
