# Catalog invalidation is driven by metadata signatures and filesystem notifications.
# A shared one-minute generation covers unavailable/dropped watcher events on network mounts.
function Test-CatalogCreatorName([string]$Name, [switch]$IncludeDLsite) {
    if (-not $Name -or $Name.StartsWith('_') -or $Name.StartsWith('.')) { return $false }
    if ($Name -in @('Sasayaki','the owner 2','covers','models','fonts')) { return $false }
    if (-not $IncludeDLsite -and $Name -eq 'DLsite') { return $false }
    return $true
}

function Get-CatalogFileSignature([string]$Path) {
    $file = Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue
    if ($file) { return "$($file.Length):$($file.LastWriteTimeUtc.Ticks)" }
    return 'missing'
}

function Get-CatalogRevision {
    if (-not $script:CatalogWatch) {
        if (-not ('SasayakiCatalogWatch' -as [type])) { Add-Type -Path (Join-Path $PSScriptRoot 'catalog_watch.cs') }
        $script:CatalogWatch = [SasayakiCatalogWatch]::new($Root, (Join-Path (Get-AppDataRoot) 'derived'), (Get-AppDataRoot))
    }
    return $script:CatalogWatch.Revision
}

function Get-CatalogRefreshBucket { return [long][math]::Floor([Environment]::TickCount64 / 60000.0) }

function Get-CatalogGeneration { return "$(Get-CatalogRevision):$(Get-CatalogRefreshBucket)" }

function Reset-LibraryCatalog([string]$Realm = 'core') {
    # Keep the last good serialized response for a temporarily unavailable mount;
    # invalidate every nested input cache, not only the outer response timestamp.
    if ($Realm -eq 'sandbox') { $script:SbxLibAt = 0; $script:SbxLibSignature = $null; return }
    $script:LibAt = 0; $script:LibSignature = $null
    $script:CatalogSnapshotAt = 0; $script:CatalogSnapshotRevision = $null
    $script:CoreMediaAt = 0; $script:CoreMediaRevision = $null
    $script:TriggerProfileCache = $null
}

function Get-CatalogSnapshot([string]$Generation = '') {
    $revision = if ($Generation) { $Generation } else { Get-CatalogGeneration }; $now = [Environment]::TickCount64
    if ($script:CatalogSnapshot -and $script:CatalogSnapshotAt -and $revision -eq $script:CatalogSnapshotRevision) { return $script:CatalogSnapshot }
    # The application image includes Python. Older stand-alone installations can
    # still use the slower PowerShell path when that optional runtime is absent.
    if (-not (Get-Command Get-AppPython -ErrorAction SilentlyContinue)) { return $null }
    try {
        $python = Get-AppPython
        $start = [Diagnostics.ProcessStartInfo]::new()
        $start.FileName = $python; $start.UseShellExecute = $false; $start.CreateNoWindow = $true
        $start.RedirectStandardOutput = $true; $start.RedirectStandardError = $true
        $start.StandardOutputEncoding = [Text.Encoding]::UTF8
        foreach ($arg in @((Join-Path $PSScriptRoot 'catalog_snapshot.py'), '--root', $Root, '--data', (Get-AppDataRoot))) { $start.ArgumentList.Add($arg) }
        $worker = [Diagnostics.Process]::Start($start)
        try {
            $stdout = $worker.StandardOutput.ReadToEndAsync(); $stderr = $worker.StandardError.ReadToEndAsync()
            if (-not $worker.WaitForExit(60000)) { $worker.Kill($true); return $null }
            $raw = $stdout.GetAwaiter().GetResult(); $null = $stderr.GetAwaiter().GetResult()
            if ($worker.ExitCode -ne 0 -or -not $raw) { return $null }
        } finally { $worker.Dispose() }
        $input = $raw | ConvertFrom-Json
        $media = [System.Collections.Generic.Dictionary[string,object]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($id in $input.media) {
            $media[$id] = [pscustomobject]@{ Name = [IO.Path]::GetFileName($id); Extension = [IO.Path]::GetExtension($id); FullName = (Join-Path $Root $id) }
        }
        $subs = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($id in $input.subtitles) { [void]$subs.Add($id) }
        $profiles = @{}
        foreach ($entry in $input.profiles.PSObject.Properties) { $profiles[$entry.Name] = $entry.Value }
        $script:CatalogSnapshot = @{ media = $media; subtitles = $subs; profiles = $profiles }
        $script:CatalogSnapshotRevision = $revision; $script:CatalogSnapshotAt = [Environment]::TickCount64
        return $script:CatalogSnapshot
    } catch { return $null }
}

function Get-CatalogSignature([string]$Generation = '') {
    $wiki = Get-AppWikiRoot; $data = Get-AppDataRoot
    $values = foreach ($path in @(
        (Join-Path $wiki 'audio_index.json'), (Join-Path $wiki 'title_translations.json'),
        (Join-Path $wiki 'tags.json'), (Join-Path $wiki 'DLsite/_products.json'),
        (Join-Path $data 'library_state.json'), (Join-Path $data 'title_overrides.json'))) {
        Get-CatalogFileSignature $path
    }
    if (-not $Generation) { $Generation = Get-CatalogGeneration }
    return (($values -join '|') + '|' + $Generation)
}

function Get-SandboxCatalogSignature([string]$Generation = '') {
    $data = Get-AppDataRoot
    $values = foreach ($leaf in @('sandbox_tags.json','sandbox_remote/catalog.json','title_overrides.json','library_state.json')) {
        Get-CatalogFileSignature (Join-Path $data $leaf)
    }
    if (-not $Generation) { $Generation = Get-CatalogGeneration }
    return (($values -join '|') + '|' + $Generation)
}

function Get-LibraryRevisionToken([string]$Realm = 'core') {
    # Only fixed-path metadata stats and an in-memory watcher counter. Never walk
    # media, parse a catalog, or disclose filenames/paths/counts in this endpoint.
    if (-not $script:CatalogRevisionSalt) { $script:CatalogRevisionSalt = [guid]::NewGuid().ToString('N') }
    $signature = if ($Realm -eq 'sandbox') { Get-SandboxCatalogSignature } else { Get-CatalogSignature }
    $bytes = [Text.Encoding]::UTF8.GetBytes($script:CatalogRevisionSalt + '|' + $Realm + '|' + $signature)
    return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
}

function Get-CachedTriggerProfile([string]$Path) {
    if (-not $script:TriggerProfileCache) { $script:TriggerProfileCache = @{} }
    $signature = Get-CatalogFileSignature $Path
    $entry = $script:TriggerProfileCache[$Path]
    if ($entry -and $entry.signature -eq $signature) { return $entry.profile }
    $profile = $null
    if ($signature -ne 'missing') {
        try { $profile = (Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json).profile } catch {}
    }
    if ($script:TriggerProfileCache.Count -ge 10000) { $script:TriggerProfileCache.Clear() }
    $script:TriggerProfileCache[$Path] = @{ signature = $signature; profile = $profile }
    return $profile
}

function Get-CoreMediaInventory($Snapshot = $null, [string]$Generation = '') {
    $revision = if ($Generation) { $Generation } else { Get-CatalogGeneration }; $now = [Environment]::TickCount64
    if ($null -ne $script:CoreMediaInventory -and $script:CoreMediaAt -and $revision -eq $script:CoreMediaRevision) { return ,$script:CoreMediaInventory }
    if (-not $Snapshot -and -not $PSBoundParameters.ContainsKey('Snapshot')) { $Snapshot = Get-CatalogSnapshot -Generation $revision }
    if ($Snapshot) {
        $files = [System.Collections.Generic.Dictionary[string,object]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($entry in $snapshot.media.GetEnumerator()) {
            if (-not $entry.Key.StartsWith('DLsite/', [StringComparison]::OrdinalIgnoreCase) -or $entry.Key.StartsWith('DLsite/Audio/', [StringComparison]::OrdinalIgnoreCase)) { $files[$entry.Key] = $entry.Value }
        }
        $script:CoreMediaInventory = $files; $script:CoreMediaRevision = $revision; $script:CoreMediaAt = [Environment]::TickCount64
        return ,$files
    }
    $files = [System.Collections.Generic.Dictionary[string,object]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($creator in (Get-ChildItem -LiteralPath $Root -Directory -ErrorAction Stop)) {
        if (-not (Test-CatalogCreatorName $creator.Name -IncludeDLsite)) { continue }
        $scanRoot = $creator.FullName
        if ($creator.Name -eq 'DLsite') {
            $scanRoot = Join-Path $scanRoot 'Audio'
            if (-not (Test-Path -LiteralPath $scanRoot -PathType Container)) { continue }
        }
        foreach ($file in (Get-ChildItem -LiteralPath $scanRoot -Recurse -File -ErrorAction Stop)) {
            if ($file.Extension.ToLowerInvariant() -notin @('.m4a','.mp3','.wav','.flac','.opus','.ogg','.mp4','.mkv','.webm','.aac','.wma','.mov','.avi','.m4v','.ts') -or $file.Name -like '*.subbed.*') { continue }
            $id = [IO.Path]::GetRelativePath($Root, $file.FullName).Replace('\', '/')
            $files[$id] = $file
        }
    }
    $script:CoreMediaInventory = $files; $script:CoreMediaRevision = $revision
    $script:CoreMediaAt = [Environment]::TickCount64
    return ,$files
}

function Test-CatalogAcceptGzip([string]$Header) {
    $explicit = $null; $wildcard = $false
    foreach ($part in ($Header -split ',')) {
        $name = ($part -split ';')[0].Trim().ToLowerInvariant()
        if ($name -notin @('gzip','*')) { continue }
        $quality = 1.0
        if ($part -match '(?i);\s*q\s*=\s*([^;]+)') {
            if (-not [double]::TryParse($Matches[1].Trim(), [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$quality)) { $quality = 0 }
        }
        $accept = $quality -gt 0 -and $quality -le 1
        if ($name -eq 'gzip') { $explicit = $accept } else { $wildcard = $accept }
    }
    if ($null -ne $explicit) { return $explicit }
    return $wildcard
}

function Send-CatalogJson($Context, [string]$Body, [string]$Realm = 'core') {
    if (-not $script:CatalogHttpPayloads) { $script:CatalogHttpPayloads = @{} }
    $key = if ($Realm -eq 'sandbox') { 'sandbox' } else { 'core' }
    $payload = $script:CatalogHttpPayloads[$key]
    if (-not $payload -or $payload.source -cne $Body) {
        $bytes = [Text.Encoding]::UTF8.GetBytes($Body)
        $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes))
        $payload = @{ source = $Body; bytes = $bytes; hash = $hash; gzip = $null }
        $script:CatalogHttpPayloads[$key] = $payload
    }
    $gzip = Test-CatalogAcceptGzip $Context.Request.Headers['Accept-Encoding']
    $etag = '"' + $payload.hash + $(if ($gzip) { '-gzip' } else { '-identity' }) + '"'
    $response = $Context.Response
    $response.ContentType = 'application/json; charset=utf-8'
    $response.Headers['Cache-Control'] = 'private, max-age=0, must-revalidate'
    $response.Headers['Vary'] = 'Accept-Encoding'
    $response.Headers['ETag'] = $etag
    $validators = @($Context.Request.Headers['If-None-Match'] -split ',' | ForEach-Object { $_.Trim() })
    if ($validators -contains $etag -or $validators -contains ('W/' + $etag) -or $validators -contains '*') {
        $response.StatusCode = 304; $response.ContentLength64 = 0
        return
    }
    $response.StatusCode = 200
    $bytes = $payload.bytes
    if ($gzip) {
        if ($null -eq $payload.gzip) {
            $memory = [IO.MemoryStream]::new()
            $compressor = [IO.Compression.GZipStream]::new($memory, [IO.Compression.CompressionLevel]::Fastest, $true)
            try { $compressor.Write($bytes, 0, $bytes.Length) } finally { $compressor.Dispose() }
            $payload.gzip = $memory.ToArray(); $memory.Dispose()
        }
        $bytes = $payload.gzip; $response.Headers['Content-Encoding'] = 'gzip'
    }
    $response.ContentLength64 = $bytes.Length
    if ($Context.Request.HttpMethod -ne 'HEAD') { $response.OutputStream.Write($bytes, 0, $bytes.Length) }
}
