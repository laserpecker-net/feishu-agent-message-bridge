#Requires -Version 5.1
<#
.SYNOPSIS
  离线安装包 STEP 00：装之前先看清楚这台机器（只读，不改任何东西）。

.DESCRIPTION
  这是「先跑这个」，回答三个问题：
    1) 这台机器现在是什么状态（Windows/WSL/虚拟化/磁盘/22 端口/sshd）；
    2) 这一个包是不是完整的（逐个文件比 payload\SHA256SUMS，缺一个/坏一个都算 bad）；
    3) 从这里跑合不合适（网络共享路径一律不合格，必须先复制到本地盘）。

  本脚本**只读**：查状态、算哈希、读服务状态，不装任何东西、不写注册表、不改 WSL。
  真正的安装断言在 01 的 E 阶段（= 02 验收调的 -Mode PrereqCheck），本脚本不重复实现那套断言：
  这里只报「机器事实 + 包完整性」，避免同一事实有两处定义。

  最后一行是机器可读回执，形如：
      PREFLIGHT ok=18 warn=1 bad=0
  bad=0 才继续跑 01。bad>0 时退出码 2，并逐条打印「下一步」。

.PARAMETER PayloadDir
  载荷目录，默认 <包根>\payload。

.PARAMETER SkipHash
  跳过 sha256 校验（只想快速看机器信息时用）。**正式安装前不要跳过**。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\preflight.ps1
#>
[CmdletBinding()]
param(
    [string]$PayloadDir = '',
    [switch]$SkipHash
)

$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

$PackageRoot = Split-Path -Parent $PSScriptRoot
if (-not $PayloadDir) { $PayloadDir = Join-Path $PackageRoot 'payload' }

$script:OkCount = 0
$script:WarnCount = 0
$script:BadCount = 0
$script:BadItems = New-Object System.Collections.Generic.List[string]

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "=== $Text ===" -ForegroundColor Cyan
}
function Write-Pass([string]$Text) {
    $script:OkCount++
    Write-Host "  [ok]   $Text" -ForegroundColor Green
}
function Write-WarnLine([string]$Text) {
    $script:WarnCount++
    Write-Host "  [warn] $Text" -ForegroundColor Yellow
}
function Write-Fail([string]$Text, [string]$Next) {
    $script:BadCount++
    $script:BadItems.Add(("{0}  ->  {1}" -f $Text, $Next))
    Write-Host "  [fail] $Text" -ForegroundColor Red
    Write-Host "         下一步：$Next" -ForegroundColor Red
}

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# wsl.exe 的输出是 UTF-16LE，PowerShell 5.1 按控制台编码解码会夹一堆 NUL：
# 统一去掉不可打印字符再判断，避免「明明装好了却匹配不上」。
function Invoke-Capture {
    param([string]$Exe, [string[]]$Arguments, [int]$TimeoutSec = 60)
    $result = New-Object psobject -Property @{ Code = -1; Out = '' }
    try {
        # 2>&1 收来的 stderr 是 ErrorRecord，Out-String 会渲染成「所在位置/CategoryInfo/
        # NativeCommandError」一大块。wsl.exe 的告警就在 stderr 上，这里先降级成纯文本。
        $raw = & $Exe @Arguments 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message }
            else { [string]$_ }
        } | Out-String
        $result.Code = $LASTEXITCODE
        $result.Out = ([string]$raw) -replace "`0", ''
    }
    catch {
        $result.Code = -1
        $result.Out = $_.Exception.Message
    }
    return $result
}

function Get-FreeGB([string]$DriveLetter) {
    try {
        $disk = Get-CimInstance Win32_LogicalDisk -Filter ("DeviceID='{0}:'" -f $DriveLetter) -ErrorAction Stop
        if ($disk) { return [math]::Round($disk.FreeSpace / 1GB, 1) }
    }
    catch { }
    return -1
}

Write-Host '============================================================' -ForegroundColor Cyan
Write-Host ' feishu-bridge Windows 前置环境安装包：STEP 00 自检（只读）' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host (" 包路径：{0}" -f $PackageRoot)

# ---------------------------------------------------------------- 1. 从哪里跑
Write-Step '1. 运行位置与权限'
$isUnc = $PackageRoot.TrimStart() -like '\\*'
if ($isUnc) {
    Write-Fail "包在网络共享上（$PackageRoot）" '把这个文件夹整个复制到本机磁盘（例如 D:\feishu-kit），再从那里运行；在共享里直接装会碰到提权与路径问题。'
}
else {
    Write-Pass "包在本机磁盘：$PackageRoot"
}
if (Test-Administrator) {
    Write-Pass '当前是管理员'
}
else {
    Write-Fail '当前不是管理员' '右键这个文件 -> 以管理员身份运行（01 装 WSL/sshd 必须要管理员）。'
}

# ---------------------------------------------------------------- 2. 系统事实
Write-Step '2. Windows 与虚拟化'
$build = 0
$caption = '未知'
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    $build = [int]$os.BuildNumber
    $caption = $os.Caption
}
catch { }
if ($build -ge 19041) {
    Write-Pass "Windows：$caption build $build"
}
else {
    Write-Fail "Windows build $build 过低（$caption）" 'WSL2 需要 Windows 10 2004+（build >= 19041）或 Windows 11；这台装不了。'
}

$hypervisor = $null
try {
    $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop
    $hypervisor = [bool]$cs.HypervisorPresent
}
catch { }
if ($hypervisor -eq $true) {
    Write-Pass '虚拟化：Hypervisor 已呈现（VT-x/AMD-V 可用）'
}
elseif ($hypervisor -eq $false) {
    Write-WarnLine '虚拟化：Hypervisor 未呈现。可能是 BIOS 里 VT-x/AMD-V 没开（WSL2 起不来），也可能只是当前没启用 Hyper-V 功能（01 会去启用）。请顺手在「任务管理器 -> 性能 -> CPU」确认「虚拟化： 已启用」。'
}
else {
    Write-WarnLine '虚拟化：读不到状态（继续装，01 会在起发行版时暴露真实结果）'
}

$psVersion = $PSVersionTable.PSVersion.ToString()
$codePage = '未知'
try { $codePage = [Console]::OutputEncoding.CodePage } catch { }
Write-Pass "PowerShell $psVersion / 输出代码页 $codePage"

# ---------------------------------------------------------------- 3. WSL 现状
Write-Step '3. WSL 现状'
$wslCmd = Get-Command wsl.exe -ErrorAction SilentlyContinue
if (-not $wslCmd) {
    Write-WarnLine '没有 wsl.exe：01 会先启用「适用于 Linux 的 Windows 子系统」和「虚拟机平台」两个功能（可能要重启一次）。'
}
else {
    $wslVersion = Invoke-Capture -Exe 'wsl.exe' -Arguments @('--version')
    if ($wslVersion.Code -eq 0 -and $wslVersion.Out -match '\d+\.\d+') {
        # wsl.exe 的 --version 输出是 UTF-16，中间会夹 NUL：只取版本号，别把整行原样打出来（会乱码）。
        $versionMatch = [regex]::Match($wslVersion.Out, '(\d+\.\d+\.\d+\.\d+)')
        $versionText = if ($versionMatch.Success) { $versionMatch.Groups[1].Value } else { '已安装（版本号解析不出，非致命）' }
        Write-Pass ("WSL 已安装：{0}" -f $versionText)
    }
    else {
        Write-WarnLine 'wsl --version 不可用（旧版 inbox WSL 就这样，属正常）：01 会走离线 import 路径，必要时用包里的 MSI 升级 WSL。'
    }

    $list = Invoke-Capture -Exe 'wsl.exe' -Arguments @('-l', '-q')
    $distros = @()
    if ($list.Code -eq 0) {
        $distros = @(($list.Out -split "`r?`n") | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    }
    if ($distros.Count -gt 0) {
        Write-Pass ("已注册发行版：{0}" -f ($distros -join ', '))
        if ($distros -contains 'Ubuntu') {
            Write-Pass 'Ubuntu 已注册：01 的 A 阶段会跳过 import，只做幂等校验'
        }
        else {
            Write-WarnLine "没有名为 Ubuntu 的发行版（现有：$($distros -join ', ')）：01 会新建。若你想用已有发行版，请改用 01-preflight? 见 README 的 -Distro 参数。"
        }
    }
    else {
        Write-WarnLine '还没有任何发行版：01 会从包里的 noble-wsl-amd64.wsl 导入 Ubuntu（不联网）。'
    }
}

# ---------------------------------------------------------------- 4. 磁盘
Write-Step '4. 磁盘空间（WSL2 发行版 + Node + lark-cli 约需 5 GB，建议 >= 10 GB）'
$systemDrive = if ($env:SystemDrive) { $env:SystemDrive.TrimEnd(':') } else { 'C' }
$freeSystem = Get-FreeGB -DriveLetter $systemDrive
if ($freeSystem -lt 0) {
    Write-WarnLine "读不到 ${systemDrive}: 的剩余空间"
}
elseif ($freeSystem -ge 10) {
    Write-Pass ("{0}: 剩余 {1} GB" -f $systemDrive, $freeSystem)
}
elseif ($freeSystem -ge 5) {
    Write-WarnLine ("{0}: 只剩 {1} GB（够装但很紧，建议先清出 10 GB）" -f $systemDrive, $freeSystem)
}
else {
    Write-Fail ("{0}: 只剩 {1} GB（不够 5 GB）" -f $systemDrive, $freeSystem) '清理磁盘后再跑，否则 WSL2 装到一半会失败。'
}

# ---------------------------------------------------------------- 5. 22 端口与 sshd
Write-Step '5. 远程协助通道（Windows OpenSSH Server）'
$sshd = Get-Service -Name 'sshd' -ErrorAction SilentlyContinue
if ($sshd -and $sshd.Status -eq 'Running') {
    Write-Pass ("sshd：Running / {0}（01 会跳过安装）" -f $sshd.StartType)
}
elseif ($sshd) {
    Write-WarnLine ("sshd：已安装但 {0}（01 会启动并设为自启）" -f $sshd.Status)
}
else {
    Write-WarnLine 'sshd：未安装（01 的 D 阶段会装 Windows OpenSSH Server；不想开就说 -SkipOpenSsh，但以后就没法远程帮你排查）'
}
$port22Busy = $false
try {
    $client = New-Object Net.Sockets.TcpClient
    $iar = $client.BeginConnect('127.0.0.1', 22, $null, $null)
    $port22Busy = $iar.AsyncWaitHandle.WaitOne(2000) -and $client.Connected
    $client.Close()
}
catch { $port22Busy = $false }
if ($port22Busy) {
    Write-WarnLine '本机 127.0.0.1:22 已有人在听。注意：WSL 活着时 wslrelay 也会占 22，所以「连得上」不代表 Windows sshd 在跑——真正的判据是 01/02 里读 SSH banner。'
}
else {
    Write-Pass '本机 127.0.0.1:22 目前空闲（01 装好 sshd 后会在 listen）'
}

# ---------------------------------------------------------------- 6. 载荷完整性
Write-Step '6. 离线载荷完整性（没网也能装，全靠这一节为真）'
$required = @(
    @{ Path = 'repo\dist\wsl2\install-windows.ps1'; What = '安装器' },
    @{ Path = 'repo\dist\wsl2\setup.sh'; What = 'WSL 内依赖脚本' },
    @{ Path = 'payload\ubuntu\noble-wsl-amd64.wsl'; What = 'Ubuntu 24.04 WSL 镜像' },
    @{ Path = 'payload\node\node-v22.23.4-linux-x64.tar.xz'; What = 'Node 22' },
    @{ Path = 'payload\windows\OpenSSH-Win64-v10.4.0.0.msi'; What = 'OpenSSH MSI' }
)
if ($isUnc) {
    Write-WarnLine '包在共享上：这一节只做存在性检查，跳过哈希（哈希要在本地盘上算才有意义）'
    $SkipHash = $true
}
foreach ($item in $required) {
    $full = Join-Path $PackageRoot $item.Path
    if (Test-Path -LiteralPath $full) {
        $sizeMb = [math]::Round((Get-Item -LiteralPath $full).Length / 1MB, 1)
        Write-Pass ("{0}：{1} MB" -f $item.What, $sizeMb)
    }
    else {
        Write-Fail ("缺文件：{0}" -f $item.Path) '这个包不完整，重新从 NAS 整个复制一次（别只拷一部分）。'
    }
}
# 按形态匹配（windows\wsl.*.x64.msi），不把版本号写死：换 MSI 版本时这里不该跟着改。
$wslMsi = @(Get-ChildItem -Path (Join-Path $PayloadDir 'windows\wsl.*.x64.msi') -File -ErrorAction SilentlyContinue | Sort-Object Name)
if ($wslMsi.Count -gt 0) {
    Write-Pass ("WSL MSI 在位：{0}（WSL 缺失时用它离线安装）" -f $wslMsi[0].Name)
}
else {
    Write-WarnLine '没有 WSL MSI（windows\wsl.*.x64.msi）：这台如果已经有可用的 WSL 就不影响；没有则需要联网装 WSL。'
}

$sumsFile = Join-Path $PayloadDir 'SHA256SUMS'
if (-not (Test-Path -LiteralPath $sumsFile)) {
    Write-Fail '缺 payload\SHA256SUMS（无法证明载荷没坏）' '重新从 NAS 整个复制一次。'
}
elseif (-not $SkipHash) {
    $lines = @(Get-Content -LiteralPath $sumsFile -Encoding UTF8 | Where-Object { $_ -match '\S' })
    $hashBad = 0
    $hashOk = 0
    Write-Host ("  正在逐个校验 {0} 个文件（约 800 MB，本地盘约 5-15 秒）..." -f $lines.Count)
    foreach ($line in $lines) {
        $trimmed = $line.Trim()
        if ($trimmed -notmatch '^([0-9a-fA-F]{64})\s+\*?(.+)$') { continue }
        $expected = $Matches[1].ToLower()
        $relative = $Matches[2].Trim()
        $full = Join-Path $PayloadDir ($relative -replace '/', '\')
        if (-not (Test-Path -LiteralPath $full)) {
            $hashBad++
            Write-Fail ("载荷缺文件：{0}" -f $relative) '重新从 NAS 整个复制一次。'
            continue
        }
        try {
            $actual = (Get-FileHash -LiteralPath $full -Algorithm SHA256).Hash.ToLower()
            if ($actual -eq $expected) { $hashOk++ }
            else {
                $hashBad++
                Write-Fail ("载荷校验失败：{0}（期望 {1}...，实际 {2}...）" -f $relative, $expected.Substring(0, 12), $actual.Substring(0, 12)) '复制过程损坏了，重新从 NAS 拷这一个文件（或整个包）。'
            }
        }
        catch {
            $hashBad++
            Write-Fail ("读不了载荷：{0}（{1}）" -f $relative, $_.Exception.Message) '检查磁盘/权限后重试。'
        }
    }
    if ($hashBad -eq 0) {
        Write-Pass ("载荷 {0} 个文件 sha256 全部匹配" -f $hashOk)
    }
}
else {
    Write-WarnLine '按 -SkipHash 跳过了 sha256 校验（正式安装前别跳过）'
}

# ---------------------------------------------------------------- 汇总
Write-Step '汇总'
Write-Host ("  包版本：{0}" -f (Get-Content -LiteralPath (Join-Path $PackageRoot 'VERSION.txt') -ErrorAction SilentlyContinue | Select-Object -First 1))
if ($script:BadCount -gt 0) {
    Write-Host ''
    Write-Host '  有不合格项，先处理它们，别往下跑 01：' -ForegroundColor Red
    $index = 0
    foreach ($bad in $script:BadItems) {
        $index++
        Write-Host ("   {0}) {1}" -f $index, $bad) -ForegroundColor Red
    }
}
Write-Host ''
Write-Host ("PREFLIGHT ok={0} warn={1} bad={2}" -f $script:OkCount, $script:WarnCount, $script:BadCount) -ForegroundColor Cyan
if ($script:BadCount -gt 0) {
    exit 2
}
Write-Host '  下一步：右键 01-装前置环境（右键以管理员运行）.cmd -> 以管理员身份运行。' -ForegroundColor Green
exit 0
