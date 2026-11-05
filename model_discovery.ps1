# Explicit settings-admin discovery: metadata only, never a generation request.
# Dot-source this file. It performs no network or filesystem operations on import.
function Resolve-ModelDiscoveryEndpoint([string]$Endpoint) {
    $value = $Endpoint.Trim()
    if (-not $value -or $value.Length -gt 2048 -or $value -match '[\x00-\x20\x7f\\]') {
        throw 'Enter a valid HTTP(S) API base URL without spaces.'
    }
    $uri = $null
    if (-not [Uri]::TryCreate($value, [UriKind]::Absolute, [ref]$uri) -or
        $uri.Scheme -notin @('http','https') -or -not $uri.Host -or
        $uri.UserInfo -or $uri.Query -or $uri.Fragment) {
        throw 'Use an HTTP(S) API base URL without credentials, query parameters or a fragment.'
    }
    $builder = [UriBuilder]::new($uri)
    $apiPath = $uri.AbsolutePath.TrimEnd('/')
    if (-not $apiPath) { $apiPath = '/v1' }
    if ($apiPath -match '/models$') { $apiPath = $apiPath.Substring(0, $apiPath.Length - 7) }
    $builder.Path = $apiPath + '/models'
    $modelsUrl = $builder.Uri.AbsoluteUri
    $builder.Path = $apiPath
    @{ Endpoint = $builder.Uri.AbsoluteUri.TrimEnd('/'); ModelsUrl = $modelsUrl }
}

function Read-ModelDiscoveryBytes($Stream, [int]$Limit, [Threading.CancellationToken]$Token) {
    $memory = [IO.MemoryStream]::new()
    try {
        $buffer = [byte[]]::new(8192)
        while ($true) {
            $Token.ThrowIfCancellationRequested()
            $wanted = [Math]::Min($buffer.Length, $Limit + 1 - [int]$memory.Length)
            $read = $Stream.ReadAsync($buffer, 0, $wanted, $Token).GetAwaiter().GetResult()
            if ($read -eq 0) { break }
            $memory.Write($buffer, 0, $read)
            if ($memory.Length -gt $Limit) { throw 'response_too_large' }
        }
        return ,$memory.ToArray()
    } finally { $memory.Dispose() }
}

function Invoke-ModelDiscovery([string]$Endpoint, [int]$TimeoutMs = 8000) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    try { $target = Resolve-ModelDiscoveryEndpoint $Endpoint }
    catch { return @{ StatusCode = 400; Payload = @{ ok = $false; code = 'invalid_endpoint'; error = $_.Exception.Message } } }
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseCookies = $false
    $handler.UseDefaultCredentials = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.Timeout = [Threading.Timeout]::InfiniteTimeSpan
    $cancel = [Threading.CancellationTokenSource]::new([Math]::Max(100, [Math]::Min(8000, $TimeoutMs)))
    $response = $null
    $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Get, $target.ModelsUrl)
    $request.Headers.Accept.ParseAdd('application/json')
    try {
        $response = $client.SendAsync($request, [Net.Http.HttpCompletionOption]::ResponseHeadersRead, $cancel.Token).GetAwaiter().GetResult()
        if (-not $response.IsSuccessStatusCode) {
            $message = if ([int]$response.StatusCode -in @(401,403)) { 'Endpoint requires authentication. Configure access on the server.' }
                elseif ([int]$response.StatusCode -ge 300 -and [int]$response.StatusCode -lt 400) { 'Endpoint redirected. Enter its final API base URL.' }
                else { 'Endpoint did not return a model list (HTTP ' + [int]$response.StatusCode + ').' }
            return @{ StatusCode = 502; Payload = @{ ok = $false; code = 'upstream_status'; error = $message; upstreamStatus = [int]$response.StatusCode } }
        }
        if ($response.Content.Headers.ContentLength -gt 1048576) { throw 'response_too_large' }
        $stream = $response.Content.ReadAsStreamAsync($cancel.Token).GetAwaiter().GetResult()
        $bytes = Read-ModelDiscoveryBytes $stream 1048576 $cancel.Token
        try { $data = [Text.Encoding]::UTF8.GetString($bytes) | ConvertFrom-Json -AsHashtable -Depth 16 -ErrorAction Stop }
        catch { throw 'invalid_model_list' }
        if ($data -isnot [Collections.IDictionary] -or -not $data.Contains('data') -or $data['data'] -isnot [Collections.IList]) { throw 'invalid_model_list' }
        $ids = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        $truncated = $false
        foreach ($item in $data['data']) {
            if ($item -isnot [Collections.IDictionary] -or $item['id'] -isnot [string]) { continue }
            $id = $item['id'].Trim()
            if (-not $id -or $id.Length -gt 256 -or $id -match '[\x00-\x1f\x7f]') { continue }
            if ($ids.Count -ge 512) { $truncated = $true; break }
            [void]$ids.Add($id)
        }
        if ($data['data'].Count -gt 0 -and $ids.Count -eq 0) { throw 'invalid_model_list' }
        $models = @($ids | Sort-Object)
        return @{ StatusCode = 200; Payload = @{ ok = $true; endpoint = $target.Endpoint; models = $models; count = $models.Count; truncated = $truncated; elapsedMs = $timer.ElapsedMilliseconds } }
    } catch {
        if ($cancel.IsCancellationRequested) { $code = 'timeout'; $message = 'Endpoint did not respond within 8 seconds.'; $status = 504 }
        elseif ($_.Exception.Message -match 'response_too_large') { $code = 'response_too_large'; $message = 'Model list exceeded the 1 MiB limit.'; $status = 502 }
        elseif ($_.Exception.Message -match 'invalid_model_list') { $code = 'invalid_model_list'; $message = 'Expected an OpenAI-compatible /models response with a data array.'; $status = 502 }
        else { $code = 'unreachable'; $message = 'Could not reach the endpoint. Check its address, server binding and network access.'; $status = 502 }
        return @{ StatusCode = $status; Payload = @{ ok = $false; code = $code; error = $message; elapsedMs = $timer.ElapsedMilliseconds } }
    } finally {
        if ($response) { $response.Dispose() }
        $request.Dispose(); $client.Dispose(); $handler.Dispose(); $cancel.Dispose()
    }
}
