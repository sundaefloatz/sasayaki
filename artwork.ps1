# Fast artwork lookup and a bounded queue; extraction/network work belongs to artwork_worker.py.
function Get-ArtworkKey([string]$Id) {
    $normalized = $Id.Replace('\', '/')
    if (-not $normalized -or $normalized.StartsWith('/') -or $normalized.Contains(':') -or @($normalized.Split('/') | Where-Object { $_ -in @('', '.', '..') }).Count) { return $null }
    [BitConverter]::ToString([Security.Cryptography.SHA1]::HashData([Text.Encoding]::UTF8.GetBytes($normalized))).Replace('-', '').Substring(0, 16)
}

function Get-ArtworkDirectories([string]$Audio, [string]$Id) {
    $parts = $Id.Replace('\', '/').Split('/')
    $boundary = if ($parts[0] -eq '_data' -and $parts.Count -ge 4) {
        Join-Path (Get-AppDataRoot) ($parts[1..2] -join '/')
    } elseif ($parts.Count -ge 5 -and $parts[0] -eq 'DLsite' -and $parts[1] -eq 'Audio') {
        Join-Path $Root ($parts[0..3] -join '/')
    } else { Join-Path $Root $parts[0] }
    $boundary = [IO.Path]::GetFullPath($boundary)
    $current = Split-Path $Audio -Parent
    for ($depth = 0; $current -and $depth -lt 10; $depth++) {
        $current
        if ($current -eq $boundary) { break }
        $next = Split-Path $current -Parent
        if (-not $next -or $next.Length -lt $boundary.Length) { break }
        $current = $next
    }
}

function Start-ArtworkWorker {
    try {
        if ($script:ArtworkWorker -and -not $script:ArtworkWorker.HasExited) { return }
        if ($script:ArtworkWorker) { $script:ArtworkWorker.Dispose() }
        $script:ArtworkWorker = Start-AppProcess -FilePath (Get-AppPython) -Arguments @((Join-Path $PSScriptRoot 'artwork_worker.py'))
    } catch { $script:ArtworkWorker = $null }
}

# The gallery's pictures are collected by gallery_build.py. Opening the gallery starts a look for new ones: one run at a
# time, and not again within two minutes of the last start. Answers whether a run is working right now.
function Start-GalleryBuild {
    try {
        if ($script:GalleryWorker) {
            if (-not $script:GalleryWorker.HasExited) { return $true }
            if ([Environment]::TickCount64 - $script:GalleryStarted -lt 120000) { return $false }
            $script:GalleryWorker.Dispose()
        }
        $script:GalleryStarted = [Environment]::TickCount64
        $script:GalleryWorker = Start-AppProcess -FilePath (Get-AppPython) -Arguments @((Join-Path $PSScriptRoot 'gallery_build.py'), '--all', '--workers', '2')
        return $true
    } catch { $script:GalleryWorker = $null; return $false }
}

function Get-CachedWorkThumb([string]$Id) {
    $script:ArtworkReply = @{ status = 'missing'; retryAfter = 600 }
    $key = Get-ArtworkKey $Id
    if (-not $key) { return $null }
    $audio = Resolve-AudioPath $Id
    if (-not $audio -or [IO.Path]::GetExtension($audio).ToLowerInvariant() -notin @('.mp3','.m4a','.wav','.flac','.opus','.ogg','.mp4','.mkv','.webm','.m4v','.mov','.aac','.wma','.avi','.ts')) { return $null }
    $base = [IO.Path]::GetFileNameWithoutExtension($audio)
    $directories = @(Get-ArtworkDirectories $audio $Id)
    $signatureParts = [System.Collections.Generic.List[string]]::new()
    $file = Get-Item -LiteralPath $audio -ErrorAction SilentlyContinue
    if (-not $file) { return $null }
    $signatureParts.Add("$($file.Length):$($file.LastWriteTimeUtc.Ticks)")
    foreach ($directory in $directories) {
        $info = Get-Item -LiteralPath $directory -ErrorAction SilentlyContinue
        $signatureParts.Add("$($info.LastWriteTimeUtc.Ticks)")
        # an album's picture folder (<pack>/artworks): the WORKER makes the cover from it, so it is only part of the
        # signature here (adding or changing a picture re-queues the work); never returned, it holds full-size originals
        foreach ($art in @('artworks', 'artwork', 'illustrations')) {
            $artInfo = Get-Item -LiteralPath (Join-Path $directory $art) -ErrorAction SilentlyContinue
            if ($artInfo) { $signatureParts.Add("$art=$($artInfo.LastWriteTimeUtc.Ticks)") }
        }
        foreach ($name in @($base, "${base}_cover", 'cover', 'folder')) {   # "<work>_cover.jpg" is how FANBOX-style packs name it
            foreach ($ext in @('webp','jpg','jpeg','png')) {
                $candidate = Join-Path $directory "$name.$ext"
                $picture = Get-Item -LiteralPath $candidate -ErrorAction SilentlyContinue
                if ($picture -and $picture.Length -gt 0) {
                    $script:ArtworkReply = @{ status = 'ready'; retryAfter = 0 }
                    return $candidate
                }
            }
        }
    }
    $coverDir = Join-Path $directories[-1] '_covers'
    $coverInfo = Get-Item -LiteralPath $coverDir -ErrorAction SilentlyContinue
    $signatureParts.Add("$($coverInfo.LastWriteTimeUtc.Ticks)")
    if ($coverInfo -and $base -match '^\d{4}-\d{2}-\d{2}') {
        $date = $Matches[0]
        $cover = Get-ChildItem -LiteralPath $coverDir -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name.StartsWith($date) -and $_.Extension -match '^\.(webp|jpe?g|png)$' } | Select-Object -First 1
        if ($cover) { $script:ArtworkReply = @{ status = 'ready'; retryAfter = 0 }; return $cover.FullName }
    }
    $signature = $signatureParts -join ':'
    $artRoot = Join-Path (Get-AppDataRoot) 'artwork'
    $stateFile = Join-Path $artRoot "status/$key.json"
    $queueDir = Join-Path $artRoot 'queue'
    $queueFile = Join-Path $queueDir "$key.json"
    $state = $null
    try { if (Test-Path -LiteralPath $stateFile) { $state = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json } } catch {}
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $cache = Join-Path (Get-AppWikiRoot) "thumbs/$key.jpg"
    $cached = Get-Item -LiteralPath $cache -ErrorAction SilentlyContinue
    if (-not $cached -or $cached.Length -eq 0) {
        # Read both historical separators so existing good thumbnails survive the canonical-key switch.
        foreach ($legacyId in @($Id.Replace('/', '\'), $Id.Replace('\', '/'))) {
            $legacy = [BitConverter]::ToString([Security.Cryptography.SHA1]::HashData([Text.Encoding]::UTF8.GetBytes($legacyId))).Replace('-', '').Substring(0, 16)
            $candidate = Join-Path (Get-AppWikiRoot) "thumbs/$legacy.jpg"
            $legacyFile = Get-Item -LiteralPath $candidate -ErrorAction SilentlyContinue
            if ($legacyFile -and $legacyFile.Length -gt 0) { $cache = $candidate; $cached = $legacyFile; break }
        }
    }
    $queue = Get-Item -LiteralPath $queueFile -ErrorAction SilentlyContinue
    $fresh = $state -and $state.signature -eq $signature -and [double]$state.retryAt -gt $now
    if (-not $fresh -and -not $queue) {
        [void][IO.Directory]::CreateDirectory($queueDir)
        if ([IO.Directory]::GetFiles($queueDir, '*.json').Count -lt 256) {
            $request = @{ id = $Id.Replace('\', '/'); signature = $signature; createdAt = $now }
            $temporary = $queueFile + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
            try {
                [IO.File]::WriteAllText($temporary, ($request | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
                [IO.File]::Move($temporary, $queueFile, $true)
                $queue = $true
            } finally { if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary } }
        }
    }
    if ($queue) { Start-ArtworkWorker }
    if ($cached -and $cached.Length -gt 0) {
        $script:ArtworkReply = @{ status = 'ready'; retryAfter = 0 }
        return $cache
    }
    if ($fresh -and $state.status -in @('missing', 'failed')) {
        $script:ArtworkReply = @{ status = $state.status; retryAfter = [math]::Max(1, [int]($state.retryAt - $now)) }
    } else { $script:ArtworkReply = @{ status = $(if ($queue) { 'queued' } else { 'deferred' }); retryAfter = 3 } }
    return $null
}
