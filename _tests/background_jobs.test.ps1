param([string]$Python = $env:SASAYAKI_PYTHON)
$ErrorActionPreference = 'Stop'
if (-not $Python) { $Python = (Get-Command python).Source }
$fixture = Join-Path ([IO.Path]::GetTempPath()) ("Sasayaki ' 音 " + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($fixture)
$Root = $fixture
function Get-AppDataRoot { $fixture }
function Get-AppWikiRoot { $fixture }
. (Join-Path (Split-Path $PSScriptRoot -Parent) 'background_jobs.ps1')
$probe = Join-Path $fixture "argv ' 音.py"
$out = Join-Path $fixture 'received.json'
[IO.File]::WriteAllText($probe, 'import sys,json;open(sys.argv[1],"w",encoding="utf-8").write(json.dumps(sys.argv[2:],ensure_ascii=False))')
$wanted = @("path with spaces ' 音", 'https://youtube.com/watch?v=abcdefghijk&list=PL1234567890')
$proc = Start-AppProcess -FilePath $Python -Arguments (@($probe, $out) + $wanted)
$proc.WaitForExit()
if ($proc.ExitCode -ne 0) { throw 'argv probe failed' }
$actual = Get-Content -LiteralPath $out -Raw | ConvertFrom-Json
if (($actual | ConvertTo-Json -Compress) -ne ($wanted | ConvertTo-Json -Compress)) { throw 'Process arguments changed' }
$id = [guid]::NewGuid().ToString('N')
$path = Get-ImportJobPath $id
Write-ImportJob $path @{ id=$id; state='queued'; createdAt=0; request=@{url='private request'} }
$job = Get-ImportJob $id
if ($job.state -ne 'failed' -or $job.exitCode -ne -1) { throw 'Interrupted job was not detected' }
if ($job.ContainsKey('request')) { throw 'Private request leaked into public status' }
if (Get-ImportJobPath '../escape') { throw 'Job path traversal accepted' }
function Test-MultiplePythonMatches {
    # Linux Get-Command can return venv, /usr/bin and /bin matches for one command.
    function Get-Command {
        param($Name, $CommandType, $ErrorAction)
        @([pscustomobject]@{ Source = '/first/python' }, [pscustomobject]@{ Source = '/second/python' })
    }
    if ((Get-AppPython) -ne '/first/python') { throw 'Multiple interpreter matches were concatenated' }
}
Test-MultiplePythonMatches
Write-Output 'PASS: exact argv, interrupted job recovery, public status, job path containment, one interpreter selection'
# Fixture-only cleanup after verifying its resolved location.
$resolved = [IO.Path]::GetFullPath($fixture)
$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
if ($resolved.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase)) { Remove-Item -LiteralPath $resolved -Recurse -Force }
