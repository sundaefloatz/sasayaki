#Requires -Version 7.0
<#
.SYNOPSIS
    Generate Japanese-learning subtitle tracks from existing .ja.srt files.
    Each cue gets stacked lines: furigana (kanji+reading), romaji, and the
    time-aligned English from the sibling .en.srt. Output: <base>.learn.srt/.vtt.

.PARAMETER Lines
    Which lines to stack, in order. Any of: japanese, furigana, romaji, english.
    Default: furigana, romaji, english.

.EXAMPLE
    .\New-JaLearningSubs.ps1 -Path "D:\...\Creator23 クリエイター23"
.EXAMPLE
    .\New-JaLearningSubs.ps1 -Path ".\track.ja.srt" -Lines japanese,romaji   # no furigana/English
.EXAMPLE
    .\New-JaLearningSubs.ps1 -Path "D:\Resources\Media\Music\Asmr" -Recurse
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)][string]$Path,
    [switch]$Recurse,
    [ValidateSet('japanese', 'furigana', 'romaji', 'english')]
    [string[]]$Lines = @('furigana', 'romaji', 'english'),
    [string]$Suffix = '.learn',
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { throw 'python not found.' }
if (-not (Test-Path -LiteralPath $Path)) { throw "Path not found: $Path" }

$item = Get-Item -LiteralPath $Path
$jaFiles =
if ($item.PSIsContainer) {
    $g = @{ LiteralPath = $item.FullName; Filter = '*.ja.srt'; File = $true }
    if ($Recurse) { $g.Recurse = $true }
    Get-ChildItem @g
}
else { @($item) }
$jaFiles = $jaFiles | Where-Object { $_.Name -like '*.ja.srt' -and $_.Length -gt 0 } | Sort-Object FullName
if (-not $jaFiles) { throw "No non-empty .ja.srt found under: $Path" }

$items = foreach ($f in $jaFiles) {
    if ($f.Name -eq 'ja.srt') {
        # mirror-style naming (derived-layer 2026-07-03): sources live at <work>/ja.srt, so the
        # learn track is <work>/learn.srt beside it -- still inside the mirror, never the library.
        $out = Join-Path $f.DirectoryName ("$($Suffix.TrimStart('.')).srt")
        $en = Join-Path $f.DirectoryName 'en.srt'
    } else {
        $base = $f.FullName -replace '\.ja\.srt$', ''
        $out = "$base$Suffix.srt"
        $en = "$base.en.srt"
    }
    if ((Test-Path -LiteralPath $out) -and -not $Force) { Write-Host "skip (exists): $(Split-Path $out -Leaf)" -ForegroundColor DarkGray; continue }
    [ordered]@{ ja = $f.FullName; en = $(if (Test-Path -LiteralPath $en) { $en } else { $null }); out = $out }
}
$items = @($items)
if (-not $items) { Write-Host "Nothing to do (all exist; use -Force to redo)." -ForegroundColor DarkGray; return }

$cfg = [ordered]@{ lines = $Lines; items = $items }
$cfgPath = Join-Path $env:TEMP ('jalearn_' + [guid]::NewGuid().ToString('N') + '.json')
($cfg | ConvertTo-Json -Depth 6) | Set-Content -LiteralPath $cfgPath -Encoding utf8
Write-Host ("Generating {0} learning track(s)  [lines: {1}]" -f $items.Count, ($Lines -join ' + ')) -ForegroundColor Cyan
& $py (Join-Path $PSScriptRoot 'ja_learning.py') $cfgPath
Remove-Item -LiteralPath $cfgPath -Force -ErrorAction SilentlyContinue
Write-Host "Done. (<base>$Suffix.srt / .vtt)" -ForegroundColor Green
