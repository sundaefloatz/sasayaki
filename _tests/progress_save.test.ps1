$ErrorActionPreference = 'Stop'
$server = Join-Path (Split-Path $PSScriptRoot -Parent) 'Show-SubtitlerLog.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($server, [ref]$null, [ref]$errors)
if ($errors) { throw 'Server parse failed' }
$function = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Invoke-ProgressSave' }, $false)
if (-not $function) { throw 'Progress handler not found' }
. ([scriptblock]::Create($function.Extent.Text))
$script:ProgressFixture = [ordered]@{}
function Get-Progress { $script:ProgressFixture }
function Save-Progress($value) { $script:ProgressFixture = $value }
function Save($body) { Invoke-ProgressSave ($body | ConvertFrom-Json) | Out-Null }

Save '{"id":"fixture-A","sec":90,"dur":100,"finished":true}'
Save '{"id":"fixture-A","sec":1,"dur":100,"finished":false}'
if (-not $script:ProgressFixture['fixture-A'].finished) { throw 'Stale automatic save cleared completion' }
if ($script:ProgressFixture['fixture-A'].sec -ne 1) { throw 'Replay position stopped updating' }
Save '{"id":"fixture-A","sec":1,"dur":100,"hidden":true,"finished":false}'
if (-not $script:ProgressFixture['fixture-A'].finished -or -not $script:ProgressFixture['fixture-A'].hidden) { throw 'Hide update changed completion' }
Save '{"id":"fixture-A","sec":0,"dur":100,"finished":false,"resetFinished":"true"}'
if (-not $script:ProgressFixture['fixture-A'].finished) { throw 'String reset flag was accepted' }
Save '{"id":"fixture-A","sec":0,"dur":100,"resetFinished":true}'
if ($script:ProgressFixture['fixture-A'].finished) { throw 'Explicit reset did not clear completion' }
if (-not $script:ProgressFixture['fixture-A'].hidden) { throw 'Reset unexpectedly changed hidden state' }
Save '{"id":"fixture-B","sec":2,"dur":100,"finished":false}'
if ($script:ProgressFixture['fixture-B'].finished) { throw 'Completion leaked between works' }
Save '{"id":"fixture-B","sec":95,"dur":100}'
if (-not $script:ProgressFixture['fixture-B'].finished) { throw 'Legacy completion inference changed' }
Write-Output 'PASS: stale saves preserve finished, replay position updates, explicit reset, hidden state and per-work isolation'
