# notify.ps1 -- push a phone notification via ntfy.sh. The topic (a private random string) is created
# once and stored in _jobs\ntfy_topic.txt; subscribe to it in the ntfy app to receive these.
#
#   pwsh -File notify.ps1 -Message "DLsite enrich done · 17 RJ" -Title "Sasayaki" -Tags white_check_mark
#   pwsh -File notify.ps1 -ShowTopic        # just print the subscribe URL
param(
    [string]$Message = '',
    [string]$Title = 'Sasayaki',
    [string]$Tags = 'loudspeaker',
    [string]$Priority = 'default',
    [switch]$ShowTopic
)
$topicFile = Join-Path $PSScriptRoot '_jobs\ntfy_topic.txt'
if (-not (Test-Path -LiteralPath $topicFile)) {
    New-Item -ItemType Directory -Force -Path (Split-Path $topicFile) | Out-Null
    $rand = -join ((1..12) | ForEach-Object { '0123456789abcdefghijklmnopqrstuvwxyz'[(Get-Random -Maximum 36)] })
    Set-Content -LiteralPath $topicFile -Value "sasayaki-$rand" -NoNewline -Encoding ascii
}
$topic = (Get-Content -LiteralPath $topicFile -Raw).Trim()

if ($ShowTopic -or -not $Message) {
    Write-Output "ntfy topic:    $topic"
    Write-Output "subscribe URL: https://ntfy.sh/$topic   (add this topic in the ntfy phone app)"
    if (-not $Message) { return }
}
$Title = ($Title -replace '[^\x20-\x7E]', '').Trim(); if (-not $Title) { $Title = 'Sasayaki' }   # HTTP headers must be ASCII
$Tags = ($Tags -replace '[^\x20-\x7E]', '').Trim()
try {
    Invoke-RestMethod -Uri "https://ntfy.sh/$topic" -Method Post -Body ([Text.Encoding]::UTF8.GetBytes($Message)) `
        -Headers @{ Title = $Title; Tags = $Tags; Priority = $Priority } -TimeoutSec 12 | Out-Null
    Write-Output "sent -> ntfy.sh/$topic"
} catch { Write-Output "ntfy failed: $($_.Exception.Message)" }
