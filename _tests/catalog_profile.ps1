param([string]$Root='/media',[string]$Data='/data',[string]$Wiki='/wiki',[string]$CompareUrl='')
$ErrorActionPreference='Stop'
$app=Split-Path $PSScriptRoot -Parent
. (Join-Path $app 'catalog_cache.ps1')
function Get-AppDataRoot { $Data }
function Get-AppWikiRoot { $Wiki }
. (Join-Path $app 'background_jobs.ps1')
$tokens=$null;$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $app 'Show-SubtitlerLog.ps1'),[ref]$tokens,[ref]$errors)
$script:PhaseClock=[Diagnostics.Stopwatch]::StartNew();$script:LastPhase=0
function Measure-Phase($Name) { $now=$script:PhaseClock.Elapsed.TotalSeconds; Write-Host ('{0}: {1:N3}s total={2:N3}s' -f $Name,($now-$script:LastPhase),$now);$script:LastPhase=$now }
foreach($name in @('Get-Library','Split-WorkId','Test-DLsiteAudioId','Resolve-AudioPath','Get-LibState','Get-LibStatePath','Get-TitleOverrides','Get-TitleOverridesPath','Get-NormalizedWorkId')) {
 $definition=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name},$true)
 $text=$definition.Extent.Text
 if($name -eq 'Get-Library') {
  foreach($pair in @(@('$wiki = Get-AppWikiRoot','signature'),@('$coreInventory = Get-CoreMediaInventory','metadata'),@('$works = [System.Collections.Generic.List[object]]::new()','inventory'),@('# --- DLsite lossy/lossless dedupe','indexed rows'),@('# --- live-merge NEW audio','dedupe'),@('# --- grouping: collapse','pending merge'),@('# hide/trash overlay','grouping'),@('# --- sortable date stamp','overlays'),@('# --- trigger summary','date'),@('$script:LibCache = $(if','triggers'))) {
   $text=$text.Replace($pair[0], ('Measure-Phase "'+$pair[1]+'"; '+$pair[0]))
  }
 }
 Invoke-Expression $text
}
$script:VidExt=@('.mp4','.mkv','.webm','.mov','.avi','.m4v','.ts')
$json=Get-Library
Measure-Phase 'serialize'
Write-Host ('rows='+@($json | ConvertFrom-Json).Count+' bytes='+[Text.Encoding]::UTF8.GetByteCount($json))
$warm=[Diagnostics.Stopwatch]::StartNew();$null=Get-Library
Write-Host ('warmSeconds='+$warm.Elapsed.TotalSeconds)
if ($CompareUrl) {
    $baseline = Invoke-RestMethod -Uri $CompareUrl -TimeoutSec 120
    $current = $json | ConvertFrom-Json
    $normalize = { param($rows) @($rows | Sort-Object id) | ConvertTo-Json -Depth 8 -Compress }
    $baselineJson = & $normalize $baseline; $currentJson = & $normalize $current
    if ($baselineJson -cne $currentJson) { throw 'Catalog rows differ from the baseline.' }
    Write-Host 'Exact normalized baseline rows match'
}
if ($script:CatalogWatch) { $script:CatalogWatch.Dispose() }
