$ErrorActionPreference = 'Stop'
# The cross-site guard (2026-10-08): a state-changing request that names another site as its Origin is
# refused before any route runs. The decision function is lifted out of the server script and tested as
# a pure function; the wiring is checked from the script's own text. Addresses are documentation ranges.
$server = Join-Path (Split-Path $PSScriptRoot -Parent) 'Show-SubtitlerLog.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($server, [ref]$null, [ref]$errors)
if ($errors) { throw 'Server parse failed' }
$function = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Test-CrossSiteRequest' }, $false)
if (-not $function) { throw 'Test-CrossSiteRequest not found' }
. ([scriptblock]::Create($function.Extent.Text))
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
$env:SASAYAKI_TRUSTED_ORIGINS = $null
$h = '192.0.2.10:8080'

# no Origin: scripts, workers, curl
Assert (-not (Test-CrossSiteRequest $null $h $null)) 'a request without Origin must pass'
Assert (-not (Test-CrossSiteRequest @() $h $null)) 'an empty Origin list must pass'
Assert (-not (Test-CrossSiteRequest @('') $h $null)) 'a blank Origin must pass'

# the page's own origin, in the spellings a browser can send
foreach ($o in @("http://$h", "HTTP://$h", "https://$h", " http://$h ")) {
    Assert (-not (Test-CrossSiteRequest @($o) $h $null)) "same origin refused: '$o'"
}
Assert (-not (Test-CrossSiteRequest @('http://NAS.example') 'nas.example' $null)) 'host comparison must ignore case'
Assert (-not (Test-CrossSiteRequest @('http://[2001:db8::1]:8080') '[2001:db8::1]:8080' $null)) 'IPv6 literal'

# another site, another port, and the shapes that must never pass
foreach ($o in @('http://evil.example', 'https://evil.example:8080', 'http://192.0.2.10:9000', 'http://192.0.2.10',
        'null', 'http://192.0.2.10:8080/path', 'file:///C:/x.html', 'ftp://192.0.2.10:8080', 'http://', '192.0.2.10:8080',
        'http://192.0.2.10:8080, http://evil.example')) {
    Assert (Test-CrossSiteRequest @($o) $h $null) "cross-site origin accepted: '$o'"
}
Assert (Test-CrossSiteRequest @("http://$h", 'http://evil.example') $h $null) 'two Origin headers must be refused'
Assert (Test-CrossSiteRequest @('http://evil.example') $null $null) 'no Host to compare with must be refused'

# a browser leaves the default port out of Origin; a proxy or an allow-list entry may spell it out
Assert (-not (Test-CrossSiteRequest @('https://listen.example') 'listen.example:443' $null)) 'https default port in Host'
Assert (-not (Test-CrossSiteRequest @('http://nas.example') 'nas.example:80' $null)) 'http default port in Host'
Assert (-not (Test-CrossSiteRequest @('https://listen.example') 'app:8080' $null 'https://listen.example:443')) 'default port in the allow-list'
Assert (Test-CrossSiteRequest @('https://listen.example:8443') 'listen.example' $null) 'a non-default port must still have to match'
Assert (Test-CrossSiteRequest @('http://192.0.2.10') '192.0.2.10:8080' $null) 'dropping default ports must not make port 8080 match'

# behind a reverse proxy that rewrites Host
Assert (-not (Test-CrossSiteRequest @('https://listen.example') 'app:8080' 'listen.example')) 'X-Forwarded-Host must be accepted'
Assert (-not (Test-CrossSiteRequest @('https://listen.example') 'app:8080' 'other.example, listen.example')) 'X-Forwarded-Host list'
Assert (Test-CrossSiteRequest @('https://evil.example') 'app:8080' 'listen.example') 'a foreign origin behind a proxy must be refused'

# the explicit allow-list
Assert (-not (Test-CrossSiteRequest @('https://listen.example') 'app:8080' $null 'https://listen.example, http://other.example:9000')) 'trusted origin (parameter)'
Assert (Test-CrossSiteRequest @('https://evil.example') 'app:8080' $null 'https://listen.example') 'an origin outside the allow-list must be refused'
$env:SASAYAKI_TRUSTED_ORIGINS = 'listen.example'
try { Assert (-not (Test-CrossSiteRequest @('https://listen.example') 'app:8080' $null)) 'trusted origin (environment)' }
finally { $env:SASAYAKI_TRUSTED_ORIGINS = $null }

# wiring: the check is the first branch of the request loop, so no route runs before it
$text = (Get-Content -LiteralPath $server -Raw) -replace "`r`n", "`n"
$loop = $text.IndexOf('$handled = $false; $keepCache = $false')
Assert ($loop -gt 0) 'request loop not found'
$after = $text.Substring($loop, 1400)
$guard = $after.IndexOf("Test-CrossSiteRequest `$ctx.Request.Headers.GetValues('Origin') `$ctx.Request.Headers['Host'] `$ctx.Request.Headers['X-Forwarded-Host']")
$firstRoute = $after.IndexOf('elseif ($path -')
Assert ($guard -gt 0) 'the guard is not wired into the request loop'
Assert ($firstRoute -gt $guard) 'a route is tested before the guard'
Assert ($after.Substring(0, $guard) -match "HttpMethod -notin @\('GET', 'HEAD', 'OPTIONS'\)") 'the guard must apply to every method that can change state'
Assert ($after.Substring($guard, $firstRoute - $guard) -match 'StatusCode = 403') 'a refused request must answer 403'
Assert (-not ($after.Substring(0, $firstRoute) -match "\n\s+if \(\`$path -")) 'the first route must be an elseif after the guard'

'PASS: the cross-site guard passes same-origin and origin-less requests, refuses foreign, null, malformed and doubled origins, honours X-Forwarded-Host and the allow-list, and runs before every route'
