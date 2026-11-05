param([Parameter(Mandatory)][string]$PythonExecutable,
      [string]$SourceRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..')))
$ErrorActionPreference='Stop'
if (-not (Test-Path -LiteralPath (Join-Path $SourceRoot 'ai_outputs_routes.ps1'))) { $SourceRoot=Join-Path $SourceRoot 'stage' }
. (Join-Path $SourceRoot 'ai_outputs_routes.ps1')
$module = Join-Path $SourceRoot 'ai_outputs.py'
$temp = Join-Path ([IO.Path]::GetTempPath()) ('sasayaki-ai-outputs-routes-'+[Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $temp)
$passed=0
function Check([bool]$Condition,[string]$Message){if(-not $Condition){throw $Message};$script:passed++}
function Request([string]$Path,[string]$Method='GET',[string]$Body='', [string]$Origin='http://127.0.0.1:19991') {
    $url=[Uri]('http://127.0.0.1:19991'+$Path)
    $headers=[Collections.Specialized.NameValueCollection]::new();$headers['Origin']=$Origin;$headers['X-Sasayaki-Review']='1';$headers['Sec-Fetch-Site']='same-origin'
    $bytes=[Text.Encoding]::UTF8.GetBytes($Body)
    @{Url=$url;HttpMethod=$Method;Headers=$headers;QueryString=[Web.HttpUtility]::ParseQueryString($url.Query);ContentType='application/json';ContentLength64=$bytes.Length;InputStream=[IO.MemoryStream]::new($bytes)}
}
function Call($Req){try{Invoke-AiOutputsHttp -Request $Req -DataRoot $temp -PythonExecutable $PythonExecutable -ModulePath $module}finally{$Req.InputStream.Dispose()}}
try {
    $wid='Fixture/album/track.wav';$query='?work_id='+[Uri]::EscapeDataString($wid)
    Check ((Call (Request ('/ai-outputs/status'+$query))).StatusCode -eq 200) 'empty status failed'
    Check (-not (Test-Path -LiteralPath (Join-Path $temp 'ai_outputs'))) 'read created state'
    Check ((Call (Request '/ai-outputs/review')).StatusCode -eq 405) 'GET could mutate'
    Check ((Call (Request '/ai-outputs/create_run' 'POST' '{}')).StatusCode -eq 404) 'browser ingest exposed'
    Check ((Call (Request '/ai-outputs/review' 'POST' '{}' 'https://foreign.invalid')).StatusCode -eq 403) 'cross-origin accepted'
    $req=Request '/ai-outputs/review' 'POST' '{}';$req.Headers.Remove('X-Sasayaki-Review');Check ((Call $req).StatusCode -eq 403) 'missing custom header accepted'
    $req=Request '/ai-outputs/review' 'POST' '{}';$req.ContentLength64=-1;Check ((Call $req).StatusCode -eq 411) 'unbounded chunked body accepted'
    $req=Request '/ai-outputs/review' 'POST' '{}';$req.ContentLength64=20000;Check ((Call $req).StatusCode -eq 413) 'oversize body accepted'
    $req=Request '/ai-outputs/review' 'POST' '{}';$req.ContentType='text/plain';Check ((Call $req).StatusCode -eq 415) 'wrong content type accepted'
    Check ((Call (Request '/ai-outputs/review' 'POST' '{"work_id":"a","work_id":"b"}')).StatusCode -eq 400) 'duplicate JSON key accepted'
    Check ((Call (Request ('/ai-outputs/runs'+$query+'&limit=100&limit=1'))).StatusCode -eq 400) 'duplicate query accepted'
    Check ((Call (Request ('/ai-outputs/cues'+$query+'&limit=NaN'))).StatusCode -eq 400) 'bad pagination accepted'
    $payload=@{work_id=$wid;role='translation';engine=@{model_id='fixture';runtime='fixture'};parameters=@{};prompt_sha256=$null;inputs=@(@{kind='text';sha256=('1'*64)});evidence_kind='text_derived';language='en';output=@{cues=@(@{cue_id='c1';start_ms=0;end_ms=1000;text='Synthetic translation';source_text='合成された原文'})}}
    $run=Invoke-AiOutputsBridge -DataRoot $temp -PythonExecutable $PythonExecutable -ModulePath $module -Command @{action='create_run';payload=$payload}
    Check ($run.StatusCode -eq 200) 'synthetic run creation failed'
    $rid=$run.Payload.result.run_id
    $read=Call (Request ('/ai-outputs/cue'+$query+'&run_id='+$rid+'&cue_id=c1'))
    Check ($read.Payload.result.cue.source_text -eq '合成された原文') 'UTF-8 source text lost'
    Check ((Call (Request ('/ai-outputs/cues'+$query+'&run_id='+$rid+'&limit=101'))).StatusCode -eq 400) 'unbounded cue page accepted'
    $review=@{work_id=$wid;kind='assessment';run_id=$rid;cue_id='c1';verdict='incorrect';correction='A fixture correction'}|ConvertTo-Json -Compress
    $saved=Call (Request '/ai-outputs/review' 'POST' $review)
    Check ($saved.StatusCode -eq 200) 'same-origin review failed'
    $again=Call (Request ('/ai-outputs/cue'+$query+'&run_id='+$rid+'&cue_id=c1'))
    Check ($again.Payload.result.cue.text -eq 'Synthetic translation') 'review modified candidate'
    $status=Call (Request ('/ai-outputs/status'+$query))
    Check ($status.Payload.result.counts.reviews -eq 1 -and $status.Payload.result.counts.acceptances -eq 0) 'review counts incorrect'
    $errors=$null;$tokens=$null
    [void][Management.Automation.Language.Parser]::ParseFile((Join-Path $SourceRoot 'Show-SubtitlerLog.ps1'),[ref]$tokens,[ref]$errors)
    Check ($errors.Count -eq 0) 'staged server PowerShell syntax failed'
    @{ok=$true;passed=$passed;live_data_reads=0;generations=0}|ConvertTo-Json -Compress
} finally {
    $resolved=[IO.Path]::GetFullPath($temp)
    $base=[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')+'\'
    if($resolved.StartsWith($base,[StringComparison]::OrdinalIgnoreCase) -and [IO.Path]::GetFileName($resolved).StartsWith('sasayaki-ai-outputs-routes-')){
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
