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
    [IO.File]::WriteAllText((Join-Path $Root '_cien_staging/not-library.m4a'), 'staging audio')
    $index = @{
        'Creator\nested\track.m4a' = @{ creator='Creator'; durationSec=60; tags=@(); _sig='13:1' }
        'Creator\removed.m4a' = @{ creator='Creator'; durationSec=50; tags=@(); _sig='13:1' }
    }
    $index | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $testWiki 'audio_index.json')
    $started = [Environment]::TickCount64
    $json = Get-Library
    $rows = @($json | ConvertFrom-Json)
    Assert ($rows.Count -eq 2) 'expected exactly one indexed work and one pending work (no ghost or duplicate)'
    Assert (@($rows | Where-Object { $_.id -like '*removed*' }).Count -eq 0) 'removed indexed work remained visible'
    Assert (@($rows | Where-Object { $_.pending }).Count -eq 1) 'pending inventory duplicated a backslash-keyed indexed work'
    Assert (@($rows | Where-Object { $_.creator -eq '_cien_staging' }).Count -eq 0) 'staging was scanned as a creator'
    Assert ($script:LibAt -ge $started) 'cache stamp did not reflect completed work'
    Assert ((Get-Library) -ceq $json) 'warm catalog changed without an input change'
    'Catalog library fixture tests passed'
} finally {
    $resolved=[IO.Path]::GetFullPath($fixture); $tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if ($resolved.StartsWith($tempRoot) -and (Split-Path $resolved -Leaf) -like 'sasayaki-lib-test-*') { Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue }
}
