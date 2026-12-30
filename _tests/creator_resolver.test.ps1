$ErrorActionPreference = 'Stop'
# LIB-6 container ("scratch") folder creator resolution -- the PowerShell mirror must agree with
# paths.resolve_creator() / suggest_containers(). Invented fixture only; no real media. The shared
# resolver functions live in catalog_cache.ps1; Get-Library wires them at both creator sites. Each
# assertion fails with the resolver reverted to the old first-folder rule.
$app = Split-Path $PSScriptRoot -Parent
. (Join-Path $app 'catalog_cache.ps1')
# parse-check every touched server file (the contract's ps1 parse check).
foreach ($f in @('Show-SubtitlerLog.ps1', 'catalog_cache.ps1')) {
    $parseErrors = $null; $tokens = $null
    [void][Management.Automation.Language.Parser]::ParseFile((Join-Path $app $f), [ref]$tokens, [ref]$parseErrors)
    if ($parseErrors) { throw "$f parse failed: $($parseErrors[0].Message)" }
}
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-creator-resolver-' + [guid]::NewGuid().ToString('N'))
$Root = Join-Path $fixture 'media'; $testData = Join-Path $fixture 'data'
function Get-AppDataRoot { $testData }
function Get-AppWikiRoot { Join-Path $fixture 'wiki' }
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
try {
    $container = 'Sample Collection'
    [void][IO.Directory]::CreateDirectory((Join-Path $Root "$container/Archive A/Aki Test"))
    [void][IO.Directory]::CreateDirectory($testData)

    # container list read from settings.json
    [IO.File]::WriteAllText((Join-Path $testData 'settings.json'), '{"containers":["Sample Collection"]}')
    $containers = @(Get-ContainerList)
    Assert (($containers.Count -eq 1) -and ($containers[0] -eq $container)) 'Get-ContainerList did not read settings.json containers'

    # resolver agreement with the Python helper (same fixture: each rule + fallbacks)
    $cases = @(
        @("$container/Archive A/Aki Test/2024-01-05 Aki Test Whisper.m4a", 'Aki Test', 'folder'),
        @("$container\Archive A\例音あお\2024-02-01 例音あお 耳かき.m4a", '例音あお', 'folder'),
        @("$container/2024-03-01 【Vtuber名前】 囁き.m4a", 'Vtuber名前', 'filename'),
        @("$container/2024-01-05 CV: みどりれい 囁き.m4a", 'みどりれい', 'filename'),
        @("$container/ABCV:foo bar.m4a", 'Unsorted (Sample Collection)', 'unsorted'),
        @("$container/2024-01-05 Aki Test whisper.m4a", 'Aki Test', 'filename'),
        @("$container/Batch 12/000001.m4a", 'Unsorted (Sample Collection)', 'unsorted'),
        @('Normal Creator/2024-01-01 Normal Creator x.m4a', 'Normal Creator', 'top')
    )
    foreach ($case in $cases) {
        $got = Resolve-WorkCreator -Id $case[0] -Containers $containers
        Assert (($got.creator -ceq $case[1]) -and ($got.creatorSrc -ceq $case[2])) "Resolve-WorkCreator('$($case[0])') = $($got.creator)/$($got.creatorSrc), expected $($case[1])/$($case[2])"
    }
    # container gate: no container configured -> the old first-folder rule is unchanged
    $got = Resolve-WorkCreator -Id "$container/Archive A/Aki Test/2024-01-05 Aki Test Whisper.m4a" -Containers @()
    Assert (($got.creator -eq $container) -and ($got.creatorSrc -eq 'top')) 'empty container list did not keep the first-folder rule'
    # a folder name NOT corroborated by the filename is not trusted ('Whisper' vs 'Whisperbox')
    $got = Resolve-WorkCreator -Id "$container/Archive/Whisper/2024-01-05 Whisperbox x.m4a" -Containers $containers
    Assert (($got.creatorSrc -eq 'filename') -and ($got.creator -cne 'Whisper')) 'an unconfirmed folder name was used as creator'
    # embedded artist/album-artist tags fallback (field read if present)
    $got = Resolve-WorkCreator -Id "$container/Batch 12/000001.m4a" -Containers $containers -Meta ([pscustomobject]@{ artist = 'Tag Creator' })
    Assert (($got.creator -eq 'Tag Creator') -and ($got.creatorSrc -eq 'tags')) 'embedded artist tag did not resolve'

    # suggestions (advisory only; mirrors paths.suggest_containers)
    foreach ($i in 1..5) { $d = Join-Path $Root "CollectionZ/Sub$i"; [void][IO.Directory]::CreateDirectory($d); [IO.File]::WriteAllText((Join-Path $d 'work.m4a'), 'x') }
    $d = Join-Path $Root 'DirectMedia'; [void][IO.Directory]::CreateDirectory($d); [IO.File]::WriteAllText((Join-Path $d 'work.m4a'), 'x')
    foreach ($i in 1..2) { $d = Join-Path $Root "FewSubs/S$i"; [void][IO.Directory]::CreateDirectory($d); [IO.File]::WriteAllText((Join-Path $d 'work.m4a'), 'x') }
    $sug = @(Get-ContainerSuggestions)
    Assert (($sug.Count -eq 1) -and ($sug[0] -eq 'CollectionZ')) "suggestions were '$(($sug -join ','))', expected only CollectionZ"

    # wiring: Get-Library resolves creators through the shared resolver at BOTH creator sites.
    $serverText = (Get-Content -LiteralPath (Join-Path $app 'Show-SubtitlerLog.ps1') -Raw)
    Assert ($serverText.Contains('Resolve-WorkCreator -Id "$($p.Name)" -Containers $containers -Meta $v')) 'Get-Library indexed rows do not use Resolve-WorkCreator'
    Assert ($serverText.Contains('Resolve-WorkCreator -Id $rel -Containers $containers')) 'Get-Library pending rows do not use Resolve-WorkCreator'
    'PASS: container resolver + suggestion agree with the Python helper; Get-Library wires the shared resolver'
} finally {
    $resolved = [IO.Path]::GetFullPath($fixture); $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if ($resolved.StartsWith($tempRoot) -and (Split-Path $resolved -Leaf) -like 'sasayaki-creator-resolver-*') { Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue }
}
