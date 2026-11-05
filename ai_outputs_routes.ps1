# Saved candidate comparison routes. Importing this file performs no I/O.
# Existing candidate/review routes plus bounded, fixed-module comparison-job requests.
function New-AiOutputsError([int]$Status, [string]$Message) {
    @{ StatusCode = $Status; Payload = @{ ok = $false; status = $Status; error = $Message } }
}

function Invoke-AiOutputsBridge {
    param([string]$DataRoot, [string]$PythonExecutable, [string]$ModulePath,
          [hashtable]$Command, [int]$TimeoutMs = 8000)
    $process = $null
    try {
        if (-not [IO.Path]::IsPathRooted($DataRoot) -or -not (Test-Path -LiteralPath $DataRoot -PathType Container)) {
            return (New-AiOutputsError 503 'Comparison storage is not configured.')
        }
        if (-not $PythonExecutable -or -not (Test-Path -LiteralPath $PythonExecutable -PathType Leaf) -or
            -not (Test-Path -LiteralPath $ModulePath -PathType Leaf)) {
            return (New-AiOutputsError 503 'Comparison runtime is unavailable.')
        }
        $start = [Diagnostics.ProcessStartInfo]::new()
        $start.FileName = $PythonExecutable
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.RedirectStandardInput = $true
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        $start.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
        $start.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
        $start.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
        $start.Environment['PYTHONIOENCODING'] = 'utf-8'
        [void]$start.ArgumentList.Add($ModulePath)
        [void]$start.ArgumentList.Add('--data-root')
        [void]$start.ArgumentList.Add($DataRoot)
        $process = [Diagnostics.Process]::new(); $process.StartInfo = $start
        if (-not $process.Start()) { throw 'start failed' }
        $output = $process.StandardOutput.ReadToEndAsync()
        $errors = $process.StandardError.ReadToEndAsync()
        $process.StandardInput.Write(($Command | ConvertTo-Json -Depth 20 -Compress))
        $process.StandardInput.Close()
        if (-not $process.WaitForExit([Math]::Max(100, [Math]::Min(8000, $TimeoutMs)))) {
            try { $process.Kill($true) } catch {}
            return (New-AiOutputsError 504 'Comparison storage timed out. Please retry.')
        }
        $raw = $output.GetAwaiter().GetResult()
        [void]$errors.GetAwaiter().GetResult() # Never disclose stderr/data paths to clients.
        if ($raw.Length -gt 8388608) { return (New-AiOutputsError 502 'Comparison response exceeded its limit.') }
        $value = $raw | ConvertFrom-Json -AsHashtable -Depth 24 -ErrorAction Stop
        if ($value -isnot [Collections.IDictionary] -or $value['ok'] -isnot [bool] -or
            $value['status'] -notin @(200,400,403,404,409,413,503)) { throw 'invalid bridge result' }
        return @{ StatusCode = [int]$value['status']; Payload = $value }
    } catch { return (New-AiOutputsError 503 'Comparison storage is unavailable.') }
    finally { if ($process) { $process.Dispose() } }
}

function Read-AiOutputsBody($Request, [int]$Limit) {
    $cancel = [Threading.CancellationTokenSource]::new(2000)
    $memory = [IO.MemoryStream]::new()
    try {
        $buffer = [byte[]]::new(4096)
        while ($true) {
            $take = [Math]::Min($buffer.Length, $Limit + 1 - [int]$memory.Length)
            $read = $Request.InputStream.ReadAsync($buffer, 0, $take, $cancel.Token).GetAwaiter().GetResult()
            if ($read -eq 0) { break }
            $memory.Write($buffer, 0, $read)
            if ($memory.Length -gt $Limit) { throw 'body too large' }
        }
        if ($memory.Length -ne $Request.ContentLength64) { throw 'body length mismatch' }
        return [Text.UTF8Encoding]::new($false, $true).GetString($memory.ToArray())
    } finally { $memory.Dispose(); $cancel.Dispose() }
}

function Assert-AiOutputsJobJsonKeys {
    param([Text.Json.JsonElement]$Element, [int]$Depth = 0)
    if ($Depth -gt 12) { throw 'job object is too deep' }
    if ($Element.ValueKind -eq [Text.Json.JsonValueKind]::Object) {
        $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        foreach ($property in $Element.EnumerateObject()) {
            if (-not $seen.Add($property.Name)) { throw 'duplicate job key' }
            Assert-AiOutputsJobJsonKeys -Element $property.Value -Depth ($Depth + 1)
        }
    } elseif ($Element.ValueKind -eq [Text.Json.JsonValueKind]::Array) {
        foreach ($item in $Element.EnumerateArray()) {
            Assert-AiOutputsJobJsonKeys -Element $item -Depth ($Depth + 1)
        }
    }
}

function Invoke-AiOutputsHttp {
    param($Request, [string]$DataRoot, [string]$PythonExecutable,
          [string]$ModulePath = (Join-Path $PSScriptRoot 'ai_outputs.py'), [string]$ExpectedOrigin = '',
          [string]$JobModulePath = (Join-Path $PSScriptRoot 'ai_comparison_jobs.py'))
    $path = $Request.Url.AbsolutePath
    $reads = @{
        '/ai-outputs/runs' = @{ Action='list_runs'; Fields=@('work_id','role','offset','limit') }
        '/ai-outputs/run' = @{ Action='get_run'; Fields=@('work_id','run_id') }
        '/ai-outputs/cues' = @{ Action='get_cues'; Fields=@('work_id','run_id','offset','limit') }
        '/ai-outputs/cue' = @{ Action='get_cue'; Fields=@('work_id','run_id','cue_id') }
        '/ai-outputs/text' = @{ Action='get_text'; Fields=@('work_id','run_id','offset','limit') }
        '/ai-outputs/history' = @{ Action='history'; Fields=@('work_id','kind','offset','limit') }
        '/ai-outputs/status' = @{ Action='status'; Fields=@('work_id') }
        '/ai-outputs/jobs/options' = @{ Action='options'; Fields=@('work_id','source_language') }
        '/ai-outputs/jobs/status' = @{ Action='status'; Fields=@('work_id','job_id') }
        '/ai-outputs/profiles' = @{ Action='profiles'; Fields=@() }
    }
    $writes = @{ '/ai-outputs/review'='add_review'; '/ai-outputs/acceptance'='accept_run'
                 '/ai-outputs/jobs/start'='start'; '/ai-outputs/jobs/resume'='resume'
                 '/ai-outputs/profiles/save'='save_profiles'; '/ai-outputs/profiles/discover'='discover_profile' }
    $isJobRoute = $path -in @('/ai-outputs/jobs/options','/ai-outputs/jobs/status',
                             '/ai-outputs/jobs/start','/ai-outputs/jobs/resume',
                             '/ai-outputs/profiles','/ai-outputs/profiles/save','/ai-outputs/profiles/discover')
    $command = $null
    if ($reads.ContainsKey($path)) {
        if ($Request.HttpMethod -ne 'GET') { return (New-AiOutputsError 405 'This route requires GET.') }
        $spec = $reads[$path]; $payload = @{}
        foreach ($key in $Request.QueryString.AllKeys) {
            if (-not $key -or $key -notin $spec.Fields -or $Request.QueryString.GetValues($key).Count -ne 1) {
                return (New-AiOutputsError 400 'Unknown or repeated query field.')
            }
            $value = $Request.QueryString[$key]
            if ($key -in @('offset','limit')) {
                $number = 0
                if ($value -notmatch '^\d{1,7}$' -or -not [int]::TryParse($value, [ref]$number)) {
                    return (New-AiOutputsError 400 'Pagination requires nonnegative integers.')
                }
                $payload[$key] = $number
            } else { $payload[$key] = $value }
        }
        $command = @{ action=$spec.Action; payload=$payload }
    } elseif ($writes.ContainsKey($path)) {
        if ($Request.HttpMethod -ne 'POST') { return (New-AiOutputsError 405 'This route requires POST.') }
        if (-not $ExpectedOrigin) { $ExpectedOrigin = $Request.Url.GetLeftPart([UriPartial]::Authority) }
        $origin = [string]$Request.Headers['Origin']
        if (-not $origin -or $origin -cne $ExpectedOrigin.TrimEnd('/') -or
            $Request.Headers['X-Sasayaki-Review'] -ne '1' -or
            ($Request.Headers['Sec-Fetch-Site'] -and $Request.Headers['Sec-Fetch-Site'] -ne 'same-origin')) {
            return (New-AiOutputsError 403 'Save feedback from the same Sasayaki page.')
        }
        if ($Request.QueryString.Count -gt 0) { return (New-AiOutputsError 400 'Send review fields in the JSON body.') }
        if ([string]$Request.ContentType -notmatch '^application/json(?:\s*;|$)') {
            return (New-AiOutputsError 415 'A JSON request is required.')
        }
        $limit = if ($path -eq '/ai-outputs/profiles/save') { 16384 }
                 elseif ($isJobRoute -or $path -eq '/ai-outputs/acceptance') { 4096 } else { 16384 }
        if ($Request.ContentLength64 -lt 0) { return (New-AiOutputsError 411 'Content-Length is required.') }
        if ($Request.ContentLength64 -gt $limit) { return (New-AiOutputsError 413 'Feedback request is too large.') }
        try {
            $raw = Read-AiOutputsBody $Request $limit
            # Reject duplicate keys before PS converts an object to a hashtable.
            $document = [Text.Json.JsonDocument]::Parse($raw)
            try {
                if ($document.RootElement.ValueKind -ne [Text.Json.JsonValueKind]::Object) { throw 'object required' }
                $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
                foreach ($property in $document.RootElement.EnumerateObject()) {
                    if (-not $seen.Add($property.Name)) { throw 'duplicate key' }
                }
                if ($isJobRoute) { Assert-AiOutputsJobJsonKeys -Element $document.RootElement }
            } finally { $document.Dispose() }
            $payload = $raw | ConvertFrom-Json -AsHashtable -Depth 12 -ErrorAction Stop
            $command = @{ action=$writes[$path]; payload=$payload }
        } catch { return (New-AiOutputsError 400 'Send a valid, bounded UTF-8 feedback object.') }
    } else { return (New-AiOutputsError 404 'Comparison route not found.') }
    $bridgeModule = if ($isJobRoute) { $JobModulePath } else { $ModulePath }
    Invoke-AiOutputsBridge -DataRoot $DataRoot -PythonExecutable $PythonExecutable -ModulePath $bridgeModule -Command $command
}
