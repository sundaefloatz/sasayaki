$ErrorActionPreference = 'Stop'
# GET /loudness?id= must mirror /peaks: the same Get-DerivedFile lookup (creator + stem; DLsite full path;
# both slash spellings), the same blank-id handling, a JSON default body with status 200 instead of a 404
# when the work has no loudness.json, and the same cache header. The two route clauses and the two
# helpers are lifted out of the server script by AST and run against a throwaway temp tree; the real
# server never starts.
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

# the `elseif ($path -eq '<route>') { ... }` body, as a scriptblock, with its outer braces removed so
# dot-sourcing RUNS the statements (a "{ ... }" text would merely return a scriptblock)
function Get-RouteClause([string]$Route) {
    $cond = "`$path -eq '$Route'"
    $if = $ast.Find({ param($node) $node -is [Management.Automation.Language.IfStatementAst] -and
        @($node.Clauses | Where-Object { $_.Item1.Extent.Text -eq $cond }).Count -eq 1 }.GetNewClosure(), $true)
    if (-not $if) { throw "route $Route not found" }
    $clause = @($if.Clauses | Where-Object { $_.Item1.Extent.Text -eq $cond })[0]
    $text = $clause.Item2.Extent.Text
    [scriptblock]::Create($text.Substring(1, $text.Length - 2))
}
$script:clauses = @{ '/loudness' = (Get-RouteClause '/loudness'); '/peaks' = (Get-RouteClause '/peaks') }

function Invoke-Route([string]$Route, $Id) {
    $path = $Route
    $ctx = [pscustomobject]@{ Request = [pscustomobject]@{ QueryString = @{ id = $Id } } }
    $res = [pscustomobject]@{ Headers = [Collections.Specialized.NameValueCollection]::new(); ContentType = ''; StatusCode = 200 }
    $body = $null
    . $script:clauses[$Route]
    [pscustomobject]@{ Body = $body; Status = $res.StatusCode; Type = $res.ContentType; Cache = $res.Headers['Cache-Control'] }
}

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("sasa-loudness-" + [guid]::NewGuid().ToString('N'))
try {
    $derived = Join-Path $tmp 'derived'
    function Get-AppDataRoot { $script:tmp }      # Get-DerivedFile resolves its root through this
    $loud = '{"i":-18.2,"tp":-1.0,"lra":6.3,"_sig":"1:2"}'
    $peaks = '{"n":1,"p":[0,0]}'
    foreach ($dir in @('Creator/track', 'DLsite/Audio/Circle/Product/SE mp3/Track01', "Creator 名前/it's [live] 囁き")) {
        $d = Join-Path $derived $dir
        [void][IO.Directory]::CreateDirectory($d)
        [IO.File]::WriteAllText((Join-Path $d 'loudness.json'), $loud)
    }
    [IO.File]::WriteAllText((Join-Path (Join-Path $derived 'Creator/track') 'peaks.json'), $peaks)
    # bait OUTSIDE derived/: a traversal that escaped would find these and answer with $bait instead of the blank default
    $bait = '{"i":-99.0,"tp":0,"lra":0,"_sig":"bait"}'
    foreach ($outside in @($tmp, (Join-Path $tmp '_secrets'), (Split-Path $tmp -Parent))) {
        New-Item -ItemType Directory -Force -Path $outside | Out-Null
        [IO.File]::WriteAllText((Join-Path $outside 'loudness.json'), $bait)
        [IO.File]::WriteAllText((Join-Path $outside 'outside.mp3.loudness.json'), $bait)
    }

    $default = '{"i":null,"tp":null,"lra":null}'
    foreach ($id in @('Creator/track.mp3', 'Creator\track.mp3', 'Creator/Pack 2026/Sub/track.mp3',
                      'DLsite/Audio/Circle/Product/SE mp3/Track01.mp3', 'DLsite\Audio\Circle\Product\SE mp3\Track01.mp3',
                      "Creator 名前/【限定】folder/it's [live] 囁き.wav")) {
        $r = Invoke-Route '/loudness' $id
        Assert ($r.Body -ceq $loud) "loudness for '$id' was '$($r.Body)'"
        Assert ($r.Status -eq 200) "loudness for '$id' did not answer 200"
        Assert ($r.Type -eq 'application/json; charset=utf-8') "loudness for '$id' is not JSON"
        Assert ($r.Cache -eq 'max-age=3600') "loudness for '$id' lost the cache header"
    }
    foreach ($id in @('Creator/nothere.mp3', 'Nobody/track.mp3', '', '   ', $null, '../../outside.mp3', 'Creator/../../../outside.mp3',
                      '../outside.mp3', '..\..\outside.mp3', '_secrets/x.mp3', '../_secrets/x.mp3', '..')) {
        $r = Invoke-Route '/loudness' $id
        Assert ($r.Body -cne $bait) "TRAVERSAL: id '$id' reached a loudness.json outside derived/"
        Assert ($r.Body -ceq $default) "a missing work answered '$($r.Body)' for id '$id'"
        Assert ($r.Status -eq 200) "a missing work changed the status for id '$id' (peaks answers 200 with a blank body)"
        Assert ($r.Type -eq 'application/json; charset=utf-8') "a missing work is not JSON for id '$id'"
        Assert ($r.Cache -eq 'max-age=3600') "a missing work lost the cache header for id '$id'"
    }
    # parity: the /peaks clause run through the same harness behaves the same way
    $p = Invoke-Route '/peaks' 'Creator/track.mp3'
    Assert ($p.Body -ceq $peaks) 'the harness does not run the real /peaks clause'
    $p = Invoke-Route '/peaks' 'Creator/nothere.mp3'
    Assert ($p.Body -ceq '{"n":0,"p":[]}' -and $p.Status -eq 200 -and $p.Cache -eq 'max-age=3600') '/peaks shape drifted from what /loudness mirrors'
}
finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
    foreach ($b in @('loudness.json', 'outside.mp3.loudness.json')) {   # the parent-dir bait sits in the system temp folder
        $f = Join-Path (Split-Path $tmp -Parent) $b
        if ((Test-Path -LiteralPath $f) -and ((Get-Content -LiteralPath $f -Raw) -like '*"_sig":"bait"*')) { Remove-Item -LiteralPath $f -Force }
    }
}

# ---- wiring: the route reads the file where compute_loudness.py writes it ----------------------------
$text = (Get-Content -LiteralPath $server -Raw) -replace "`r`n", "`n"
Assert ($text.Contains("Get-DerivedFile `$id 'loudness.json'")) 'the /loudness route does not use Get-DerivedFile'

'PASS: /loudness resolves loudness.json where compute_loudness.py writes it (creator + stem; DLsite full path; both slash spellings; CJK, apostrophes, brackets), answers the blank JSON default with 200 for unknown, blank and climbing ids, and carries the same cache header and content type as /peaks'
