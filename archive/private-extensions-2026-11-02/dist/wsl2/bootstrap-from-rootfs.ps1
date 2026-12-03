#Requires -Version 5.1
<#
.SYNOPSIS
  用本地 rootfs 导入 Ubuntu 发行版（绕开 wsl --install 对 raw.githubusercontent.com 的依赖）。
.DESCRIPTION
  本机 WinINET 代理 127.0.0.1:7897 无人监听，而 wsl.exe 走 WinINET，
  所以 wsl --install -d Ubuntu 报 WININET_E_CANNOT_CONNECT 拉不到 DistributionInfo.json。
  curl.exe 直连正常 → 用 curl 下 rootfs，再由 wsl --import 落地。
.PARAMETER TarPath
  本地 rootfs 归档（.tar.gz 或 .tar.xz）。
#>
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu',
    [string]$InstallLocation = 'C:\WSL\Ubuntu',
    [string]$TarPath = 'C:\WSL\downloads\noble-server-cloudimg-amd64-root.tar.xz',
    [string]$TargetUser = 'pc',
    [switch]$NoElevate
)

$ErrorActionPreference = 'Continue'
$log = Join-Path $env:TEMP 'feishu-wsl-import.log'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $NoElevate) {
    Write-Host '需要管理员权限（wsl --import），正在请求提权...'
    try {
        $child = Start-Process -FilePath 'powershell.exe' -Verb RunAs -PassThru -Wait -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $PSCommandPath),
            '-Distro', ('"{0}"' -f $Distro), '-InstallLocation', ('"{0}"' -f $InstallLocation),
            '-TarPath', ('"{0}"' -f $TarPath), '-TargetUser', ('"{0}"' -f $TargetUser), '-NoElevate')
    }
    catch { Write-Host '提权被取消。' -ForegroundColor Yellow; exit 1 }
    exit [int]$child.ExitCode
}

function Log([string]$text) {
    $line = '[{0}] {1}' -f (Get-Date).ToString('HH:mm:ss'), $text
    Write-Host $line
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}

function Wsl([string[]]$arguments) {
    $old = [Console]::OutputEncoding
    try {
        try { [Console]::OutputEncoding = [System.Text.Encoding]::Unicode } catch { }
        $out = (& wsl.exe @arguments 2>&1 | Out-String) -replace "`0", ''
        $code = [int]$LASTEXITCODE
    }
    finally { try { [Console]::OutputEncoding = $old } catch { } }
    return @{ text = $out.Trim(); code = $code }
}

function ConvertTo-WslPath([string]$Path) {
    $full = [System.IO.Path]::GetFullPath($Path)
    return '/mnt/' + $full.Substring(0, 1).ToLower() + ($full.Substring(2) -replace '\\', '/')
}

Log "import start (Distro=$Distro, location=$InstallLocation, tar=$TarPath)"

if (-not (Test-Path -LiteralPath $TarPath)) { Log "FATAL: rootfs 不存在：$TarPath"; exit 11 }
Log ('rootfs size = {0:N1} MB' -f ((Get-Item -LiteralPath $TarPath).Length / 1MB))

$existing = Wsl @('-l', '-q')
$distros = @($existing.text -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
Log ('已有发行版: ' + ($distros -join ', '))

if ($distros -contains $Distro) {
    Log "$Distro 已注册，跳过 import"
} else {
    if (Test-Path -LiteralPath $InstallLocation) {
        Log ('安装目录已存在但未注册，复用：' + $InstallLocation)
    } else {
        New-Item -ItemType Directory -Force -Path $InstallLocation | Out-Null
    }
    Log '执行 wsl --import ...'
    $import = Wsl @('--import', $Distro, $InstallLocation, $TarPath, '--version', '2')
    Log ('wsl --import exit=' + $import.code + ' :: ' + (($import.text -split "`r?`n") -join ' | '))
    if ($import.code -ne 0) {
        Log 'FATAL: import 失败。若提示格式不支持，改用 .tar.gz 归档（ubuntu-base）重试。'
        exit 12
    }
}
$after = Wsl @('-l', '-q')
$distros = @($after.text -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
Log ('发行版: ' + ($distros -join ', '))
if ($distros -notcontains $Distro) { Log 'FATAL: 导入后仍未注册'; exit 4 }

Log 'root 自检'
$uid = Wsl @('-d', $Distro, '-u', 'root', '--', 'id', '-u')
Log ('id -u -> ' + $uid.text + ' (exit=' + $uid.code + ')')
if ($uid.code -ne 0) { Log $uid.text; Log 'FATAL: 发行版无法启动'; exit 2 }

Log '检查 systemd 与 python3（cloud rootfs 应自带；ubuntu-base 则没有）'
$probe = Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-lc', 'ls -l /usr/lib/systemd/systemd 2>/dev/null; command -v python3 || echo NO_PYTHON3; command -v systemctl || echo NO_SYSTEMCTL')
Log ("probe: `n" + $probe.text)

Log '关闭 cloud-init（无 cloud 数据源时会拖慢启动）'
$cloudInit = Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-lc', 'touch /etc/cloud/cloud-init.disabled 2>/dev/null; echo done')
Log ('cloud-init disable exit=' + $cloudInit.code)

Log '写 /etc/wsl.conf（先只开 systemd；default user 由阶段 2 建好后再补）'
$conf = Join-Path $env:TEMP 'wsl.conf.import'
$body = "[boot]`n" + "systemd=true`n`n" + "[interop]`n" + "appendWindowsPath=true`n"
[System.IO.File]::WriteAllText($conf, $body, (New-Object System.Text.UTF8Encoding($false)))
$copy = Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-lc', ("cp '" + (ConvertTo-WslPath $conf) + "' /etc/wsl.conf && cat /etc/wsl.conf"))
Log ('写 /etc/wsl.conf exit=' + $copy.code)
Log $copy.text

Log '重启发行版并验证 systemd 是否 PID 1'
Wsl @('--shutdown') | Out-Null
Start-Sleep -Seconds 4
$ready = $false
for ($attempt = 1; $attempt -le 20; $attempt++) {
    $p = Wsl @('-d', $Distro, '--', 'bash', '-lc', 'ps -p 1 -o comm=')
    if ($p.text -match 'systemd') { $ready = $true; Log ('systemd 就绪（第 ' + $attempt + ' 次探测）'); break }
    Start-Sleep -Seconds 2
}
if (-not $ready) { Log 'FATAL: systemd 未成为 PID 1（rootfs 可能缺 systemd，改用 cloud rootfs 或 apt install systemd）'; exit 3 }

Log '调用阶段 2（依赖 + 用户 + 拷仓库 + lark-cli）'
$stage2 = ConvertTo-WslPath (Join-Path $PSScriptRoot 'bootstrap-stage2.sh')
$run = Wsl @('-d', $Distro, '-u', 'root', '--', 'env', "TARGET_USER=$TargetUser", 'bash', $stage2)
Write-Host $run.text
foreach ($line in ($run.text -split "`r?`n")) { Add-Content -LiteralPath $log -Value $line -Encoding UTF8 }
Log ('stage2 exit=' + $run.code)
if ($run.code -ne 0) { Log 'FATAL: 阶段 2 失败'; exit 10 }

Log '补 [user] default 并重启发行版'
$addUser = Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-lc', ("grep -q '^\[user\]' /etc/wsl.conf || printf '\n[user]\ndefault=" + $TargetUser + "\n' >> /etc/wsl.conf; cat /etc/wsl.conf"))
Log ('[user] default exit=' + $addUser.code)
Log $addUser.text
Wsl @('--shutdown') | Out-Null
Start-Sleep -Seconds 3
$who = Wsl @('-d', $Distro, '--', 'bash', '-lc', 'whoami; ps -p 1 -o comm=; python3 --version; node --version; command -v lark-cli')
Log ("自检: `n" + $who.text)

Log 'import done'
exit 0
