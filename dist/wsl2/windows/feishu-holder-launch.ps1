#Requires -Version 5.1
<#
feishu-holder-launch.ps1 -- short-lived launcher for feishu-holder.ps1.

WHY NOT Start-Process -WindowStyle Hidden: a console subsystem process spawned by Task
Scheduler gets a real console, and Windows 11 hands it to Windows Terminal, which then
shows a window that stays on screen forever (the holder never exits). ProcessStartInfo
with CreateNoWindow=true creates the holder with no console at all, so no window is
possible. The launcher's own console window is avoided by the task action
(conhost.exe --headless); the hide below is the fallback for old machines.

ASCII-only on purpose.
#>
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu',
    [string]$LinuxUser = 'pc'
)

$ErrorActionPreference = 'Stop'

# Best effort, first thing: hide our own console window. The scheduled task action wraps us in
# conhost.exe --headless (no console window at all). On machines where that is unavailable the
# task starts us with a real console window; hiding it here cuts the flash from ~1s to the
# PowerShell startup time. GetConsoleWindow() returns 0 under --headless, so this is a no-op there.
try {
    if (-not ('FeishuBridge.Win32Console' -as [type])) {
        Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace FeishuBridge {
    public static class Win32Console {
        [DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
        [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    }
}
'@
    }
    $hwnd = [FeishuBridge.Win32Console]::GetConsoleWindow()
    if ($hwnd -ne [IntPtr]::Zero) { [void][FeishuBridge.Win32Console]::ShowWindow($hwnd, 0) }
}
catch { }

$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$script = Join-Path $PSScriptRoot 'feishu-holder.ps1'
if (-not (Test-Path -LiteralPath $script)) {
    Write-Host "feishu-holder-launch: missing $script" -ForegroundColor Yellow
    exit 2
}

# Idempotent: a holder loop may already be running (started by a previous upgrade or a
# manual Start-ScheduledTask). Starting another one accumulates generations of loops that
# each keep their own wsl.exe client and each self-heal every 15s. Exit instead.
$existing = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like '*feishu-holder.ps1*' })
if ($existing.Count -gt 0) {
    Write-Host ("feishu-holder-launch: holder already running (pid " + $existing[0].ProcessId + "), nothing to do")
    exit 0
}

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $psExe
$psi.Arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $script + '" -Distro "' + $Distro + '" -LinuxUser "' + $LinuxUser + '"'
$psi.UseShellExecute = $false
$psi.CreateNoWindow = $true
$psi.WorkingDirectory = $PSScriptRoot

try {
    [void][System.Diagnostics.Process]::Start($psi)
}
catch {
    Write-Host ("feishu-holder-launch: could not start holder: " + $_.Exception.Message) -ForegroundColor Yellow
    exit 3
}

exit 0
