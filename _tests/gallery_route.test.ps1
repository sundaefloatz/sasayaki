$ErrorActionPreference = 'Stop'
# GET /gallery.json?creator= and /galimg?creator=&f= serve only what gallery_build.py wrote under _wiki\<creator>\:
# the manifest (a blank default when there is none) and 12-hex _t/_v preview pictures. The creator is one plain folder
# name and the picture name is fixed-shape, so nothing a caller sends can reach another file. The route clause is lifted
# out of the server script by AST and run against a throwaway tree; the real server never starts.
$server = Join-Path (Split-Path $PSScriptRoot -Parent) 'Show-SubtitlerLog.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($server, [ref]$null, [ref]$errors)
if ($errors) { throw 'Server parse failed' }
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
$cond = "`$path -eq '/gallery.json' -or `$path -eq '/galimg'"
$if = $ast.Find({ param($node) $node -is [Management.Automation.Language.IfStatementAst] -and
    @($node.Clauses | Where-Object { $_.Item1.Extent.Text -eq $cond }).Count -eq 1 }.GetNewClosure(), $true)
if (-not $if) { throw 'gallery route not found' }
$text = @($if.Clauses | Where-Object { $_.Item1.Extent.Text -eq $cond })[0].Item2.Extent.Text
$clause = [scriptblock]::Create($text.Substring(1, $text.Length - 2))

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("sasa-gallery-" + [guid]::NewGuid().ToString('N'))
try {
    $wiki = Join-Path $tmp 'wiki'
    function Get-AppWikiRoot { $script:wiki }
    $script:starts = 0
    function Start-GalleryBuild { $script:starts++; $script:starts -eq 1 }
    $name = "Name  ไทย"
    $gd = Join-Path (Join-Path $wiki $name) '_gallery'
    [void][IO.Directory]::CreateDirectory($gd)
    $manifest = '{"creator":"x","count":1,"albums":[{"title":"A","prefix":"p","images":[{"name":"a.png","id":"0123456789ab"}]}]}'
    [IO.File]::WriteAllText((Join-Path (Join-Path $wiki $name) '_gallery.json'), $manifest)
    [IO.File]::WriteAllBytes((Join-Path $gd '0123456789ab_t.jpg'), [byte[]](1..40))
    [IO.File]::WriteAllBytes((Join-Path $gd '0123456789ab_v.jpg'), [byte[]](1..90))
    # bait outside the gallery folder: an escape would find it
    [IO.File]::WriteAllBytes((Join-Path $wiki 'secret.jpg'), [byte[]](9..20))
    [IO.File]::WriteAllText((Join-Path $wiki '_gallery.json'), '{"bait":true}')
    [void][IO.Directory]::CreateDirectory((Join-Path $wiki '_hidden'))
    [IO.File]::WriteAllText((Join-Path (Join-Path $wiki '_hidden') '_gallery.json'), '{"bait":true}')

    function Invoke-Route([string]$Route, [hashtable]$Query) {
        $path = $Route
        $ms = [IO.MemoryStream]::new()
        $ctx = [pscustomobject]@{ Request = [pscustomobject]@{ QueryString = $Query } }
        $res = [pscustomobject]@{ Headers = [Collections.Specialized.NameValueCollection]::new(); ContentType = ''; StatusCode = 200; ContentLength64 = 0; OutputStream = $ms }
        $body = $null; $handled = $false
        . $clause
        [pscustomobject]@{ Body = $body; Bytes = $ms.ToArray(); Status = $res.StatusCode; Type = $res.ContentType; Cache = $res.Headers['Cache-Control'] }
    }
    $blank = '{"albums":[],"count":0}'

    $r = Invoke-Route '/gallery.json' @{ creator = $name }
    Assert ($r.Body.Trim() -ceq $manifest) "manifest was '$($r.Body)'"
    Assert ($r.Type -eq 'application/json; charset=utf-8') 'manifest is not JSON'
    foreach ($c in @('Nobody', '..', '../wiki', '..\wiki', 'a/b', 'a\b', 'C:', '_hidden', '.hidden', "$name/..")) {
        $r = Invoke-Route '/gallery.json' @{ creator = $c }
        Assert ($r.Body -ceq $blank) "creator '$c' answered '$($r.Body)' instead of the blank default"
    }
    Assert ($script:starts -eq 0) 'asking for one creator started a search for new pictures'
    # without a creator: every set, for the /gallery page, and a search for new pictures starts
    $r = Invoke-Route '/gallery.json' @{}
    Assert ($r.Body -ceq '{"building":true,"index":null}') "no index yet answered '$($r.Body)'"
    [IO.File]::WriteAllText((Join-Path $wiki '_gallery_index.json'), '{"count":1,"sets":[]}')
    $r = Invoke-Route '/gallery.json' @{ creator = '' }
    Assert ($r.Body -ceq '{"building":false,"index":{"count":1,"sets":[]}}' -and ($r.Body | ConvertFrom-Json).index.count -eq 1) "index answered '$($r.Body)'"
    Assert ($r.Type -eq 'application/json; charset=utf-8') 'index is not JSON'
    # the search itself: one at a time, a pause after each, and a missing Python is no error for the reader
    $worker = Join-Path (Split-Path $PSScriptRoot -Parent) 'artwork.ps1'
    $fn = [Management.Automation.Language.Parser]::ParseFile($worker, [ref]$null, [ref]$null).Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Start-GalleryBuild' }, $true)
    . ([scriptblock]::Create($fn.Extent.Text.Replace('$PSScriptRoot', "'.'")))        # a lifted function has no folder of its own
    $script:runs = [Collections.Generic.List[object]]::new()
    function Get-AppPython { 'py' }
    function Start-AppProcess { param($FilePath, $Arguments)
        $run = [pscustomobject]@{ HasExited = $false; Arguments = $Arguments }
        $run | Add-Member -MemberType ScriptMethod -Name Dispose -Value {}
        $script:runs.Add($run); $run }
    $script:GalleryWorker = $null
    Assert ((Start-GalleryBuild) -and (Start-GalleryBuild) -and $script:runs.Count -eq 1) 'a second search started beside the first'
    Assert ($script:runs[0].Arguments -contains '--all' -and (Split-Path $script:runs[0].Arguments[0] -Leaf) -eq 'gallery_build.py') 'wrong command'
    $script:runs[0].HasExited = $true
    Assert (-not (Start-GalleryBuild) -and $script:runs.Count -eq 1) 'it searched again without a pause'
    $script:GalleryStarted -= 121000
    Assert ((Start-GalleryBuild) -and $script:runs.Count -eq 2) 'it never looked for new pictures again'
    function Get-AppPython { throw 'no python' }
    $script:GalleryWorker = $null
    Assert (-not (Start-GalleryBuild)) 'a missing Python was reported as a running search'
    foreach ($k in 't', 'v') {
        $r = Invoke-Route '/galimg' @{ creator = $name; f = "0123456789ab_$k.jpg" }
        Assert ($r.Status -eq 200 -and $r.Type -eq 'image/jpeg' -and $r.Bytes.Length -gt 0) "picture _$k not served"
        Assert ($r.Cache -eq 'max-age=86400') "picture _$k lost its cache header"
    }
    Assert ((Invoke-Route '/galimg' @{ creator = $name; f = '0123456789ab_t.jpg' }).Bytes.Length -eq 40) 'wrong picture bytes for _t'
    foreach ($q in @(
        @{ creator = $name; f = '0123456789ab_x.jpg' }, @{ creator = $name; f = '0123456789AB_t.jpg' }, @{ creator = $name; f = '../secret.jpg' },
        @{ creator = $name; f = '..\secret.jpg' }, @{ creator = $name; f = '0123456789ab_t.jpg/../../secret.jpg' }, @{ creator = $name; f = 'secret.jpg' },
        @{ creator = $name; f = '' }, @{ creator = $name }, @{ creator = 'Nobody'; f = '0123456789ab_t.jpg' }, @{ creator = '..'; f = '0123456789ab_t.jpg' },
        @{ creator = "$name/.."; f = 'secret.jpg' }, @{ f = '0123456789ab_t.jpg' })) {
        $r = Invoke-Route '/galimg' $q
        Assert ($r.Status -eq 404 -and $r.Bytes.Length -eq 0) "bad request ($($q | ConvertTo-Json -Compress)) was not a plain 404"
    }
    Write-Host 'gallery route OK'
} finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
}
