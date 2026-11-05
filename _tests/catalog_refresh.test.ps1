param([string]$Python = 'python')
$ErrorActionPreference = 'Stop'
$app = Split-Path $PSScriptRoot -Parent
. (Join-Path $app 'catalog_cache.ps1')
$tokens=$null; $parseErrors=$null
$ast = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $app 'Show-SubtitlerLog.ps1'),[ref]$tokens,[ref]$parseErrors)
if ($parseErrors.Count) { throw 'Server source has parse errors' }
foreach ($name in @('Get-Library','Get-DerivedKey','Get-SandboxLibrary','Split-WorkId','Test-DLsiteAudioId','Resolve-AudioPath')) {
    $definition = $ast.Find({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $true)
    Invoke-Expression $definition.Extent.Text
}
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-refresh-test-' + [guid]::NewGuid().ToString('N'))
$Root = Join-Path $fixture 'media'; $testData = Join-Path $fixture 'data'; $testWiki = Join-Path $fixture 'wiki'
$script:WatchRevision = 10L; $script:Bucket = 100L; $script:SnapshotLaunches=0; $script:State=@{}
function Get-AppDataRoot { $testData }
function Get-AppWikiRoot { $testWiki }
function Get-AppPython { $script:SnapshotLaunches++; return $Python }
function Get-LibState { $script:State }
function Get-TitleOverrides { @{} }
function Get-NormalizedWorkId([string]$Id) { $Id.Replace('\','/') }
function Get-CatalogRevision { $script:WatchRevision }
function Get-CatalogRefreshBucket { $script:Bucket }
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
function Write-Fixture([string]$Relative, [string]$Text='synthetic') {
    $path = Join-Path $Root $Relative
    [void][IO.Directory]::CreateDirectory((Split-Path $path -Parent)); [IO.File]::WriteAllText($path,$Text)
    return $path
}
function Rows { return @((Get-Library) | ConvertFrom-Json) }
$script:VidExt = @('.mp4','.mkv','.webm')
try {
    foreach ($directory in @($Root,$testData,$testWiki)) { [void][IO.Directory]::CreateDirectory($directory) }
    foreach ($id in @('Creator/indexed.m4a','Creator/pending.mp3',
        'DLsite/Audio/Circle/Product1/mp3/01.mp3','DLsite/Audio/Circle/Product1/wav/01.wav',
        'DLsite/Audio/Circle/Product2/mp3/01.mp3','DLsite/Audio/Circle/Product2/wav/01.wav',
        'DLsite/Audio/Circle/Product2/no-sfx/mp3/01.mp3',
        'DLsite/Audio/Circle/Product2/CD1/01.mp3','DLsite/Audio/Circle/Product2/CD2/01.mp3',
        'DLsite/Audio/Circle/Hidden/mp3/01.mp3','DLsite/Audio/Circle/Trash/mp3/01.mp3',
        'DLsite/Video/Excluded/clip.mp4','_staging/no.mp3','the owner 2/no.mp3')) { $null=Write-Fixture $id }
    $index = @{
        'Creator\indexed.m4a' = @{creator='Creator';durationSec=60;tags=@();_sig='9:1'}
        'DLsite/Audio/Circle/Product1/wav/01.wav' = @{creator='DLsite';durationSec=99;tags=@('retained');_sig='9:1'}
    }
    $index | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $testWiki 'audio_index.json')
    $script:State = @{
        'DLsite/Audio/Circle/Hidden/mp3/01.mp3' = @{s='hidden'}
        'DLsite/Audio/Circle/Trash/mp3/01.mp3' = @{s='trashed'}
    }
    $tokenBefore = Get-LibraryRevisionToken 'core'
    $rows = Rows
    Assert ($null -ne $script:CatalogSnapshot) 'synthetic Python inventory did not run'
    Assert ($rows.Count -eq 8) 'pending/indexed inventory, exclusions or twin dedupe changed expected work count'
    $product1 = @($rows | Where-Object { $_.id -like '*Product1*' })
    Assert ($product1.Count -eq 1 -and $product1[0].id -like '*.wav' -and $product1[0].dur -eq 99) 'pending format twin replaced analyzed metadata'
    $product2 = @($rows | Where-Object { $_.id -eq 'DLsite/Audio/Circle/Product2/mp3/01.mp3' })
    Assert ($product2.Count -eq 1 -and $product2[0].pending -and $product2[0].platform -eq 'dlsite') 'new DLsite format twins must have one pending playable representative'
    Assert ($product2[0].creator -eq 'DLsite' -and $product2[0].grpkind -eq 'album' -and $product2[0].grptitle -eq 'Product2') 'pending DLsite creator/group metadata is incorrect'
    Assert (@($rows | Where-Object { $_.id -like '*no-sfx*' }).Count -eq 1) 'a distinct product variant was collapsed'
    Assert (@($rows | Where-Object { $_.id -match '/CD[12]/01.mp3$' }).Count -eq 2) 'distinct numbered discs were collapsed as format twins'
    Assert (@($rows | Where-Object { $_.id -like '*Hidden*' -and $_.hidden }).Count -eq 1) 'hide overlay did not apply to pending DLsite work'
    Assert (@($rows | Where-Object { $_.id -like '*Trash*' -or $_.id -like '*Excluded*' -or $_.id -like '*_staging*' }).Count -eq 0) 'trash/source exclusion was bypassed'
    Assert ((Get-LibraryRevisionToken 'core') -eq $tokenBefore) 'catalog build changed its own public revision'
    $launches=$script:SnapshotLaunches; $snapshot=$script:CatalogSnapshot; $null=Rows
    Assert ($script:SnapshotLaunches -eq $launches -and [object]::ReferenceEquals($snapshot,$script:CatalogSnapshot)) 'same generation did not coalesce inventory work'

    $old=Write-Fixture 'Creator/nested/old-timestamp.mp3'; [IO.File]::SetLastWriteTimeUtc($old,[DateTime]::new(2000,1,1))
    $script:WatchRevision++
    Assert ((Get-LibraryRevisionToken 'core') -ne $tokenBefore) 'watcher did not change opaque revision'
    $rows=Rows
    Assert (@($rows | Where-Object { $_.id -eq 'Creator/nested/old-timestamp.mp3' -and $_.pending }).Count -eq 1) 'old-timestamp import did not appear after generation change'
    $null=Write-Fixture 'Creator/no-watch.mp3'; $rows=Rows
    Assert (@($rows | Where-Object id -eq 'Creator/no-watch.mp3').Count -eq 0) 'fixture did not warm the cache before no-watch test'
    $script:Bucket++; $rows=Rows
    Assert (@($rows | Where-Object id -eq 'Creator/no-watch.mp3').Count -eq 1) 'safety bucket failed to invalidate nested inventory'
    $launches=$script:SnapshotLaunches; $null=Rows
    Assert ($script:SnapshotLaunches -eq $launches) 'second client rebuilt the same safety generation'

    $null=Write-Fixture 'Creator/manual.mp3'; Reset-LibraryCatalog 'core'; $rows=Rows
    Assert (@($rows | Where-Object id -eq 'Creator/manual.mp3').Count -eq 1) 'manual refresh failed without a watcher or epoch change'
    $renamed=Join-Path $Root 'Creator/renamed.mp3'
    [IO.File]::Move((Join-Path $Root 'Creator/manual.mp3'),$renamed)
    [IO.File]::Delete((Join-Path $Root 'Creator/pending.mp3'))
    Reset-LibraryCatalog 'core'; $rows=Rows
    Assert (@($rows | Where-Object id -eq 'Creator/renamed.mp3').Count -eq 1) 'rename target was not discovered'
    Assert (@($rows | Where-Object { $_.id -in @('Creator/manual.mp3','Creator/pending.mp3') }).Count -eq 0) 'renamed/deleted pending media survived manual refresh'

    # A read failure must not replace the last verified catalog with an empty one.
    $lastGood=Get-Library; $offline=Join-Path $fixture 'media-offline'
    $checkedRoot=[IO.Path]::GetFullPath($Root); $checkedOffline=[IO.Path]::GetFullPath($offline); $checkedFixture=[IO.Path]::GetFullPath($fixture)+[IO.Path]::DirectorySeparatorChar
    Assert ($checkedRoot.StartsWith($checkedFixture) -and $checkedOffline.StartsWith($checkedFixture)) 'fixture move escaped its owned directory'
    [IO.Directory]::Move($checkedRoot,$checkedOffline)
    Reset-LibraryCatalog 'core'; $failed=$false
    try { $null=Get-Library } catch { $failed=$_.Exception.Message -eq 'Library inventory unavailable' }
    Assert $failed 'unavailable root was incorrectly reported as a successful fresh response'
    Assert ($script:LibCache -ceq $lastGood) 'unavailable root erased the last good internal cache'
    Assert ($script:LibAt -eq 0) 'failed refresh incorrectly advanced cache freshness'
    [IO.Directory]::Move($checkedOffline,$checkedRoot)
    $null=Rows; Assert ($script:LibAt -gt 0) 'same-generation recovery did not retry the failed inventory'

    # Revision is metadata only: forbid inventory helper execution while reading it.
    $launches=$script:SnapshotLaunches; $core=Get-LibraryRevisionToken 'core'; $sandbox=Get-LibraryRevisionToken 'sandbox'
    Assert ($core -match '^[a-f0-9]{64}$' -and $sandbox -match '^[a-f0-9]{64}$' -and $core -ne $sandbox) 'public revisions are not opaque realm-specific hashes'
    Assert ($script:SnapshotLaunches -eq $launches) 'revision endpoint scanned media'
    Reset-LibraryCatalog 'core'; Assert ((Get-LibraryRevisionToken 'core') -eq $core) 'manual cache invalidation changed public revision and would provoke a loop'
    [IO.File]::WriteAllText((Join-Path $testData 'sandbox_tags.json'),'{}')
    Assert ((Get-LibraryRevisionToken 'sandbox') -ne $sandbox) 'sandbox metadata did not invalidate its revision'

    $channel=Join-Path $testData 'yt_ingest/Fixture Channel';[void][IO.Directory]::CreateDirectory($channel)
    [IO.File]::WriteAllText((Join-Path $channel 'one.mp3'),'synthetic')
    $sandboxRows=@((Get-SandboxLibrary)|ConvertFrom-Json)
    Assert ($sandboxRows.Count -eq 1 -and $sandboxRows[0].platform -eq 'youtube') 'sandbox baseline inventory failed'
    [IO.File]::WriteAllText((Join-Path $channel 'two.mp3'),'synthetic');$script:Bucket++
    $sandboxRows=@((Get-SandboxLibrary)|ConvertFrom-Json)
    Assert ($sandboxRows.Count -eq 2) 'sandbox safety epoch failed to discover new media'
    [IO.File]::WriteAllText((Join-Path $channel 'three.mp3'),'synthetic');Reset-LibraryCatalog 'sandbox'
    Assert (@((Get-SandboxLibrary)|ConvertFrom-Json).Count -eq 3) 'sandbox manual refresh failed within a generation'

    # Execute only the actual safe revision route body against a synthetic context.
    $route=$ast.Find({param($node) $node -is [System.Management.Automation.Language.IfStatementAst] -and @($node.Clauses | Where-Object { $_.Item1.Extent.Text -eq "`$path -eq '/library/revision'" }).Count -gt 0},$true)
    $clause=@($route.Clauses | Where-Object { $_.Item1.Extent.Text -eq "`$path -eq '/library/revision'" })[0]
    Assert ($null -ne $clause) 'revision route is missing'
    $ctx=[pscustomobject]@{Request=[pscustomobject]@{QueryString=@{realm='sandbox'}}};$res=[pscustomobject]@{ContentType='';Headers=@{}}
    Invoke-Expression ($clause.Item2.Extent.Text.Trim().Substring(1).TrimEnd().TrimEnd('}'))
    $result=$body|ConvertFrom-Json
    Assert ($result.revision -eq (Get-LibraryRevisionToken 'sandbox') -and $res.ContentType -like 'application/json*') 'revision route contract is incorrect'
    'Catalog refresh fixture tests passed'
} finally {
    $resolved=[IO.Path]::GetFullPath($fixture);$tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if ($resolved.StartsWith($tempRoot) -and (Split-Path $resolved -Leaf) -like 'sasayaki-refresh-test-*') { Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue }
}
