#Requires -Version 5.1
<#
.SYNOPSIS
  离线安装包 STEP 02：验收前置环境（只读，不需要管理员）。

.DESCRIPTION
  调 repo\dist\wsl2\install-windows.ps1 -Mode PrereqCheck：那是**同一份**断言实现
  （01 最后一步用的就是它），本脚本不另写一套判断。这里只负责：
    · 说明在验什么；
    · 把结论翻译成「该做什么」；
    · 打印一行回执，方便把结果发回给对接人。

  只读：不改文件、不装东西、不重启服务、不需要管理员。

.PARAMETER Distro
  WSL 发行版名，默认 Ubuntu。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\verify.ps1
#>
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu'
)

$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

$PackageRoot = Split-Path -Parent $PSScriptRoot
$Installer = Join-Path $PackageRoot 'repo\dist\wsl2\install-windows.ps1'

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "=== $Text ===" -ForegroundColor Cyan
}
function Write-Ok([string]$Text) { Write-Host "  [ok]   $Text" -ForegroundColor Green }
function Write-Fail([string]$Text) { Write-Host "  [fail] $Text" -ForegroundColor Red }

Write-Host '============================================================' -ForegroundColor Cyan
Write-Host ' feishu-bridge Windows 前置环境安装包：STEP 02 验收（只读）' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan

if (-not (Test-Path -LiteralPath $Installer)) {
    Write-Fail ("缺文件：{0}（包不完整，重新从 NAS 整个复制一次）" -f $Installer)
    Write-Host ('VERIFY host={0} distro={1} exit=2' -f $env:COMPUTERNAME, $Distro) -ForegroundColor Cyan
    exit 2
}

Write-Step '验收项（与 01 的 E 阶段完全同一套断言）'
Write-Host '  WSL 内：pid1=systemd、普通用户 uid>=1000、python3/sqlite3/curl/git/npm/lark-cli 都在、Node >= 18'
Write-Host '  Windows：sshd 服务在跑、22 端口有真的 SSH banner（不是 WSL 转发）'
Write-Host ''

# 同进程调用：PS 5.1 里 `& script.ps1` 的 exit 只结束那个脚本、退出码留在 $LASTEXITCODE，
# 所以不另开 powershell 进程（见 docs/HISTORY.md §8「踩坑 3」）。
$LASTEXITCODE = $null
& $Installer -Mode PrereqCheck -Distro $Distro
$code = $LASTEXITCODE
if ($null -eq $code) { $code = 1 }

Write-Step '结果'
if ($code -eq 0) {
    Write-Ok '前置环境全部就绪（上面每条 [ok] 都是断言通过的证据）'
    Write-Host '  下一步：装 bridge 服务（不在本包里），按 repo\dist\wsl2\README.md 的 -Mode Install 一节做。' -ForegroundColor Green
}
elseif ($code -eq 7) {
    Write-Fail '有断言没过：上面每条 [fail] 就是没装好的一项，按它括号里的提示回到 01。'
}
else {
    Write-Fail ("验收器退出码 {0}：多半是这台机器读不到 WSL（还没装，或 WSL 没起来）。" -f $code)
}
Write-Host ''
Write-Host ('VERIFY host={0} distro={1} exit={2}' -f $env:COMPUTERNAME, $Distro, $code) -ForegroundColor Cyan
exit $code
