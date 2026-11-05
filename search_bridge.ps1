# Synchronous, bounded settings/connection checks; no shell interpolation or credential payloads.
function Invoke-SearchService([string]$Command, [string]$InputJson = '{}') {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = Get-AppPython
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    if ($IsWindows) { $psi.WindowStyle = [Diagnostics.ProcessWindowStyle]::Hidden }
    $psi.RedirectStandardInput = $true; $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $psi.Environment['PYTHONIOENCODING'] = 'utf-8'
    $psi.Environment['SASAYAKI_ROOT'] = $Root
    $psi.Environment['SASAYAKI_DATA'] = Get-AppDataRoot
    $psi.Environment['SASAYAKI_WIKI'] = Get-AppWikiRoot
    $psi.ArgumentList.Add((Join-Path $PSScriptRoot 'search_service.py')); $psi.ArgumentList.Add($Command)
    $process = [Diagnostics.Process]::Start($psi)
    try {
        $output = $process.StandardOutput.ReadToEndAsync()
        $errors = $process.StandardError.ReadToEndAsync()
        $process.StandardInput.Write($InputJson); $process.StandardInput.Close()
        if (-not $process.WaitForExit(18000)) {
            $process.Kill($true)
            return '{"ok":false,"status":"unavailable","error":"The search provider timed out."}'
        }
        $text = $output.GetAwaiter().GetResult()
        if ($process.ExitCode -ne 0 -or -not $text) { return '{"ok":false,"status":"unavailable","error":"Search service is unavailable."}' }
        return $text
    } finally { $process.Dispose() }
}
