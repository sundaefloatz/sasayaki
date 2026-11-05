$ErrorActionPreference = 'Stop'
. (Join-Path (Split-Path $PSScriptRoot -Parent) 'catalog_cache.ps1')
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
function New-TestContext($Encoding='', $Validator='', $Method='GET') {
    $headers = [Collections.Specialized.NameValueCollection]::new()
    $headers['Accept-Encoding'] = $Encoding; $headers['If-None-Match'] = $Validator
    [pscustomobject]@{
        Request = [pscustomobject]@{ Headers=$headers; HttpMethod=$Method }
        Response = [pscustomobject]@{ Headers=[Collections.Specialized.NameValueCollection]::new(); StatusCode=200; ContentType=''; ContentLength64=0L; OutputStream=[IO.MemoryStream]::new() }
    }
}
$body = '[{"id":"Creator/clip.m4a","title":"静かな音声"}]'
$plain = New-TestContext
Send-CatalogJson $plain $body 'core'
Assert ($plain.Response.StatusCode -eq 200) 'first catalog request should return 200'
Assert ([Text.Encoding]::UTF8.GetString($plain.Response.OutputStream.ToArray()) -ceq $body) 'identity JSON changed'
$etag = $plain.Response.Headers['ETag']
Assert ($etag -match '-identity"$') 'identity ETag must identify its representation'
$cached = New-TestContext -Validator $etag
Send-CatalogJson $cached $body 'core'
Assert ($cached.Response.StatusCode -eq 304 -and $cached.Response.OutputStream.Length -eq 0) 'conditional request should return empty 304'
$compressed = New-TestContext -Encoding 'br, gzip;q=0.8'
Send-CatalogJson $compressed $body 'core'
Assert ($compressed.Response.Headers['Content-Encoding'] -eq 'gzip') 'gzip was not selected'
Assert ($compressed.Response.Headers['ETag'] -ne $etag) 'strong ETags must differ by encoding'
$inputBytes = [IO.MemoryStream]::new($compressed.Response.OutputStream.ToArray())
$zip = [IO.Compression.GZipStream]::new($inputBytes, [IO.Compression.CompressionMode]::Decompress)
$reader = [IO.StreamReader]::new($zip, [Text.Encoding]::UTF8)
try { Assert ($reader.ReadToEnd() -ceq $body) 'gzip did not roundtrip JSON' } finally { $reader.Dispose(); $inputBytes.Dispose() }
$disabled = New-TestContext -Encoding 'gzip;q=0, *;q=1'
Send-CatalogJson $disabled $body 'core'
Assert (-not $disabled.Response.Headers['Content-Encoding']) 'explicit gzip;q=0 must override wildcard'
$changed = New-TestContext -Validator $etag
Send-CatalogJson $changed '[]' 'core'
Assert ($changed.Response.StatusCode -eq 200 -and $changed.Response.Headers['ETag'] -ne $etag) 'changed data incorrectly returned 304'
$head = New-TestContext -Method 'HEAD'
Send-CatalogJson $head $body 'sandbox'
Assert ($head.Response.OutputStream.Length -eq 0 -and $head.Response.ContentLength64 -gt 0) 'HEAD must retain metadata without body bytes'
foreach ($context in @($plain,$cached,$compressed,$disabled,$changed,$head)) { $context.Response.OutputStream.Dispose() }
'Catalog HTTP tests passed'
