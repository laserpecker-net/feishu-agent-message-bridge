#Requires -Version 5.1
<#
.SYNOPSIS
  Windows → WSL2 前置引导（阶段 1，需管理员）。与 install-windows.ps1 等价，但：
    * 全程非交互（不用 Read-Host），结果写日志，便于 DSH 会话读取；
    * 显式用 DISM 启用两个可选功能，退出码 3010 明确表示"需要重启"；
    * 只装 WSL2 与 Ubuntu 发行版，不启动发行版、不建用户（阶段 2 处理）。
#>
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu',
    [int]$NoRestart = 1
)

$ErrorActionPreference = 'Continue'
$log = Join-Path $env:TEMP 'feishu-wsl-bootstrap.log'
$summary = [ordered]@{ started = (Get-Date).ToString('s'); user = "$env:USERDOMAIN\$env:USERNAME"; steps = @() }

function Log([string]$text) {
    $line = '[{0}] {1}' -f (Get-Date).ToString('HH:mm:ss'), $text
    Write-Host $line
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}

function Step([string]$name, [scriptblock]$body) {
    Log "=== $name ==="
    $code = 0
    try { & $body; $code = if ($LASTEXITCODE -ne $null) { [int]$LASTEXITCODE } else { 0 } }
    catch { Log ("EXCEPTION: " + $_.Exception.Message); $code = -1 }
    Log ("exit=$code (" + $name + ")")
    $summary.steps += [ordered]@{ step = $name; exit = $code }
    return $code
}

Log "bootstrap stage1 start; log=$log"
Log ("admin=" + ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator))
Log ("build=" + (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').CurrentBuildNumber)

# 1) 显式启用两个可选功能（wsl --install 内部也做这两步，这里为了拿到确定的退出码 3010）
Step 'dism: Microsoft-Windows-Subsystem-Linux' {
    dism.exe /online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart
} | Out-Null

Step 'dism: VirtualMachinePlatform' {
    dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
} | Out-Null

# 2) 装 WSL 本体（内核对 24H2 是 Store 包；--no-distribution 表示先不装发行版）
Step 'wsl --install --no-distribution' {
    wsl.exe --install --no-distribution
} | Out-Null

# 3) 更新到最新 WSL（拿内核 + 新 CLI）
Step 'wsl --update' {
    wsl.exe --update
} | Out-Null

$status = & wsl.exe --status 2>&1 | Out-String
Log ('wsl --status: ' + ($status -replace "`0", '').Trim())
$summary.wsl_status_ok = ($LASTEXITCODE -eq 0)

# 4) 只有在 WSL 已可用时才尝试装发行版（否则等重启后阶段 1b 再跑）
if ($LASTEXITCODE -eq 0) {
    Step "wsl --install -d $Distro --no-launch" {
        wsl.exe --install -d $Distro --no-launch
    } | Out-Null

    $distros = (& wsl.exe -l -q 2>$null | Out-String) -replace "`0", ''
    Log ("wsl -l -q: " + (($distros -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ }) -join ', '))
    $summary.distros = @($distros -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}
else {
    Log 'WSL 尚不可用：需要重启 Windows 后执行阶段 1b / 阶段 2。'
}

$summary.finished = (Get-Date).ToString('s')
$summary | ConvertTo-Json -Depth 4 | Add-Content -LiteralPath $log -Encoding UTF8
Log 'bootstrap stage1 end'
