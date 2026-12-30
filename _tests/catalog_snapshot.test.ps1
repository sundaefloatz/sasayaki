param([string]$Python='python')
$ErrorActionPreference='Stop'
$app=Split-Path $PSScriptRoot -Parent
function Get-AppPython { $Python }
. (Join-Path $app 'catalog_cache.ps1')
$tokens=$null;$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $app 'Show-SubtitlerLog.ps1'),[ref]$tokens,[ref]$errors)
foreach($name in @('Get-Library','Get-DerivedKey','Split-WorkId','Test-DLsiteAudioId','Resolve-AudioPath')) {
 $definition=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name},$true)
 Invoke-Expression $definition.Extent.Text
}
$fixture=Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-snapshot-test-'+[guid]::NewGuid().ToString('N'))
$Root=Join-Path $fixture 'media';$dataRoot=Join-Path $fixture 'data';$wikiRoot=Join-Path $fixture 'wiki'
function Get-AppDataRoot {$dataRoot}
function Get-AppWikiRoot {$wikiRoot}
function Get-LibState {@{ 'Creator/track.m4a' = @{s='hidden'} }}
function Get-TitleOverrides {@{ 'Creator/track.m4a' = 'My title' }}
function Get-NormalizedWorkId([string]$Id) {$Id.Replace('\','/')}
function Assert($Condition,$Message) {if(-not $Condition){throw $Message}}
function Write-Fixture($Path,$Value) {[void][IO.Directory]::CreateDirectory((Split-Path $Path -Parent));[IO.File]::WriteAllText($Path,$Value)}
function Wait-Change($Before) {
 for($i=0;$i -lt 30 -and (Get-CatalogRevision) -eq $Before;$i++){Start-Sleep -Milliseconds 50}
 Assert ((Get-CatalogRevision) -ne $Before) 'watcher missed source change'
}
$script:VidExt=@('.mp4','.mkv','.webm')
try {
 [void][IO.Directory]::CreateDirectory($wikiRoot)
 foreach($id in @('Creator/track.m4a','Creator/remove.m4a','Creator/pending.mp3','_cien_staging/no.mp3','the owner 2/no.mp3','sasayaki/no.mp3','DLsite/Audio/Circle/Product/mp3/01.mp3','DLsite/Audio/Circle/Product/wav/01.wav')){Write-Fixture (Join-Path $Root $id) 'fixture'}
 Write-Fixture (Join-Path $dataRoot 'derived/DLsite/Audio/Circle/Product/wav/01/ja.srt') 'subtitle'
 Write-Fixture (Join-Path $dataRoot 'derived/Creator/track/rseg.en.srt') 'subtitle'
 $twins=@('DLsite/Audio/Group/Set/mp3/02.mp3','DLsite/Audio/Group/Set/m4a/02.m4a')
 foreach($id in $twins){Write-Fixture (Join-Path $Root $id) 'fixture'}
 Write-Fixture (Join-Path $dataRoot 'derived/DLsite/Audio/Group/Set/m4a/02/rseg.ja.srt') 'subtitle'
 Write-Fixture (Join-Path $Root 'DLsite/Audio/Circle/Product/wav/01.ko.srt') 'subtitle'
 Write-Fixture (Join-Path $Root 'Creator/pending.zh.srt') 'subtitle'
 $profile=Join-Path $dataRoot 'derived/Creator/track/triggers.json';Write-Fixture $profile '{"profile":{"rain":12}}'
 $index=@{}
 foreach($id in @('Creator/track.m4a','Creator/remove.m4a','Creator/missing.m4a','DLsite/Audio/Circle/Product/mp3/01.mp3','DLsite/Audio/Circle/Product/wav/01.wav')) {$index[$id]=@{creator=($id -split '/')[0];durationSec=60;tags=@();_sig='7:1'}}
 foreach($id in $twins){$index[$id]=@{creator='DLsite';durationSec=60;tags=@()}}
 $product='DLsite/Audio/Group/Set'
 $siblingChips=[ordered]@{
    'Collection/mix.m4a'='en,ja'
    'Collection/mix.claude.m4a'='ja'
    "$product/draft.m4a"=''
    "$product/draft.claude.m4a"='zh'
    "$product/original.m4a"='en'
 }
 foreach($id in $siblingChips.Keys){
    Write-Fixture (Join-Path $Root $id) 'fixture'
    $index[$id]=@{creator=($id -split '/')[0];durationSec=60;tags=@()}
 }
 foreach($sub in @('Collection/mix.rseg.en.srt','Collection/mix.claude.ja.srt','Collection/orphan.rseg.ko.srt',"$product/draft.rseg.en.srt","$product/draft.claude.zh.srt","$product/original.official.en.srt")){
    Write-Fixture (Join-Path $Root $sub) 'subtitle'
 }
 Write-Fixture (Join-Path $wikiRoot 'audio_index.json') ($index|ConvertTo-Json -Depth 5)
 $rows=@((Get-Library)|ConvertFrom-Json)
 Assert ($null -ne $script:CatalogSnapshot) 'Python snapshot was not used'
 Assert ($rows.Count -eq 10) 'snapshot changed source filtering/dedupe/pending rows'
 Assert (@($rows|Where-Object id -eq 'DLsite/Audio/Circle/Product/wav/01.wav').Count -eq 1) 'dedupe failed to prefer variant with subtitles'
 $track=$rows|Where-Object id -eq 'Creator/track.m4a'
 Assert ($track.hidden -and $track.title -eq 'My title' -and $track.triggers[0].s -eq 12) 'overlays or trigger profile changed'
 function Assert-SubtitleRows($library) {
    $english=$library|Where-Object id -eq 'Creator/track.m4a'
    Assert ($english.subs -is [array] -and ($english.subs -join ',') -ceq 'en') 'tier-only English subtitle missing from row'
    $twin=$library|Where-Object id -in $twins
    Assert ($twin.id -ceq $twins[1] -and ($twin.subs -join ',') -ceq 'ja') 'format dedup discarded the tier-only subtitled twin'
    $shipped=$library|Where-Object id -eq 'DLsite/Audio/Circle/Product/wav/01.wav'
    Assert (($shipped.subs -join ',') -ceq 'ja,ko') 'derived and shipped languages were not merged'
    foreach($id in $siblingChips.Keys){
       $row=$library|Where-Object id -eq $id
       $chips=$row.subs -join ','
       Assert ($null -ne $row -and $chips -ceq $siblingChips[$id]) "Sibling chips for ${id}: expected '$($siblingChips[$id])', got '$chips'"
    }
    Assert (-not ($library|Where-Object base -eq 'orphan')) 'orphan tiered subtitle produced a library row'
    Assert (-not ($library|Where-Object { $_.pending -and $_.PSObject.Properties['subs'] })) 'pending rows must omit subtitles'
 }
 Assert-SubtitleRows $rows
 for($i=0;$i -lt 50 -and -not $script:CatalogWatch.Ready;$i++){Start-Sleep -Milliseconds 50}
 Assert $script:CatalogWatch.Ready 'watcher registration did not finish'
 $null=Get-Library
 $before=Get-CatalogRevision
 $added=Join-Path $Root 'Creator/old-added.mp3';Write-Fixture $added 'old import';[IO.File]::SetLastWriteTimeUtc($added,[DateTime]::new(2000,1,1))
 Remove-Item -LiteralPath (Join-Path $Root 'Creator/remove.m4a')
 $stamp=[IO.File]::GetLastWriteTimeUtc($profile);Write-Fixture $profile '{"profile":{"rain":24}}';[IO.File]::SetLastWriteTimeUtc($profile,$stamp)
 Wait-Change $before
 $rows=@((Get-Library)|ConvertFrom-Json)
 Assert (@($rows|Where-Object id -eq 'Creator/remove.m4a').Count -eq 0) 'deleted indexed file remained visible'
 Assert (@($rows|Where-Object {$_.id -eq 'Creator/old-added.mp3' -and $_.pending}).Count -eq 1) 'old-timestamp addition did not appear pending'
 Assert (($rows|Where-Object id -eq 'Creator/track.m4a').triggers[0].s -eq 24) 'same-size/same-mtime profile rewrite stayed stale'
 # An older installation without Python keeps the existing readable catalog path.
 function Get-AppPython {throw 'runtime unavailable fixture'}
 $script:CatalogSnapshot=$null;$script:CoreMediaInventory=$null;$script:LibCache=$null
 $fallback=@((Get-Library)|ConvertFrom-Json)
 Assert ($fallback.Count -eq $rows.Count) 'legacy fallback lost rows when helper unavailable'
 Assert-SubtitleRows $fallback
 'Catalog snapshot integration tests passed'
} finally {
 if($script:CatalogWatch){$script:CatalogWatch.Dispose()}
 $resolved=[IO.Path]::GetFullPath($fixture);$tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath())
 if($resolved.StartsWith($tempRoot) -and (Split-Path $resolved -Leaf) -like 'sasayaki-snapshot-test-*'){Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue}
}
