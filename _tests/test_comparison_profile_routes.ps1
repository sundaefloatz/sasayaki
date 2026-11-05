param([string]$PythonExecutable = 'synthetic-python-unused',
      [string]$SourceRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..')))
$ErrorActionPreference = 'Stop'
. (Join-Path $SourceRoot 'ai_outputs_routes.ps1')
$script:passed = 0
$script:bridgeCalls = [Collections.Generic.List[object]]::new()
$storeModule = 'synthetic-store-module.py'
$jobModule = 'synthetic-comparison-job-module.py'

# Replace only the fixed Python bridge. This test starts no server/process and
# touches no catalog, saved profile, credential or model endpoint.
function Invoke-AiOutputsBridge {
    param([string]$DataRoot, [string]$PythonExecutable, [string]$ModulePath,
          [hashtable]$Command, [int]$TimeoutMs = 8000)
    $record = @{ ModulePath=$ModulePath; Command=$Command; DataRoot=$DataRoot }
    $script:bridgeCalls.Add($record)
    return @{ StatusCode=200; Payload=@{ ok=$true; status=200; result=$record } }
}

function Check([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
    $script:passed++
}

function Request([string]$Path, [string]$Method='GET', [string]$Body='',
                 [string]$Origin='http://127.0.0.1:19991') {
    $url = [Uri]('http://127.0.0.1:19991' + $Path)
    $headers = [Collections.Specialized.NameValueCollection]::new()
    $headers['Origin'] = $Origin
    $headers['X-Sasayaki-Review'] = '1'
    $headers['Sec-Fetch-Site'] = 'same-origin'
    $bytes = [Text.Encoding]::UTF8.GetBytes($Body)
    @{ Url=$url; HttpMethod=$Method; Headers=$headers
       QueryString=[Web.HttpUtility]::ParseQueryString($url.Query)
       ContentType='application/json'; ContentLength64=$bytes.Length
       InputStream=[IO.MemoryStream]::new($bytes) }
}

function Call($Req) {
    try {
        Invoke-AiOutputsHttp -Request $Req -DataRoot 'synthetic-data-unused' `
            -PythonExecutable $PythonExecutable -ModulePath $storeModule -JobModulePath $jobModule
    } finally { $Req.InputStream.Dispose() }
}

function Refused($Req, [int]$Status, [string]$Message) {
    $before = $script:bridgeCalls.Count
    $result = Call $Req
    Check ($result.StatusCode -eq $Status -and $script:bridgeCalls.Count -eq $before) $Message
}

$profileId = '11111111111111111111111111111111'
$revision = 'a' * 64
$profile = @{ id=$profileId; label='Synthetic 端点'; endpoint='http://127.0.0.1:18009/v1'; model='synthetic/shared'; auth='none' }
$saveBody = @{ profiles=@($profile); revision=$revision } | ConvertTo-Json -Depth 8 -Compress

$listed = Call (Request '/ai-outputs/profiles')
Check ($listed.StatusCode -eq 200 -and $listed.Payload.result.ModulePath -eq $jobModule) 'profile list used the wrong bridge'
Check ($listed.Payload.result.Command.action -eq 'profiles' -and $listed.Payload.result.Command.payload.Count -eq 0) 'profile list shape changed'
Check ($script:bridgeCalls.Count -eq 1) 'profile GET initiated more than one metadata bridge'
$saved = Call (Request '/ai-outputs/profiles/save' 'POST' $saveBody)
Check ($saved.StatusCode -eq 200 -and $saved.Payload.result.ModulePath -eq $jobModule) 'profile save used wrong bridge'
Check ($saved.Payload.result.Command.action -eq 'save_profiles') 'profile save action changed'
Check ($saved.Payload.result.Command.payload.revision -ceq $revision) 'CAS revision lost'
Check ($saved.Payload.result.Command.payload.profiles[0].label -ceq $profile.label) 'UTF-8 profile label changed'
Check ($saved.Payload.result.Command.payload.profiles[0].id -ceq $profileId) 'profile ID changed'
$discovered = Call (Request '/ai-outputs/profiles/discover' 'POST' '{"endpoint":"http://127.0.0.1:18009/v1"}')
Check ($discovered.Payload.result.ModulePath -eq $jobModule -and $discovered.Payload.result.Command.action -eq 'discover_profile') 'unsaved discovery was not routed to job backend'
Check ($discovered.Payload.result.Command.payload.Count -eq 1 -and $discovered.Payload.result.Command.payload.endpoint -eq $profile.endpoint) 'unsaved discovery payload changed'
$discovered = Call (Request '/ai-outputs/profiles/discover' 'POST' ('{"profile_id":"' + $profileId + '"}'))
Check ($discovered.Payload.result.Command.payload.Count -eq 1 -and $discovered.Payload.result.Command.payload.profile_id -eq $profileId) 'saved discovery ID lost'
$started = Call (Request '/ai-outputs/jobs/start' 'POST' ('{"profile_id":"' + $profileId + '","model":"synthetic/shared","work_id":"Fixture/Nested/音声.wav"}'))
Check ($started.Payload.result.Command.action -eq 'start' -and $started.Payload.result.Command.payload.profile_id -eq $profileId) 'selected profile was not forwarded on explicit start'

Refused (Request '/ai-outputs/profiles' 'POST' '{}') 405 'profile list accepted POST'
foreach ($route in @('save','discover')) {
    Refused (Request ('/ai-outputs/profiles/' + $route)) 405 ('profile ' + $route + ' accepted GET')
    Refused (Request ('/ai-outputs/profiles/' + $route) 'POST' '{}' 'https://foreign.invalid') 403 ('foreign origin accepted for ' + $route)
    $req = Request ('/ai-outputs/profiles/' + $route) 'POST' '{}'
    $req.Headers.Remove('Origin')
    Refused $req 403 ('missing origin accepted for ' + $route)
    $req = Request ('/ai-outputs/profiles/' + $route) 'POST' '{}'
    $req.Headers.Remove('X-Sasayaki-Review')
    Refused $req 403 ('missing explicit page header accepted for ' + $route)
    $req = Request ('/ai-outputs/profiles/' + $route) 'POST' '{}'
    $req.Headers['Sec-Fetch-Site'] = 'cross-site'
    Refused $req 403 ('cross-site request accepted for ' + $route)
    Refused (Request ('/ai-outputs/profiles/' + $route + '?endpoint=ignored') 'POST' '{}') 400 ('query accepted on ' + $route)
    $req = Request ('/ai-outputs/profiles/' + $route) 'POST' '{}'
    $req.ContentType = 'text/plain'
    Refused $req 415 ('non-JSON body accepted for ' + $route)
    $req = Request ('/ai-outputs/profiles/' + $route) 'POST' '{}'
    $req.ContentLength64 = -1
    Refused $req 411 ('unbounded body accepted for ' + $route)
}
Refused (Request '/ai-outputs/profiles?profile_id=x') 400 'unexpected profile-list query accepted'
Refused (Request '/ai-outputs/profiles?profile_id=x&profile_id=y') 400 'repeated profile-list query accepted'
Refused (Request '/ai-outputs/profiles/save' 'POST' '{"revision":"a","revision":"b","profiles":[]}') 400 'duplicate revision accepted'
Refused (Request '/ai-outputs/profiles/save' 'POST' '{"profiles":[{"id":"a","id":"b"}],"revision":"x"}') 400 'nested duplicate profile ID accepted'
Refused (Request '/ai-outputs/profiles/discover' 'POST' '{"endpoint":"a","endpoint":"b"}') 400 'duplicate discovery endpoint accepted'
Refused (Request '/ai-outputs/profiles/save' 'POST' '[]') 400 'profile save accepted JSON array'
Refused (Request '/ai-outputs/profiles/save' 'POST' (('{"x":' * 15) + '0' + ('}' * 15))) 400 'deep profile object accepted'
$req = Request '/ai-outputs/profiles/save' 'POST' '{}'
$req.ContentLength64 = 3
Refused $req 400 'mismatched profile content length accepted'
$req = Request '/ai-outputs/profiles/discover' 'POST' ''
$req.InputStream.Dispose()
$req.InputStream = [IO.MemoryStream]::new([byte[]]@(255))
$req.ContentLength64 = 1
Refused $req 400 'invalid UTF-8 discovery body accepted'

foreach ($case in @(@('/ai-outputs/profiles/save',16384), @('/ai-outputs/profiles/discover',4096))) {
    $route = $case[0]; $limit = [int]$case[1]
    $boundary = '{"pad":"' + ('x' * ($limit - 10)) + '"}'
    Check ([Text.Encoding]::UTF8.GetByteCount($boundary) -eq $limit) 'fixture boundary byte count wrong'
    Check ((Call (Request $route 'POST' $boundary)).StatusCode -eq 200) ('exact body boundary refused on ' + $route)
    Refused (Request $route 'POST' ($boundary + ' ')) 413 ('oversized body accepted on ' + $route)
}
$legacyLimit = '{"pad":"' + ('x' * 4087) + '"}'
Refused (Request '/ai-outputs/jobs/start' 'POST' $legacyLimit) 413 'profile allowance expanded job-start body limit'
Refused (Request '/ai-outputs/profiles/delete' 'POST' '{}') 404 'unapproved profile mutation exposed'
Refused (Request '/ai-outputs/profiles/extra') 404 'profile route matched a prefix'

$injected = Call (Request '/ai-outputs/profiles/save' 'POST' '{"module_path":"evil.py","action":"worker","profiles":[],"revision":"x"}')
Check ($injected.Payload.result.ModulePath -eq $jobModule -and $injected.Payload.result.Command.action -eq 'save_profiles') 'body changed fixed module/action'
$legacy = Call (Request '/ai-outputs/status?work_id=Fixture%2FTrack.wav')
Check ($legacy.Payload.result.ModulePath -eq $storeModule -and $legacy.Payload.result.Command.action -eq 'status') 'existing store status route changed'

@{ ok=$true; passed=$script:passed; mocked_bridge_calls=$script:bridgeCalls.Count
   processes_started=0; model_calls=0; actual_profile_writes=0; live_data_reads=0 } | ConvertTo-Json -Compress
