$ErrorActionPreference = 'Stop'
# Invoke-LibMutation containment (docs/2026-10-02-login-design.md section 5, fix 1). The handler is
# lifted out of the server script and run against a throwaway temp tree -- never the live library.
$server = Join-Path (Split-Path $PSScriptRoot -Parent) 'Show-SubtitlerLog.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($server, [ref]$null, [ref]$errors)
if ($errors) { throw 'Server parse failed' }
$function = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Invoke-LibMutation' }, $false)
if (-not $function) { throw 'Invoke-LibMutation not found' }
. ([scriptblock]::Create($function.Extent.Text))
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("sasa-libmut-" + [guid]::NewGuid().ToString('N'))
$Root = Join-Path $tmp 'library'
$script:DataRoot = Join-Path $tmp 'data'
function Get-AppDataRoot { $script:DataRoot }
$script:State = @{}
function Get-LibState { $script:State }
function Save-LibState($value) { $script:State = $value }
function Mutate($action, $json) { Invoke-LibMutation $action ($json | ConvertFrom-Json) | ConvertFrom-Json }
function New-Fixture {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
    foreach ($dir in @("$Root/Creator", "$script:DataRoot/_trash", "$script:DataRoot/derived/Creator/track", "$tmp/PRECIOUS", "$script:DataRoot/PRECIOUS", "$Root/PRECIOUS")) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    Set-Content -LiteralPath "$Root/Creator/track.mp3" -Value 'audio'
    Set-Content -LiteralPath "$script:DataRoot/derived/Creator/track/track.ja.srt" -Value 'subs'
    foreach ($keep in @("$tmp/PRECIOUS", "$script:DataRoot/PRECIOUS", "$Root/PRECIOUS")) { Set-Content -LiteralPath "$keep/keep.txt" -Value 'keep' }
    $script:State = @{}
}
function Assert-Intact($label) {
    foreach ($keep in @("$tmp/PRECIOUS/keep.txt", "$script:DataRoot/PRECIOUS/keep.txt", "$Root/PRECIOUS/keep.txt", "$Root/Creator/track.mp3")) {
        Assert (Test-Path -LiteralPath $keep) "$label touched $keep"
    }
}

try {
    New-Fixture
    $bad = @('..\..\PRECIOUS', '../../PRECIOUS', '..\PRECIOUS', 'Creator\..\..\PRECIOUS', 'Creator/../../../PRECIOUS',
             '.\Creator\track.mp3', 'Creator/./track.mp3', 'Creator\...\track.mp3', 'Creator\.. \track.mp3',
             '   ', '\PRECIOUS', '/PRECIOUS', '\\server\share\x', 'C:\Windows\x', 'C:PRECIOUS', 'remote:youtube:abcdefghijk',
             'Creator\track.mp3:stream', '..', 'Creator\. .\track.mp3', '.. .\PRECIOUS', 'Creator/ /track.mp3')
    foreach ($action in @('hide', 'unhide', 'delete', 'restore', 'purge')) {
        foreach ($id in $bad) {
            # a well-formed remote bookmark id is state-only: hide/unhide accept it (checked below)
            if ($action -in @('hide', 'unhide') -and $id -eq 'remote:youtube:abcdefghijk') { continue }
            $r = Mutate $action (@{ ids = @($id) } | ConvertTo-Json -Compress)
            Assert ($r.done -eq 0) "$action accepted '$id'"
            Assert (@($r.errors).Count -eq 1 -and "$(@($r.errors)[0])" -like '*refused*') "$action did not report '$id' as refused"
            Assert ($script:State.Count -eq 0) "$action '$id' changed the library state"
            Assert-Intact "$action '$id'"
        }
    }
    # an empty id (alone it is 'no ids'; beside another id it reaches the loop)
    $r = Mutate 'unhide' '{"ids":["","Creator/track.mp3"]}'
    Assert ($r.done -eq 1 -and @($r.errors).Count -eq 1 -and "$(@($r.errors)[0])" -like '*refused*') 'an empty id was not refused'
    $r = Mutate 'purge' '{"ids":[""]}'
    Assert (-not $r.ok -and $r.error -eq 'no ids') 'a lone empty id was acted on'
    Assert-Intact 'empty id'
    # a poisoned state key cannot ride in through {all:true} either
    $script:State = @{ '..\..\PRECIOUS' = @{ s = 'trashed'; at = 'x' }; '../PRECIOUS' = @{ s = 'trashed'; at = 'x' } }
    $r = Mutate 'purge' '{"all":true}'
    Assert ($r.done -eq 0 -and @($r.errors).Count -eq 2) 'purge-all acted on a traversal key'
    Assert-Intact 'purge-all'
    $r = Mutate 'restore' '{"all":true}'
    Assert ($r.done -eq 0) 'restore-all acted on a traversal key'
    Assert-Intact 'restore-all'

    # remote bookmarks: hide/unhide flip state only; a malformed or traversal-shaped remote id is refused
    New-Fixture
    $r = Mutate 'hide' '{"ids":["remote:youtube:abcdefghijk"]}'
    Assert ($r.done -eq 1 -and @($r.errors).Count -eq 0) 'hide refused a remote bookmark'
    Assert ("$($script:State['remote:youtube:abcdefghijk'].s)" -eq 'hidden') 'remote bookmark was not hidden'
    Assert-Intact 'remote hide'
    $r = Mutate 'unhide' '{"ids":["remote:youtube:abcdefghijk"]}'
    Assert ($r.done -eq 1 -and $script:State.Count -eq 0) 'remote bookmark was not unhidden'
    foreach ($evil in @('remote:youtube:../../PRECIOUS', 'remote:youtube:a/b', 'remote:YouTube:x', 'remote:youtube:', 'remote::x')) {
        $r = Mutate 'hide' (@{ ids = @($evil) } | ConvertTo-Json -Compress)
        Assert ($r.done -eq 0 -and "$(@($r.errors)[0])" -like '*refused*') "hide accepted malformed remote id '$evil'"
    }
    Assert ($script:State.Count -eq 0) 'a malformed remote id changed the library state'
    Assert-Intact 'remote malformed'

    # delete / restore / purge act on media files only: a folder, the creator folder itself or a text
    # file is a plain, well-formed id and used to go to the trash (and from there be purged) like any work
    New-Fixture
    New-Item -ItemType Directory -Path "$Root/Creator/album.mp3" -Force | Out-Null
    Set-Content -LiteralPath "$Root/Creator/album.mp3/inside.txt" -Value 'keep'
    Set-Content -LiteralPath "$Root/Creator/notes.txt" -Value 'keep'
    foreach ($action in @('delete', 'restore', 'purge')) {
        foreach ($id in @('PRECIOUS', 'PRECIOUS/keep.txt', 'Creator', 'Creator/notes.txt', 'Creator/track', 'Creator/track.mp3.bak')) {
            $r = Mutate $action (@{ ids = @($id) } | ConvertTo-Json -Compress)
            Assert ($r.done -eq 0 -and "$(@($r.errors)[0])" -like '*refused*') "$action accepted non-media id '$id'"
            Assert ($script:State.Count -eq 0) "$action '$id' changed the library state"
            Assert-Intact "$action '$id'"
        }
    }
    $r = Mutate 'delete' '{"ids":["Creator/album.mp3"]}'
    Assert ($r.done -eq 0 -and "$(@($r.errors)[0])" -like '*refused*') 'delete accepted a folder named like a media file'
    Assert (Test-Path -LiteralPath "$Root/Creator/album.mp3/inside.txt") 'delete moved a folder named like a media file'
    Assert (Test-Path -LiteralPath "$Root/Creator/notes.txt") 'a non-media file was touched'
    # hide / unhide only write state, so they keep taking any well-formed id
    $r = Mutate 'hide' '{"ids":["Creator/notes.txt"]}'
    Assert ($r.done -eq 1 -and $script:State.Count -eq 1) 'hide refused a well-formed non-media id'
    # a name containing ':' is refused cleanly on every platform (off Windows it is a legal file name, but
    # PowerShell's path cmdlets cannot split it and this handler never worked for one)
    $r = Mutate 'hide' '{"ids":["Creator/Vol 1: Rain.mp3"]}'
    Assert ($r.done -eq 0 -and "$(@($r.errors)[0])" -like '*refused: not a library id*') "a name containing ':' was not refused cleanly"

    # a mixed batch: the good id is acted on, the bad one is refused
    New-Fixture
    $r = Mutate 'hide' '{"ids":["Creator\\track.mp3","..\\..\\PRECIOUS"]}'
    Assert ($r.done -eq 1 -and @($r.errors).Count -eq 1) 'mixed batch was not split into done + refused'
    Assert ("$($script:State['Creator\track.mp3'].s)" -eq 'hidden' -and $script:State.Count -eq 1) 'good id was not hidden'

    # ordinary ids still work end to end: delete -> restore -> delete -> purge
    New-Fixture
    $r = Mutate 'delete' '{"ids":["Creator/track.mp3"]}'
    Assert ($r.done -eq 1 -and @($r.errors).Count -eq 0) 'delete of a real work failed'
    Assert (-not (Test-Path -LiteralPath "$Root/Creator/track.mp3")) 'delete left the original'
    Assert (Test-Path -LiteralPath "$script:DataRoot/_trash/Creator/track.mp3") 'delete did not move into the trash'
    Assert (Test-Path -LiteralPath "$script:DataRoot/_trash/_derived/Creator/track/track.ja.srt") 'delete did not move the derived folder'
    $r = Mutate 'restore' '{"ids":["Creator/track.mp3"]}'
    Assert ($r.done -eq 1 -and (Test-Path -LiteralPath "$Root/Creator/track.mp3")) 'restore did not bring the work back'
    Assert (Test-Path -LiteralPath "$script:DataRoot/derived/Creator/track/track.ja.srt") 'restore did not bring the derived folder back'
    $r = Mutate 'delete' '{"ids":["Creator\\track.mp3"]}'
    $r = Mutate 'purge' '{"all":true}'
    Assert ($r.done -eq 1 -and @($r.errors).Count -eq 0) 'purge-all of a trashed work failed'
    Assert (-not (Test-Path -LiteralPath "$script:DataRoot/_trash/Creator/track.mp3")) 'purge left the trashed file'
    Assert ((Test-Path -LiteralPath "$tmp/PRECIOUS/keep.txt") -and (Test-Path -LiteralPath "$script:DataRoot/PRECIOUS/keep.txt")) 'purge reached outside the trash'
}
finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
}
Write-Output 'PASS: library mutations refuse empty/rooted/colon/dot-segment ids and anything resolving outside the library, trash or derived roots; delete, restore and purge take media files only, never a folder; ordinary ids still delete, restore and purge'
