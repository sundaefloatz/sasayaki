# Catalog invalidation is driven by metadata signatures and filesystem notifications.
# A shared one-minute generation covers unavailable/dropped watcher events on network mounts.
function Test-CatalogCreatorName([string]$Name, [switch]$IncludeDLsite) {
    if (-not $Name -or $Name.StartsWith('_') -or $Name.StartsWith('.')) { return $false }
    if ($Name -in @('Sasayaki','the owner 2','covers','models','fonts')) { return $false }
    if (-not $IncludeDLsite -and $Name -eq 'DLsite') { return $false }
    return $true
}

# --- container ("scratch") folder resolution (LIB-6) -------------------------------------------
# Mirrors paths.resolve_creator() / suggest_containers() so the dashboard and the Python catalog
# agree on the DISPLAYED creator for works inside a collection folder. Only the displayed creator
# changes: ids, derived keys (Get-DerivedKey -> creator folder = container) and subs stay keyed to
# the real folder path, so nothing is renamed, moved or re-ingested.

function Get-ContainerList {
    # Configured collection folder names from _data/settings.json (`containers` array). Empty until
    # Add entries in Settings (seeded empty).
    $p = Join-Path (Get-AppDataRoot) 'settings.json'
    if (-not (Test-Path -LiteralPath $p)) { return @() }
    try {
        $o = Get-Content -LiteralPath $p -Raw | ConvertFrom-Json
        if ($o -and $o.PSObject.Properties['containers'] -and $o.containers -is [array]) {
            return @($o.containers | ForEach-Object { "$_".Trim() } | Where-Object { $_ })
        }
    } catch {}
    return @()
}

function Test-CreatorNameMention([string]$Filename, [string]$Name) {
    # Mirror paths._container_mentions: the name must appear as a delimited token (case-insensitive;
    # CJK/kana, letters and digits are name characters, so a boundary is any non-name char).
    if ([string]::IsNullOrWhiteSpace($Name) -or [string]::IsNullOrWhiteSpace($Filename)) { return $false }
    $fn = $Filename.ToLowerInvariant(); $nm = $Name.ToLowerInvariant()
    $i = $fn.IndexOf($nm)
    while ($i -ge 0) {
        $before = if ($i -gt 0) { [char]$fn[$i-1] } else { [char]' ' }
        $after = if ($i + $nm.Length -lt $fn.Length) { [char]$fn[$i + $nm.Length] } else { [char]' ' }
        $bIsName = [char]::IsLetterOrDigit($before) -or $before -eq '_' -or $before -eq '-'
        $aIsName = [char]::IsLetterOrDigit($after) -or $after -eq '_' -or $after -eq '-'
        if (-not $bIsName -and -not $aIsName) { return $true }
        $i = $fn.IndexOf($nm, $i + 1)
    }
    return $false
}

function Get-CreatorFromFilename([string]$Name) {
    # Mirror paths._parse_container_filename: 【名前】/[名前]/〔名前〕 bracket, then a CV:/CV:/CV.
    # credit, then a date-prefixed name token (CJK/kana whole token, else leading Capitalized ASCII
    # words). $null when nothing names a real creator.
    if ([string]::IsNullOrWhiteSpace($Name)) { return $null }
    $m = [regex]::Match($Name, '[【\[〔]([^】\]〕]+)[】\]〕]')
    if ($m.Success) { return $m.Groups[1].Value.Trim() }
    $m = [regex]::Match($Name, '(?i)\bCV\s*[:：.・]\s*([0-9A-Za-z぀-ヿ㐀-鿿]+)')
    if ($m.Success) { return $m.Groups[1].Value.Trim() }
    $rest = ([regex]::Replace($Name, '^\s*(?:\d{2,4}[-./]){2}\d{2,4}\s*', '')).Trim()
    if (-not $rest) { return $null }
    $words = @($rest -split '\s+' | Where-Object { $_ })
    if ($words[0] -match '[぀-ヿ㐀-鿿]') { return $words[0] }
    $tokens = @()
    foreach ($w in $words) {
        if ($w -cmatch '^[A-Z][a-z]+$') { $tokens += $w } else { break }
    }
    if ($tokens.Count) { return ($tokens -join ' ') }
    return $null
}

function Resolve-WorkCreator {
    # The DISPLAYED creator for one ROOT-relative work id (either separator). Returns an object with
    # `creator` and `creatorSrc` (which rule fired: top | folder | filename | tags | unsorted).
    param(
        [Parameter(Mandatory = $true)][string]$Id,
        [string[]]$Containers = @(),
        $Meta = $null
    )
    $parts = @(("$Id" -replace '\\', '/') -split '/' | Where-Object { $_ })
    if ($parts.Count -eq 0) { return [pscustomobject]@{ creator = 'Unsorted'; creatorSrc = 'unsorted' } }
    $top = $parts[0]
    $isContainer = $false
    foreach ($c in $Containers) {
        if ([string]::Equals("$c", $top, [StringComparison]::OrdinalIgnoreCase)) { $isContainer = $true; break }
    }
    if (-not $isContainer) { return [pscustomobject]@{ creator = $top; creatorSrc = 'top' } }
    $name = [IO.Path]::GetFileNameWithoutExtension($parts[-1])
    # (a)+(b): the folder that directly holds the audio is the file's immediate parent (every folder
    # between the container and that parent only holds folders); it counts when the filename
    # corroborates its name.
    if ($parts.Count -ge 3 -and (Test-CreatorNameMention -Filename $name -Name $parts[-2])) {
        return [pscustomobject]@{ creator = $parts[-2]; creatorSrc = 'folder' }
    }
    # (c): audio directly in the container, or an unconfirmed folder -> parse the filename.
    $parsed = Get-CreatorFromFilename -Name $name
    if ($parsed) { return [pscustomobject]@{ creator = $parsed; creatorSrc = 'filename' } }
    if ($Meta) {
        $tag = $null
        if ($Meta.PSObject.Properties['artist'] -and "$($Meta.artist)".Trim()) { $tag = "$($Meta.artist)".Trim() }
        elseif ($Meta.PSObject.Properties['albumArtist'] -and "$($Meta.albumArtist)".Trim()) { $tag = "$($Meta.albumArtist)".Trim() }
        if ($tag) { return [pscustomobject]@{ creator = $tag; creatorSrc = 'tags' } }
    }
    return [pscustomobject]@{ creator = "Unsorted ($top)"; creatorSrc = 'unsorted' }
}

function Test-ContainerMedia([string]$Path, [int]$Depth = 0) {
    # Any media file in this subtree (mirror of paths._holds_container_media).
    if ($Depth -gt 8) { return $false }
    foreach ($entry in (Get-ChildItem -LiteralPath $Path -Force -ErrorAction SilentlyContinue)) {
        if ($entry.Name.StartsWith('.')) { continue }
        if (-not $entry.PSIsContainer -and $script:ContainerMediaExt -contains $entry.Extension.ToLowerInvariant()) { return $true }
        if ($entry.PSIsContainer -and (Test-ContainerMedia -Path $entry.FullName -Depth ($Depth + 1))) { return $true }
    }
    return $false
}

function Get-ContainerSuggestions {
    # Mirror paths.suggest_containers: top-level folders that LOOK like collections but are NOT
    # configured containers (no media directly inside AND >= 5 direct subfolders each holding media
    # somewhere below). Advisory only -- the settings page shows these, it never applies them silently.
    if (-not $script:ContainerMediaExt) { $script:ContainerMediaExt = @('.m4a','.mp3','.wav','.flac','.opus','.ogg','.mp4','.mkv','.webm','.aac','.wma','.mov','.avi','.m4v','.ts') }
    $configured = @{}; foreach ($c in (Get-ContainerList)) { $configured[$c.ToLowerInvariant()] = $true }
    $out = @()
    foreach ($top in (Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue)) {
        if (-not (Test-CatalogCreatorName $top.Name)) { continue }
        if ($configured.ContainsKey($top.Name.ToLowerInvariant())) { continue }
        $direct = $false; $subdirs = @()
        foreach ($item in (Get-ChildItem -LiteralPath $top.FullName -Force -ErrorAction SilentlyContinue)) {
            if ($item.Name.StartsWith('.')) { continue }
            if ($item.PSIsContainer) { $subdirs += $item.Name }
            elseif ($script:ContainerMediaExt -contains $item.Extension.ToLowerInvariant()) { $direct = $true }
        }
        if ($direct -or $subdirs.Count -lt 5) { continue }
        $holders = 0
        foreach ($sd in $subdirs) {
            if (Test-ContainerMedia -Path (Join-Path $top.FullName $sd)) { $holders++ }
        }
        if ($holders -ge 5) { $out += $top.Name }
    }
    return @($out | Sort-Object)
}

function Get-CatalogFileSignature([string]$Path) {
    # PowerShell on Linux treats the stats cache (.durations.json) as hidden.
    $file = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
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
        (Join-Path $wiki 'audio_index.json'), (Join-Path $wiki '.durations.json'),
        (Join-Path $wiki 'title_translations.json'),
        (Join-Path $wiki 'tags.json'), (Join-Path $wiki 'DLsite/_products.json'),
        (Join-Path $data 'library_state.json'), (Join-Path $data 'title_overrides.json'),
        (Join-Path $data 'settings.json'))) {   # settings.json: the LIB-6 container list changes the displayed creator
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
