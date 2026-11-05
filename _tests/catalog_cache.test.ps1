$ErrorActionPreference = 'Stop'
$app = Split-Path $PSScriptRoot -Parent
. (Join-Path $app 'catalog_cache.ps1')
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-catalog-test-' + [guid]::NewGuid().ToString('N'))
$Root = Join-Path $fixture 'media'; $testData = Join-Path $fixture 'data'; $testWiki = Join-Path $fixture 'wiki'
function Get-AppDataRoot { $testData }
function Get-AppWikiRoot { $testWiki }
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
try {
    foreach ($directory in @((Join-Path $Root 'Creator/nested'), (Join-Path $testData 'derived'), $testWiki)) { [void][IO.Directory]::CreateDirectory($directory) }
    Assert (-not (Test-CatalogCreatorName '_cien_staging')) 'staging must not be walked'
    Assert (-not (Test-CatalogCreatorName 'the owner 2')) 'personal music must not enter the ASMR catalog'
    Assert (Test-CatalogCreatorName 'DLsite' -IncludeDLsite) 'rollup must retain DLsite totals'
    $null = Get-CatalogRevision
    for ($attempt=0; $attempt -lt 50 -and -not $script:CatalogWatch.Ready; $attempt++) { Start-Sleep -Milliseconds 50 }
    Assert $script:CatalogWatch.Ready 'watcher registration did not finish'
    $initial = Get-CatalogSignature
    Assert ((Get-CatalogSignature) -eq $initial) 'unchanged metadata should reuse serialized catalog'
    $before = Get-CatalogRevision
    [IO.File]::WriteAllText((Join-Path $testData 'progress.json'), '{}')
    Start-Sleep -Milliseconds 150
    Assert ((Get-CatalogRevision) -eq $before) 'unrelated progress writes invalidated the catalog'
    $sandbox = Join-Path $testData 'yt_ingest/Fixture Channel'
    [void][IO.Directory]::CreateDirectory($sandbox)
    [IO.File]::WriteAllText((Join-Path $sandbox 'new.mp3'), 'synthetic audition')
    for ($attempt=0; $attempt -lt 20 -and (Get-CatalogRevision) -eq $before; $attempt++) { Start-Sleep -Milliseconds 100 }
    Assert ((Get-CatalogRevision) -ne $before) 'new sandbox ingest directory was not watched'
    $index = Join-Path $testWiki 'audio_index.json'
    [IO.File]::WriteAllText($index, '{}')
    Assert ((Get-CatalogSignature) -ne $initial) 'metadata signature failed to invalidate'
    $before = Get-CatalogRevision
    $media = Join-Path $Root 'Creator/nested/old-import.m4a'
    [IO.File]::WriteAllText($media, 'fixture audio')
    [IO.File]::SetLastWriteTimeUtc($media, [DateTime]::new(2000,1,1,0,0,0,[DateTimeKind]::Utc))
    for ($attempt=0; $attempt -lt 20 -and (Get-CatalogRevision) -eq $before; $attempt++) { Start-Sleep -Milliseconds 100 }
    Assert ((Get-CatalogRevision) -ne $before) 'old-timestamp nested import did not invalidate via watcher'
    $before = Get-CatalogRevision
    Rename-Item -LiteralPath (Join-Path $Root 'Creator') -NewName '_staging'
    for ($attempt=0; $attempt -lt 20 -and (Get-CatalogRevision) -eq $before; $attempt++) { Start-Sleep -Milliseconds 100 }
    Assert ((Get-CatalogRevision) -ne $before) 'moving a creator into an excluded directory did not invalidate'
    Rename-Item -LiteralPath (Join-Path $Root '_staging') -NewName 'Creator'
    # Test cache reuse separately from the multiple notifications emitted for create + utime.
    function Get-CatalogRevision { return 42L }
    $inventory = Get-CoreMediaInventory
    Assert ($inventory.ContainsKey('Creator/nested/old-import.m4a')) 'pending inventory omitted a nested import'
    Assert ([object]::ReferenceEquals($inventory, (Get-CoreMediaInventory))) 'unchanged source should reuse the inventory'
    $profile = Join-Path $testData 'derived/triggers.json'
    [IO.File]::WriteAllText($profile, '{"profile":{"rain":10}}')
    Assert ((Get-CachedTriggerProfile $profile).rain -eq 10) 'trigger profile did not load'
    [IO.File]::WriteAllText($profile, '{"profile":{"rain":250}}')
    Assert ((Get-CachedTriggerProfile $profile).rain -eq 250) 'trigger profile cached stale values'
    Remove-Item -LiteralPath $profile
    Assert (-not (Get-CachedTriggerProfile $profile)) 'removed trigger profile remained cached'
    'Catalog cache tests passed'
} finally {
    if ($script:CatalogWatch) { $script:CatalogWatch.Dispose() }
    $resolved = [IO.Path]::GetFullPath($fixture); $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if ($resolved.StartsWith($tempRoot) -and (Split-Path $resolved -Leaf) -like 'sasayaki-catalog-test-*') { Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue }
}
