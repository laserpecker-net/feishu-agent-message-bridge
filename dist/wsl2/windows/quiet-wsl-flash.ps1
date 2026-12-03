#Requires -Version 5.1
<#
quiet-wsl-flash.ps1 -- stop the periodic "a window flashes for a second" symptom.

WHY: two WSL settings combine into a flash loop on this host:

  1. WSLg is on (guiApplications defaults to true). Every time the WSL VM boots,
     WSLGd starts msrdc.exe, which shows a full-screen (screen-sized) window for
     ~0.4s before hiding it. Window classes: OPContainerClass / IHWindowClass,
     title "Output Painter Window" / "Input Capture Window".
  2. vmIdleTimeout is left at its 60s default, so the VM is recycled when idle.
     feishu-holder.ps1 polls every 15s and pulls the VM back up immediately, so
     the machine cycles "recycle -> holder restarts VM -> msrdc flashes" every
     1-11 minutes.

  A headless deployment (bridge + DSH consumer + lark-cli) never runs Linux GUI
  apps, and the holder already keeps the distro alive, so both settings are pure
  overhead here. Turning them off removes the flash without touching the bridge.

WHAT: merges guiApplications=false and vmIdleTimeout=-1 into
%USERPROFILE%\.wslconfig (keeping every other key), backs the file up, then
restarts WSL so the new settings take effect.

Usage:
  powershell -NoProfile -ExecutionPolicy Bypass -File quiet-wsl-flash.ps1            # apply
  powershell -NoProfile -ExecutionPolicy Bypass -File quiet-wsl-flash.ps1 -Check     # read-only
  powershell -NoProfile -ExecutionPolicy Bypass -File quiet-wsl-flash.ps1 -Restore   # undo
  ... -NoRestart    # write the config only; WSL picks it up on its next start
  ... -Distro Ubuntu -LinuxUser pc    # non-default distro/user (restart only)

ASCII-only on purpose: parses identically under any console code page.
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$Restore,
    [switch]$NoRestart,
    [string]$Distro = 'Ubuntu',
    [string]$LinuxUser = ''
)

$ErrorActionPreference = 'Stop'
$configPath = Join-Path $env:USERPROFILE '.wslconfig'
$backupGlob = '.wslconfig.bak-*'
# ordered: both keys are part of the same fix, order matters only for readability
$managedKeys = [ordered]@{
    'guiApplications' = 'false'
    'vmIdleTimeout'   = '-1'
}

function Get-Backups {
    return @(Get-ChildItem -LiteralPath $env:USERPROFILE -Filter $backupGlob -Force -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending)
}

function Read-ConfigText {
    if (Test-Path -LiteralPath $configPath) { return [IO.File]::ReadAllText($configPath) }
    return ''
}

function Save-ConfigLines([string[]]$lines) {
    $enc = New-Object System.Text.ASCIIEncoding
    [IO.File]::WriteAllLines($configPath, $lines, $enc)
}

function Test-KeySet([string]$text, [string]$name, [string]$value) {
    if (-not $text) { return $false }
    $pattern = '(?mi)^\s*' + [regex]::Escape($name) + '\s*=\s*' + [regex]::Escape($value) + '\s*$'
    return [bool]($text -match $pattern)
}

function Test-AllKeysSet([string]$text) {
    foreach ($name in $managedKeys.Keys) {
        if (-not (Test-KeySet $text $name $managedKeys[$name])) { return $false }
    }
    return $true
}

function Merge-Config([string[]]$inputLines) {
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($line in $inputLines) { $lines.Add($line) }
    $pending = @()
    foreach ($name in $managedKeys.Keys) {
        $pattern = '(?i)^\s*' + [regex]::Escape($name) + '\s*='
        $found = $false
        for ($i = 0; $i -lt $lines.Count; $i++) {
            if ($lines[$i] -match $pattern) {
                $lines[$i] = $name + '=' + $managedKeys[$name]
                $found = $true
                break
            }
        }
        if (-not $found) { $pending += ($name + '=' + $managedKeys[$name]) }
    }
    $sectionIndex = -1
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i].Trim() -eq '[wsl2]') { $sectionIndex = $i; break }
    }
    if ($sectionIndex -lt 0) {
        $lines.Insert(0, '[wsl2]')
        $sectionIndex = 0
    }
    if ($pending.Count -gt 0) { $lines.InsertRange($sectionIndex + 1, [string[]]$pending) }
    return $lines
}

function Restart-Wsl {
    if ($NoRestart) {
        Write-Host 'skip restart: -NoRestart given (new settings apply on the next WSL start)'
        return
    }
    Write-Host 'restarting WSL so the new .wslconfig takes effect ...'
    & "$env:SystemRoot\System32\wsl.exe" --shutdown | Out-Null
    Start-Sleep -Seconds 4
    $user = $LinuxUser
    if (-not $user) { $user = $env:USERNAME.ToLower() }
    # boot the distro again; the holder task takes over keeping it alive afterwards
    & "$env:SystemRoot\System32\wsl.exe" -d $Distro -u $user --exec /bin/true | Out-Null
}

function Show-State([string]$text) {
    foreach ($name in $managedKeys.Keys) {
        $want = $managedKeys[$name]
        if (Test-KeySet $text $name $want) {
            Write-Host ("WSL_{0}=ok ({1}={2})" -f $name.ToUpper(), $name, $want)
        } else {
            Write-Host ("WSL_{0}=missing (want {1}={2})" -f $name.ToUpper(), $name, $want)
        }
    }
    if (Test-AllKeysSet $text) { Write-Host 'WSLG=disabled' } else { Write-Host 'WSLG=enabled' }
    $bk = Get-Backups
    if ($bk.Count -gt 0) { Write-Host ('backup=' + $bk[0].FullName) } else { Write-Host 'backup=none' }
    return (Test-AllKeysSet $text)
}

if ($Check) {
    [void](Show-State (Read-ConfigText))
    exit 0
}

if ($Restore) {
    $bk = Get-Backups
    if ($bk.Count -eq 0) {
        Write-Host 'RESULT=no-backup (nothing to restore)'
        exit 3
    }
    Copy-Item -LiteralPath $bk[0].FullName -Destination $configPath -Force
    Write-Host ('restored from ' + $bk[0].Name)
    Restart-Wsl
    Write-Host 'RESULT=restored'
    exit 0
}

$text = Read-ConfigText
if (Test-AllKeysSet $text) {
    Write-Host 'WSLG=already-disabled (nothing to change)'
    Write-Host 'RESULT=noop'
    exit 0
}

if ($text.Length -gt 0) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    Copy-Item -LiteralPath $configPath -Destination (Join-Path $env:USERPROFILE ('.wslconfig.bak-' + $stamp)) -Force
    $bk = Get-Backups
    if ($bk.Count -gt 5) {
        $bk | Select-Object -Skip 5 | ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue }
    }
}

$lines = Merge-Config ([string[]]($text -split "`r?`n"))
Save-ConfigLines $lines.ToArray()

Write-Host ('config=' + $configPath)
Write-Host '--- new .wslconfig ---'
foreach ($line in $lines) { Write-Host ('  ' + $line) }
Restart-Wsl
Write-Host 'RESULT=applied'
