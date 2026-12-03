#Requires -Version 5.1
<#
.SYNOPSIS
  离线安装包 STEP 01：装前置环境（WSL2 + Ubuntu + systemd + Node + lark-cli + Windows OpenSSH Server）。

.DESCRIPTION
  这是「装」的那一步，对应仓库安装器的 -Mode Prereq。本脚本**不重写安装逻辑**：
    1) 先跑 STEP 00 自检（同一个 preflight.ps1：机器事实 + 载荷 sha256），不合格就不动手；
    2) 解除 payload 里 MSI 的 MOTW（从网络共享/邮件来的文件会被 SmartScreen 拦）；
    3) 调 repo\dist\wsl2\install-windows.ps1 -Mode Prereq -PayloadDir <包内 payload>，
       下载/安装策略全部由安装器决定（有载荷就离线用，缺了才联网）；
    4) 用安装器的退出码说话，最后打印一行回执。

  不做的事：不装 bridge（不写 ~/.feishu-personal-agent）、不登录飞书、不写飞书身份、不碰你已有的
  Ubuntu 发行版和数据。装完这台机器是「准备好的空机器」。

  没有转录日志是**故意的**：安装过程会问一次 Ubuntu 用户密码（SecureString），转录文件可能
  把交互内容落盘。要留证据请用安装器自己写到桌面的 Markdown 报告。

.PARAMETER Distro
  WSL 发行版名，默认 Ubuntu。已有同名发行版时只做幂等校验，不会重建。

.PARAMETER DistroRoot
  离线导入发行版的落盘目录，默认 <系统盘>:\WSL\<Distro>。必须是本地盘（不能是 \\ 开头的共享路径）。

.PARAMETER SkipOpenSsh
  不装 Windows OpenSSH Server（你另有远程通道时用）。

.PARAMETER AllowLanSsh
  装 OpenSSH 时防火墙额外放行本机所在局域网（默认只放行 Tailscale 网段）。

.PARAMETER SkipHash
  跳过载荷 sha256 校验（不推荐；只在急着装、且已经单独核过哈希时用）。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run-prereq.ps1
#>
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu',
    [string]$DistroRoot = '',
    [switch]$SkipOpenSsh,
    [switch]$AllowLanSsh,
    [switch]$SkipHash,
    [string]$PayloadDir = ''
)

$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

$PackageRoot = Split-Path -Parent $PSScriptRoot
if (-not $PayloadDir) { $PayloadDir = Join-Path $PackageRoot 'payload' }
$Installer = Join-Path $PackageRoot 'repo\dist\wsl2\install-windows.ps1'
$Preflight = Join-Path $PSScriptRoot 'preflight.ps1'

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "=== $Text ===" -ForegroundColor Cyan
}
function Write-Ok([string]$Text) { Write-Host "  [ok]   $Text" -ForegroundColor Green }
function Write-Fail([string]$Text) { Write-Host "  [fail] $Text" -ForegroundColor Red }

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Resolve-ExitAction([int]$Code) {
    # 退出码的**含义**只在 repo\dist\wsl2\README.md §3.2 定义一次（包里带的就是那份快照）。
    # 这里只给「现在该干什么」，不复制那张表。
    switch ($Code) {
        0 { return '前置环境已就绪。下一步：右键 02-验收（不需要管理员运行）.cmd（或直接装 bridge，见 README 末节）。' }
        3010 { return '这次安装改了 Windows 功能，需要重启这台电脑，然后原样再运行一次 01（已完成的步骤会自动跳过）。' }
        1 { return '提权或参数问题：确认是「右键 -> 以管理员身份运行」，且没有手工敲错参数。' }
        2 { return 'Windows/WSL 前置没满足：看上面最后一段 [fail]（Windows 版本、虚拟化、WSL、发行版、sshd 之一）。' }
        3 { return 'systemd 没起来：看上面 [fail] 那段与 README 排错表「systemd 未就绪」。' }
        4 { return '代码落位/补丁问题：包的 repo\ 不完整，重新从 NAS 整个复制一次。' }
        5 { return '拿不到飞书 open_id —— 只装前置环境时不该出现，出现说明跑成了 -Mode Install，请报告。' }
        6 { return '依赖安装失败：看上面 setup.sh 打印的排查项（apt/Node/lark-cli 三者之一）。' }
        7 { return '体检未通过：上面每一条 [fail] 就是没装好的一项，按它后面的提示处理。' }
        8 { return '保活/计划任务失败 —— 只装前置环境时不该出现，请报告。' }
        default { return ("未见过的退出码 {0}：把上面全部输出原样发回给对接人。" -f $Code) }
    }
}

Write-Host '============================================================' -ForegroundColor Cyan
Write-Host ' feishu-bridge Windows 前置环境安装包：STEP 01 安装（管理员）' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan

# ---------------------------------------------------------------- 0. 守卫
Write-Step '0. 守卫：权限 / 路径 / 安装器'
$isUnc = $PackageRoot.TrimStart() -like '\\*'
if ($isUnc) {
    Write-Fail "包在网络共享上（$PackageRoot）：先把这个文件夹整个复制到本机磁盘（例如 D:\feishu-kit）再运行。"
    Write-Host ('PREREQ_DONE host={0} distro={1} exit=2 stage=guard' -f $env:COMPUTERNAME, $Distro) -ForegroundColor Cyan
    exit 2
}
if (-not (Test-Administrator)) {
    Write-Fail '不是管理员：请右键 -> 以管理员身份运行（要装 WSL 与 sshd，必须要管理员）。'
    exit 1
}
foreach ($required in @($Installer, $Preflight, (Join-Path $PackageRoot 'payload\ubuntu\noble-wsl-amd64.wsl'))) {
    if (-not (Test-Path -LiteralPath $required)) {
        Write-Fail ("缺文件：{0}" -f $required)
        Write-Fail '这个包不完整：重新从 NAS 整个复制一次（别只拷一部分）。'
        exit 2
    }
}
Write-Ok "管理员 / 本地路径 / 安装器在位：$Installer"

# ---------------------------------------------------------------- 1. 自检门禁
Write-Step '1. 先跑 STEP 00 自检（同一份 preflight.ps1，不通过就不动手）'
$preflightArgs = @{ PayloadDir = $PayloadDir }
if ($SkipHash) { $preflightArgs['SkipHash'] = $true }
# 同一个会话里直接调（不另开 powershell 进程）：PS 5.1 里 `& script.ps1` 中的 exit 只结束
# 那个脚本并把码留给 $LASTEXITCODE，调用方继续跑 —— 见 docs/HISTORY.md §8「踩坑 3」。
$LASTEXITCODE = $null
& $Preflight @preflightArgs
$preflightCode = $LASTEXITCODE
if ($null -eq $preflightCode) { $preflightCode = 1 }
if ($preflightCode -ne 0) {
    Write-Step '安装未开始'
    Write-Fail ("自检不合格（exit {0}）：上面每一条 [fail] 都给了「下一步」，先处理它们。" -f $preflightCode)
    Write-Host ('PREREQ_DONE host={0} exit={1} stage=preflight' -f $env:COMPUTERNAME, $preflightCode) -ForegroundColor Cyan
    exit $preflightCode
}
Write-Ok '自检通过，开始装前置环境'

# ---------------------------------------------------------------- 2. 解除 MOTW
Write-Step '2. 解除 payload 里 MSI 的「来自网络」标记（否则 SmartScreen 会拦静默安装）'
$msis = @(Get-ChildItem -LiteralPath (Join-Path $PayloadDir 'windows') -Filter '*.msi' -File -ErrorAction SilentlyContinue)
if ($msis.Count -eq 0) {
    Write-Ok '没有 MSI 需要处理（这台机器已具备 WSL 与 sshd 时不走 MSI 分支）'
}
else {
    foreach ($msi in $msis) {
        try {
            Unblock-File -LiteralPath $msi.FullName -ErrorAction Stop
            Write-Ok ("已解除：{0}" -f $msi.Name)
        }
        catch {
            Write-Ok ("{0}：本来就没有标记（{1}）" -f $msi.Name, $_.Exception.Message)
        }
    }
}

# ---------------------------------------------------------------- 3. 调用安装器
Write-Step '3. 调用安装器 -Mode Prereq（离线优先：有载荷用载荷，缺了才联网）'
Write-Host '  将要发生（按依赖顺序，已完成的步骤会跳过）：'
Write-Host '    A 环境   ：Windows 版本/WSL2/发行版/普通用户/systemd'
Write-Host '    B 代码   ：把 repo\ 复制进 WSL2 的 ext4 家目录'
Write-Host '    C 依赖   ：apt 基础包 -> Node >=18 -> lark-cli（有载荷就不联网）'
Write-Host '    D OpenSSH：Windows OpenSSH Server（不想开就加 -SkipOpenSsh）'
Write-Host '    E 体检   ：逐项断言，任一不过就退出码 7'
Write-Host ''
# 参数用**哈希表**（具名 splat），不是数组：PS 5.1 里数组 splat `@('-Mode','Prereq')` 是按位置传参，
# '-Mode' 会被当成 $Mode 的值 → "The argument "-Mode" does not belong to the set …"，安装器一行都没跑（真机踩过）。
$installerArgs = @{ Mode = 'Prereq'; Distro = $Distro; PayloadDir = $PayloadDir; NoElevate = $true }
if ($DistroRoot) { $installerArgs['DistroRoot'] = $DistroRoot }
if ($SkipOpenSsh) { $installerArgs['SkipOpenSsh'] = $true }
if ($AllowLanSsh) { $installerArgs['AllowLanSsh'] = $true }
Write-Host ("  安装器参数：{0}" -f (($installerArgs.GetEnumerator() | Sort-Object Key | ForEach-Object { '-{0} {1}' -f $_.Key, $_.Value }) -join ' ')) -ForegroundColor DarkGray
Write-Host ''
# 同进程调用（不另开 powershell 进程）：安装器结尾的 `exit` 只结束它自己，退出码在 $LASTEXITCODE。
$LASTEXITCODE = $null
& $Installer @installerArgs
$code = $LASTEXITCODE
if ($null -eq $code) { $code = 1 }

# ---------------------------------------------------------------- 4. 收尾
Write-Step '4. 结果'
if ($code -eq 0) {
    Write-Host ("  {0}" -f (Resolve-ExitAction -Code $code)) -ForegroundColor Green
    Write-Ok '桌面上会有一份 `feishu-bridge-install-*.md` 报告（含每一阶段的结论），别删，报障时要用'
}
else {
    Write-Fail ("安装器退出码 {0}" -f $code)
    Write-Host ("  {0}" -f (Resolve-ExitAction -Code $code)) -ForegroundColor Yellow
    Write-Host '  权威的退出码含义表（只此一处）：repo\dist\wsl2\README.md 第 3.2 节'
}
Write-Host ''
Write-Host ('PREREQ_DONE host={0} distro={1} exit={2}' -f $env:COMPUTERNAME, $Distro, $code) -ForegroundColor Cyan
exit $code
