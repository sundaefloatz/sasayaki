#Requires -Version 7.0
<#
.SYNOPSIS
    Embed the sidecar <base>.ja.srt / <base>.en.srt into a video as SOFT,
    selectable subtitle tracks (mov_text), so players show JA/EN without needing
    the loose .srt files. Stream-copy only (no re-encode) — fast and lossless,
    and it preserves any embedded cover art. Different from the burned
    .subbed.mp4 (which is hard-burned for audio works).

.DESCRIPTION
    Targets video containers (mp4/mkv/mov/m4v) by default. Skips files that
    already carry a subtitle stream unless -Force. Only non-empty srt are added.

.EXAMPLE
    .\Embed-SoftSubs.ps1 -Dir "D:\...\Creator11 クリエイター11"
.EXAMPLE
    .\Embed-SoftSubs.ps1 -Dir "D:\Resources\Media\Music\Asmr" -Recurse -WhatIf
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Dir,
    [switch]$Recurse,
    [switch]$Force,
    [switch]$WhatIf
)
$ffmpeg = (Get-Command ffmpeg -ErrorAction SilentlyContinue).Source
if (-not $ffmpeg) { foreach ($p in 'C:\ffmpeg\ffmpeg.exe') { if (Test-Path $p) { $ffmpeg = $p } } }
$ffprobe = (Get-Command ffprobe -ErrorAction SilentlyContinue).Source
if (-not $ffprobe) { foreach ($p in 'C:\ffmpeg\ffprobe.exe') { if (Test-Path $p) { $ffprobe = $p } } }
if (-not $ffmpeg) { throw 'ffmpeg not found.' }
$python = (Get-Command python -ErrorAction SilentlyContinue).Source
$pathsPy = Join-Path $PSScriptRoot 'paths.py'

$VideoExt = '.mp4', '.mkv', '.mov', '.m4v', '.webm'
$g = @{ LiteralPath = $Dir; File = $true }; if ($Recurse) { $g.Recurse = $true }
$vids = Get-ChildItem @g | Where-Object { $VideoExt -contains $_.Extension.ToLower() -and $_.BaseName -notmatch '\.subbed$' } | Sort-Object FullName

# Sub lookup is now mirror-first (paths.art), falling back to the legacy same-folder sibling
# during the transition. One batched art-batch call resolves every candidate's mirror path.
$mirrorMap = @{}
if ($python -and $vids.Count -gt 0) {
    $batchOut = $vids.FullName | & $python $pathsPy art-batch 'ja.srt' 'en.srt'
    foreach ($line in $batchOut) {
        $parts = $line -split "`t"
        if ($parts.Count -eq 3) { $mirrorMap["$($parts[0])|$($parts[1])"] = $parts[2] }
    }
}

$ok = 0; $skip = 0; $nosub = 0; $fail = 0
foreach ($v in $vids) {
    $dir = $v.Directory.FullName; $base = $v.BaseName
    $ja = $mirrorMap["$($v.FullName)|ja.srt"]; $en = $mirrorMap["$($v.FullName)|en.srt"]
    if (-not $ja -or -not (Test-Path -LiteralPath $ja)) { $ja = Join-Path $dir "$base.ja.srt" }   # legacy fallback
    if (-not $en -or -not (Test-Path -LiteralPath $en)) { $en = Join-Path $dir "$base.en.srt" }
    $haveJa = (Test-Path -LiteralPath $ja) -and (Get-Item -LiteralPath $ja).Length -gt 0
    $haveEn = (Test-Path -LiteralPath $en) -and (Get-Item -LiteralPath $en).Length -gt 0
    if (-not ($haveJa -or $haveEn)) { $nosub++; continue }

    if (-not $Force) {
        $hasSub = & $ffprobe -v error -select_streams s -show_entries stream=index -of csv=p=0 -- $v.FullName 2>$null
        if ($hasSub) { Write-Host "skip (subs present): $($v.Name)" -ForegroundColor DarkGray; $skip++; continue }
    }
    Write-Host ("embed-soft  {0}  (ja={1} en={2})" -f $v.Name, [bool]$haveJa, [bool]$haveEn) -ForegroundColor Cyan
    if ($WhatIf) { $ok++; continue }

    $inputs = @('-i', $v.FullName); $maps = @('-map', '0'); $idx = 1; $si = 0; $meta = @()
    if ($haveJa) { $inputs += @('-i', $ja); $maps += @('-map', "$idx"); $meta += @("-metadata:s:s:$si", 'language=jpn', "-metadata:s:s:$si", 'title=Japanese'); $idx++; $si++ }
    if ($haveEn) { $inputs += @('-i', $en); $maps += @('-map', "$idx"); $meta += @("-metadata:s:s:$si", 'language=eng', "-metadata:s:s:$si", 'title=English'); $idx++; $si++ }
    $tmp = Join-Path $dir ('._soft_' + [guid]::NewGuid().ToString('N') + $v.Extension)
    $args = @('-y', '-hide_banner', '-loglevel', 'error') + $inputs + $maps +
            @('-c', 'copy', '-c:s', 'mov_text') + $meta + @('-disposition:s:0', 'default', '--', $tmp)
    & $ffmpeg @args
    if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $tmp) -and (Get-Item -LiteralPath $tmp).Length -gt 0) {
        Move-Item -LiteralPath $tmp -Destination $v.FullName -Force; $ok++
    }
    else { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue; Write-Host "   FAILED: $($v.Name)" -ForegroundColor Red; $fail++ }
}
Write-Host ("`nSoft-embedded {0}, skipped {1}, no-sub {2}, failed {3}." -f $ok, $skip, $nosub, $fail) -ForegroundColor Green
