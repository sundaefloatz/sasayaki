<#
  resort-data.ps1 -- Immich-style overnight resort. Moves GENERATED / ripped artifacts out of the
  source library into a clean _data\ root, leaving ORIGINALS (audio/video) untouched. Overnight,
  I/O-only (no GPU). DRY-RUN by default (reports the full scope + writes _data\resort_plan.json);
  -Execute moves only the SAFE categories and writes a reversible manifest (restore-data.ps1).

  Categories:
    subbed  = *.subbed.mp4                          -> _data\_trash\subbed   (burned videos you don't want)
    ytmeta  = *.info.json *.description *.live_chat.json -> _data\ytmeta\...  (yt-dlp clutter, unread)
    subs    = *.ja.srt *.en.srt *.srt *.vtt         (REPORT only — pipeline still reads these from source)
    thumbs  = *.webp cover.jpg folder.jpg           (REPORT only — /thumb still reads these from source)
  Subs + thumbs need their readers repointed at _data first (phased), so this v1 never moves them.
#>
param([switch]$Execute, [string]$Root = $(if ($env:SASAYAKI_ROOT) { $env:SASAYAKI_ROOT } else { 'D:\Resources\Media\Music\Asmr' }))
$ErrorActionPreference = 'Continue'
$data = if ($env:SASAYAKI_DATA) { $env:SASAYAKI_DATA } else { Join-Path $PSScriptRoot '_data' }
$stamp = Get-Date -Format yyyyMMdd_HHmmss

$creators = Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -notmatch '^(_|\.)' -and $_.Name -ne 'Sasayaki' }

$cat = @{ subbed = @{ pat = @('*.subbed.mp4'); dst = '_trash\subbed'; move = $true }
    ytmeta        = @{ pat = @('*.info.json', '*.description', '*.live_chat.json'); dst = 'ytmeta'; move = $true }
    subs          = @{ pat = @('*.srt', '*.vtt'); dst = 'subs'; move = $false }
    thumbs        = @{ pat = @('*.webp', 'cover.jpg', 'folder.jpg'); dst = 'thumbs'; move = $false } }

$plan = [ordered]@{}; $manifest = [System.Collections.Generic.List[object]]::new()
foreach ($k in $cat.Keys) { $plan[$k] = [ordered]@{ count = 0; sizeMB = 0.0; moved = 0 } }

foreach ($c in $creators) {
    foreach ($k in $cat.Keys) {
        $files = foreach ($p in $cat[$k].pat) { Get-ChildItem -LiteralPath $c.FullName -Recurse -Filter $p -File -ErrorAction SilentlyContinue }
        foreach ($f in $files) {
            $plan[$k].count++; $plan[$k].sizeMB += [math]::Round($f.Length / 1MB, 3)
            if ($Execute -and $cat[$k].move) {
                $rel = $f.FullName.Substring($Root.Length).TrimStart('\')
                $dst = Join-Path (Join-Path $data $cat[$k].dst) $rel
                New-Item -ItemType Directory -Force (Split-Path $dst -Parent) | Out-Null
                try { Move-Item -LiteralPath $f.FullName -Destination $dst -Force -ErrorAction Stop
                    $manifest.Add([pscustomobject]@{ from = $f.FullName; to = $dst }); $plan[$k].moved++ } catch {}
            }
        }
    }
}
foreach ($k in $plan.Keys) { $plan[$k].sizeMB = [math]::Round($plan[$k].sizeMB, 1) }

New-Item -ItemType Directory -Force $data | Out-Null
@{ updated = (Get-Date -Format o); execute = [bool]$Execute; plan = $plan } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $data 'resort_plan.json') -Encoding utf8

"=== resort-data ($(if($Execute){'EXECUTE'}else{'DRY-RUN'})) ==="
foreach ($k in 'subbed', 'ytmeta', 'subs', 'thumbs') {
    $m = if ($cat[$k].move) { '(moves)' } else { '(report-only — reader repoint needed first)' }
    "  {0,-7} {1,5} files  {2,8} MB  {3}{4}" -f $k, $plan[$k].count, $plan[$k].sizeMB, $(if ($Execute -and $cat[$k].move) { "moved $($plan[$k].moved)  " } else { '' }), $m
}
if ($Execute -and $manifest.Count) {
    $bk = Join-Path $data "_resort_manifest_$stamp.csv"; $manifest | Export-Csv $bk -NoTypeInformation -Encoding utf8
    "  reversible manifest -> $bk"
} elseif (-not $Execute) {
    "  (dry run — re-run with -Execute to move the SAFE categories: subbed + ytmeta)"
}
