#Requires -Version 5.1
<#
.SYNOPSIS
  重启 Windows 之后的阶段 1b：安装 Ubuntu 发行版、启用 systemd、建 Linux 用户、装依赖、拷仓库。
  需要管理员。非交互，日志写到 %TEMP%\feishu-wsl-bootstrap2.log。
.NOTES
  可重复执行：已完成的步骤会跳过。
#>
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu',
    [string]$TargetUser = 'pc',
    [switch]$NoElevate
)

$ErrorActionPreference = 'Continue'
$log = Join-Path $env:TEMP 'feishu-wsl-bootstrap2.log'

# 自提权：双击桌面入口时不必手动"以管理员身份运行"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $NoElevate) {
    Write-Host '需要管理员权限（安装 WSL 发行版），正在请求提权...'
    try {
        $child = Start-Process -FilePath 'powershell.exe' -Verb RunAs -PassThru -Wait -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $PSCommandPath),
            '-Distro', ('"{0}"' -f $Distro), '-TargetUser', ('"{0}"' -f $TargetUser), '-NoElevate')
    }
    catch {
        Write-Host '提权被取消或失败，未做任何修改。' -ForegroundColor Yellow
        exit 1
    }
    Write-Host ('提权子进程结束，退出码 ' + $child.ExitCode)
    exit [int]$child.ExitCode
}

function Log([string]$text) {
    $line = '[{0}] {1}' -f (Get-Date).ToString('HH:mm:ss'), $text
    Write-Host $line
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}

function ConvertTo-WslPath([string]$Path) {
    # C:\Users\<WinUser>\...  ->  /mnt/c/Users/<WinUser>/...
    $full = [System.IO.Path]::GetFullPath($Path)
    $drive = $full.Substring(0, 1).ToLower()
    return '/mnt/' + $drive + ($full.Substring(2) -replace '\\', '/')
}

function Wsl([string[]]$arguments) {
    # wsl.exe 输出是 UTF-16LE；PowerShell 5.1 默认按 OEM(936) 解码 → 中文全乱码。
    # 只在调用期间把 Console.OutputEncoding 切到 Unicode，拿完立刻还原。
    $old = [Console]::OutputEncoding
    try {
        try { [Console]::OutputEncoding = [System.Text.Encoding]::Unicode } catch { }
        $out = (& wsl.exe @arguments 2>&1 | Out-String) -replace "`0", ''
        $code = [int]$LASTEXITCODE
    }
    finally {
        try { [Console]::OutputEncoding = $old } catch { }
    }
    return @{ text = $out.Trim(); code = $code }
}

Log "stage1b start (Distro=$Distro, user=$TargetUser)"
Log ('admin=' + ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator))

Log '1. WSL 可用性'
# 注意：Store 版 wsl.exe 的 --status 即使报"无法启动 WSL2"也可能返回 0，不能只看退出码；
# 真正可靠的就绪信号是 (a) wsl --version 成功，且 (b) 能注册/列出发行版。
$status = Wsl @('--status')
Log ('wsl --status exit=' + $status.code)
Log $status.text
$version = Wsl @('--version')
Log ('wsl --version exit=' + $version.code + ' -> ' + ($version.text -split "`r?`n" | Select-Object -First 1))

Log "2. 安装发行版 $Distro"
$list = Wsl @('-l', '-q')
$distros = @($list.text -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
Log ('已有发行版: ' + ($distros -join ', '))
if ($distros -notcontains $Distro) {
    $install = Wsl @('--install', '-d', $Distro, '--no-launch')
    Log ('wsl --install -d ' + $Distro + ' exit=' + $install.code + ' output: ' + ($install.text -replace "`r?`n", ' | '))
    # 安装可能异步落盘/首次初始化，轮询最多 30 次 × 4s
    for ($attempt = 1; $attempt -le 30; $attempt++) {
        Start-Sleep -Seconds 4
        $list = Wsl @('-l', '-q')
        $distros = @($list.text -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        if ($distros -contains $Distro) { Log ('发行版已注册（第 ' + $attempt + ' 次轮询）'); break }
    }
    Log ('发行版: ' + ($distros -join ', '))
}
if ($distros -notcontains $Distro) {
    Log "FATAL: $Distro 未注册。"
    Log '  刚启用过 WSL 功能的话必须重启 Windows 后再跑本脚本；'
    Log '  已重启仍不行时看 wsl --status 的虚拟化提示，或 wsl --list --online 换发行版名。'
    exit 4
}

Log '3. root 初始化检查'
$init = Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-lc', 'id -u')
Log ('root exit=' + $init.code + ' uid=' + $init.text)
if ($init.code -ne 0) { Log $init.text; Log 'FATAL: root 初始化失败'; exit 2 }

Log '4. 写 /etc/wsl.conf（systemd + 默认用户）'
$tempConf = Join-Path $env:TEMP 'wsl.conf.staged'
$body = "[boot]`n" + "systemd=true`n`n" + "[user]`n" + "default=$TargetUser`n`n" + "[interop]`n" + "appendWindowsPath=true`n"
[System.IO.File]::WriteAllText($tempConf, $body, (New-Object System.Text.UTF8Encoding($false)))
$copy = Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-lc', ("cp '" + (ConvertTo-WslPath $tempConf) + "' /etc/wsl.conf && cat /etc/wsl.conf"))
Log ('写 /etc/wsl.conf exit=' + $copy.code)
Log $copy.text

Log '5. 写 %USERPROFILE%\.wslconfig（全局 [boot] systemd=true，保留其它配置）'
$wslconfig = Join-Path $env:USERPROFILE '.wslconfig'
$lines = New-Object System.Collections.Generic.List[string]
if (Test-Path -LiteralPath $wslconfig) {
    foreach ($line in (Get-Content -LiteralPath $wslconfig -Encoding UTF8)) { $lines.Add($line) }
    Copy-Item -LiteralPath $wslconfig -Destination ($wslconfig + '.bak') -Force
}
$bootIndex = -1
for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i].Trim() -ieq '[boot]') { $bootIndex = $i; break } }
if ($bootIndex -lt 0) {
    if ($lines.Count -gt 0 -and $lines[$lines.Count - 1].Trim() -ne '') { $lines.Add('') }
    $lines.Add('[boot]'); $lines.Add('systemd=true')
} else {
    $end = $lines.Count
    for ($i = $bootIndex + 1; $i -lt $lines.Count; $i++) { if ($lines[$i].Trim() -match '^\[.+\]$') { $end = $i; break } }
    $found = $false
    for ($i = $bootIndex + 1; $i -lt $end; $i++) { if ($lines[$i].Trim() -match '^systemd\s*=') { $lines[$i] = 'systemd=true'; $found = $true } }
    if (-not $found) { $lines.Insert($bootIndex + 1, 'systemd=true') }
}
[System.IO.File]::WriteAllText($wslconfig, (($lines -join "`r`n") + "`r`n"), (New-Object System.Text.UTF8Encoding($false)))
Log ('已写 ' + $wslconfig)

Log '6. 重启 WSL 并等待 systemd 就绪'
Wsl @('--shutdown') | Out-Null
Start-Sleep -Seconds 4
$ready = $false
for ($attempt = 1; $attempt -le 30; $attempt++) {
    $probe = Wsl @('-d', $Distro, '--', 'bash', '-lc', 'ps -p 1 -o comm= | grep -qx systemd && echo SYSTEMD_OK')
    if ($probe.text -match 'SYSTEMD_OK') { $ready = $true; Log ('systemd 就绪（第 ' + $attempt + ' 次探测）'); break }
    Start-Sleep -Seconds 2
}
if (-not $ready) { Log 'FATAL: systemd 未就绪'; exit 3 }

Log '7. 内核与版本'
$kernel = Wsl @('-d', $Distro, '--', 'uname', '-r')
Log ('kernel=' + $kernel.text)
$ver = Wsl @('-l', '-v')
Log ("wsl -l -v:`n" + $ver.text)

Log '8. 阶段 2：WSL 内 root 装依赖 + 建用户 + 拷仓库'
$stage2 = ConvertTo-WslPath (Join-Path $PSScriptRoot 'bootstrap-stage2.sh')
$run = Wsl @('-d', $Distro, '-u', 'root', '--', 'env', "TARGET_USER=$TargetUser", 'bash', $stage2)
Write-Host $run.text
Log ('stage2 exit=' + $run.code)
foreach ($line in ($run.text -split "`r?`n")) { Add-Content -LiteralPath $log -Value $line -Encoding UTF8 }
if ($run.code -ne 0) { Log 'FATAL: 阶段 2 失败'; exit 10 }

Log 'stage1b end (OK)'
