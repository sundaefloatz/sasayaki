$ErrorActionPreference = 'Stop'
# The server must look for a work's sound cues and waveform where the pipeline writes them
# (paths.art): _data\derived\<creator>\<stem>\ for community works, with subfolders dropped, and the full
# path for DLsite. It used the id's full parent path, so works inside subfolders never showed cue chips,
# the cue timeline or the waveform (2026-10-10: 24 scanned works of one creator showed none). The two
# helpers are lifted out of the server script and run against a throwaway temp tree.
$server = Join-Path (Split-Path $PSScriptRoot -Parent) 'Show-SubtitlerLog.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($server, [ref]$null, [ref]$errors)
if ($errors) { throw 'Server parse failed' }
foreach ($name in @('Get-DerivedKey', 'Get-DerivedFile')) {
    $function = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }.GetNewClosure(), $false)
    if (-not $function) { throw "$name not found" }
    . ([scriptblock]::Create($function.Extent.Text))
}
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }

# ---- the key ------------------------------------------------------------------------------------
$cases = [ordered]@{
    'Creator/track.mp3'                                  = 'Creator/track'
    'Creator\track.mp3'                                  = 'Creator/track'
    'Creator/Pack 2026/Sub/track one.wav'                = 'Creator/track one'
    'Creator\Pack 2026\Sub\track one.wav'                = 'Creator/track one'
    "Creator 名前/【限定】folder/it's [live] 囁き.wav"       = "Creator 名前/it's [live] 囁き"
    'Creator/Sub/title ends in dots....mp3'              = 'Creator/title ends in dots'
    'Creator/Sub/two.dots.in.name.m4a'                   = 'Creator/two.dots.in.name'
    'DLsite/Audio/Circle/Product/SE mp3/Track01.mp3'     = 'DLsite/Audio/Circle/Product/SE mp3/Track01'
    'DLsite\Audio\Circle\Product...\WAV\Track01.wav'     = 'DLsite/Audio/Circle/Product/WAV/Track01'
}
foreach ($id in $cases.Keys) {
    $got = Get-DerivedKey $id
    Assert ($got -ceq $cases[$id]) "key for '$id' was '$got', expected '$($cases[$id])'"
}
foreach ($id in @('', '   ', 'track.mp3', 'Creator/', 'Creator/....mp3')) {
    Assert ($null -eq (Get-DerivedKey $id)) "an id with no creator or no stem produced a key: '$id'"
}
Assert ((Get-DerivedKey 'dlsite/x/y.mp3') -ceq 'dlsite/y') 'only the exact folder name DLsite keeps its full path (as paths.art does)'

# ---- the file -----------------------------------------------------------------------------------
$tmp = Join-Path ([IO.Path]::GetTempPath()) ("sasa-derived-" + [guid]::NewGuid().ToString('N'))
$script:DataRoot = Join-Path $tmp 'data'
function Get-AppDataRoot { $script:DataRoot }
function Put($rel, $text) { $p = Join-Path $script:DataRoot "derived/$rel"; [void][IO.Directory]::CreateDirectory((Split-Path $p -Parent)); [IO.File]::WriteAllText($p, $text); $p }
try {
    $a = Put 'Creator/track one/triggers.json' '{"where":"creator+stem"}'
    $b = Put 'DLsite/Audio/Circle/Product/SE mp3/Track01/peaks.json' '{"where":"dlsite full path"}'
    $c = Put 'Creator Two/Old Sub/legacy/peaks.json' '{"where":"old full-parent location"}'
    $d = Put 'Creator/top/triggers.json' '{"where":"top level"}'
    [IO.File]::WriteAllText((Join-Path $tmp 'outside.json'), '{"secret":true}')

    Assert ((Get-DerivedFile 'Creator/Pack 2026/Sub/track one.wav' 'triggers.json') -eq $a) 'a work inside subfolders did not resolve to creator + stem'
    Assert ((Get-DerivedFile 'Creator\Pack 2026\Sub\track one.wav' 'triggers.json') -eq $a) 'the backslash spelling did not resolve'
    Assert ((Get-DerivedFile 'Creator/top.mp3' 'triggers.json') -eq $d) 'a top-level work stopped resolving'
    Assert ((Get-DerivedFile 'DLsite/Audio/Circle/Product/SE mp3/Track01.mp3' 'peaks.json') -eq $b) 'a DLsite track did not keep its full path'
    Assert ((Get-DerivedFile 'Creator Two/Old Sub/legacy.mp3' 'peaks.json') -eq $c) 'a file stored at the old full-parent location was lost'
    Assert ($null -eq (Get-DerivedFile 'Creator/Pack 2026/Sub/track one.wav' 'peaks.json')) 'a missing file was reported as present'
    Assert ($null -eq (Get-DerivedFile 'Creator/Pack 2026/Sub/unknown.wav' 'triggers.json')) 'an unknown work resolved to something'
    foreach ($evil in @('../../outside.json', '..\..\x\outside.mp3', 'Creator/../../../outside.mp3', '', '   ')) {
        Assert ($null -eq (Get-DerivedFile $evil 'outside.json')) "an id that climbs out resolved: '$evil'"
        Assert ($null -eq (Get-DerivedFile $evil 'triggers.json')) "an id that climbs out resolved: '$evil'"
    }
}
finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
}

# ---- wiring: the three places use the helpers ------------------------------------------------------
$text = (Get-Content -LiteralPath $server -Raw) -replace "`r`n", "`n"
Assert ($text.Contains("Get-DerivedFile `$id 'triggers.json'")) 'the /triggers route does not use Get-DerivedFile'
Assert ($text.Contains("Get-DerivedFile `$id 'peaks.json'")) 'the /peaks route does not use Get-DerivedFile'
Assert ($text.Contains('$derivedKey = Get-DerivedKey "$($w.id)"')) 'the library cards do not use Get-DerivedKey'
Assert (-not $text.Contains("(Split-Path `$id -Parent) + '\' + `$base)))")) 'a route still builds the folder from the full parent path'

'PASS: sound cues and waveforms resolve where the pipeline writes them (creator + stem; DLsite full path), for both slash spellings and names with spaces, apostrophes, brackets, CJK and trailing dots; the old location still works; ids that climb out resolve to nothing'
