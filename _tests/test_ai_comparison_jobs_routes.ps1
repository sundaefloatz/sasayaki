param([Parameter(Mandatory)][string]$PythonExecutable,
      [string]$SourceRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..')))
$ErrorActionPreference = 'Stop'
. (Join-Path $SourceRoot 'ai_outputs_routes.ps1')
$temp = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-comparison-job-routes-' + [Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $temp)
$storeModule = Join-Path $temp 'synthetic_store_bridge.py'
$jobModule = Join-Path $temp 'synthetic_jobs_bridge.py'
$passed = 0

function Check([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
    $script:passed++
}

function Request([string]$Path, [string]$Method = 'GET', [string]$Body = '',
                 [string]$Origin = 'http://127.0.0.1:19991') {
    $url = [Uri]('http://127.0.0.1:19991' + $Path)
    $headers = [Collections.Specialized.NameValueCollection]::new()
    $headers['Origin'] = $Origin
    $headers['X-Sasayaki-Review'] = '1'
    $headers['Sec-Fetch-Site'] = 'same-origin'
    $bytes = [Text.Encoding]::UTF8.GetBytes($Body)
    @{ Url = $url; HttpMethod = $Method; Headers = $headers
       QueryString = [Web.HttpUtility]::ParseQueryString($url.Query)
       ContentType = 'application/json'; ContentLength64 = $bytes.Length
       InputStream = [IO.MemoryStream]::new($bytes) }
}

function Call($Req) {
    try {
        Invoke-AiOutputsHttp -Request $Req -DataRoot $temp -PythonExecutable $PythonExecutable `
            -ModulePath $storeModule -JobModulePath $jobModule
    } finally { $Req.InputStream.Dispose() }
}

try {
    # These programs only echo the command. They never inspect a catalog, queue work or open a model.
    $fixture = @'
import argparse, json, os, sys
args = argparse.ArgumentParser()
args.add_argument('--data-root', required=True)
parsed = args.parse_args()
command = json.load(sys.stdin)
target = 'jobs' if os.path.basename(__file__) == 'synthetic_jobs_bridge.py' else 'store'
result = {'target': target, 'action': command['action'], 'payload': command['payload'],
          'data_root': parsed.data_root, 'state': 'queued' if command['action'] in ('start', 'resume') else 'fixture'}
print(json.dumps({'ok': True, 'status': 200, 'result': result}, ensure_ascii=False))
'@
    [IO.File]::WriteAllText($storeModule, $fixture, [Text.UTF8Encoding]::new($false))
    [IO.File]::WriteAllText($jobModule, $fixture, [Text.UTF8Encoding]::new($false))

    $workId = 'Fixture/Nested/音声.wav'
    $query = '?work_id=' + [Uri]::EscapeDataString($workId)
    $options = Call (Request ('/ai-outputs/jobs/options' + $query + '&source_language=ja'))
    Check ($options.StatusCode -eq 200 -and $options.Payload.result.target -eq 'jobs') 'options used wrong module'
    Check ($options.Payload.result.action -eq 'options' -and $options.Payload.result.payload.source_language -eq 'ja') 'options command shape changed'
    Check ($options.Payload.result.payload.work_id -ceq $workId) 'full UTF-8 work identity changed'
    Check ($options.Payload.result.data_root -ceq $temp) 'data root argument lost'

    $status = Call (Request ('/ai-outputs/jobs/status' + $query + '&job_id=fixture-job'))
    Check ($status.Payload.result.target -eq 'jobs' -and $status.Payload.result.action -eq 'status') 'job status used wrong target'
    Check ($status.Payload.result.payload.job_id -eq 'fixture-job') 'job id was not forwarded'

    $body = @{ work_id = $workId; candidate_id = 'fixture-model' } | ConvertTo-Json -Compress
    $start = Call (Request '/ai-outputs/jobs/start' 'POST' $body)
    Check ($start.StatusCode -eq 200 -and $start.Payload.result.state -eq 'queued') 'queued start did not return 200'
    Check ($start.Payload.result.target -eq 'jobs' -and $start.Payload.result.action -eq 'start') 'start target/action incorrect'
    $resumeBody = @{ work_id = $workId; job_id = 'fixture-job' } | ConvertTo-Json -Compress
    $resume = Call (Request '/ai-outputs/jobs/resume' 'POST' $resumeBody)
    Check ($resume.StatusCode -eq 200 -and $resume.Payload.result.action -eq 'resume' -and $resume.Payload.result.target -eq 'jobs') 'resume target/action incorrect'

    $store = Call (Request ('/ai-outputs/status' + $query))
    Check ($store.Payload.result.target -eq 'store' -and $store.Payload.result.action -eq 'status') 'old status route was redirected'
    $review = Call (Request '/ai-outputs/review' 'POST' '{"work_id":"Fixture/file.wav","verdict":"uncertain"}')
    Check ($review.Payload.result.target -eq 'store' -and $review.Payload.result.action -eq 'add_review') 'old review route was redirected'

    foreach ($route in @('start','resume')) {
        Check ((Call (Request ('/ai-outputs/jobs/' + $route))).StatusCode -eq 405) ('GET accepted on ' + $route)
    }
    foreach ($route in @('options','status')) {
        Check ((Call (Request ('/ai-outputs/jobs/' + $route) 'POST' '{}')).StatusCode -eq 405) ('POST accepted on ' + $route)
    }
    Check ((Call (Request '/ai-outputs/jobs/start' 'POST' '{}' 'https://foreign.invalid')).StatusCode -eq 403) 'cross-origin start accepted'
    $req = Request '/ai-outputs/jobs/resume' 'POST' '{}'
    $req.Headers.Remove('Origin')
    Check ((Call $req).StatusCode -eq 403) 'missing origin accepted'
    $req = Request '/ai-outputs/jobs/start' 'POST' '{}'
    $req.Headers.Remove('X-Sasayaki-Review')
    Check ((Call $req).StatusCode -eq 403) 'missing custom header accepted'
    $req = Request '/ai-outputs/jobs/resume' 'POST' '{}'
    $req.Headers['Sec-Fetch-Site'] = 'cross-site'
    Check ((Call $req).StatusCode -eq 403) 'cross-site resume accepted'

    Check ((Call (Request '/ai-outputs/jobs/options?work_id=a&work_id=b')).StatusCode -eq 400) 'repeated options query accepted'
    Check ((Call (Request '/ai-outputs/jobs/status?work_id=a&job_id=x&job_id=y')).StatusCode -eq 400) 'repeated job id accepted'
    Check ((Call (Request '/ai-outputs/jobs/options?module_path=wrong.py')).StatusCode -eq 400) 'module selection query accepted'
    Check ((Call (Request '/ai-outputs/jobs/start?work_id=ignored' 'POST' '{}')).StatusCode -eq 400) 'query fields accepted for job write'
    Check ((Call (Request '/ai-outputs/jobs/start' 'POST' '{"work_id":"a","work_id":"b"}')).StatusCode -eq 400) 'duplicate root key accepted'
    Check ((Call (Request '/ai-outputs/jobs/start' 'POST' '{"nested":{"id":"a","id":"b"}}')).StatusCode -eq 400) 'nested duplicate key accepted'
    Check ((Call (Request '/ai-outputs/jobs/resume' 'POST' '{"nested":[{"id":1,"id":2}]}')).StatusCode -eq 400) 'array nested duplicate key accepted'
    $deep = ('{"x":' * 15) + '0' + ('}' * 15)
    Check ((Call (Request '/ai-outputs/jobs/start' 'POST' $deep)).StatusCode -eq 400) 'deep object accepted'
    Check ((Call (Request '/ai-outputs/jobs/start' 'POST' '[]')).StatusCode -eq 400) 'non-object JSON accepted'
    $req = Request '/ai-outputs/jobs/start' 'POST' '{}'
    $req.ContentType = 'text/plain'
    Check ((Call $req).StatusCode -eq 415) 'non-JSON content type accepted'
    $req = Request '/ai-outputs/jobs/start' 'POST' '{}'
    $req.ContentLength64 = -1
    Check ((Call $req).StatusCode -eq 411) 'unbounded request accepted'
    $large = '{"pad":"' + ('x' * 4087) + '"}'
    Check ((Call (Request '/ai-outputs/jobs/start' 'POST' $large)).StatusCode -eq 413) '4097-byte job request accepted'
    $boundary = '{"pad":"' + ('x' * 4086) + '"}'
    Check ((Call (Request '/ai-outputs/jobs/start' 'POST' $boundary)).StatusCode -eq 200) '4096-byte transport limit changed'
    $req = Request '/ai-outputs/jobs/resume' 'POST' '{}'
    $req.ContentLength64 = 3
    Check ((Call $req).StatusCode -eq 400) 'mismatched body length accepted'
    $req = Request '/ai-outputs/jobs/start' 'POST' ''
    $req.InputStream.Dispose()
    $req.InputStream = [IO.MemoryStream]::new([byte[]]@(255))
    $req.ContentLength64 = 1
    Check ((Call $req).StatusCode -eq 400) 'invalid UTF-8 body accepted'

    Check ((Call (Request '/ai-outputs/jobs/delete' 'POST' '{}')).StatusCode -eq 404) 'unknown jobs mutation exposed'
    Check ((Call (Request '/ai-outputs/jobs/status/extra')).StatusCode -eq 404) 'route prefix accepted as exact route'
    # The backend validates fields; the route must never use body values to select a module/action.
    $injected = Call (Request '/ai-outputs/jobs/start' 'POST' '{"module_path":"other.py","action":"create_run"}')
    Check ($injected.Payload.result.target -eq 'jobs' -and $injected.Payload.result.action -eq 'start') 'body selected executable or action'
    @{ ok = $true; passed = $passed; actual_jobs = 0; model_calls = 0; live_data_reads = 0 } | ConvertTo-Json -Compress
} finally {
    $resolved = [IO.Path]::GetFullPath($temp)
    $base = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    if ($resolved.StartsWith($base, [StringComparison]::OrdinalIgnoreCase) -and
        [IO.Path]::GetFileName($resolved).StartsWith('sasayaki-comparison-job-routes-')) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
