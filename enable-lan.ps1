# enable-lan.ps1 -- ONE-TIME: lets the Sasayaki dashboard answer on the LOCAL NETWORK so you can open it
#   from any device on your home LAN (a friend's PC, your phone): http://<this-pc-ip>:8787/
#
# Why admin: binding all interfaces (http://+:PORT/) needs a URL ACL reservation, and inbound traffic
# needs a firewall rule -- both require elevation. Self-elevates: run it and click "Yes" on UAC.
# Reversible: -Remove undoes the urlacl, the firewall rule, and the LAN flag (back to localhost-only).
#
#   pwsh -File enable-lan.ps1            # enable LAN access (UAC once)
#   pwsh -File enable-lan.ps1 -Remove    # close it again (LAN -> localhost-only)
#
# NOTE: this exposes the dashboard (incl. NSFW library content) to every device on your LAN. Only do this
# on a trusted home network. The host's network profile must be Private for the firewall rule to apply.
param([int]$Port = 8787, [switch]$Remove)

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    $argline = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Port $Port" + $(if ($Remove) { ' -Remove' } else { '' })
    Start-Process pwsh -Verb RunAs -ArgumentList $argline
    Write-Host "Elevation requested - approve the UAC prompt." -ForegroundColor Yellow
    return
}

$url = "http://+:$Port/"
$ruleName = "Sasayaki Dashboard $Port"

function Restart-Dashboard([string]$lan) {
    $me = $PID
    Get-CimInstance Win32_Process -Filter "Name='pwsh.exe'" |
        Where-Object { $_.CommandLine -like '*Show-SubtitlerLog.ps1*-Serve*' -and $_.ProcessId -ne $me } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
    $env:SASAYAKI_LAN = $lan                                   # inherited by the child we launch
    # windowless relaunch (conhost --headless avoids a flashing PS window)
    Start-Process -FilePath 'conhost.exe' -WindowStyle Hidden -ArgumentList @(
        '--headless', 'pwsh.exe', '-NoProfile', '-File',
        (Join-Path $PSScriptRoot 'Show-SubtitlerLog.ps1'), '-Serve', '-Port', "$Port")
}

if ($Remove) {
    netsh http delete urlacl url=$url 2>$null
    Remove-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    [Environment]::SetEnvironmentVariable('SASAYAKI_LAN', $null, 'Machine')
    Restart-Dashboard ''
    Write-Host "LAN access removed - dashboard is localhost-only again." -ForegroundColor Green
} else {
    netsh http add urlacl url=$url user=Everyone | Out-Null
    if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow -Protocol TCP `
            -LocalPort $Port -Profile Private | Out-Null
    }
    [Environment]::SetEnvironmentVariable('SASAYAKI_LAN', '1', 'Machine')   # persists across restarts
    Restart-Dashboard '1'
    $ip = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -like '192.168.*' -and $_.InterfaceAlias -match 'Wi-Fi|Ethernet' `
            -and $_.InterfaceAlias -notmatch 'VMware|vEthernet|Tailscale|Loopback' } |
        Select-Object -First 1).IPAddress
    $prof = (Get-NetConnectionProfile | Select-Object -First 1).NetworkCategory
    Write-Host "`nLAN access ENABLED." -ForegroundColor Green
    Write-Host "  Open from any device on your network:  http://${ip}:$Port/" -ForegroundColor Cyan
    if ($prof -ne 'Private') {
        Write-Host "  WARNING: network profile is '$prof', not Private - the firewall rule may not apply." -ForegroundColor Yellow
        Write-Host "  Set it Private:  Set-NetConnectionProfile -NetworkCategory Private" -ForegroundColor Yellow
    }
}
