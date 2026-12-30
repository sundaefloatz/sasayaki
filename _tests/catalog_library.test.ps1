$ErrorActionPreference = 'Stop'
$app = Split-Path $PSScriptRoot -Parent
. (Join-Path $app 'catalog_cache.ps1')
$tokens=$null; $parseErrors=$null
$ast = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $app 'Show-SubtitlerLog.ps1'),[ref]$tokens,[ref]$parseErrors)
foreach ($name in @('Get-Library','Get-DerivedKey','Split-WorkId','Test-DLsiteAudioId','Resolve-AudioPath')) {
    $definition = $ast.Find({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $true)
    Invoke-Expression $definition.Extent.Text
}
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-lib-test-' + [guid]::NewGuid().ToString('N'))
$Root = Join-Path $fixture 'media'; $testData = Join-Path $fixture 'data'; $testWiki = Join-Path $fixture 'wiki'
function Get-AppDataRoot { $testData }
function Get-AppWikiRoot { $testWiki }
function Get-LibState { @{} }
function Get-TitleOverrides { @{} }
function Get-NormalizedWorkId([string]$Id) { $Id.Replace('\','/') }
function Get-CatalogRevision { 1L }
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
$script:VidExt = @('.mp4','.mkv','.webm')
try {
    foreach ($directory in @((Join-Path $Root 'Creator/nested'), (Join-Path $Root '_cien_staging'), $testData, $testWiki)) { [void][IO.Directory]::CreateDirectory($directory) }
    [IO.File]::WriteAllText((Join-Path $Root 'Creator/nested/track.m4a'), 'indexed audio')
    [IO.File]::WriteAllText((Join-Path $Root 'Creator/pending.m4a'), 'pending audio')
    [IO.File]::WriteAllText((Join-Path $Root 'Creator/empty.m4a'), '')
    [IO.File]::WriteAllText((Join-Path $Root '_cien_staging/not-library.m4a'), 'staging audio')
    $index = @{
        'Creator\nested\track.m4a' = @{ creator='Creator'; durationSec=60; tags=@(); _sig='13:1' }
        'Creator\removed.m4a' = @{ creator='Creator'; durationSec=50; tags=@(); _sig='13:1' }
    }
    $index | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $testWiki 'audio_index.json')
    $started = [Environment]::TickCount64
    $json = Get-Library
    $rows = @($json | ConvertFrom-Json)
    Assert ($rows.Count -eq 3) 'expected one indexed work, one pending work and an empty file'
    Assert (@($rows | Where-Object { $_.id -like '*removed*' }).Count -eq 0) 'removed indexed work remained visible'
    Assert (@($rows | Where-Object { $_.pending }).Count -eq 2) 'pending inventory duplicated a backslash-keyed indexed work'
    $empty = $rows | Where-Object { $_.emptyFile }
    Assert ($empty.id -like '*empty.m4a' -and $empty.canPlay -eq $false) 'empty file must stay visible but unplayable'
    Assert (@($rows | Where-Object { $_.creator -eq '_cien_staging' }).Count -eq 0) 'staging was scanned as a creator'
    Assert ($script:LibAt -ge $started) 'cache stamp did not reflect completed work'
    Assert ((Get-Library) -ceq $json) 'warm catalog changed without an input change'
    $file = Get-Item -LiteralPath (Join-Path $Root 'Creator/pending.m4a')
    $stamp = ($file.LastWriteTimeUtc.Ticks - [DateTime]::UnixEpoch.Ticks) * 100
    $key = "$($file.FullName)|$($file.Length)|"
    $cachePath = Join-Path $testWiki '.durations.json'
    @{ "$key$($stamp + 43)" = 81.2 } | ConvertTo-Json | Set-Content -LiteralPath $cachePath
    $updated = Get-Library | ConvertFrom-Json
    Assert (($updated | Where-Object { $_.id -like '*pending.m4a' }).dur -eq 81.2) 'pending duration was not read from the versioned stats cache'
    Assert (($updated | Where-Object { -not $_.pending }).dur -eq 60) 'pending cache changed indexed duration'
    @{ "$key$($stamp - 1000)" = 500; "$($file.FullName)|$($file.Length)" = 700 } | ConvertTo-Json | Set-Content -LiteralPath $cachePath
    $updated = Get-Library | ConvertFrom-Json
    Assert (-not ($updated | Where-Object { $_.id -like '*pending.m4a' }).dur) 'stale and unversioned durations should be ignored'
    'Catalog library fixture tests passed'
} finally {
    $resolved=[IO.Path]::GetFullPath($fixture); $tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if ($resolved.StartsWith($tempRoot) -and (Split-Path $resolved -Leaf) -like 'sasayaki-lib-test-*') { Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue }
}
