#Requires -Version 7.0
<#
.SYNOPSIS
    Twitcasting stream downloader driven by the streams CSV (URLs + passwords).
    Like a scriptable Video DownloadHelper for a creator's whole back catalog.
    Uses yt-dlp; skips streams you already have (matched by date + tier).

.DESCRIPTION
    CSV columns used: improved_name, stream_date, tier, stream_password, stream_link.
    stream_link may hold multiple parts separated by " | " (downloaded as _part1/_part2).
    Files are saved as "<improved_name>.mp4" in -Dir.

    SAFETY: with no selection switch it only PREVIEWS (these are multi-GB each).
    Use -Match / -Newest / -Limit to pick, or -All to take everything missing.

.EXAMPLE
    .\Get-TwitcastingStreams.ps1 -Dir "D:\...\Creator10 クリエイター10"            # preview catalog
.EXAMPLE
    .\Get-TwitcastingStreams.ps1 -Dir "..." -Newest 5                              # grab 5 most recent missing
.EXAMPLE
    .\Get-TwitcastingStreams.ps1 -Dir "..." -Match 'サファイア' -Limit 3            # 3 newest Sapphire streams
.EXAMPLE
    .\Get-TwitcastingStreams.ps1 -Dir "..." -All                                   # everything you don't have
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Dir,
    [string]$Csv,
    [string]$Match,                 # regex filter on improved_name / title
    [int]$Newest = 0,               # only the N most recent missing
    [int]$Limit = 0,                # cap number downloaded
    [switch]$All,                   # download everything missing (no preview gate)
    [string]$Format = 'best',
    [string]$Cookies,               # Netscape cookies.txt from a logged-in member session
                                    # (REQUIRED for password streams whose AUDIO is member-gated:
                                    #  without it yt-dlp gets video + a SILENT audio track)
    [switch]$AudioOnly,             # download .mp4 then ffmpeg-extract .m4a, delete the .mp4.
                                    # twitcasting serves only a combined video+audio mp4 (no
                                    # standalone audio rendition), so true audio-only isn't
                                    # selectable via -f — we grab best then demux. ~95% smaller.
    [switch]$WhatIf
)
if (-not $Csv) { $Csv = (Get-ChildItem -LiteralPath $Dir -Filter *.csv -ErrorAction SilentlyContinue | Select-Object -First 1).FullName }
if (-not $Csv) { throw "No CSV in $Dir (pass -Csv)." }
$ytdlp = { param($a) & python -m yt_dlp @a }

# what's already present (match by date|tier, tolerate both naming styles).
# Recurse into subfolders so older grabs filed under "MM.DD.YY - tier 限定配信/"
# or "YYYY-MM-DD_..._part1/" are seen as present and not re-downloaded. An
# audio-only .m4a also counts as present (same date|tier key) so -AudioOnly
# re-runs skip streams already demuxed.
$present = [System.Collections.Generic.HashSet[string]]::new()
function Add-PresentKey([string]$base, $set) {
    if ($base -match '^(\d{2})\.(\d{2})\.(\d{2})\s*-\s*(\S+)') { [void]$set.Add(("20{0}-{1}-{2}|{3}" -f $Matches[3], $Matches[1], $Matches[2], $Matches[4])) }
    elseif ($base -match '^(\d{4}-\d{2}-\d{2})_([^_]+)_') { [void]$set.Add("$($Matches[1])|$($Matches[2])") }
}
foreach ($f in Get-ChildItem -LiteralPath $Dir -Recurse -File -Include *.mp4,*.m4a -ErrorAction SilentlyContinue) {
    Add-PresentKey $f.BaseName $present
}

# candidates = rows with a stream link we don't already have
$rows = Import-Csv -LiteralPath $Csv | Where-Object { $_.stream_link -and $_.stream_link.Trim() }
$cand = foreach ($r in $rows) {
    if ($present.Contains("$($r.stream_date)|$($r.tier)")) { continue }
    if ($Match -and ($r.improved_name -notmatch $Match) -and ($r.stream_title -notmatch $Match)) { continue }
    $r
}
$cand = $cand | Sort-Object stream_date -Descending
if ($Newest -gt 0) { $cand = $cand | Select-Object -First $Newest }
if ($Limit  -gt 0) { $cand = $cand | Select-Object -First $Limit }

Write-Host ("Have {0} streams locally. {1} missing match your filter." -f $present.Count, ($cand | Measure-Object).Count) -ForegroundColor Cyan
if (-not $cand) { return }

$preview = $WhatIf -or (-not $All -and $Newest -le 0 -and $Limit -le 0 -and -not $Match)
if ($preview) {
    Write-Host "PREVIEW (no download). Add -Newest N / -Match X / -Limit N / -All to fetch:" -ForegroundColor Yellow
    $cand | Select-Object -First 40 | ForEach-Object { "  {0}  {1}" -f $_.stream_date, $_.improved_name }
    if (($cand | Measure-Object).Count -gt 40) { "  ... and $((($cand|Measure-Object).Count)-40) more" }
    return
}

$ok = 0; $fail = 0
foreach ($r in $cand) {
    $urls = $r.stream_link -split '\s*\|\s*'
    $i = 0
    foreach ($u in $urls) {
        $i++
        $suffix = if ($urls.Count -gt 1) { "_part$i" } else { '' }
        $name = "$($r.improved_name)$suffix"
        $finalMp4  = Join-Path $Dir "$name.mp4"
        $finalM4a  = Join-Path $Dir "$name.m4a"
        if ($AudioOnly -and (Test-Path -LiteralPath $finalM4a)) { Write-Host "skip (m4a exists): $name" -ForegroundColor DarkGray; continue }
        if (Test-Path -LiteralPath $finalMp4) { Write-Host "skip (mp4 exists): $name" -ForegroundColor DarkGray; continue }
        Write-Host ("download: {0}" -f $name) -ForegroundColor Cyan
        # --downloader ffmpeg: member fMP4-HLS streams place the EXT-X-MAP init
        # fragment AFTER the media fragments, which yt-dlp's native hls downloader
        # sometimes rejects ("Initialization fragment found after media fragments").
        # We still pass --downloader ffmpeg as a fallback for those, AND
        # --concurrent-fragments 8: the twitcasting CDN throttles per-account to
        # ~0.6 MB/s but tolerates modest parallelism per stream (~25% faster).
        # Measured: 16 fragments ≈ 0.67 MB/s vs 4 ≈ 0.78 MB/s on a 2-min slice —
        # the ceiling is server-side, so 8 is a sane middle.
        # Throttle-resilient args: the twitcasting CDN throttles this account to
        # ~256 KB/s, so a 2-3 GB combined mp4 takes 2-3.5 hrs/stream. yt-dlp's
        # default fragment-retries/socket-timeout fires before that finishes and
        # marks the stream FAILED (leaving orphaned .part files). --fragment-retries
        # infinite + --retry-sleep + a generous socket-timeout let slow downloads
        # run to completion. --concurrent-fragments 8 gives ~25% lift (ceiling is
        # server-side, not client-side). See memory creator--Creator10-grab-2026-07-08.
        $ytArgs = @('--no-warnings', '--no-mtime', '--no-check-certificate', '--downloader', 'ffmpeg',
            '--concurrent-fragments', '8',
            '--fragment-retries', 'infinite', '--retry-sleep', '5', '--socket-timeout', '60',
            '-f', $Format, '-o', (Join-Path $Dir "$name.%(ext)s"))
        if ($AudioOnly) {
            # twitcasting serves only a combined video+audio mp4 (no standalone
            # audio rendition), so we can't -f bestaudio. Instead grab the
            # combined stream and let yt-dlp demux audio in-memory via ffmpeg
            # (--extract-audio, AAC copy — no re-encode). Output is .m4a directly;
            # no multi-GB .mp4 ever lands on disk. ~1/13th the bytes of the mp4.
            $ytArgs += @('--extract-audio', '--audio-format', 'm4a', '--audio-quality', '0')
        }
        if ($Cookies) { $ytArgs += @('--cookies', $Cookies) }
        if ($r.stream_password) { $ytArgs += @('--video-password', $r.stream_password) }
        $ytArgs += $u
        # Per-stream retry (2 attempts): run 1 died when yt-dlp's inline
        # --extract-audio post-processor made ffmpeg crash (code 4294967295)
        # AFTER a 51-min download had finished — the crash was in the demux
        # step, not the download, and it permanently lost the whole stream.
        # With inline demux a crash = lost download, so retry the whole stream
        # rather than letting one ffmpeg hiccup kill 236-worth of progress.
        $attempt = 0; $done = $false
        while (-not $done -and $attempt -lt 2) {
            $attempt++
            if ($attempt -gt 1) { Write-Host "  retry ${attempt}: $name" -ForegroundColor Yellow }
            & $ytdlp $ytArgs
            if ($LASTEXITCODE -eq 0) { $done = $true }
            else {
                # clean orphaned .part so the retry starts fresh
                Get-ChildItem -LiteralPath $Dir -Filter "$name*.part" -ErrorAction SilentlyContinue |
                    Remove-Item -Force -ErrorAction SilentlyContinue
            }
        }
        if (-not $done) { Write-Host "  FAILED ($u) after $attempt attempts" -ForegroundColor Red; $fail++; continue }
        $ok++
        if ($AudioOnly) { Write-Host ("  m4a: {0}" -f $name) -ForegroundColor DarkGreen; continue }
        # Non-AudioOnly: full .mp4 kept (demux later if needed)
    }
}
Write-Host ("`nDownloaded {0}, failed {1}." -f $ok, $fail) -ForegroundColor Green
