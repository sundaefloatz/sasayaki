#Requires -Version 7.0
<#
.SYNOPSIS
    Embed each audio track's same-basename <base>.jpg as cover art (ID3/atom),
    so every file shows its own thumbnail in Explorer/players instead of one
    shared folder image. Stream-copy only (no re-encode). Skips files that
    already have embedded art unless -Force.

.EXAMPLE
    .\Embed-AudioCovers.ps1 -Dir "D:\...\Creator23 クリエイター23"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Dir,
    [switch]$Recurse,
    [switch]$Force
)
$ffmpeg = (Get-Command ffmpeg -ErrorAction SilentlyContinue).Source
if (-not $ffmpeg) { foreach ($p in 'C:\ffmpeg\ffmpeg.exe') { if (Test-Path $p) { $ffmpeg = $p } } }
$ffprobe = (Get-Command ffprobe -ErrorAction SilentlyContinue).Source
if (-not $ffprobe) { foreach ($p in 'C:\ffmpeg\ffprobe.exe') { if (Test-Path $p) { $ffprobe = $p } } }
if (-not $ffmpeg) { throw 'ffmpeg not found.' }

$g = @{ LiteralPath = $Dir; File = $true }; if ($Recurse) { $g.Recurse = $true }
$audio = Get-ChildItem @g | Where-Object { '.mp3', '.m4a', '.flac' -contains $_.Extension.ToLower() } | Sort-Object FullName

$ok = 0; $skip = 0; $miss = 0; $fail = 0
foreach ($a in $audio) {
    $jpg = Join-Path $a.Directory.FullName ($a.BaseName + '.jpg')
    if (-not (Test-Path -LiteralPath $jpg)) { Write-Host "-- no jpg: $($a.Name)" -ForegroundColor Yellow; $miss++; continue }
    if (-not $Force) {
        $has = & $ffprobe -v error -select_streams v -show_entries stream=codec_name -of csv=p=0 -- $a.FullName 2>$null
        if ($has) { Write-Host "skip (art present): $($a.Name)" -ForegroundColor DarkGray; $skip++; continue }
    }
    $tmp = Join-Path $a.Directory.FullName ('._art_' + [guid]::NewGuid().ToString('N') + $a.Extension)
    $args = @('-y', '-hide_banner', '-loglevel', 'error', '-i', $a.FullName, '-i', $jpg,
        '-map', '0:a', '-map', '1:0', '-c', 'copy', '-disposition:v:0', 'attached_pic',
        '-metadata:s:v:0', 'title=Album cover', '-metadata:s:v:0', 'comment=Cover (front)')
    if ($a.Extension -ieq '.mp3') { $args += @('-id3v2_version', '3') }
    $args += @('--', $tmp)
    & $ffmpeg @args
    if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $tmp)) {
        Move-Item -LiteralPath $tmp -Destination $a.FullName -Force
        Write-Host "embedded: $($a.Name)" -ForegroundColor Cyan; $ok++
    }
    else { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue; Write-Host "  FAILED: $($a.Name)" -ForegroundColor Red; $fail++ }
}
Write-Host ("`nEmbedded {0}, skipped {1}, no-jpg {2}, failed {3}." -f $ok, $skip, $miss, $fail) -ForegroundColor Green
