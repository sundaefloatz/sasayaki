$ErrorActionPreference = 'Stop'
# Two routes an independent review found still open on 2026-10-08, after the /audio and library-mutation
# fixes: POST /sandbox/promote moved files using an unchecked id, and POST /open handed any file under the
# library to the operating system. Both handlers are lifted out of the server script and run against a
# throwaway temp tree; nothing is ever launched (Start-Process is replaced by a recorder).
$server = Join-Path (Split-Path $PSScriptRoot -Parent) 'Show-SubtitlerLog.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($server, [ref]$null, [ref]$errors)
if ($errors) { throw 'Server parse failed' }
foreach ($name in @('Test-PathUnder', 'Invoke-SandboxPromote', 'Invoke-OpenLocal')) {
    $function = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }.GetNewClosure(), $false)
    if (-not $function) { throw "$name not found" }
    . ([scriptblock]::Create($function.Extent.Text))
}
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("sasa-promote-" + [guid]::NewGuid().ToString('N'))
$Root = Join-Path $tmp 'parent/library'
$script:DataRoot = Join-Path $tmp 'parent/data'
function Get-AppDataRoot { $script:DataRoot }
$script:Launched = [System.Collections.Generic.List[string]]::new()
function Start-Process { param($FilePath, $ArgumentList) $script:Launched.Add("$FilePath $ArgumentList".Trim()) }
function Get-VlcPath { $null }
function Resolve-AudioPath { param([string]$Id) $p = Join-Path $Root ($Id -replace '\\', '/'); if (Test-Path -LiteralPath $p -PathType Leaf) { $p } else { $null } }
function Promote($ids) { Invoke-SandboxPromote ([pscustomobject]@{ ids = @($ids) }) | ConvertFrom-Json }
function New-Fixture {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
    foreach ($dir in @("$Root/Creator", "$script:DataRoot/yt_ingest/Chan", "$script:DataRoot/yt_ingest/Other")) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    Set-Content -LiteralPath "$script:DataRoot/yt_ingest/Chan/work.mp3" -Value 'audio'
    Set-Content -LiteralPath "$script:DataRoot/yt_ingest/Chan/work.ja.srt" -Value 'subs'
    Set-Content -LiteralPath "$script:DataRoot/yt_ingest/Chan/other.mp3" -Value 'audio'
    foreach ($state in @('settings.json', 'library_state.json', 'playlists.json')) { Set-Content -LiteralPath "$script:DataRoot/$state" -Value '{}' }
    Set-Content -LiteralPath "$script:DataRoot/yt_ingest/settings.json" -Value '{}'
    foreach ($f in @('track.mp3', 'clip.MKV', 'notes.txt', 'run.bat', 'tool.exe', 'link.lnk', 'script.py', 'page.html')) { Set-Content -LiteralPath "$Root/Creator/$f" -Value 'x' }
    $script:Launched.Clear()
}
function Assert-StateIntact($label) {
    foreach ($keep in @("$script:DataRoot/settings.json", "$script:DataRoot/library_state.json", "$script:DataRoot/playlists.json", "$script:DataRoot/yt_ingest/settings.json")) {
        Assert (Test-Path -LiteralPath $keep) "$label moved $keep"
    }
    $strays = @(Get-ChildItem -LiteralPath (Join-Path $tmp 'parent') -File -ErrorAction SilentlyContinue) + @(Get-ChildItem -LiteralPath $tmp -File -ErrorAction SilentlyContinue)
    Assert ($strays.Count -eq 0) "$label left files outside the library and data folders: $($strays.Name -join ', ')"
}

try {
    # ---- /sandbox/promote -------------------------------------------------------------------
    New-Fixture
    $bad = @('_data/yt_ingest/../settings.json', '_data\yt_ingest\..\settings.json', '_data/yt_ingest/./settings.json',
             '_data/yt_ingest/.. /settings.json', '_data/yt_ingest/.. ./settings.json', '_data/yt_ingest/ /settings.json',
             '_data/yt_ingest//work.mp3', '_data/yt_ingest/Chan/../../settings.json', '_data/yt_ingest/Chan/work.mp3/..',
             '_data/../x_ingest/Chan/work.mp3', '_data/._ingest/../settings.json', '/_data/yt_ingest/Chan/work.mp3')
    if ($IsWindows) { $bad += @('_data/yt_ingest/C:/work.mp3', '_data/yt_ingest/Chan/work.mp3:stream') }
    foreach ($id in $bad) {
        $r = Promote $id
        Assert ($r.moved -eq 0 -and @($r.errors).Count -eq 1) "promote acted on '$id'"
        Assert-StateIntact "promote '$id'"
        Assert (Test-Path -LiteralPath "$script:DataRoot/yt_ingest/Chan/work.mp3") "promote '$id' moved the sandbox work"
    }
    Assert (-not (Test-Path -LiteralPath "$Root/Chan")) 'a refused promote created the destination folder'
    # an ordinary sandbox work still moves, with its siblings and nothing else
    $r = Promote '_data/yt_ingest/Chan/work.mp3'
    Assert ($r.ok -and $r.moved -eq 1 -and @($r.errors).Count -eq 0) 'promote of a real sandbox work failed'
    Assert ((Test-Path -LiteralPath "$Root/Chan/work.mp3") -and (Test-Path -LiteralPath "$Root/Chan/work.ja.srt")) 'promote did not move the work and its subtitle'
    Assert (Test-Path -LiteralPath "$script:DataRoot/yt_ingest/Chan/other.mp3") 'promote moved a different work'
    Assert-StateIntact 'promote of a real work'
    $r = Promote '_data\yt_ingest\Chan\other.mp3'
    Assert ($r.moved -eq 1 -and (Test-Path -LiteralPath "$Root/Chan/other.mp3")) 'promote refused the backslash spelling of a real id'

    # ---- Test-PathUnder ------------------------------------------------------------------------
    Assert (Test-PathUnder "$Root/Creator/x" $Root) 'a child was not under its base'
    Assert (-not (Test-PathUnder $Root $Root)) 'the base counted as under itself'
    Assert (-not (Test-PathUnder "$Root/../data/settings.json" $Root)) 'a climb out was accepted'
    Assert (-not (Test-PathUnder "$Root-sibling/x" $Root)) 'a sibling that starts with the base name was accepted'

    # ---- /open -----------------------------------------------------------------------------------
    New-Fixture
    foreach ($id in @('Creator/notes.txt', 'Creator/run.bat', 'Creator/tool.exe', 'Creator/link.lnk', 'Creator/script.py', 'Creator/page.html')) {
        foreach ($player in @('default', 'vlc')) {
            $r = Invoke-OpenLocal ([pscustomobject]@{ id = $id; player = $player }) | ConvertFrom-Json
            Assert (-not $r.ok) "open accepted '$id' ($player)"
        }
    }
    Assert ($script:Launched.Count -eq 0) "a non-media file was handed to the operating system: $($script:Launched -join '; ')"
    $r = Invoke-OpenLocal ([pscustomobject]@{ id = 'Creator/track.mp3'; player = 'default' }) | ConvertFrom-Json
    Assert ($r.ok -and $script:Launched.Count -eq 1 -and $script:Launched[0] -like '*track.mp3') 'open refused a real track'
    $r = Invoke-OpenLocal ([pscustomobject]@{ id = 'Creator/clip.MKV'; player = 'default' }) | ConvertFrom-Json
    Assert ($r.ok -and $script:Launched.Count -eq 2) 'open refused a video with an upper-case extension'
}
finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
}
Write-Output 'PASS: /sandbox/promote refuses every id whose segments are not plain names and cannot move files out of the data folder, while real sandbox works still move with their siblings; /open launches media files only'
