$ErrorActionPreference = 'Stop'
$app = Split-Path $PSScriptRoot -Parent
. (Join-Path $app 'artwork.ps1')
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-art-test-' + [guid]::NewGuid().ToString('N'))
$Root = Join-Path $fixture 'media'
$testData = Join-Path $fixture 'data-override'
$testWiki = Join-Path $fixture 'wiki'
function Get-AppDataRoot { $testData }
function Get-AppWikiRoot { $testWiki }
function Start-ArtworkWorker { $script:WorkerStarts++ }
function Resolve-AudioPath([string]$Id) { Join-Path $Root $Id.Replace('\','/') }
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
try {
    [void][IO.Directory]::CreateDirectory((Join-Path $Root 'Creator'))
    [void][IO.Directory]::CreateDirectory((Join-Path $testWiki 'thumbs'))
    $audio = Join-Path $Root 'Creator/track.m4a'
    [IO.File]::WriteAllText($audio, 'synthetic input')
    $id = 'Creator/track.m4a'; $key = Get-ArtworkKey $id
    Assert ($key -eq (Get-ArtworkKey 'Creator\track.m4a')) 'separator variants must deduplicate'
    Assert (-not (Get-ArtworkKey '../escape.m4a')) 'parent traversal must be refused'
    $null = Get-CachedWorkThumb $id
    Assert ($script:ArtworkReply.status -eq 'queued') 'first request should enqueue and return fallback'
    $queue = Join-Path $testData "artwork/queue/$key.json"
    Assert (Test-Path -LiteralPath $queue) 'queue record missing'
    $request = Get-Content -LiteralPath $queue -Raw | ConvertFrom-Json
    $null = Get-CachedWorkThumb 'Creator\track.m4a'
    Assert ([IO.Directory]::GetFiles((Split-Path $queue), '*.json').Count -eq 1) 'duplicate request created another job'
    Remove-Item -LiteralPath $queue
    $statePath = Join-Path $testData "artwork/status/$key.json"
    [void][IO.Directory]::CreateDirectory((Split-Path $statePath))
    @{ signature=$request.signature; status='failed'; retryAt=([DateTimeOffset]::UtcNow.ToUnixTimeSeconds()+300) } | ConvertTo-Json | Set-Content -LiteralPath $statePath
    $null = Get-CachedWorkThumb $id
    Assert ($script:ArtworkReply.status -eq 'failed') 'transient failures need an expiring status'
    Assert (-not (Test-Path -LiteralPath $queue)) 'fresh failure retried too early'
    [IO.File]::AppendAllText($audio, 'changed source')
    $null = Get-CachedWorkThumb $id
    Assert (Test-Path -LiteralPath $queue) 'source signature change must bypass negative cooldown'
    $legacyId = 'Creator\track.m4a'
    $legacyKey = [BitConverter]::ToString([Security.Cryptography.SHA1]::HashData([Text.Encoding]::UTF8.GetBytes($legacyId))).Replace('-', '').Substring(0,16)
    $legacyPath = Join-Path $testWiki "thumbs/$legacyKey.jpg"
    [IO.File]::WriteAllBytes($legacyPath, [byte[]]@(255,216,1,2,255,217))
    $found = Get-CachedWorkThumb $id
    Assert ($found -eq $legacyPath) 'good legacy thumbnail was lost during canonicalization'
    Assert ($script:ArtworkReply.status -eq 'ready') 'cached artwork must remain immediately available'

    # "<work>_cover.jpg" beside "<work>.wav" (FANBOX-style packs) is the work's own image
    [void][IO.Directory]::CreateDirectory((Join-Path $Root 'Creator/Pack 2026'))
    $packAudio = Join-Path $Root "Creator/Pack 2026/2607 耳舐め [live] it's.wav"
    [IO.File]::WriteAllText($packAudio, 'synthetic input')
    $packCover = Join-Path $Root "Creator/Pack 2026/2607 耳舐め [live] it's_cover.jpg"
    [IO.File]::WriteAllBytes($packCover, [byte[]]@(255,216,1,2,255,217))
    $script:WorkerStarts = 0
    $found = Get-CachedWorkThumb "Creator/Pack 2026/2607 耳舐め [live] it's.wav"
    Assert ($found -and ([IO.Path]::GetFullPath($found) -eq [IO.Path]::GetFullPath($packCover))) 'a cover named <work>_cover.jpg was not used'
    Assert ($script:ArtworkReply.status -eq 'ready' -and $script:WorkerStarts -eq 0) 'a local cover must be served at once, with no worker'
    [IO.File]::WriteAllText((Join-Path $Root 'Creator/Pack 2026/another work.wav'), 'synthetic input')
    $other = Get-CachedWorkThumb 'Creator/Pack 2026/another work.wav'
    Assert (-not $other -or ([IO.Path]::GetFullPath($other) -ne [IO.Path]::GetFullPath($packCover))) 'another work in the folder borrowed the cover'
    'Artwork queue tests passed'
} finally {
    $resolved = [IO.Path]::GetFullPath($fixture)
    $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if ($resolved.StartsWith($tempRoot) -and (Split-Path $resolved -Leaf) -like 'sasayaki-art-test-*') {
        Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue
    }
}
