#Requires -Version 7.0
param([string]$Source = (Join-Path $PSScriptRoot '../Show-SubtitlerLog.ps1'))
$ErrorActionPreference = 'Stop'
$tokens = $null; $parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Source, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'Server source failed PowerShell parsing' }
$definitions = @{}
foreach ($name in @('Get-AppDataRoot','Get-AppWikiRoot','Get-StateJson')) {
    $match = @($ast.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $true))
    if ($match.Count -ne 1) { throw "Expected one function: $name" }
    $definitions[$name] = $match[0].Extent.Text
}
$temp = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-stats-http-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($temp)
$checks = 0
function Assert-Equal($actual, $expected, [string]$label) {
    if ($actual -ne $expected) { throw "FAIL: $label" }
    $script:checks++
}
try {
    # Functions are extracted by AST; the real server and its startup code never run.
    $functionFixture=Join-Path $temp 'path-functions.ps1'
    [IO.File]::WriteAllText($functionFixture, $definitions['Get-AppDataRoot']+"`n"+$definitions['Get-AppWikiRoot'])
    . $functionFixture
    $script:Root = Join-Path $temp 'media'
    $script:Data = Join-Path $temp 'app-data'
    $script:Wiki = Join-Path $temp 'research'
    foreach ($folder in @($script:Root,$script:Data,$script:Wiki)) { [void][IO.Directory]::CreateDirectory($folder) }
    function Invoke-ShadowedRoots {
        $wiki = [pscustomobject]@{ state='idle'; feed=@() }
        $data = [pscustomobject]@{ invented='request body' }
        $root = Join-Path $temp 'wrong-library'
        [pscustomobject]@{ Wiki=(Get-AppWikiRoot); Data=(Get-AppDataRoot) }
    }
    $shadowed = Invoke-ShadowedRoots
    Assert-Equal $shadowed.Wiki ([IO.Path]::GetFullPath($script:Wiki)) 'configured Wiki ignores caller wiki object'
    Assert-Equal $shadowed.Data ([IO.Path]::GetFullPath($script:Data)) 'configured Data ignores caller data object'

    # The compatibility fallback must bind to the script root as well.
    $savedWiki=$script:Wiki; $savedData=$script:Data
    $script:Wiki=''; $script:Data=''; $script:AppWikiRoot=$null; $script:AppDataRoot=$null
    $fallback = Invoke-ShadowedRoots
    Assert-Equal $fallback.Wiki (Join-Path $script:Root '_wiki') 'fallback Wiki ignores caller Root'
    Assert-Equal $fallback.Data (Join-Path $script:Root '_data') 'fallback Data ignores caller Root'
    [void][IO.Directory]::CreateDirectory((Join-Path $temp '_data'))
    [IO.File]::WriteAllText((Join-Path $temp '_data/.layout_migrated'), 'synthetic')
    $script:AppWikiRoot=$null; $script:AppDataRoot=$null
    $migrated = Invoke-ShadowedRoots
    Assert-Equal $migrated.Wiki (Join-Path $temp '_wiki') 'migrated Wiki compatibility'
    Assert-Equal $migrated.Data (Join-Path $temp '_data') 'migrated Data compatibility'
    $script:Wiki=$savedWiki; $script:Data=$savedData

    # Exercise the actual /data.json generator with invented inputs. The sole
    # nonfixture filesystem observation (the unrelated disk-space tile) is stubbed.
    $stateSource=$definitions['Get-StateJson']
    $diskLine = '$diskFree = try { [int][math]::Round(([IO.DriveInfo]::new(''D:\'').AvailableFreeSpace) / 1GB) } catch { 0 }'
    if (-not $stateSource.Contains($diskLine)) { throw 'Disk tile fixture seam changed' }
    $stateSource=$stateSource.Replace($diskLine,'$diskFree = 0')
    $stateFixture=Join-Path $temp 'state-function.ps1'
    [IO.File]::WriteAllText($stateFixture, $stateSource)
    . $stateFixture
    function Parse-State { [pscustomobject]@{ Exists=$false; Done=$true; LastWrite=$null; BatchN=0; CurIdx=0; CurFile=''; Deduped=0; SkipExist=0; SkipNoSub=0; Failed=0; Feed=@() } }
    function Get-Eta { param($state) $null }
    function Get-CatalogSignature { 'synthetic-1' }
    function Get-LibraryRollup { [pscustomobject]@{ Name='Invented'; Total=2; Ja=1; En=0; Mp4=0 } }
    function Get-WikiState { param($roll) [pscustomobject]@{ state='idle'; feed=@(); marker='synthetic wiki state' } }
    function Get-NetThroughput { $null }
    function Get-GpuStat { $null }
    function Get-AiJobs { @() }
    $script:LogPinned=$true; $script:Log=Join-Path $temp 'absent.log'; $script:StateSig=$null
    $script:RollCache=$null; $script:RollAt=0; $script:RollSignature=''
    foreach ($cache in @('Wiki','Stats','Grades','Ens','Overall','Titles')) { Set-Variable -Scope Script -Name ($cache+'At') -Value 0 }
    foreach ($file in @('stats','grades','ensemble','eta')) {
        $value = if ($file -eq 'stats') { '{"summary":{"totalWorks":7,"totalCreators":2}}' } else { '{"marker":"synthetic-'+$file+'"}' }
        [IO.File]::WriteAllText((Join-Path $script:Wiki ($file+'.json')), $value)
    }
    $result=Get-StateJson | ConvertFrom-Json
    Assert-Equal $result.archive.summary.totalWorks 7 '/data.json archive reads configured stats'
    Assert-Equal $result.wiki.marker 'synthetic wiki state' '/data.json retains separate wiki state'
    Assert-Equal $result.grades.marker 'synthetic-grades' '/data.json grades use configured Wiki'
    Assert-Equal $result.ensemble.marker 'synthetic-ensemble' '/data.json ensemble uses configured Wiki'
    Assert-Equal $result.overall.marker 'synthetic-eta' '/data.json ETA uses configured Wiki'
    [IO.File]::WriteAllText((Join-Path $script:Wiki 'stats.json'), '{"summary":{"totalWorks":9,"totalCreators":3}}')
    $script:StatsAt=0
    $refreshed=Get-StateJson | ConvertFrom-Json
    Assert-Equal $refreshed.archive.summary.totalWorks 9 '/data.json refreshed stats remain correctly resolved'
    Write-Output "PASS: $checks synthetic stats HTTP/path checks"
} finally {
    # Only this freshly created, verified temp workspace is removed.
    $resolved=[IO.Path]::GetFullPath($temp)
    $tempPrefix=[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    if (-not $resolved.StartsWith($tempPrefix,[StringComparison]::OrdinalIgnoreCase) -or [IO.Path]::GetFileName($resolved) -notmatch '^sasayaki-stats-http-[0-9a-f]{32}$') { throw 'Unsafe fixture cleanup target' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
