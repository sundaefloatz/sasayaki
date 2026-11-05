# Portable process launching for PowerShell 7. ArgumentList is a real argv list.
function Start-AppProcess {
    param([string]$FilePath, [string[]]$Arguments, [string]$WorkingDirectory = $PSScriptRoot)
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $FilePath
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    if ($IsWindows) { $info.WindowStyle = [Diagnostics.ProcessWindowStyle]::Hidden }
    $info.WorkingDirectory = $WorkingDirectory
    foreach ($arg in $Arguments) { $info.ArgumentList.Add($arg) }
    $info.Environment['SASAYAKI_ROOT'] = $Root
    $info.Environment['SASAYAKI_DATA'] = Get-AppDataRoot
    $info.Environment['SASAYAKI_WIKI'] = Get-AppWikiRoot
    [Diagnostics.Process]::Start($info)
}

function Get-AppPython {
    foreach ($candidate in @($env:SASAYAKI_PYTHON, 'python', 'python3')) {
        if (-not $candidate) { continue }
        $cmd = Get-Command $candidate -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { return $cmd.Source }
    }
    throw 'Python is missing from the app runtime. Rebuild the app image.'
}

function Get-ImportJobPath([string]$Id) {
    if ($Id -notmatch '^[a-f0-9]{32}$') { return $null }
    Join-Path (Join-Path (Get-AppDataRoot) 'jobs/import') ($Id + '.json')
}

function Write-ImportJob($Path, $Job) {
    $dir = Split-Path $Path -Parent
    [void][IO.Directory]::CreateDirectory($dir)
    $tmp = $Path + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
        [IO.File]::WriteAllText($tmp, ($Job | ConvertTo-Json -Depth 10), [Text.UTF8Encoding]::new($false))
        [IO.File]::Move($tmp, $Path, $true)
    } finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp } }
}

function Get-ImportJob([string]$Id) {
    $path = Get-ImportJobPath $Id
    if (-not $path -or -not (Test-Path -LiteralPath $path)) { return @{ ok = $false; error = 'Import job not found.' } }
    try { $job = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json -AsHashtable }
    catch { return @{ ok = $false; error = 'Import job status could not be read.' } }
    $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [double]$job.createdAt
    if ($job.state -in @('queued', 'running') -and $age -gt 30) {
        $alive = $job.pid -and (Get-Process -Id ([int]$job.pid) -ErrorAction SilentlyContinue)
        if (-not $alive -or $age -gt 900) {
            $job.state = 'failed'; $job.error = 'The import worker stopped before completion. Retry the import.'
            $job.exitCode = -1; $job.finishedAt = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            Write-ImportJob $path $job
        }
    }
    # Return only public status; request data, paths and raw subprocess output stay private.
    @{ ok = $true; id = $job.id; state = $job.state; createdAt = $job.createdAt
       startedAt = $job.startedAt; finishedAt = $job.finishedAt; exitCode = $job.exitCode
       error = $job.error; result = $job.result }
}

function Start-MetadataJob($Request) {
    $id = [guid]::NewGuid().ToString('N')
    $path = Get-ImportJobPath $id
    $job = @{ id = $id; state = 'queued'; createdAt = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
              request = $Request; pid = $null; exitCode = $null; error = $null }
    Write-ImportJob $path $job
    try {
        $python = Get-AppPython
        $proc = Start-AppProcess -FilePath $python -Arguments @((Join-Path $PSScriptRoot 'job_runner.py'), '--job', $path)
        $proc.Dispose()   # worker owns subsequent durable state; do not race its writes here
        @{ ok = $true; id = $id; state = 'queued' }
    } catch {
        $job.state = 'failed'; $job.exitCode = -1
        $job.error = 'The import worker could not start. Check the app Python runtime.'
        Write-ImportJob $path $job
        @{ ok = $false; id = $id; state = 'failed'; error = $job.error }
    }
}
