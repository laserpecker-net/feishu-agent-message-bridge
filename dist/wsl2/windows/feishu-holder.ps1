#Requires -Version 5.1
<#
feishu-holder.ps1 -- keep one hidden wsl.exe client attached.

WHY: WSL2 shuts a distro down a few seconds after its last wsl.exe client exits, and
while shutting down it also tears down the user-level systemd instance. A bridge unit
that lives inside WSL therefore needs somebody to keep the distro alive. This script
maintains exactly one `wsl.exe -d <Distro> --exec /bin/sleep infinity` holder:
no console window, restarted if it dies, single instance per (distro,user) via a mutex.

It is started by feishu-holder-launch.ps1 (so Task Scheduler never keeps a console) and
is normally launched by the logon task that install-windows.ps1 registers.

ASCII-only on purpose: parses identically under any console code page.
#>
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu',
    [string]$LinuxUser = 'pc',
    [int]$IntervalSeconds = 15
)

$ErrorActionPreference = 'Continue'

$mutexName = 'Local\FeishuBridgeHolder_' + ($Distro + '_' + $LinuxUser -replace '[^A-Za-z0-9_]', '_')
$mutex = New-Object System.Threading.Mutex($false, $mutexName)
if (-not $mutex.WaitOne(0)) { exit 0 }

$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'

function Test-HolderAlive {
    $clients = Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue
    foreach ($client in $clients) {
        if ($client.CommandLine -and $client.CommandLine -like "*$Distro*sleep infinity*") { return $true }
    }
    return $false
}

function Start-Holder {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $wsl
    $psi.Arguments = "-d $Distro -u $LinuxUser --exec /bin/sleep infinity"
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    try { [void][System.Diagnostics.Process]::Start($psi) } catch { }
}

while ($true) {
    if (-not (Test-HolderAlive)) { Start-Holder }
    Start-Sleep -Seconds $IntervalSeconds
}
