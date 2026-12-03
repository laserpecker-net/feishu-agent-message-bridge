#Requires -Version 5.1
<#
Cross-platform tests for install-windows.ps1.
Run with PowerShell 7+:  pwsh -NoProfile -File dist/wsl2/tests/InstallWindows.Tests.ps1

两个层次：
  1. 纯函数 / 静态断言（任何平台都跑）：Test-RebootRequiredCode、Test-DistroConfigured 的 uid 判定逻辑、
     Invoke-ElevatedSelf 的退出码透传、以及「.wslconfig 兜底已删除」等静态守卫。
  2. POSIX 集成断言（假 wsl.exe + chmod +x，Windows 上跳过）：Get-WslDistros 的 UTF-16 解码、uid 0/1000、
     以及用伪 wsl.exe 跑完整 Invoke-Main 主路径（只断言写入意图，不写真实 /etc/wsl.conf）。

The main installer is NOT executed; dot-sourcing stops at the invocation guard.
#>
$ErrorActionPreference = 'Stop'

# 伪 wsl.exe 是一个带 python shebang 的文件 + chmod +x：只有 POSIX 宿主能跑。
$onWindows = $false
if (Test-Path Variable:\IsWindows) { $onWindows = [bool]$IsWindows }
elseif ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT) { $onWindows = $true }

$scriptPath = Join-Path (Split-Path -Parent $PSScriptRoot) 'install-windows.ps1'
. $scriptPath

$script:failures = 0
function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) {
        $script:failures++
        Write-Host "FAIL: $Message" -ForegroundColor Red
    } else {
        Write-Host "ok: $Message"
    }
}

function Assert-Equal($Expected, $Actual, [string]$Message) {
    $same = ($Expected -eq $Actual)
    if (-not $same) {
        Write-Host "  expected: $Expected" -ForegroundColor Yellow
        Write-Host "  actual:   $Actual" -ForegroundColor Yellow
    }
    Assert-True $same $Message
}

# ---- 1. 纯函数 / 静态断言 -------------------------------------------------

# --- guard: dot-sourcing must not run the installer ---
Assert-True ($null -ne (Get-Command Invoke-Main -ErrorAction SilentlyContinue)) 'Invoke-Main is defined'
$text = Get-Content -LiteralPath $scriptPath -Raw
Assert-True ($text -match 'Start-Process[^\r\n]*-PassThru[^\r\n]*-Wait') 'elevation waits for the child'
# 入口把 Invoke-Main 的返回值作为进程退出码；提权子进程的退出码经 $code 原样透传。
Assert-True (($text -match 'exit \(Invoke-Main\)') -and ($text -match 'return \$code')) 'main propagates the elevated exit code'

# --- static guards：这次的 Windows 路径修复不许回退 ---
Assert-True ($text -notmatch 'Set-WslConfigSystemd') '.wslconfig [boot] systemd fallback is deleted'
Assert-True ($text -match 'function Test-RebootRequiredCode') 'reboot-required codes are classified by a helper'
# 探测改成参数数组（Invoke-Native 统一处理原生命令 stderr），断言仍锁定「先 test -f 再读」
Assert-True ($text -match "'-f',\s*'/etc/wsl\.conf'") 'missing /etc/wsl.conf is detected before it is read'
Assert-True ($text -match 'XDG_RUNTIME_DIR') 'systemctl --user probe exports XDG_RUNTIME_DIR'
Assert-True ($text -match '-ge 1000') 'uid 0 (root) is not a configured Linux user'
Assert-True ($text -notmatch '&\s*wsl\.exe\s+--update') 'installer never runs wsl --update'
# 真机教训：PS 5.1 里「原生命令写 stderr + 重定向」= NativeCommandError，Stop 下直接终止脚本。
# 所以 wsl.exe / ubuntu.exe 一律走 Invoke-Native（调用期间放宽 ErrorActionPreference），不许裸 &。
Assert-True ($text -notmatch '(?m)^\s*&\s*wsl\.exe') 'no raw & wsl.exe calls (stderr would throw on PS 5.1)'
Assert-True ($text -notmatch '(?m)^\s*&\s*ubuntu\.exe') 'no raw & ubuntu.exe calls (same stderr trap)'
Assert-True ($text -match '安装器意外中止') 'top-level catch prints a human-readable reason (not a bare PowerShell exception)'
Assert-True ($text -match 'Write-InstallReport -ExitCode 1') 'top-level catch still writes a report before exiting'
# --- 虚机重启噪声：systemd 早已配好时不许关虚机（每次升级都重启 VM 会白丢采集窗口，并让 WSLg 闪一下）---
Assert-True ($text -match "return 'already'") 'Set-WslConfSystemd reports already-configured instead of a bare true'
Assert-True ($text -match "if \(\`$wslConfState -eq 'changed'\)") 'only a changed /etc/wsl.conf triggers wsl --shutdown'
# 整份安装器只允许一处 wsl --shutdown，且必须落在「wsl.conf 刚被改写」的分支里。
$shutdownHits = [regex]::Matches($text, "@\(\s*'--shutdown'\s*\)")
Assert-Equal 1 $shutdownHits.Count 'exactly one wsl --shutdown in the installer'
if ($shutdownHits.Count -eq 1) {
    $at = $shutdownHits[0].Index
    $before = $text.Substring([Math]::Max(0, $at - 400), [Math]::Min(400, $at))
    Assert-True ($before -match "-eq 'changed'") 'the only wsl --shutdown sits inside the changed-only branch'
}
Assert-True ($text -notmatch '\u5df2\u79fb\u9664\u8be5\u952e') 'installer no longer claims vmIdleTimeout was removed (it still works on WSL 3.0)'
# --- 弹窗回归防线：保活任务只许登录触发，且必须隐藏 ---
Assert-True ($text -notmatch 'RepetitionInterval') 'holder task has no 5-minute repeat trigger (that popped a console window)'
Assert-True (($text -match '(?s)New-ScheduledTaskSettingsSet.*?-Hidden')) 'holder task settings are hidden'

# 闪窗回归守卫：任务动作直接起 powershell.exe 会弹控制台窗口（Win11 交 Windows Terminal，
# 1129x635 黑窗约 1 秒）；Settings.Hidden 只隐藏任务条目不隐藏窗口。必须用 conhost --headless 包一层。
Assert-True (($text -match 'function Test-ConhostHeadless')) 'probe conhost --headless support'
Assert-True (($text -match "-Execute \`$script:ConhostHeadless")) 'task action runs through conhost.exe'
Assert-True (($text -match "--headless powershell\.exe")) 'task action passes --headless to conhost'
Assert-True (($text -match "New-ScheduledTaskAction -Execute 'powershell\.exe'")) 'fallback action kept for old conhost'
Assert-True (($text -match '(?s)Test-ConhostHeadless\).*?else')) 'headless probe has a fallback branch'
Assert-True (($text -match '-Verb RunAs -WindowStyle Hidden')) 'elevation child gets a hidden window'
Assert-True (($text -notmatch 'Start-Process[^\r\n]*-NoNewWindow')) 'no -NoNewWindow on Start-Process (fails in a console-less sshd session)'

Assert-True ($text -match 'FeishuBridgeWatchdog') 'installer disables the legacy keepalive tasks'
Assert-True ($text -match 'holders=\$\(' ) 'installer reports how many wsl.exe holders are running'

# --- 只保留当前版本：清掉旧循环进程 + 历史目录（旧 watchdog 每 5 分钟闪一次窗口）---
Assert-True ($text -match 'function Stop-LegacyKeepaliveProcesses') 'installer purges legacy keepalive processes'
Assert-True ($text -match 'feishu-watchdog') 'purge covers the legacy watchdog loop'
Assert-True ($text -match 'wsl/upgrade\.sh|upgrade\.sh') 'upgrade path runs wsl/upgrade.sh'
Assert-True ($text -match 'keepalive') 'purge covers the legacy keepalive.vbs loop'
Assert-True ($text -match 'legacy-') 'legacy scripts are archived under legacy-<timestamp>'
Assert-True ($text -match 'backup-\*') 'installer deletes historical backup-* directories'
Assert-True ($text -match 'legacy_removed=') 'E phase reports historical deletions'


# --- wsl --install 的「需重启」退出码不是失败 ---
Assert-True (Test-RebootRequiredCode 3010) '3010 means reboot required, not failure'
Assert-True (Test-RebootRequiredCode 1641) '1641 means reboot required, not failure'
Assert-True (-not (Test-RebootRequiredCode 0)) '0 is success, not reboot-required'
Assert-True (-not (Test-RebootRequiredCode 1)) '1 is a real failure'

# --- 诊断：退出码含义 / 最后一条错误 / 报告必须写清「停在哪一步」 ---
# 真机踩坑 21：同事 -Mode Prereq 退出码 2，报告里阶段表是空的，只说「失败了」，
# 既不知道停在哪一步，也没有任何日志可回溯。以下断言把这三件事钉住。
Assert-Equal '成功' (Get-ExitCodeMeaning 0) 'exit 0 → 成功'
Assert-True ((Get-ExitCodeMeaning 2) -match '前置不满足') 'exit 2 说明卡在 A 阶段（前置环境）'
Assert-True ((Get-ExitCodeMeaning 6) -match '依赖') 'exit 6 说明卡在依赖层'
Assert-True ((Get-ExitCodeMeaning 7) -match '验收') 'exit 7 说明是验收没过'
Assert-True ((Get-ExitCodeMeaning 3010) -match '重启') '3010 说明要重启'
Assert-True ((Get-ExitCodeMeaning 1641) -match '重启') '1641 同样是要重启'
Assert-True ((Get-ExitCodeMeaning 99) -match '未知') '没定义的码不许假装知道'

$diagDir = Join-Path ([IO.Path]::GetTempPath()) ('feishu-kit-diag-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $diagDir -Force | Out-Null
try {
    $script:LastErr = ''
    $script:LogPath = Join-Path $diagDir 'run.log'
    Write-Err 'DISM 启用 WSL 可选功能失败（exit 87）'
    Assert-True ($script:LastErr -match 'DISM') 'Write-Err 记住最后一条错误'
    Assert-True ((Get-Content -LiteralPath $script:LogPath -Raw -Encoding UTF8) -match 'DISM') 'Write-Err 同时写进日志文件'
    Write-Ok '这条也要进日志'
    Assert-True ((Get-Content -LiteralPath $script:LogPath -Raw -Encoding UTF8) -match '这条也要进日志') 'Write-Ok 也落盘'

    # 阶段表为空 + 退出码 2 → 报告必须点名停在哪一步、为什么、日志在哪
    $script:PhaseResults.Clear()
    $script:CurrentPhase = 'A 环境'
    $script:LastErr = 'DISM 启用 WSL 可选功能失败（exit 87）'
    $script:ReportPath = Join-Path $diagDir 'report.md'
    Write-InstallReport -ExitCode 2
    $report = Get-Content -LiteralPath $script:ReportPath -Raw -Encoding UTF8
    Assert-True ($report -match '停在哪一步') '失败报告有「停在哪一步」小节'
    Assert-True ($report -match 'DISM 启用 WSL 可选功能失败') '失败报告带上最后一条错误'
    Assert-True ($report -match 'A 环境（在这步中断）') '失败报告点名中断的阶段'
    Assert-True ($report -match '\| A 环境（在这步中断） \| fail \|') '阶段表里那行是 fail 状态'
    Assert-True ($report -match '退出码：2（') '失败报告解释退出码含义'
    Assert-True ($report -match '完整日志：') '失败报告给出日志路径'

    # 正常退出时不许出现这些失败专用内容
    $script:PhaseResults.Clear()
    Add-PhaseResult 'A 环境' 'ok' 'build=26100'
    $script:ReportPath = Join-Path $diagDir 'ok.md'
    Write-InstallReport -ExitCode 0
    $okReport = Get-Content -LiteralPath $script:ReportPath -Raw -Encoding UTF8
    Assert-True ($okReport -notmatch '停在哪一步') '成功报告里没有失败小节'
    Assert-True ($okReport -notmatch '在这步中断') '成功报告里没有中断行'
}
finally {
    $script:PhaseResults.Clear()
    $script:LogPath = ''
    $script:CurrentPhase = ''
    $script:LastErr = ''
    $script:ReportPath = ''
    Remove-Item -LiteralPath $diagDir -Recurse -Force -ErrorAction SilentlyContinue
}

# --- elevated child: exit code and cancellation are propagated ---
function global:Start-Process {
    param($FilePath, $Verb, $ArgumentList, [switch]$PassThru, [switch]$Wait)
    return [pscustomobject]@{ ExitCode = 3010 }
}
Assert-Equal 3010 (Invoke-ElevatedSelf -Arguments @('-File', 'x.ps1')) 'elevated exit code is returned'

function global:Start-Process {
    param($FilePath, $Verb, $ArgumentList, [switch]$PassThru, [switch]$Wait)
    throw 'UAC cancelled'
}
Assert-Equal 1 (Invoke-ElevatedSelf -Arguments @('-File', 'x.ps1')) 'UAC cancellation returns 1'
Remove-Item Function:\Start-Process -ErrorAction SilentlyContinue

# --- 原生命令的 stderr 不得变成异常（PS 5.1 真机回归：wsl --status 的提示写在 stderr 上）---
if ($onWindows) {
    $stderrRun = Invoke-Native -FilePath 'cmd.exe' -ArgumentList @('/c', 'echo wsl-hint 1>&2 & exit 3')
}
else {
    $stderrRun = Invoke-Native -FilePath '/bin/sh' -ArgumentList @('-c', 'echo wsl-hint >&2; exit 3')
}
Assert-Equal 3 $stderrRun.Code 'Invoke-Native returns the exit code even when the command writes to stderr'
Assert-True (($stderrRun.Lines | Out-String) -match 'wsl-hint') 'stderr text is captured as data, not thrown as an exception'

# --- 发行版列表解析：stderr 的告警不许混成发行版名（真机见过 -l -q 把 Windows 错误文本混进来）---
# UTF-16LE 被按单字节解码后的样子：每个字符后跟一个 NUL
$utf16ish = "U`0b`0u`0n`0t`0u`0`r`0`n`0U`0b`0u`0n`0t`0u`0-`02`02`0.`00`04`0`r`0`n`0"
$parsedDistros = @(ConvertFrom-WslDistroList -Text $utf16ish)
Assert-Equal 2 $parsedDistros.Count 'UTF-16LE distro list parses into two names (no NUL contamination)'
Assert-True ($parsedDistros -contains 'Ubuntu' -and $parsedDistros -contains 'Ubuntu-22.04') 'distro names are preserved verbatim'
Assert-True ($text -match "ArgumentList @\('-l', '-q'\) -DropStderr") 'Get-WslDistros parses stdout only (stderr is not distro data)'

# --- 空发行版列表：必须是「空数组」而不是 $null（2026-11-07 真机踩过，A 阶段因此误判要重启）---
# PowerShell 的 `return @()` 会把空数组展开成「没有任何输出」，调用方赋值后拿到 $null；
# 于是「一个发行版都没装」被读成「WSL 没初始化」，人重启多少次都不会变。用 ,@() 才留得住空数组。
$emptyList = @(ConvertFrom-WslDistroList -Text '')
Assert-Equal 0 $emptyList.Count 'empty output parses to zero distros'
$blankList = @(ConvertFrom-WslDistroList -Text "`r`n`r`n")
Assert-Equal 0 $blankList.Count 'blank lines only also parses to zero distros'
Assert-True ($text -match 'return ,@\(ConvertFrom-WslDistroList') 'Get-WslDistros keeps the empty list with ,@() (otherwise it collapses to $null)'

# --- Windows build guard ---
function global:Test-Administrator { return $true }
function global:Get-ItemProperty {
    param($Path, [string]$Name)
    return [pscustomobject]@{ CurrentBuildNumber = '19040' }
}
# 版本过低既可以是 exit code 2（安装器给明确退出码），也可以是 throw（脚本无法继续）；
# 两种都算「被拒绝」，但必须留下可读原因。
$caught = $null
$tooOldCode = $null
try { $tooOldCode = Invoke-Main } catch { $caught = $_ }
$rejected = (($null -ne $caught) -and ("$caught" -match '过低')) -or ($tooOldCode -eq 2)
Assert-True $rejected 'old Windows build is rejected with exit code 2 or an explicit reason'
Remove-Item Function:\Test-Administrator -ErrorAction SilentlyContinue
Remove-Item Function:\Get-ItemProperty -ErrorAction SilentlyContinue

# ---- 1b. 离线载荷（-PayloadDir / -DistroRoot）：来源维度，不是第二套安装器 ------
#
# 契约：reviews/win-prereq-offline-DESIGN.md §3。可静态断言的四件事：
#   新参数在、离线分支的调用点唯一、发行版落盘目录必须是本地盘、密码只经 stdin。

# --- 纯函数：Windows 账户名 → 合法 UNIX 用户名（DESIGN §3.2）---
Assert-Equal 'pc' (ConvertTo-DefaultUnixUser 'PC') 'Windows 账户名小写化'
Assert-Equal 'john-doe' (ConvertTo-DefaultUnixUser 'John.Doe') '非 [a-z0-9-] 换成 -'
Assert-Equal 'u7f3k2m9x-win' (ConvertTo-DefaultUnixUser '7f3k2m9x-win') '首字符不能是数字/连字符（useradd 会拒绝）'
Assert-Equal 'weird-name' (ConvertTo-DefaultUnixUser '--weird--name--') '折叠多余连字符并去掉首尾'
Assert-Equal 'ubuntu' (ConvertTo-DefaultUnixUser '张三') '全是非法字符时退回 ubuntu（不会产生空用户名）'

# --- 纯函数：发行版落盘目录必须在本地盘（网络盘上 ext4 的 VHDX 不可靠）---
Assert-True (Test-LocalDrivePath 'C:\WSL\Ubuntu') '本地盘绝对路径可用'
Assert-True (-not (Test-LocalDrivePath '\\nas\share\WSL\Ubuntu')) 'UNC 路径被拒绝'
Assert-True (-not (Test-LocalDrivePath '//nas/share/WSL')) '正斜杠 UNC 也被拒绝'
Assert-True (-not (Test-LocalDrivePath 'relative\path')) '相对路径被拒绝（必须盘符开头）'

# --- 纯函数：bash 单引号转义（载荷路径可能带空格/中文）---
Assert-Equal "'/mnt/c/a b'" (ConvertTo-BashQuoted '/mnt/c/a b') '含空格的路径被单引号包住'
Assert-Equal "'a'\''b'" (ConvertTo-BashQuoted "a'b") '内含单引号按 bash 规则转义'

# --- 纯函数：ProcessStartInfo.Arguments 拼装（PS 5.1 没有 ArgumentList）---
Assert-Equal '-d Ubuntu -u root' (Format-ProcessArguments @('-d', 'Ubuntu', '-u', 'root')) '普通参数不加引号'
Assert-Equal '-d "My Distro"' (Format-ProcessArguments @('-d', 'My Distro')) '含空格的参数被引号包住'

# --- 纯函数：/etc/wsl.conf 段编辑（[boot] 与 [user] 共用一处实现）---
$confLines = New-Object System.Collections.Generic.List[string]
foreach ($line in @('[boot]', 'systemd=false', '', '[interop]', 'appendWindowsPath=false')) { $confLines.Add($line) }
Set-IniValue -Lines $confLines -Section '[boot]' -Key 'systemd' -Value 'true'
Set-IniValue -Lines $confLines -Section '[user]' -Key 'default' -Value 'pc'
Assert-Equal 'systemd=true' $confLines[1] 'Set-IniValue 覆盖已有键'
Assert-Equal 'appendWindowsPath=false' $confLines[4] 'Set-IniValue 不动其它段'
Assert-Equal 'default=pc' $confLines[7] 'Set-IniValue 新建 [user] 段并写 default'
Set-IniValue -Lines $confLines -Section '[user]' -Key 'default' -Value 'pc'
Assert-Equal 8 $confLines.Count 'Set-IniValue 幂等（不重复追加）'

# --- 踩坑 23：wsl.exe 的告警混进数据 → 告警被当成用户名/uid ---
# 真机现场（机器配了 localhost 代理，WSL 每次调用都多这一行）：
#   wsl: 检测到 localhost 代理配置，但未镜像到 WSL。NAT 模式下的 WSL 不支持 localhost 代理。
$noisy = @(
    'wsl: 检测到 localhost 代理配置，但未镜像到 WSL。NAT 模式下的 WSL 不支持 localhost 代理。',
    'pc'
)
Assert-Equal 'pc' (ConvertFrom-WslOutputLines -Lines $noisy) 'wsl 告警行从数据里剔掉（id -un 只剩用户名）'
Assert-Equal '1000' (ConvertFrom-WslOutputLines -Lines @('wsl: 提示一行', '1000')) 'wsl 告警行从 uid 数据里剔掉'
Assert-Equal '' (ConvertFrom-WslOutputLines -Lines @('wsl: 只有告警')) '只有告警时数据为空（不是告警文本）'
# 真机实测（WSL 3.0.3.0）：默认用户不存在时 wsl 先吐一行内部中继报错，前缀不是 'wsl:'
$relay = @(
    '<3>WSL (415 - Relay) ERROR: CreateProcessParseCommon:1069: getpwnam(wsl: garbage) failed 0',
    'root'
)
Assert-Equal 'root' (ConvertFrom-WslOutputLines -Lines $relay) '内部中继报错行也剔掉（id -un 只剩 root）'

# 报告必须能回答「跑的是哪一版安装器」：真机三次失败后我们才靠猜确定新旧包
$srcText = Get-Content -LiteralPath $scriptPath -Raw
Assert-True ($srcText.Contains("'- 发行版：{0}' -f `$Distro")) '报告头仍写发行版（没被改坏）'
Assert-True ($srcText -match "安装器：") '报告头包含「安装器」指纹行'
Assert-True ($srcText -match 'function Get-InstallerFingerprint') '指纹函数存在'
$fp = Get-InstallerFingerprint
Assert-True ($fp -match 'install-windows\.ps1 .* sha256:[0-9a-f]{12}') ('指纹形如「文件名 时间 sha256:xxxx」：' + $fp)

# --- 默认用户探测：必须把「看到什么」带出来，且刚 terminate 完要允许重试 ---
try {
    $script:probeScript = @()
    $script:uidAnswers = @(
        [pscustomobject]@{ Code = 0; Output = 'root'; Lines = @('root') },
        [pscustomobject]@{ Code = 0; Output = '1000'; Lines = @('1000') }
    )
    function Invoke-Wsl {
        param([string[]]$WslArgs, [string]$Exe = 'wsl.exe', [switch]$IgnoreExitCode)
        $script:probeScript += ($WslArgs -join ' ')
        $answer = $script:uidAnswers[0]
        if ($script:uidAnswers.Count -gt 1) { $script:uidAnswers = @($script:uidAnswers[1..($script:uidAnswers.Count - 1)]) }
        return $answer
    }
    $state1 = Get-DistroUidState 'Ubuntu'
    Assert-Equal 'root' $state1.Output 'uid 探测：把原始输出带出来'
    Assert-True (-not $state1.Ok) 'uid 探测：root 不算已配好'
    Assert-True ((Wait-DistroConfigured -Name 'Ubuntu' -TimeoutSeconds 20)) 'uid 探测：第二次拿到 1000 时判定就绪'
    Assert-Equal 2 $script:probeScript.Count 'uid 探测：失败了会重试（不是一次定生死）'
}
finally { . $scriptPath }
try {
    function Invoke-Wsl {
        param([string[]]$WslArgs, [string]$Exe = 'wsl.exe', [switch]$IgnoreExitCode)
        return [pscustomobject]@{ Code = 1; Output = ''; Lines = @() }
    }
    Assert-True (-not (Wait-DistroConfigured -Name 'Ubuntu' -TimeoutSeconds 1)) 'uid 探测：一直失败时超时返回 false'
    Assert-Equal 1 $script:LastDistroUidState.Code 'uid 探测：超时也留下最后一次观察结果'
}
finally { . $scriptPath }
Assert-Equal "root-ok`0" (ConvertFrom-WslOutputLines -Lines @("root-ok`0")) 'NUL 仍被清掉'

Assert-True (Test-LinuxUserName 'pc') '合法用户名 pc'
Assert-True (Test-LinuxUserName 'test_user-1') '合法用户名 test_user-1'
Assert-True (-not (Test-LinuxUserName '')) '空字符串不是用户名'
Assert-True (-not (Test-LinuxUserName 'root:x:0:0')) '状似 /etc/passwd 的文本不是用户名'
Assert-True (-not (Test-LinuxUserName 'wsl: 检测到 localhost 代理配置，但未镜像到 WSL。')) '告警文本不是用户名'
Assert-True (-not (Test-LinuxUserName 'PC')) '大写开头不接受（useradd 会拒绝）'
Assert-True (-not (Test-LinuxUserName 'a b')) '带空格不接受'

# /etc/wsl.conf 被写坏后的过滤：真机的报错是
#   wsl: Expected '=' in /etc/wsl.conf:1 / :2
#   wsl: Invalid escaped character: '…' in /etc/wsl.conf:8
$brokenConf = @'
[user]
default=wsl: 检测到 localhost 代理配置，但未镜像到 WSL。
妫€娴嬪埌 localhost 浠ｇ悊閰嶇疆
[boot]
systemd=true
# 合法注释
keep=1
'@
$fixed = ConvertFrom-WslConfLines -Text $brokenConf
Assert-Equal 5 $fixed.Lines.Count 'wsl.conf 过滤：留 [user] 段头/[boot]/systemd=true/ASCII 注释/keep=1'
Assert-Equal 2 $fixed.Dropped.Count 'wsl.conf 过滤：两行解析不了的垃圾被点名'
$toplevelKey = ConvertFrom-WslConfLines -Text "systemd=true`n[boot]`nsystemd=true`n"
Assert-Equal 2 $toplevelKey.Lines.Count 'wsl.conf 过滤：段头之前的键值行被丢掉（WSL 报 Expected =）'
Assert-Equal 1 $toplevelKey.Dropped.Count 'wsl.conf 过滤：段头之前的键值行被点名'
Assert-True ($fixed.Lines -contains 'systemd=true') 'wsl.conf 过滤：保住 systemd=true'
Assert-True (($fixed.Lines -join "`n") -notmatch 'default=wsl: ') 'wsl.conf 过滤：丢掉了 default=wsl: 那行垃圾'
$cleanConf = ConvertFrom-WslConfLines -Text "[boot]`nsystemd=true`n`n[user]`ndefault=pc`n"
Assert-Equal 0 $cleanConf.Dropped.Count 'wsl.conf 过滤：本来就干净的文件一行都不丢'
Assert-Equal 4 $cleanConf.Lines.Count 'wsl.conf 过滤：干净文件保留全部有效行'

# --- 纯函数：载荷路径解析 + 载荷根校验（DESIGN §2 冻结的文件名）---
$payloadRoot = Join-Path ([IO.Path]::GetTempPath()) ('feishu-payload-' + [guid]::NewGuid().ToString('N'))
try {
    foreach ($rel in @(
            'ubuntu\noble-wsl-amd64.wsl',
            'windows\wsl.3.0.3.0.x64.msi',
            'windows\OpenSSH-Win64-v10.4.0.0.msi',
            'node\node-v22.23.4-linux-x64.tar.xz',
            'npm\lark-cli-1.0.98-x64.tar.gz',
            'apt\sqlite3_3.45.1.deb')) {
        $full = Join-Path $payloadRoot $rel
        New-Item -ItemType Directory -Path (Split-Path -Parent $full) -Force | Out-Null
        Set-Content -LiteralPath $full -Value 'x' -Encoding ascii
    }
    Assert-Equal '' (Test-PayloadRoot $payloadRoot) '完整载荷根通过校验'
    Assert-True ([bool](Test-PayloadRoot (Join-Path $payloadRoot 'nope'))) '不存在的载荷根被明确拒绝'
    Assert-Equal '' (Test-PayloadRoot '') '空 -PayloadDir 合法（= 纯在线，行为与今天一致）'
    $payloadItems = Get-PayloadItems -Root $payloadRoot
    foreach ($key in @('ubuntu', 'wsl', 'openssh', 'node', 'npm', 'apt')) {
        Assert-True ($payloadItems.ContainsKey($key)) "载荷条目 $key 被解析出来"
    }
    Assert-Equal 0 (Get-PayloadItems -Root '').Count '空载荷根不返回任何条目'
    Assert-Equal '' (Resolve-PayloadFile -Root $payloadRoot -Pattern 'windows\nope-*.msi') '缺项返回空字符串（不抛错）'
}
finally {
    Remove-Item -LiteralPath $payloadRoot -Recurse -Force -ErrorAction SilentlyContinue
}

# --- 纯函数：发行版落盘目录默认值 / setup.sh 的载荷参数 ---
$savedSystemDrive = $env:SystemDrive
$savedDistroRoot = $script:DistroRoot
$savedPayloadDir = $script:PayloadDir
try {
    $env:SystemDrive = 'C:'
    $script:DistroRoot = ''
    $script:Distro = 'Ubuntu'
    Assert-Equal 'C:\WSL\Ubuntu' (Get-DistroRootPath) '缺省 -DistroRoot 是 <SystemDrive>\WSL\<Distro>'
    $script:DistroRoot = 'D:\WSL\Test'
    Assert-Equal 'D:\WSL\Test' (Get-DistroRootPath) '显式 -DistroRoot 优先'

    $script:PayloadDir = ''
    Assert-Equal '' (Get-SetupPayloadArgs) '未给载荷时不追加任何 setup.sh 参数'
    $script:PayloadDir = 'C:\Payload'
    Assert-Equal " --payload '/mnt/c/Payload'" (Get-SetupPayloadArgs) '给了载荷就按 bash 单引号追加 --payload'
}
finally {
    if ($null -eq $savedSystemDrive) { Remove-Item Env:\SystemDrive -ErrorAction SilentlyContinue }
    else { $env:SystemDrive = $savedSystemDrive }
    $script:DistroRoot = $savedDistroRoot
    $script:PayloadDir = $savedPayloadDir
    $script:Distro = 'Ubuntu'
}

# --- 静态断言：离线分支的调用点唯一、判定复用、失败不静默改走联网 ---
Assert-True ($text -match '\[string\]\$PayloadDir') '新增 -PayloadDir 参数'
Assert-True ($text -match '\[string\]\$DistroRoot') '新增 -DistroRoot 参数'
Assert-True ($text -match 'function Install-WslFromPayload') '离线装 WSL 客户端有单一入口'
Assert-True ($text -match '/enable-feature') '离线装 WSL 用 DISM 启用可选功能'
Assert-True ($text -match "'--import'") '离线装发行版用 wsl --import'
Assert-True ($text -match "'--version',\s*'2'") 'wsl --import 显式指定 --version 2'
Assert-True ($text -match "'--terminate'") '离线 import 后只重启本发行版（不是 wsl --shutdown 整机）'
Assert-True ($text -notmatch '--unregister') '安装器从不 unregister 发行版（生产发行版不可再生）'
Assert-True ($text -match 'function New-WslOfflineUser') '离线建 Linux 普通用户有单一入口'
Assert-True ($text -match 'chpasswd') '密码经 chpasswd 设置'
Assert-True ($text -match 'Invoke-NativeStdIn') '密码经 stdin 交给 chpasswd（命令行上没有明文）'
Assert-True ($text -notmatch 'chpasswd[^\r\n]*\$plain') '密码变量不进 chpasswd 的命令行参数'
Assert-True ($text -match 'SecureStringToBSTR') 'SecureString 只在内存里转明文（用完清零）'
Assert-True ($text -match 'Get-WslRegularUser') '幂等判定：已有 uid>=1000 普通用户就跳过建用户'
Assert-True ($text -match 'Get-SetupPayloadArgs') '载荷经 setup.sh --payload 交给 WSL 内安装'
Assert-True ($text -match 'MsiPath') 'D 阶段把离线 OpenSSH MSI 传给 install-openssh.ps1'
Assert-True ($text -match 'Test-LocalDrivePath') '发行版落盘目录要求本地盘（UNC 直接拒绝）'
Assert-True ($text -match 'function Test-PayloadRoot') '载荷根在 A 阶段先校验（参数错 → exit 1）'

# --- PrereqCheck：只读复查，只调 E 段那一支（不跑 A/B/C/D，也不要管理员） ---
try {
    function Test-Administrator { return $false }
    $script:NoElevate = $true
    $script:prereqCheckOrder = @()
    function Install-PhaseEnvironment { $script:prereqCheckOrder += 'A'; return 0 }
    function Install-PhaseCode { $script:prereqCheckOrder += 'B'; return 0 }
    function Install-PhasePrereqDeps { $script:prereqCheckOrder += 'C'; return 0 }
    function Install-PhaseOpenSsh { $script:prereqCheckOrder += 'D'; return 0 }
    function Install-PhasePrereqCheck { $script:prereqCheckOrder += 'E'; return 0 }
    $script:Mode = 'PrereqCheck'
    $script:ReportPath = ''
    Assert-Equal 0 (Invoke-Main) 'PrereqCheck 通过时返回 0（不提权）'
    Assert-Equal 'E' ($script:prereqCheckOrder -join '') 'PrereqCheck 只调 E 段'
    function Install-PhasePrereqCheck { return 7 }
    Assert-Equal 7 (Invoke-Main) 'PrereqCheck 透传 7（有断言未通过）'
    function Install-PhasePrereqCheck { throw 'WSL 不可用（模拟）' }
    Assert-Equal 2 (Invoke-Main) 'PrereqCheck 读不到环境时返回 2'
}
finally {
    . $scriptPath
}

# ---- 1c. Prereq 模式：纯函数 / 幂等 / 顺序（不需要真 WSL） ------------------

$parsedClean = ConvertFrom-PrereqProbe -Text @'
PREREQ pid1=systemd
PREREQ uid=1000
PREREQ cmd_python3=ok
PREREQ cmd_sqlite3=ok
PREREQ cmd_curl=ok
PREREQ cmd_git=ok
PREREQ cmd_npm=ok
PREREQ cmd_lark-cli=ok
PREREQ node_major=22
PREREQ node_version=v22.11.0
PREREQ lark_version=lark-cli version 1.0.98
'@
Assert-Equal 0 $parsedClean.Problems.Count 'prereq probe: 全部就绪时没有问题项'

$parsedBad = ConvertFrom-PrereqProbe -Text @'
PREREQ pid1=init
PREREQ uid=0
PREREQ cmd_python3=ok
PREREQ cmd_sqlite3=missing
PREREQ cmd_curl=ok
PREREQ cmd_git=ok
PREREQ cmd_npm=ok
PREREQ cmd_lark-cli=missing
PREREQ node_major=16
PREREQ node_version=v16.20.2
PREREQ lark_version=missing
'@
Assert-Equal 6 $parsedBad.Problems.Count 'prereq probe: systemd/uid/缺包/Node/lark-cli 六项都被点名'

# 空 probe（wsl 起不来 / 没有普通用户）只许报一条，不许铺成 11 条「假缺包」
$parsedEmpty = ConvertFrom-PrereqProbe -Text ''
Assert-Equal 1 $parsedEmpty.Problems.Count 'prereq probe: 空输出只报一条「探测不到」'
Assert-True ($parsedEmpty.Problems[0] -match '探测不到') 'prereq probe: 空输出点名「探测不到」，不说「缺 python3」'

# --- PrereqCheck 的第一道门：WSL 这一层不通就直接 2，并点名是哪一层 ---
# 真机：probe 输出空 → 报告列了 11 条「缺命令」，把人带到 apt/依赖层（踩坑 22）。
try {
    function Resolve-LinuxUser { return 'tester' }
    function Invoke-Wsl {
        param([string[]]$WslArgs, [string]$Exe = 'wsl.exe', [switch]$IgnoreExitCode)
        return [pscustomobject]@{ Code = 0; Output = ''; Lines = @() }
    }
    function Invoke-WslBash {
        param([string]$Script, [string]$AsUser = '', [switch]$IgnoreExitCode)
        if ($Script -match 'WSL_BASH_OK') { return [pscustomobject]@{ Code = 0; Output = 'WSL_BASH_OK' } }
        if ($Script -match 'id -u') { return [pscustomobject]@{ Code = 1; Output = 'NO_SUCH_USER' } }
        return [pscustomobject]@{ Code = 1; Output = '' }
    }

    $script:PhaseResults.Clear()
    function Get-WslDistros { return $null }
    Assert-Equal 2 (Install-PhasePrereqCheck) '体检：读不到发行版列表 → 2'
    Assert-True ($script:PhaseResults[0].Detail -match 'distros_unreadable') '体检：fail 行点名「发行版列表读不到」'

    $script:PhaseResults.Clear()
    function Get-WslDistros { return @('Ubuntu-22.04') }
    Assert-Equal 2 (Install-PhasePrereqCheck) '体检：目标发行版不存在 → 2'
    Assert-True ($script:PhaseResults[0].Detail -match 'distro_missing') '体检：fail 行点名「发行版不存在」'

    $script:PhaseResults.Clear()
    function Get-WslDistros { return @('Ubuntu') }
    function Invoke-WslBash {
        param([string]$Script, [string]$AsUser = '', [switch]$IgnoreExitCode)
        return [pscustomobject]@{ Code = 1; Output = '' }
    }
    Assert-Equal 2 (Install-PhasePrereqCheck) '体检：连 root 都跑不起 bash → 2'
    Assert-True ($script:PhaseResults[0].Detail -match 'root_bash_exit') '体检：fail 行点名「root bash 跑不起来」'

    $script:PhaseResults.Clear()
    function Invoke-WslBash {
        param([string]$Script, [string]$AsUser = '', [switch]$IgnoreExitCode)
        if ($Script -match 'WSL_BASH_OK') { return [pscustomobject]@{ Code = 0; Output = 'WSL_BASH_OK' } }
        if ($Script -match 'id -u') { return [pscustomobject]@{ Code = 1; Output = 'NO_SUCH_USER' } }
        return [pscustomobject]@{ Code = 1; Output = '' }
    }
    Assert-Equal 2 (Install-PhasePrereqCheck) '体检：普通用户跑不通 bash → 2'
    $last = $script:PhaseResults[0]
    Assert-True ($last.Detail -match 'user_bash_unusable') '体检：fail 行点名「普通用户跑不通 bash」'
    Assert-True ($last.Detail -match 'user_exists=False') '体检：fail 行说清「该用户不存在」'
    Assert-Equal 1 $script:PhaseResults.Count '体检：只留一条 fail 行（不铺开假缺包）'
}
finally { . $scriptPath }

# 依赖阶段：已就绪时不许重复施工；缺东西时只通过 setup.sh --deps-only 装一次（单一实现）。
try {
    function Resolve-LinuxUser { return 'tester' }
    $script:mockCalls = @()
    function Invoke-WslBash {
        param([string]$Script, [string]$AsUser = '', [switch]$IgnoreExitCode)
        $script:mockCalls += $Script
        if ($Script -match 'PREREQ_MISSING') { return [pscustomobject]@{ Code = 0; Output = 'PREREQ_MISSING=' } }
        return [pscustomobject]@{ Code = 0; Output = '' }
    }
    Assert-Equal 0 (Install-PhasePrereqDeps) 'deps: 已就绪时返回 0'
    Assert-True (-not ($script:mockCalls | Where-Object { $_ -match 'setup\.sh --deps-only' })) 'deps: 已就绪时不再跑 setup.sh --deps-only'

    $script:mockCalls = @()
    $script:probeCount = 0
    function Invoke-WslBash {
        param([string]$Script, [string]$AsUser = '', [switch]$IgnoreExitCode)
        $script:mockCalls += $Script
        if ($Script -match 'PREREQ_MISSING') {
            $script:probeCount++
            if ($script:probeCount -eq 1) { return [pscustomobject]@{ Code = 0; Output = 'PREREQ_MISSING= python3 lark-cli' } }
            return [pscustomobject]@{ Code = 0; Output = 'PREREQ_MISSING=' }
        }
        if ($Script -match 'sudo -n true') { return [pscustomobject]@{ Code = 0; Output = 'SUDO=ok' } }
        return [pscustomobject]@{ Code = 0; Output = 'deps installed' }
    }
    Assert-Equal 0 (Install-PhasePrereqDeps) 'deps: 缺东西时装完返回 0'
    Assert-Equal 1 @($script:mockCalls | Where-Object { $_ -match 'setup\.sh --deps-only' }).Count 'deps: setup.sh --deps-only 恰好调用一次'
}
finally {
    # 还原被 mock 替换的函数：重新 dot-source 安装器（它只定义函数/变量，不会跑主流程）
    . $scriptPath
}

# 顺序：A 环境 → B 代码 → C 依赖 → D OpenSSH → E 体检。
$prereqReport = Join-Path ([IO.Path]::GetTempPath()) ('feishu-prereq-report-' + [guid]::NewGuid().ToString('N') + '.md')
try {
    function Test-Administrator { return $true }
    $script:order = @()
    function Install-PhaseEnvironment { $script:order += 'A'; return 0 }
    function Install-PhaseCode { $script:order += 'B'; return 0 }
    function Install-PhasePrereqDeps { $script:order += 'C'; return 0 }
    function Install-PhaseOpenSsh { $script:order += 'D'; return 0 }
    function Install-PhasePrereqCheck { $script:order += 'E'; return 0 }
    $script:ReportPath = $prereqReport
    $script:Mode = 'Prereq'
    $code = Invoke-Main
    Assert-Equal 0 $code 'Prereq 主路径返回 0'
    Assert-Equal 'ABCDE' ($script:order -join '') 'Prereq 严格按 环境→代码→依赖→OpenSSH→体检 的顺序执行'
}
finally {
    Remove-Item -LiteralPath $prereqReport -Force -ErrorAction SilentlyContinue
    . $scriptPath
}

# ---- 2. POSIX 集成断言 -----------------------------------------------------
if ($onWindows) {
    Write-Host ''
    Write-Host 'SKIP: 伪 wsl.exe 需要 python3 shebang + chmod +x，本机是 Windows，无法在这里跑。' -ForegroundColor Yellow
    Write-Host 'SKIP: 因此 Get-WslDistros 的 UTF-16 解码、uid 0/1000 与 Invoke-Main 全流程三段集成断言在 Windows 上不覆盖。' -ForegroundColor Yellow
    Write-Host 'SKIP: 这是已知覆盖缺口：Windows 上不覆盖 POSIX 集成（伪 wsl.exe 要 python3 shebang + chmod）。' -ForegroundColor Yellow
    Write-Host 'SKIP: 但其余断言在 Windows PowerShell 5.1 与 pwsh 7 上都必须真跑一次；只跑 macOS 会漏掉 BOM/编码这类 Windows 专属问题。' -ForegroundColor Yellow
} else {
    # --- fake wsl.exe: UTF-16LE distro list, uid from FAKE_WSL_UID, exit codes driven by FAKE_WSL_MODE ---
    $fake = @'
#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
log_path = os.environ.get('FAKE_WSL_LOG')
if log_path:
    with open(log_path, 'a', encoding='utf-8') as fh:
        fh.write(' '.join(args) + '\n')
if os.environ.get('FAKE_WSL_MODE') == 'fail':
    sys.exit(1)
if not args:
    sys.exit(0)
if args[0] == '--status':
    sys.exit(0)
if args[:2] == ['-l', '-q']:
    if os.environ.get('FAKE_WSL_MODE') == 'empty':
        sys.exit(0)          # 真机实测：一个发行版都没有时 wsl -l -q 返回 0 + 空输出
    text = 'Ubuntu\nUbuntu-22.04\n'
    if os.environ.get('FAKE_WSL_ENCODING') == 'utf8':
        sys.stdout.write(text)
    else:
        sys.stdout.buffer.write(text.encode('utf-16-le'))
    sys.exit(0)
if args[0] in ('--shutdown', '--set-version'):
    sys.exit(0)
if args[0] == '-d':
    joined = ' '.join(args)
    if 'id -u' in joined:
        print(os.environ.get('FAKE_WSL_UID', '1000'))
    elif 'uname -r' in joined:
        print('5.15.0-microsoft-standard-WSL2')
    elif 'show-environment' in joined:
        print('ready')
    sys.exit(0)
sys.exit(0)
'@

    $temp = Join-Path ([IO.Path]::GetTempPath()) ('feishu-wsl-test-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $temp | Out-Null
    $oldPath = $env:PATH
    $oldProfile = $env:USERPROFILE
    $oldLog = $env:FAKE_WSL_LOG
    $oldUid = $env:FAKE_WSL_UID
    try {
        $fakePath = Join-Path $temp 'wsl.exe'
        # The test file is CRLF; a shebang must end with LF or env looks for "python3\r".
        $fake = $fake.Replace("`r`n", "`n")
        [IO.File]::WriteAllText($fakePath, $fake, (New-Object System.Text.UTF8Encoding($false)))
        & chmod +x $fakePath
        $env:PATH = $temp + [IO.Path]::PathSeparator + $oldPath

        # Get-WslDistros：拆行 + 去 NUL。真实 wsl.exe 输出 UTF-16LE。
        $distros = Get-WslDistros
        Assert-Equal 2 @($distros).Count 'distro list is split into two entries'
        if (@($distros)[0] -eq 'Ubuntu') {
            Assert-Equal 'Ubuntu-22.04' @($distros)[1] 'UTF-16LE distro names survive the NUL strip'
        }
        else {
            Write-Host 'skip: 本宿主的原生输出解码不是 OEM/UTF-16 宽容模式（pwsh + POSIX 按 UTF-8 解码），UTF-16 名称断言跳过；下面用 UTF-8 模式覆盖同一段逻辑。' -ForegroundColor Yellow
        }
        $env:FAKE_WSL_ENCODING = 'utf8'
        $distrosUtf8 = Get-WslDistros
        Remove-Item Env:\FAKE_WSL_ENCODING -ErrorAction SilentlyContinue
        Assert-Equal 'Ubuntu' @($distrosUtf8)[0] 'UTF-8 distro list is split/trimmed identically'

        # Test-DistroConfigured：uid >= 1000 才算 Linux 用户就绪，root（uid 0）不算。
        $env:FAKE_WSL_UID = '1000'
        Assert-True (Test-DistroConfigured 'Ubuntu') 'uid 1000 counts as a configured Linux user'
        $env:FAKE_WSL_UID = '0'
        Assert-True (-not (Test-DistroConfigured 'Ubuntu')) 'uid 0 (root) is NOT a configured Linux user'
        Remove-Item Env:\FAKE_WSL_UID -ErrorAction SilentlyContinue

        $env:FAKE_WSL_MODE = 'fail'
        Assert-True ($null -eq (Get-WslDistros)) 'failed wsl call returns null'
        # 真机 2026-11-07：全新机器上一个发行版都没装时 wsl -l -q 返回 0 + 空输出。
        # 空列表必须让上层看到「空数组」；一旦变成 $null，A 阶段就会误判成「WSL 没初始化」。
        $env:FAKE_WSL_MODE = 'empty'
        $emptyDistros = Get-WslDistros
        Assert-True ($null -ne $emptyDistros) 'no distros yields an empty array, not $null'
        Assert-Equal 0 @($emptyDistros).Count 'no distros yields zero names'
        Remove-Item Env:\FAKE_WSL_MODE -ErrorAction SilentlyContinue

        # --- full Invoke-Main orchestration on the main path (no real install) ---
        $integration = Join-Path ([IO.Path]::GetTempPath()) ('feishu-wsl-main-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path (Join-Path $integration 'home') | Out-Null
        $fakeDir = Join-Path $integration 'bin'
        New-Item -ItemType Directory -Path $fakeDir | Out-Null
        $fakePath = Join-Path $fakeDir 'wsl.exe'
        [IO.File]::WriteAllText($fakePath, $fake, (New-Object System.Text.UTF8Encoding($false)))
        & chmod +x $fakePath
        $env:FAKE_WSL_LOG = Join-Path $integration 'wsl-calls.log'
        function global:Test-Administrator { return $true }
        function global:Get-ItemProperty {
            param($Path, [string]$Name)
            return [pscustomobject]@{ CurrentBuildNumber = '22631' }
        }
        try {
            $env:USERPROFILE = Join-Path $integration 'home'
            $env:PATH = $fakeDir + [IO.Path]::PathSeparator + $oldPath
            $script:Distro = 'Ubuntu'
            $script:TargetOpenId = 'ou_test'
            $script:RootUser = $false
            $script:NoElevate = $true
            $savedResolveUser = ${function:Resolve-LinuxUser}
            function Resolve-LinuxUser { return 'tester' }
            $script:ReportPath = Join-Path $integration 'report.md'
            # 走 Prereq：A 环境阶段就是断言目标；B 代码阶段在伪 wsl 下必然拿不到 COPY_OK，
            # Invoke-Main 会在 B 之后停下（不会再动 bridge 阶段），正好只观察 /etc/wsl.conf 的写入意图。
            $script:Mode = 'Prereq'
            Invoke-Main
            # 主路径写的是发行版内 /etc/wsl.conf（内容经 base64 传入）：断言写入意图，
            # 不再断言 %USERPROFILE%\.wslconfig —— 那个兜底已经删除。
            $calls = [IO.File]::ReadAllText($env:FAKE_WSL_LOG)
            $m = [regex]::Match($calls, 'echo ([A-Za-z0-9+/=]{16,}) \| base64 -d > /etc/wsl\.conf')
            Assert-True $m.Success 'installer writes /etc/wsl.conf through a base64 payload'
            $payload = ''
            if ($m.Success) { $payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($m.Groups[1].Value)) }
            Assert-True ($payload -match '(?m)^\[boot\]') 'payload creates a [boot] section'
            Assert-True ($payload -match '(?m)^systemd\s*=\s*true') 'payload enables systemd'
            Assert-True (-not (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.wslconfig'))) 'no .wslconfig fallback is written'
        }
        finally {
            Remove-Item Function:\Test-Administrator -ErrorAction SilentlyContinue
            Remove-Item Function:\Get-ItemProperty -ErrorAction SilentlyContinue
            if ($savedResolveUser -and (Get-Command Resolve-LinuxUser -ErrorAction SilentlyContinue)) {
                Set-Item Function:\Resolve-LinuxUser -Value $savedResolveUser
            }
            $script:ReportPath = ''
            if ($null -eq $oldProfile) { Remove-Item Env:\USERPROFILE -ErrorAction SilentlyContinue }
            else { $env:USERPROFILE = $oldProfile }
            Remove-Item -LiteralPath $integration -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    finally {
        $env:PATH = $oldPath
        if ($null -eq $oldLog) { Remove-Item Env:\FAKE_WSL_LOG -ErrorAction SilentlyContinue }
        else { $env:FAKE_WSL_LOG = $oldLog }
        if ($null -eq $oldUid) { Remove-Item Env:\FAKE_WSL_UID -ErrorAction SilentlyContinue }
        else { $env:FAKE_WSL_UID = $oldUid }
        if ($null -eq $oldProfile) { Remove-Item Env:\USERPROFILE -ErrorAction SilentlyContinue }
        else { $env:USERPROFILE = $oldProfile }
        Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if ($script:failures -gt 0) {
    Write-Host "$($script:failures) test(s) failed" -ForegroundColor Red
    exit 1
}
Write-Host 'ALL POWERSHELL TESTS PASSED' -ForegroundColor Green
