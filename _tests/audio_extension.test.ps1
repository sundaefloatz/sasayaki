$ErrorActionPreference = 'Stop'
# Send-AudioFile media allowlist on /audio AND /download (docs/2026-10-02-login-design.md section 5,
# fix 2). The three functions the streaming runspace receives are lifted out of the server script and
# run against a temp tree with a fake HttpListener context -- no server is started.
$server = Join-Path (Split-Path $PSScriptRoot -Parent) 'Show-SubtitlerLog.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($server, [ref]$null, [ref]$errors)
if ($errors) { throw 'Server parse failed' }
foreach ($name in @('Resolve-AudioPath', 'Get-AudioContentType', 'Send-AudioFile')) {
    $function = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $false)
    if (-not $function) { throw "$name not found" }
    . ([scriptblock]::Create($function.Extent.Text))
}
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("sasa-audio-" + [guid]::NewGuid().ToString('N'))
# the runspace's injected roots: the library and the app-data root (for '_data/...' ids)
$ArchiveRoot = Join-Path $tmp 'library'
$SandboxDataRoot = Join-Path $tmp 'data'
function New-Context($route, $id, $range = '', $method = 'GET') {
    $query = [Collections.Specialized.NameValueCollection]::new(); $query['id'] = $id
    $headers = [Collections.Specialized.NameValueCollection]::new(); if ($range) { $headers['Range'] = $range }
    [pscustomobject]@{
        Request  = [pscustomobject]@{ QueryString = $query; Headers = $headers; HttpMethod = $method; Url = [uri]("http://fixture$route") }
        Response = [pscustomobject]@{ StatusCode = 200; ContentType = ''; ContentLength64 = 0L
                                      Headers = [Collections.Specialized.NameValueCollection]::new(); OutputStream = [IO.MemoryStream]::new() }
    }
}
function Get-Route($route, $id, $range = '') {
    $ctx = New-Context $route $id $range
    Send-AudioFile $ctx
    $bytes = $ctx.Response.OutputStream.ToArray(); $ctx.Response.OutputStream.Dispose()
    [pscustomobject]@{ Status = $ctx.Response.StatusCode; Body = [Text.Encoding]::UTF8.GetString($bytes); Type = $ctx.Response.ContentType; Headers = $ctx.Response.Headers }
}

try {
    foreach ($dir in @("$ArchiveRoot/Creator", "$ArchiveRoot/Sasayaki/_secrets", "$SandboxDataRoot/auth", "$SandboxDataRoot/yt_ingest/ch")) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $media = @('track.mp3', 'a.m4a', 'b.flac', 'c.wav', 'd.opus', 'e.ogg', 'f.aac', 'g.wma', 'h.mp4', 'i.m4v', 'j.mkv', 'k.webm', 'l.mov', 'm.avi', 'n.ts', 'UPPER.MP3')
    foreach ($f in $media) { Set-Content -LiteralPath "$ArchiveRoot/Creator/$f" -Value "media $f" -NoNewline }
    Set-Content -LiteralPath "$SandboxDataRoot/yt_ingest/ch/clip.m4a" -Value 'sandbox media' -NoNewline
    $private = @{
        '_data/settings.json'             = "$SandboxDataRoot/settings.json"
        '_data/auth/users.json'           = "$SandboxDataRoot/auth/users.json"
        'Sasayaki/CLAUDE.md'              = "$ArchiveRoot/Sasayaki/CLAUDE.md"
        'Sasayaki/_secrets/cookies.txt'   = "$ArchiveRoot/Sasayaki/_secrets/cookies.txt"
        'Creator/track.ja.srt'            = "$ArchiveRoot/Creator/track.ja.srt"
        'Creator/cover.jpg'               = "$ArchiveRoot/Creator/cover.jpg"
        'Creator/track.mp3.json'          = "$ArchiveRoot/Creator/track.mp3.json"
        'Creator/noext'                   = "$ArchiveRoot/Creator/noext"
    }
    foreach ($path in $private.Values) { Set-Content -LiteralPath $path -Value 'PRIVATE' -NoNewline }

    foreach ($route in @('/audio', '/download')) {
        foreach ($id in $private.Keys) {
            $r = Get-Route $route $id
            Assert ($r.Status -eq 404 -and $r.Body -eq 'not found') "$route served non-media '$id' (status $($r.Status))"
        }
        foreach ($f in $media) {
            $r = Get-Route $route "Creator/$f"
            Assert ($r.Status -eq 200 -and $r.Body -eq "media $f") "$route refused media 'Creator/$f' (status $($r.Status))"
        }
        $r = Get-Route $route '_data/yt_ingest/ch/clip.m4a'
        Assert ($r.Status -eq 200 -and $r.Body -eq 'sandbox media') "$route refused a sandbox-realm media id"
        $r = Get-Route $route 'Creator\track.mp3' 'bytes=0-4'
        Assert ($r.Status -eq 206 -and $r.Body -eq 'media' -and $r.Headers['Content-Range'] -eq 'bytes 0-4/15') "$route lost Range support"
        $r = Get-Route $route '../outside.mp3'
        Assert ($r.Status -eq 404) "$route escaped the library root"
    }
    $r = Get-Route '/download' 'Creator/track.mp3'
    Assert ("$($r.Headers['Content-Disposition'])" -like 'attachment;*') '/download lost Content-Disposition'
    $r = Get-Route '/audio' 'Creator/track.mp3'
    Assert (-not $r.Headers['Content-Disposition'] -and $r.Type -eq 'audio/mpeg') '/audio changed its headers'
}
finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
}
Write-Output 'PASS: /audio and /download serve only the 15 media extensions (case-insensitive), refuse data/app/secret/sidecar files, and keep Range, sandbox ids and containment'
