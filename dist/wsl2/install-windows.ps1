#Requires -Version 5.1
<#
.SYNOPSIS
  feishu-bridge Windows 一键安装器（WSL2 形态 A）：环境 → 代码 → 安装 → 托管 → 保活 → 验收。

.DESCRIPTION
  这个脚本把「在一台 Windows 上把 feishu-bridge 跑起来」收敛成一条命令，并且是**幂等**的：
  每个阶段先探测当前状态，已完成的步骤只做校验不重复施工。可反复运行，也可先跑 -Mode Check 只读体检。

  阶段（-Mode Install，默认）：
    A 环境    Windows 版本 / WSL2 / 发行版 / Linux 用户 / systemd（写发行版 /etc/wsl.conf）
    B 代码    把 SourcePath（默认本脚本所在仓库）镜像进 WSL2 的 ext4 家目录
              （源树已删除的文件会一并移除；/mnt 下跑不了服务）
    C 安装    首次：dist/wsl2/setup.sh（含 lark-cli 登录、依赖、install.py、worker 验收）
              已装：python3 install.py（升级，保留 config/身份/状态）
    D 托管    dist/wsl2/wsl/finalize-systemd.sh：系统级 unit + 停用用户级 + scoped sudoers
    E 保活    windows/feishu-holder*.ps1 → 计划任务（仅登录触发一次；holder 进程内自愈）
    F 验收    dist/wsl2/wsl/verify.sh 的每条断言，输出机器可读结果 + Markdown 报告

  -Mode Prereq（只装前置资源和环境，**不装 bridge 服务**）：
    A 环境      Windows 版本 / WSL2 / 发行版 / Linux 普通用户 / systemd
    B 代码      把仓库镜像进 WSL2 ext4 家目录（依赖脚本从这里跑；不装服务）
    C 依赖      dist/wsl2/setup.sh --deps-only：apt 基础包 → Node ≥18 → lark-cli(@larksuite/cli)
    D OpenSSH   默认不装；显式 -WithOpenSsh 才复用 tools/windows/install-openssh.ps1
    E 体检      逐项断言：systemd / uid / python3 sqlite3 curl git npm / node ≥18 / lark-cli；仅 -WithOpenSsh 时再断言 sshd 22

  为什么 Prereq 与 Install 是两个模式：前置资源（WSL/Node/lark-cli）是「机器能力」，
  装一次可以反复用；bridge 是「这台机器上的一个服务」，还要飞书应用、登录、署名、验收。
  混在一个模式里，装 bridge 失败时没人分得清是环境没装好还是 bridge 没配好。Prereq 只做前者，
  失败点全部落在「环境」这一层；装完再跑 -Mode Install 装 bridge。


  为什么必须这么装（都是实测踩出来的）：
    * WSL2 在最后一个 wsl.exe 客户端断开后会回收发行版，用户级 systemd 实例随之消失 →
      用户级 unit（哪怕 Linger=yes）会被一起带走。所以托管走**系统级 unit**。
    * 发行版在零客户端时会被关掉 → Windows 侧必须有常驻 holder（隐藏的 wsl.exe 客户端）。
      用 CreateNoWindow 而不是 -WindowStyle Hidden，否则 Windows 11 会把它接到 Windows Terminal 弹窗。

  退出码：0 成功；1 提权失败或参数错误；2 Windows/WSL 前置不满足；3 systemd 未就绪；
          4 代码缺失或不含 WSL 系统作用域补丁；5 拿不到飞书 open_id；6 依赖或 bridge 安装失败；
          7 验收未通过；8 保活/计划任务失败；3010 需要重启 Windows 后重跑。
          离线（-PayloadDir）失败不新增码：参数错 1、前置/载荷错 2、systemd 错 3、依赖错 6、需重启 3010。

.PARAMETER Mode
  Install（默认，装 bridge）/ Prereq（只装前置资源和环境）/ PrereqCheck（只读验证前置环境，不提权不改文件）/
  Check（整套安装的只读体检，不提权不改文件）/ Uninstall（拆除托管与保活）。

.PARAMETER WithOpenSsh
  Prereq 模式下显式安装/启动 Windows OpenSSH Server（远程协助通道）。默认不安装、不启动；
  首次安装不会因为执行 Prereq 就悄悄多出一个远程入口。

.PARAMETER AllowLanSsh
  Prereq 模式装 OpenSSH 时，防火墙额外放行本机所在局域网（默认只放行 Tailscale 网段）。

.PARAMETER Distro
  WSL 发行版名称，默认 Ubuntu。

.PARAMETER PayloadDir
  离线载荷根目录（布局见 DESIGN §2：ubuntu/ node/ npm/ apt/ windows/）。留空 = 纯在线，行为与之前完全一致；
  给了它就走离线优先：WSL 客户端用 windows\wsl.*.x64.msi 装、发行版用 ubuntu\*.wsl 导入，
  WSL 内的 apt/Node/lark-cli 由 setup.sh --payload 从同一目录装（不在 PowerShell 里重写一遍）。
  给了载荷但某项缺失 → 明确失败并给出「下一步」，不静默改成联网（那会让"离线装完"变成假话）。

.PARAMETER DistroRoot
  离线 import 的发行版落盘目录（ext4 的 VHDX 建在这里），默认 "$env:SystemDrive\WSL\<Distro>"。
  必须是本地盘绝对路径：网络盘（UNC）会让 systemd/sqlite/权限全部不可靠，直接拒绝（exit 2）。

.PARAMETER TargetOpenId
  飞书 open_id。留空则从 `lark-cli auth status` 自动取；首次安装若未登录会打开登录窗口。

.PARAMETER SourcePath
  含本仓库工作树的目录（默认从脚本位置推导：<repo>/dist/wsl2/install-windows.ps1 → <repo>）。

.PARAMETER LinuxUser
  WSL 内的运行用户，默认取发行版默认用户。

.PARAMETER LinuxPassword
  WSL 内该用户的密码（SecureString）。给了它就不再交互提问，用来支持「无人值守装完」：
    1) 离线导入的发行版没有 OOBE，脚本用它建用户/设密码；
    2) setup.sh 内部的 sudo 用它预热时间戳（密码只走标准输入，不进命令行/环境变量/文件）。
  注意：SecureString 不能跨进程传递，所以只在**本进程内**有效（GUI 向导或已提权的会话直接传对象）；
  需要自提权时本参数会被忽略，仍按交互提问处理。

.PARAMETER SkipHolder
  不安装 Windows 侧保活任务（只适用于你另有保活手段的场景）。

.PARAMETER TailnetJoin
  Install/升级时让安装器把 Tailscale 装好并入网（`install.py --tailnet-join`）；需要配 -TailnetKsHost。

.PARAMETER TailnetKsHost
  KS 云主机的 MagicDNS 名（如 `<ks>.<tailnet>.ts.net`）；与 -TailnetJoin 一起用。

.PARAMETER TailnetLabel
  这台机在 KS 白名单里的 label（默认取主机名派生）；同一 label 只能属于一个 open_id。

.PARAMETER EnrollTokenFile
  KS 自上报的一次性令牌文件（Windows 路径，脚本会转成 WSL 路径）；给了就自动加 --enroll。

.PARAMETER Signature
    回复正文末尾的署名。不传就当场提问（回车沿用既有 config.json 里的署名，再没有就用内置默认）。
    署名模板由安装者决定，不由代码统一写死人名：模板里的 {owner} 会渲染成这台机器当前登录的
    飞书账号姓名（与正文自称同一个来源），所以默认不用为每台机器写一遍人名。

.PARAMETER ReportPath
  Markdown 报告输出路径，默认桌面。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\install-windows.ps1
  powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -Mode Check
#>
[CmdletBinding()]
param(
    [ValidateSet('Install', 'Prereq', 'PrereqCheck', 'Check', 'Uninstall')]
    [string]$Mode = 'Install',
    [string]$Distro = 'Ubuntu',
    [string]$PayloadDir = '',
    [string]$DistroRoot = '',
    [string]$TargetOpenId = '',
    [string]$SourcePath = '',
    [string]$LinuxUser = '',
    [securestring]$LinuxPassword = $null,
    [switch]$SkipHolder,
    [switch]$WithOpenSsh,
    [switch]$AllowLanSsh,
    [switch]$NoElevate,
    [switch]$RootUser,
    [string]$ReportPath = '',
    [string]$Signature = '',
    # tailnet 接入 / 自上报（2026-12-01）：与 mac 的 install.py 同一组参数。
    [switch]$TailnetJoin,
    [string]$TailnetKsHost = '',
    [string]$TailnetLabel = '',
    [string]$TailnetTag = '',
    [string]$OnboardFile = '',
    [string]$EnrollTokenFile = ''
)

$ErrorActionPreference = 'Stop'

# wsl.exe / bash 输出是 UTF-8，中文 Windows 控制台默认 GBK：不设这一步，脚本里的中文提示会变成乱码。
# 只影响本进程的输出解码，不改系统区域设置。
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$env:PYTHONIOENCODING = 'utf-8'

$script:UnitName = 'io.feishu-agent.bridge.service'
$script:TaskName = 'FeishuBridgeBoot'
# conhost 只存在于 Windows；非 Windows 主机（macOS 上 dot-source 跑静态测试）没有 $env:SystemRoot，
# 直接 Join-Path null 会让测试连脚本都加载不了 —— 所以这里按「有 SystemRoot 才探测」写。
$script:ConhostHeadless = $null
if ($env:SystemRoot) {
    $conhostCandidate = Join-Path $env:SystemRoot 'System32\conhost.exe'
    if (Test-Path -LiteralPath $conhostCandidate) { $script:ConhostHeadless = $conhostCandidate }
}
$script:ConhostHeadlessSupported = $null
$script:PhaseResults = New-Object System.Collections.Generic.List[object]
# 诊断三件套：日志落到文件、记住「当前阶段」和「最后一条错误」。
# 起因（踩坑 21）：同事的 -Mode Prereq 退出码 2，报告里阶段表是空的 ——
# 报告只说「失败了」，没说停在哪一步、为什么，只能靠人在控制台往回翻。
$script:LogPath = ''
$script:CurrentPhase = ''
$script:LastErr = ''

# ---------------------------------------------------------------- 输出

function Write-LogLine([string]$Text) {
    # 每条输出都同时进日志文件：报告里给路径，出问题时一个文件就能定位。
    if (-not $script:LogPath) { return }
    try { Add-Content -LiteralPath $script:LogPath -Value $Text -Encoding UTF8 } catch { }
}

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "=== $Text ===" -ForegroundColor Cyan
    Write-LogLine "=== $Text ==="
}

function Write-Ok([string]$Text) {
    Write-Host "  [ok]   $Text" -ForegroundColor Green
    Write-LogLine "  [ok]   $Text"
}

function Write-Warn([string]$Text) {
    Write-Host "  [warn] $Text" -ForegroundColor Yellow
    Write-LogLine "  [warn] $Text"
}

function Write-Err([string]$Text) {
    Write-Host "  [fail] $Text" -ForegroundColor Red
    Write-LogLine "  [fail] $Text"
    $script:LastErr = $Text
}

function Get-ExitCodeMeaning([int]$Code) {
    # 纯函数（方便单测）：退出码 → 卡在哪一层。报告里必须出现这一行，
    # 否则读报告的人只知道「失败」，不知道 2 和 6 是不是同一件事。
    switch ($Code) {
        0 { return '成功' }
        1 { return '提权失败或参数错误（没有改动任何东西）' }
        2 { return 'Windows/WSL 前置不满足（A 阶段：WSL 组件、发行版、systemd、Linux 用户这一层）' }
        3 { return 'systemd 未就绪（发行版里 PID 1 不是 systemd）' }
        4 { return '代码缺失或不含 WSL 系统作用域补丁' }
        5 { return '拿不到飞书 open_id' }
        6 { return '依赖或 bridge 安装失败（C 阶段：apt/Node/lark-cli/bridge）' }
        7 { return '验收未通过（F 阶段断言失败）' }
        8 { return '保活/计划任务失败（E 阶段）' }
        default {
            if (Test-RebootRequiredCode $Code) { return '需要重启 Windows 后重跑（已完成的步骤会跳过）' }
            return ("未知退出码 $Code")
        }
    }
}

function Add-PhaseResult([string]$Name, [string]$Status, [string]$Detail) {
    $script:PhaseResults.Add([pscustomobject]@{ Phase = $Name; Status = $Status; Detail = $Detail })
}

# ---------------------------------------------------------------- 基础探测

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-RebootRequiredCode([int]$Code) {
    return ($Code -eq 3010 -or $Code -eq 1641)
}

function ConvertFrom-WslDistroList {
    # 纯函数（方便单测）：wsl -l -q 的文本 → 发行版名数组。
    # 两件事：wsl.exe 输出是 UTF-16LE（不清 NUL 会把名字比错）；空行不算发行版。
    # stderr 的告警不在这里处理——调用方用 -DropStderr 只取 stdout（混进来就会变成假发行版名）。
    #
    # 返回的是「摊平的数组」：空结果会被 PowerShell 展开成没有输出，所以调用方必须自己用 @() 兜住。
    # 2026-11-07 真机（Win11 26200 / WSL 3.0.3.0 / 全新机器，一个发行版都没装）：
    # wsl -l -q 返回 exit 0 + 空输出，空数组被展开成 $null，A 阶段因此误判
    # 「WSL 尚未初始化完成：请重启 Windows 后重跑」—— 重启多少次都不会变。
    param([string]$Text)
    $clean = ($Text -replace "`0", '')
    return @($clean -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}

function Get-WslDistros {
    # 三种结果语义必须分清：$null = wsl 调用真失败（未知）；@() = 调得通但没有任何发行版；否则是名字数组。
    $run = Invoke-Native -FilePath 'wsl.exe' -ArgumentList @('-l', '-q') -DropStderr
    if ($run.Code -ne 0) { return $null }
    # 内层 @() 把空结果变成空数组，外层 ,@() 挡住 return 的数组展开。少了任何一层，
    # 「一个发行版都没装」都会变成 $null，被上层读成「WSL 没初始化」。
    return ,@(ConvertFrom-WslDistroList -Text (($run.Lines | Out-String)))
}

function ConvertFrom-WslOutputLines([object[]]$Lines) {
    # 纯函数（方便单测）：wsl.exe 自己的告警写在 **stderr** 上，未加 -DropStderr 的调用会把它
    # 并进数据。真机（踩坑 23）：机器配了 localhost 代理，WSL 每次调用都多一行
    #   wsl: 检测到 localhost 代理配置，但未镜像到 WSL。NAT 模式下的 WSL 不支持 localhost 代理。
    # 于是 `id -u` 的输出变成告警文本（TryParse 失败 → 判定「没有普通用户」），
    # awk 取用户名也变成告警文本（被当成用户名写进 /etc/wsl.conf）。
    # 这里把 `wsl: …` / `wsl.exe: …` 行剔掉：只影响 Output（给解析用），Lines 里原文仍在。
    $kept = New-Object System.Collections.Generic.List[string]
    foreach ($line in @($Lines)) {
        $text = ([string]$line) -replace "`0", ''
        # wsl.exe 的三种噪声前缀（都在 stderr 上）：
        #   wsl: 检测到 localhost 代理配置……            ← 配置类告警
        #   wsl: Expected '=' in /etc/wsl.conf:1        ← 发行版配置解析失败
        #   <3>WSL (415 - Relay) ERROR: CreateProcess…  ← WSL 内部中继的报错（getpwnam 失败等）
        if ($text -match '^\s*wsl(\.exe)?\s*:') { continue }
        if ($text -match '^\s*WSL\s*:') { continue }
        if ($text -match '^\s*<\d+>\s*WSL\b') { continue }
        $kept.Add($text)
    }
    return (($kept | Out-String).Trim())
}

function Test-LinuxUserName([string]$Name) {
    # 纯函数（方便单测）：必须是 useradd/adduser 真的会接受的普通用户名。
    # 这条校验的意义：不校验时「告警文本」会被当作用户名一路传下去（踩坑 23）。
    if (-not $Name) { return $false }
    # -cmatch：PowerShell 的 -match 默认忽略大小写，用 -match 会把 'PC' 也判成合法。
    return [bool]($Name -cmatch '^[a-z_][a-z0-9_-]{0,31}$')
}

function ConvertFrom-WslConfLines([string]$Text) {
    # 纯函数（方便单测）：把 /etc/wsl.conf 的内容过滤成 WSL 能解析的行。
    # 为什么需要：踩坑 23 里我们自己的 bug 把一段中文告警写成了 `default=<告警>`，
    # 之后 WSL 每次调用都报
    #   wsl: Expected '=' in /etc/wsl.conf:1
    #   wsl: Invalid escaped character: '…' in /etc/wsl.conf:8
    # 且默认用户永远是 root。WSL 只接受 ASCII 的值，所以非 ASCII 的键值行也要丢掉。
    $kept = New-Object System.Collections.Generic.List[string]
    $dropped = New-Object System.Collections.Generic.List[string]
    $seenSection = $false
    foreach ($line in ($Text -split "`r?`n")) {
        $t = $line.Trim()
        if (-not $t) { continue }
        if ($t -match '^\[[^\[\]]+\]$') { $kept.Add($t); $seenSection = $true; continue }
        if ($t -match '^[#;]') { $kept.Add($t); continue }
        # 键值行必须落在某个 [section] 里：段头之前的「键=值」是 WSL 眼里的语法错误
        # （真机报的就是 "Expected '='"）。值只许 ASCII：非 ASCII 会被判 "Invalid escaped character"。
        if ($seenSection -and $t -match '^[A-Za-z][A-Za-z0-9_.-]*\s*=[\x20-\x7E]*$') { $kept.Add($t); continue }
        $dropped.Add($t)
    }
    return [pscustomobject]@{ Lines = $kept; Dropped = $dropped }
}

function Get-DistroUidState([string]$Name) {
    # 判定「默认用户是不是普通用户」的唯一实现：把**观察到的东西**一起返回，
    # 免得调用方只拿到 true/false、失败时说不清看到的是什么（踩坑 22 的教训）。
    # 只认纯数字：告警/别的话混进来时宁可判「没配好」，也不要误判成已配好。
    $run = Invoke-Wsl -WslArgs @('-d', $Name, '--', 'id', '-u') -IgnoreExitCode
    $text = ([string]$run.Output).Trim()
    $uid = 0
    $ok = $false
    if ($run.Code -eq 0 -and $text -match '^\d+$' -and [int]::TryParse($text, [ref]$uid)) {
        $ok = ($uid -ge 1000)
    }
    return [pscustomobject]@{ Code = $run.Code; Output = $text; Uid = $uid; Ok = $ok }
}

function Test-DistroConfigured([string]$Name) {
    # uid 0 不算「已创建用户」：root 的 HOME=/root，身份/路径全对不上。
    return (Get-DistroUidState $Name).Ok
}

function Wait-DistroConfigured([string]$Name, [int]$TimeoutSeconds = 60) {
    # 刚 --terminate 过就立刻断言必输：发行版重启是秒级到几十秒级（启用 systemd 后要等 boot 完成）。
    # 真机教训：建用户和 /etc/wsl.conf 都成功了，紧接着**一次** id -u 就判成「没有普通用户」→ exit 2。
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $attempt = 0
    $last = $null
    while ($true) {
        $attempt++
        $last = Get-DistroUidState $Name
        if ($last.Ok) {
            if ($attempt -gt 1) { Write-Ok ("{0} 已就绪（第 {1} 次探测）" -f $Name, $attempt) }
            $script:LastDistroUidState = $last
            return $true
        }
        if ((Get-Date) -ge $deadline) { break }
        Start-Sleep -Seconds 2
    }
    Write-Warn ("等待 {0} 就绪超时（{1}s，探测 {2} 次）：最后一次 id -u 输出「{3}」（exit {4}）" -f $Name, $TimeoutSeconds, $attempt, $last.Output, $last.Code)
    $script:LastDistroUidState = $last
    return $false
}

function ConvertTo-WslPath([string]$WindowsPath) {
    $p = $WindowsPath -replace '\\', '/'
    if ($p -match '^([A-Za-z]):(.*)$') {
        return '/mnt/' + $Matches[1].ToLower() + $Matches[2]
    }
    return $p
}

function Invoke-Native {
    # PS 5.1 的坑：把原生命令的 stderr 一起重定向（2>&1）时，$ErrorActionPreference='Stop'
    # 会把 stderr 每一行变成异常（NativeCommandError）。而 wsl.exe 的告警恰恰写在 stderr 上，
    # 那不是脚本失败。这里临时放宽，只按退出码判断成败。
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        # 解析型调用（例如 wsl -l -q 取发行版名）只认 stdout：stderr 混进数据会把
        # 「The system cannot find message text…」之类的告警当成发行版名。
        [switch]$DropStderr
    )
    # 另一个坑（真机踩过）：2>&1 收来的 stderr 是 ErrorRecord，之后 Out-String 会把它渲染成
    # 「所在位置 / CategoryInfo / NativeCommandError」一大块（控制台里是红的）。setup.sh 的
    # 「WARN: npm 还不在 PATH 里」就是这么变成红块的，紧接着 3 步其实全装成功了 —— 同事会以为坏了。
    # 所以在**捕获处**就把记录降级成纯文本：stderr 的内容一个字不少，PowerShell 的错误外壳全丢。
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($DropStderr) {
            $lines = & $FilePath @ArgumentList 2>$null | ForEach-Object { [string]$_ }
        }
        else {
            $lines = & $FilePath @ArgumentList 2>&1 | ForEach-Object {
                if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message }
                else { [string]$_ }
            }
        }
    }
    finally { $ErrorActionPreference = $previous }
    return [pscustomobject]@{ Code = $LASTEXITCODE; Lines = @($lines) }
}

function Invoke-Wsl {
    # 所有 wsl.exe / ubuntu.exe 调用都必须走这里（或 Invoke-Native）：PS 5.1 里
    # 「原生命令向 stderr 写一行 + 任何形式的重定向」会产生 NativeCommandError，
    # 在 $ErrorActionPreference='Stop' 下直接终止整个安装器。真机踩过：wsl --status
    # 把「没有发行版，运行 wsl --install」写在 stderr 上 → 退出码 1、无任何可读原因。
    # Invoke-Native 会在调用期间把 ErrorActionPreference 放宽成 Continue，只按退出码判断。
    param(
        [Parameter(Mandatory = $true)][string[]]$WslArgs,
        [string]$Exe = 'wsl.exe',
        [switch]$IgnoreExitCode
    )
    $run = Invoke-Native -FilePath $Exe -ArgumentList $WslArgs
    # Output 是给解析用的干净数据（告警行剔除）；原始 Lines 仍在 $run 里，需要排查时可看。
    $text = ConvertFrom-WslOutputLines -Lines $run.Lines
    if (-not $IgnoreExitCode -and $run.Code -ne 0) {
        # 报错信息用**原始**输出：wsl 的告警常常正是失败原因，不能被过滤掉。
        $rawText = ((($run.Lines | Out-String) -replace "`0", '')).Trim()
        throw "$Exe $($WslArgs -join ' ') 失败（exit $($run.Code)）：$rawText"
    }
    return [pscustomobject]@{ Code = $run.Code; Output = $text }
}

function Invoke-WslBash {
    # 多行 bash 经 base64 传入：PS 5.1 对内层引号转义不可靠，引号一多必被打散。
    param(
        [Parameter(Mandatory = $true)][string]$Script,
        [string]$AsUser = '',
        [switch]$IgnoreExitCode
    )
    # 本文件是 CRLF：here-string 里的 bash 脚本会带上 \r，bash 会报 "set: -: invalid option"。
    # 传给 Linux 之前必须归一成 LF。
    $normalized = $Script -replace "`r`n", "`n"
    $bytes = [Text.Encoding]::UTF8.GetBytes($normalized)
    $b64 = [Convert]::ToBase64String($bytes)
    $wslArgs = @('-d', $Distro)
    if ($AsUser) { $wslArgs += @('-u', $AsUser) }
    $wslArgs += @('--', 'bash', '-lc', ('echo ' + $b64 + ' | base64 -d | bash'))
    return (Invoke-Wsl -WslArgs $wslArgs -IgnoreExitCode:$IgnoreExitCode)
}

function Invoke-WslBashWithPasswordSudo {
    # 以普通用户身份跑脚本，并让脚本内部的 sudo 不再找人输密码（无人值守的 C 阶段需要这个）。
    # 密码只走标准输入：不进命令行、不进环境变量、不落文件。做法：
    #   1) 脚本本身写成 Windows 临时文件（里面没有机密），再用 /mnt 路径交给 WSL 的 bash 执行；
    #   2) 该 bash 的 stdin 就是我们的管道，脚本第一行 `read -r SUDO_PW` 只吃掉那一行密码；
    #   3) 随后 `sudo -S -v` 预热时间戳 —— 实测 sudo 的 timestamp 按 tty 记，跨 `wsl` 调用不继承，
    #      所以预热必须与 setup.sh 在**同一次** bash 会话里完成。
    # 为什么不像 Invoke-WslBash 那样把脚本 base64 塞进命令行：`wsl.exe` 的命令行还要再过一层
    # Windows/shell 解析（实测：`$(...)`/`$var`/`;` 会在到达 bash 之前被展开、拆散成空命令）。
    # 走文件就没有任何要转义的字符，密码也不必编码进 argv。
    param(
        [Parameter(Mandatory = $true)][string]$Script,
        [Parameter(Mandatory = $true)][Security.SecureString]$Password
    )
    $user = Resolve-LinuxUser
    $plain = ConvertFrom-SecureStringPlain $Password
    if (-not $plain) {
        Write-Err '给了 -LinuxPassword 但内容为空：无法预授权 sudo。'
        return [pscustomobject]@{ Code = 2; Output = '' }
    }
    $prefix = @'
set -u
read -r SUDO_PW || true
if [ -n "${SUDO_PW:-}" ]; then printf '%s\n' "$SUDO_PW" | sudo -S -v >/dev/null 2>&1 || true; fi
unset SUDO_PW
'@
    $body = (($prefix + "`n" + $Script) -replace "`r`n", "`n")
    $runDir = Join-Path $env:ProgramData 'feishu-kit\run'
    New-Item -ItemType Directory -Path $runDir -Force | Out-Null
    $localScript = Join-Path $runDir ('sudo-run-' + [guid]::NewGuid().ToString('N') + '.sh')
    [IO.File]::WriteAllText($localScript, $body, (New-Object System.Text.UTF8Encoding($false)))
    $wslScript = ConvertTo-WslPath $localScript
    try {
        $wslArgs = @('-d', $Distro, '-u', $user, '--', 'bash', '-lc', $wslScript)
        $run = Invoke-NativeStdIn -FilePath 'wsl.exe' -ArgumentList $wslArgs -InputText ("{0}`n" -f $plain)
    }
    finally {
        $plain = ''
        Remove-Item -LiteralPath $localScript -Force -ErrorAction SilentlyContinue
    }
    return [pscustomobject]@{ Code = $run.Code; Output = (($run.Lines | Out-String) -replace "`0", '') }
}
function Resolve-LinuxUser {
    if ($LinuxUser) { return $LinuxUser }
    $probe = Invoke-Wsl -WslArgs @('-d', $Distro, '--', 'id', '-un') -IgnoreExitCode
    $name = ([string]$probe.Output).Trim()
    if ($probe.Code -ne 0 -or -not (Test-LinuxUserName $name)) {
        throw "无法确定 $Distro 的默认 Linux 用户（exit $($probe.Code)，输出「$name」）：请用 -LinuxUser 指定。"
    }
    return $name
}

# ---------------------------------------------------------------- 离线载荷（-PayloadDir）
#
# 原则：不写第二套安装器。载荷只回答「这一项从哪来」，判定、幂等、断言、退出码全部复用现有实现。
# 载荷布局与文件名由 DESIGN §2 冻结，这里是**唯一**的路径解析处（A 阶段与 D 阶段都从 Get-PayloadItems 取）。

function Test-LocalDrivePath([string]$Path) {
    # 纯函数（方便单测）：发行版落盘目录必须是本地盘绝对路径。
    # wsl --import 把 ext4 的 VHDX 建在该目录下：放 UNC/网络盘时跨盘 I/O + 无 POSIX 语义，
    # systemd/sqlite/文件权限全部不可靠（和 setup.sh 的 /mnt 守卫是同一个理由）。
    if (-not $Path) { return $false }
    $text = ([string]$Path).Trim()
    if ($text.StartsWith('\\') -or $text.StartsWith('//')) { return $false }
    return [bool]($text -match '^[A-Za-z]:')
}

function Resolve-PayloadFile([string]$Root, [string]$Pattern) {
    # 纯函数（方便单测）：载荷根 + 相对通配符 → 第一个匹配文件的绝对路径；没有就返回空字符串。
    if (-not $Root) { return '' }
    $found = @(Get-ChildItem -Path (Join-Path $Root $Pattern) -File -ErrorAction SilentlyContinue | Sort-Object Name)
    if ($found.Count -eq 0) { return '' }
    return $found[0].FullName
}

function Get-PayloadItems([string]$Root) {
    # 载荷条目表（DESIGN §2 的冻结文件名）→ 绝对路径。空 -PayloadDir 返回空表（= 纯在线）。
    $items = @{}
    if (-not $Root) { return $items }
    $patterns = [ordered]@{
        ubuntu  = 'ubuntu\*.wsl'
        wsl     = 'windows\wsl.*.x64.msi'
        openssh = 'windows\OpenSSH-*.msi'
        node    = 'node\node-*.tar.xz'
        npm     = 'npm\lark-cli-*.tar.gz'
    }
    foreach ($key in $patterns.Keys) {
        $file = Resolve-PayloadFile -Root $Root -Pattern $patterns[$key]
        if ($file) { $items[$key] = $file }
    }
    $debs = @(Get-ChildItem -Path (Join-Path $Root 'apt\*.deb') -File -ErrorAction SilentlyContinue)
    if ($debs.Count -gt 0) { $items['apt'] = (Join-Path $Root 'apt') }
    return $items
}

function Test-PayloadRoot([string]$Root) {
    # 空字符串 = 纯在线（合法）；给了就必须是存在的目录。返回 '' 表示可用。
    if (-not $Root) { return '' }
    if (-not (Test-Path -LiteralPath $Root)) { return "载荷目录不存在：$Root" }
    if (-not (Test-Path -LiteralPath $Root -PathType Container)) { return "载荷路径不是目录：$Root" }
    return ''
}

function Get-DistroRootPath {
    # 离线 import 的落盘目录：显式 -DistroRoot 优先，否则 <SystemDrive>\WSL\<Distro>（DESIGN §3.1）。
    if ($DistroRoot) { return $DistroRoot }
    $drive = if ($env:SystemDrive) { $env:SystemDrive } else { 'C:' }
    return ($drive.TrimEnd('\') + '\WSL\' + $Distro)
}

function ConvertTo-DefaultUnixUser([string]$Name) {
    # 纯函数（方便单测）：Windows 账户名 → 合法 UNIX 用户名（DESIGN §3.2）。
    # 小写；非 [a-z0-9-] 换成 '-'；首字符不能是数字/'-'（useradd 会拒绝）→ 补 'u'；最长 32。
    $value = ([string]$Name).Trim().ToLowerInvariant()
    $value = ($value -replace '[^a-z0-9-]', '-')
    $value = ($value -replace '-{2,}', '-').Trim('-')
    if (-not $value) { return 'ubuntu' }
    if ($value -notmatch '^[a-z]') { $value = 'u' + $value }
    if ($value.Length -gt 32) { $value = $value.Substring(0, 32).TrimEnd('-') }
    return $value
}

function ConvertTo-BashQuoted([string]$Value) {
    # 纯函数（方便单测）：值 → bash 单引号字面量。载荷路径可能带空格/中文，直接拼进 -lc 字符串会散。
    return ("'" + ([string]$Value -replace "'", "'\''") + "'")
}

function Format-ProcessArguments([string[]]$Values) {
    # 纯函数（方便单测）：参数数组 → ProcessStartInfo.Arguments 的单字符串。
    # PS 5.1 跑在 .NET Framework 上，ProcessStartInfo 没有 ArgumentList（那是 .NET Core 才有的），
    # 所以这里的引号转义是必需的，不是风格选择。
    $parts = New-Object System.Collections.Generic.List[string]
    foreach ($value in $Values) {
        $text = [string]$value
        if ($text -match '[\s"]') { $parts.Add('"' + ($text -replace '"', '\"') + '"') }
        else { $parts.Add($text) }
    }
    return ($parts -join ' ')
}

function Invoke-NativeStdIn {
    # 原生 exe + 标准输入。**密码只能这么进 chpasswd**：命令行参数会留在进程列表、Transcript 日志、
    # 安装报告里（DESIGN §3.2 明确禁止），标准输入不会。
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [string]$InputText = ''
    )
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $FilePath
    $info.Arguments = (Format-ProcessArguments $ArgumentList)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $info
    $code = -1
    $stdout = ''
    $stderr = ''
    try {
        [void]$proc.Start()
        $proc.StandardInput.Write($InputText)
        $proc.StandardInput.Close()
        $stdout = $proc.StandardOutput.ReadToEnd()
        $stderr = $proc.StandardError.ReadToEnd()
        $proc.WaitForExit()
        $code = $proc.ExitCode
    }
    finally {
        try { $proc.Dispose() } catch { }
    }
    $text = (([string]$stdout + [string]$stderr) -replace "`0", '')
    return [pscustomobject]@{ Code = $code; Lines = @($text -split "`r?`n") }
}

function ConvertFrom-SecureStringPlain([Security.SecureString]$Value) {
    # SecureString → 明文（只在内存里活一会儿，调用方用完立刻清引用）。PS 5.1 没有
    # ConvertFrom-SecureString -AsPlainText（那是 PS 7），所以走 BSTR。
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Value)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

function Get-TailnetSetupArgs {
    # 传给 setup.sh 的 tailnet/自上报参数（空字符串 = 不涉及，行为与以前逐字节一致）。
    $parts = @()
    if ($TailnetJoin) { $parts += '--tailnet-join' }
    if ($TailnetKsHost) { $parts += ('--tailnet-ks-host ' + (ConvertTo-BashQuoted $TailnetKsHost)) }
    if ($TailnetLabel) { $parts += ('--tailnet-label ' + (ConvertTo-BashQuoted $TailnetLabel)) }
    if ($TailnetTag) { $parts += ('--tailnet-tag ' + (ConvertTo-BashQuoted $TailnetTag)) }
    if ($OnboardFile) { $parts += ('--onboard-file ' + (ConvertTo-BashQuoted $OnboardFile)) }
    if ($EnrollTokenFile) {
        $wslToken = ConvertTo-WslPath $EnrollTokenFile
        $parts += ('--enroll --enroll-token-file ' + (ConvertTo-BashQuoted $wslToken))
    }
    if ($parts.Count -eq 0) { return '' }
    return (' ' + ($parts -join ' '))
}

function Get-SetupPayloadArgs {
    # 传给 setup.sh 的载荷参数（空字符串 = 纯在线）。bash 单引号包住，空格/中文路径都不会被打散。
    if (-not $PayloadDir) { return '' }
    return (' --payload ' + (ConvertTo-BashQuoted (ConvertTo-WslPath $PayloadDir)))
}

# ---------------------------------------------------------------- 署名

function Get-ExistingSignature {
    # 升级时沿用安装者上次定的署名：只读 config.json，不碰状态。
    param([string]$User)
    $read = Invoke-WslBash -Script 'cat "$HOME/.feishu-personal-agent/config.json" 2>/dev/null' -AsUser $User -IgnoreExitCode
    if ($read.Code -ne 0 -or -not $read.Output) { return '' }
    try {
        $config = $read.Output | ConvertFrom-Json
        if ($config.signature) { return ([string]$config.signature).Trim() }
        return ''
    }
    catch { return '' }
}

function Resolve-SignatureValue {
    # 决策：署名由安装者决定。优先级 = 命令行 -Signature → 当场提问 → 既有配置 → 内置默认。
    param([string]$User)
    if ($Signature) {
        # 在 PS 里先拦超长：否则要等到 install.py 深处才抛 RuntimeError，用户只看到 traceback。
        $trimmed = $Signature.Trim()
        if ($trimmed.Length -gt 60) {
            throw ("回复署名过长（{0} 字，上限 60）：请给短一点，例如「来自{{owner}}的 AI助手」。" -f $trimmed.Length)
        }
        return $trimmed
    }
    $existing = Get-ExistingSignature -User $User
    $interactive = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
    if (-not $interactive) { return $existing }
    $hint = if ($existing) { '回车沿用「' + $existing + '」' } else { '回车用内置模板（其中 {owner} 渲染成这台机器的账号姓名）' }
    $answer = ''
    try { $answer = [string](Read-Host ("回复正文末尾的署名（{0}）" -f $hint)) } catch { $answer = '' }
    $answer = $answer.Trim()
    if ($answer) { return $answer }
    return $existing
}

# ---------------------------------------------------------------- 代码来源

function Resolve-SourceRoot {
    if ($SourcePath) {
        if (-not (Test-Path -LiteralPath $SourcePath)) {
            throw "SourcePath 不存在：$SourcePath"
        }
        return (Resolve-Path -LiteralPath $SourcePath).ProviderPath
    }
    # dist/wsl2/install-windows.ps1 → 仓库根；打包目录布局见 dist/wsl2/pack-windows.sh
    $candidates = @(
        (Join-Path $PSScriptRoot '..\..'),
        (Join-Path $PSScriptRoot '..\..\repo'),
        (Join-Path $PSScriptRoot '..')
    )
    foreach ($candidate in $candidates) {
        $full = [IO.Path]::GetFullPath($candidate)
        if (Test-Path -LiteralPath (Join-Path $full 'dist\wsl2\setup.sh')) { return $full }
    }
    throw "找不到仓库工作树：请用 -SourcePath 指定（需含 dist\wsl2\setup.sh）。"
}

function Test-SourceTree([string]$Root) {
    $required = @(
        'dist\wsl2\setup.sh',
        'dist\wsl2\wsl\finalize-systemd.sh',
        'dist\wsl2\wsl\verify.sh',
        'dist\wsl2\windows\feishu-holder.ps1',
        'bridge\cli.py',
        # 挂起开关与安装器是 bridge 的强依赖（cli/service 里 from . import hold）：
        # 只查 cli.py 时，漏拷会在 F 阶段验收才炸成 ImportError，定位成本高。
        'bridge\hold.py',
        'install.py'
    )
    foreach ($rel in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $Root $rel))) {
            return "缺少 $rel"
        }
    }
    # WSL 系统作用域补丁：没有它 feishu-bridge 在系统级 unit 下会误报 process_running=false。
    $cli = Get-Content -LiteralPath (Join-Path $Root 'bridge\cli.py') -Raw
    if ($cli -notmatch '_system_scope_installed') {
        return 'bridge/cli.py 不含 WSL 系统作用域补丁（_system_scope_installed）'
    }
    return ''
}

# ---------------------------------------------------------------- 阶段 A：环境

function Set-IniValue {
    # 纯函数（改的是传入的 List；方便单测）：确保 [Section] 段里 Key=Value 存在且取值正确。
    # /etc/wsl.conf 的两段（[boot] systemd / [user] default）共用这一段解析：同一事实只有一处实现。
    param(
        # 用 IList 而不是 List[string]：PS 5.1 把泛型集合参数按元素绑定，空列表会被当成空字符串拒掉。
        # 这里要的是「同一个可变列表的引用」——传值改了调用方就能看到。
        [System.Collections.IList]$Lines,
        [Parameter(Mandatory = $true)][string]$Section,
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][string]$Value
    )
    if ($null -eq $Lines) { throw 'Set-IniValue 需要一个可变的行列表（List[string]）' }
    $sectionIndex = -1
    for ($i = 0; $i -lt $Lines.Count; $i++) {
        if ($Lines[$i].Trim() -ieq $Section) { $sectionIndex = $i; break }
    }
    if ($sectionIndex -lt 0) {
        if ($Lines.Count -gt 0 -and $Lines[$Lines.Count - 1].Trim() -ne '') { $Lines.Add('') }
        $Lines.Add($Section)
        $Lines.Add(('{0}={1}' -f $Key, $Value))
        return
    }
    $sectionEnd = $Lines.Count
    for ($i = $sectionIndex + 1; $i -lt $Lines.Count; $i++) {
        if ($Lines[$i].Trim() -match '^\[.+\]$') { $sectionEnd = $i; break }
    }
    $found = $false
    for ($i = $sectionIndex + 1; $i -lt $sectionEnd; $i++) {
        if ($Lines[$i].Trim() -match ('^' + [regex]::Escape($Key) + '\s*=')) {
            $Lines[$i] = ('{0}={1}' -f $Key, $Value)
            $found = $true
        }
    }
    if (-not $found) { $Lines.Insert($sectionIndex + 1, ('{0}={1}' -f $Key, $Value)) }
}

function Set-WslConfSystemd([string]$Name, [string]$DefaultUser = '') {
    # systemd 是「发行版」配置：权威位置是发行版内 /etc/wsl.conf 的 [boot]。
    # %USERPROFILE%\.wslconfig 只有 [wsl2]/[general]/[experimental]，写它无效（本脚本不写它）。
    #
    # -DefaultUser 只有离线 import 分支会传：那种发行版没有 Store 版的 OOBE，没人给它写
    # [user] default=<user>，不写这一项就等于「建了用户但默认进不去」。默认空 = 只保证 systemd。 
    # 非法用户名直接忽略：写进 [user] default= 会让 WSL 整份 wsl.conf 解析失败（踩坑 23）。
    if ($DefaultUser -and -not (Test-LinuxUserName $DefaultUser)) {
        Write-Warn ("默认用户名「{0}」不是合法 Linux 用户名，不写入 /etc/wsl.conf。" -f $DefaultUser)
        $DefaultUser = ''
    }
    $exists = $true
    $probeFile = Invoke-Native -FilePath 'wsl.exe' -ArgumentList @('-d', $Name, '-u', 'root', '--', 'test', '-f', '/etc/wsl.conf')
    if ($probeFile.Code -ne 0) { $exists = $false }
    $current = ''
    $parsedConf = $null
    if ($exists) {
        $probe = Invoke-Native -FilePath 'wsl.exe' -ArgumentList @('-d', $Name, '--', 'cat', '/etc/wsl.conf')
        if ($probe.Code -ne 0) {
            Write-Warn "读取 $Name 的 /etc/wsl.conf 失败（exit $($probe.Code)），未做写入。"
            return 'failed'
        }
        $current = ((($probe.Lines | Out-String) -replace "`0", '')).Trim()
        # 已被写坏的文件先过滤：WSL 解析不了的垃圾行留着，它每次调用都会报警，
        # 而且 `[user] default=` 永远不生效（真机就是这样卡在「默认用户是 root」）。
        $parsedConf = ConvertFrom-WslConfLines -Text $current
        if ($parsedConf.Dropped.Count -gt 0) {
            Write-Warn ("/etc/wsl.conf 里有 {0} 行 WSL 解析不了（会一直报警且让 [user] default 失效），本次重写时丢掉：" -f $parsedConf.Dropped.Count)
            foreach ($bad in $parsedConf.Dropped) { Write-Warn ('  | ' + $bad) }
            $backupSuffix = (Get-Date).ToString('yyyyMMdd-HHmmss')
            [void](Invoke-Native -FilePath 'wsl.exe' -ArgumentList @('-d', $Name, '-u', 'root', '--', 'cp', '-f', '/etc/wsl.conf', ('/etc/wsl.conf.broken-' + $backupSuffix)))
            $current = ($parsedConf.Lines -join "`n")
        }
    }
    # 返回字符串而不是 bool：调用方要据此决定「需不需要 wsl --shutdown」。
    # 已经配好就不要再关整台虚机（每次升级都重启 VM 会白丢采集窗口，还会触发 WSLg 弹窗）。
    # 离线建用户时要求「systemd 与 [user] default 都已在位」才算 already：只查一半等于没配好。
    $repaired = ($null -ne $parsedConf -and $parsedConf.Dropped.Count -gt 0)
    $systemdReady = (-not $repaired) -and [bool]($current -match '(?m)^\s*systemd\s*=\s*true')
    $userReady = $true
    if ($DefaultUser) {
        $userReady = [bool]($current -match ('(?m)^\s*default\s*=\s*' + [regex]::Escape($DefaultUser) + '\s*$'))
    }
    if ($systemdReady -and $userReady) { return 'already' }

    $lines = New-Object System.Collections.Generic.List[string]
    if ($current) { foreach ($l in ($current -split "`r?`n")) { $lines.Add($l) } }
    Set-IniValue -Lines $lines -Section '[boot]' -Key 'systemd' -Value 'true'
    if ($DefaultUser) { Set-IniValue -Lines $lines -Section '[user]' -Key 'default' -Value $DefaultUser }
    $content = ($lines -join "`n") + "`n"
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($content))
    if ($exists) {
        [void](Invoke-Native -FilePath 'wsl.exe' -ArgumentList @('-d', $Name, '-u', 'root', '--', 'cp', '-n', '/etc/wsl.conf', '/etc/wsl.conf.bak'))
    }
    $written = Invoke-Native -FilePath 'wsl.exe' -ArgumentList @('-d', $Name, '-u', 'root', '--', 'bash', '-lc', ('echo ' + $b64 + ' | base64 -d > /etc/wsl.conf && echo WSL_CONF_OK'))
    if ($written.Code -eq 0) { return 'changed' }
    return 'failed'
}

function Write-WslConfigNotice {
    # WSL 会在 stderr 上抱怨 .wslconfig 里的无效键。常见历史遗留：[boot] 段（WSL 从来不认，
    # systemd 只认发行版内 /etc/wsl.conf）。注意 vmIdleTimeout 在 WSL 3.0.3.0 上**仍然有效**，
    # 不是无效键（长期误传，实测见 docs/HISTORY.md）。不改用户文件：只把事实和后果说清楚。
    # 非 Windows 主机（macOS 上 dot-source 跑测试）没有 USERPROFILE：直接跳过这项 Windows 专属提示。
    if (-not $env:USERPROFILE) { return }
    $path = Join-Path $env:USERPROFILE '.wslconfig'
    if (-not (Test-Path -LiteralPath $path)) { return }
    $content = [IO.File]::ReadAllText($path)
    if ($content -match '(?m)^\s*\[boot\]') {
        Write-Warn "发现 $path 里有 [boot] 段：WSL 不认这个段（systemd 只认发行版内 /etc/wsl.conf），会被忽略并告警。"
    }
    # vmIdleTimeout 在 WSL 3.0.3.0 上仍然有效（实测：60000 → 零客户端 100 秒内虚机消失；
    # -1 → 同样条件下虚机保持存活）。它只是「第二道保险」，保活仍以 holder 为准。
    if ($content -notmatch '(?m)^\s*vmIdleTimeout\s*=') {
        Write-Warn ("$path 没有 vmIdleTimeout：虚机在没有 wsl 客户端时会按默认 60 秒空闲回收，建议设为 -1（见 windows\quiet-wsl-flash.ps1）")
    }
}

function Install-WslFromPayload {
    # 离线 A1（DESIGN §3.1 第 1 条）：DISM 启用两项可选功能 → MSI 装 WSL 客户端。
    # 返回 0 成功 / 3010 需要重启 / 2 失败。判定与在线路径同一把尺：装完必须能跑 wsl --status，
    # 否则「装好了」是假话（这一步不自己判断成功，交给调用方重新探测）。
    param([hashtable]$Items)
    $dismArgs = @('/online', '/enable-feature',
        '/featurename:Microsoft-Windows-Subsystem-Linux',
        '/featurename:VirtualMachinePlatform', '/all', '/norestart')
    Write-Warn '离线启用可选功能：Microsoft-Windows-Subsystem-Linux + VirtualMachinePlatform（DISM）…'
    $dism = Invoke-Native -FilePath 'dism.exe' -ArgumentList $dismArgs
    $dismText = ((($dism.Lines | Out-String) -replace "`0", '')).Trim()
    if ($dismText) { Write-Host $dismText }
    $needReboot = Test-RebootRequiredCode $dism.Code
    if ($dism.Code -ne 0 -and -not $needReboot) {
        Write-Err "DISM 启用 WSL 可选功能失败（exit $($dism.Code)）。"
        Write-Warn '下一步：把上面 DISM 输出原样贴出来报告；家庭版/精简镜像可能需要改用 Windows 更新或 MSI 单独安装。'
        return 2
    }
    Write-Ok '可选功能已启用（Microsoft-Windows-Subsystem-Linux / VirtualMachinePlatform）'

    if (-not $Items.ContainsKey('wsl')) {
        Write-Err '载荷缺少 windows\wsl.*.x64.msi：离线装不了 WSL 客户端（可选功能只是前提，不是 wsl.exe）。'
        Write-Warn '下一步：把 WSL 的 x64 MSI 放进 payload\windows\ 后重跑；或去掉 -PayloadDir 走联网安装。'
        return 2
    }
    $msi = [string]$Items['wsl']
    Write-Warn "离线安装 WSL 客户端：$msi"
    # 从网络位置拷来的 MSI 带 MOTW：不解除会被 SmartScreen/Installer 拦成无提示失败。
    Unblock-File -LiteralPath $msi -ErrorAction SilentlyContinue
    $proc = Start-Process -FilePath 'msiexec.exe' `
        -ArgumentList @('/i', ('"{0}"' -f $msi), '/qn', '/norestart') -PassThru -Wait
    $msiCode = 0
    if ($null -ne $proc) { $msiCode = [int]$proc.ExitCode }
    if ($msiCode -ne 0 -and -not (Test-RebootRequiredCode $msiCode)) {
        Write-Err "WSL MSI 安装失败（msiexec exit $msiCode）。"
        Write-Warn '下一步：确认 MSI 是 x64 且完整（payload\SHA256SUMS 核对一遍），或用 msiexec /l*v 抓日志定位。'
        return 2
    }
    if ($msiCode -ne 0) { $needReboot = $true }
    if ($needReboot) {
        Write-Warn 'WSL 组件已装好，但系统要求重启：请重启 Windows 后原样重跑（已完成的步骤会跳过）。'
        return 3010
    }
    return 0
}

function Get-WslRegularUser {
    # 幂等判定的唯一来源：发行版里已有的 uid>=1000 普通用户（nologin/false 的空壳账号不算）。
    # 建用户之前问一次，已存在就不再问（DESIGN §3.2 的幂等要求）。
    $probe = Invoke-WslBash -AsUser 'root' -IgnoreExitCode `
        -Script 'awk -F: ''$3 >= 1000 && $3 < 65534 && $7 !~ /(nologin|false)$/ { print $1 }'' /etc/passwd'
    if ($probe.Code -ne 0) { return '' }
    $candidates = @((($probe.Output -split "`r?`n") | ForEach-Object { $_.Trim() } | Where-Object { $_ }))
    $users = @($candidates | Where-Object { Test-LinuxUserName $_ })
    if ($users.Count -eq 0) {
        if ($candidates.Count -gt 0) {
            # 读到的东西不像用户名：宁可当作「没有普通用户」去建一个，也不能把这段文本
            # 当成用户名写进 /etc/wsl.conf（踩坑 23：那段文本是 wsl.exe 的代理告警）。
            Write-Warn ("普通用户探测结果不是合法用户名，已忽略：{0}" -f ($candidates -join ' / '))
        }
        return ''
    }
    return [string]$users[0]
}

function New-WslOfflineUser {
    # 离线 A2 的第二步（DESIGN §3.2）：代替 Store 版的 OOBE 建一个普通用户。
    # 幂等：已有 uid>=1000 的普通用户 → 复用，不重建、不再问。
    # 密码只经 stdin 交给 chpasswd，绝不出现在命令行参数/Transcript 日志/安装报告里。
    # 返回用户名；返回 '' 表示失败（调用方 return 2，不静默降级）。
    $user = Get-WslRegularUser
    if ($user) {
        Write-Ok "Linux 普通用户已存在：$user（跳过建用户，不重复提问）"
    }
    else {
        $defaultUser = if ($LinuxUser) { ConvertTo-DefaultUnixUser $LinuxUser } else { ConvertTo-DefaultUnixUser $env:USERNAME }
        # GUI 向导/已提权会话可以把密码直接传进来（SecureString 只在进程内）：跳过所有提问。
        $givenPassword = ($null -ne $LinuxPassword)
        $interactive = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
        if (-not $givenPassword -and -not $interactive) {
            Write-Err '离线路径需要建一个 Linux 普通用户，但当前会话没有控制台可交互（用户名/密码必须人工输入）。'
            Write-Warn '下一步（在 WSL 窗口里手工执行，然后原样重跑）：'
            Write-Warn ("  wsl -d {0} -u root -- useradd -m -s /bin/bash -G sudo <用户名>" -f $Distro)
            Write-Warn ("  wsl -d {0} -u root -- passwd <用户名>" -f $Distro)
            Write-Warn ("  并在 /etc/wsl.conf 写入 [user] default=<用户名>（本脚本重跑时会补 [boot] systemd=true）")
            return ''
        }
        Write-Warn "离线导入的发行版没有普通用户（$Distro 不是 Store 版，没有 OOBE）：由本脚本建一个。"
        if ($givenPassword) {
            $user = $defaultUser
            $plain = ConvertFrom-SecureStringPlain $LinuxPassword
            $again = $plain
            if (-not $plain) {
                $plain = ''; $again = ''
                Write-Err '密码不能为空：未做任何修改。'
                return ''
            }
            Write-Ok ("用 -LinuxPassword 建用户：{0}（不提问）" -f $user)
        }
        else {
            $answer = ''
            try { $answer = [string](Read-Host ("UNIX 用户名（回车用 {0}）" -f $defaultUser)) } catch { $answer = '' }
            $answer = $answer.Trim()
            $user = ConvertTo-DefaultUnixUser ($(if ($answer) { $answer } else { $defaultUser }))
            if ($answer -and $answer -ne $user) { Write-Warn "用户名按 Linux 规则归一：$answer → $user" }

            $first = Read-Host ('{0} 的密码（输入不回显）' -f $user) -AsSecureString
            $second = Read-Host '再输一遍确认' -AsSecureString
            $plain = ConvertFrom-SecureStringPlain $first
            $again = ConvertFrom-SecureStringPlain $second
            if (-not $plain) {
                $plain = ''; $again = ''
                Write-Err '密码不能为空：未做任何修改。'
                return ''
            }
            if ($plain -ne $again) {
                $plain = ''; $again = ''
                Write-Err '两次输入的密码不一致：未做任何修改。'
                return ''
            }
        }
        $createScript = @(
            'set -eu',
            'getent group sudo >/dev/null 2>&1 || groupadd sudo',
            ("id -u '{0}' >/dev/null 2>&1 || useradd -m -s /bin/bash -G sudo '{0}'" -f $user),
            ("id -u '{0}' >/dev/null 2>&1" -f $user),
            'echo USER_CREATED'
        ) -join "`n"
        $created = Invoke-WslBash -AsUser 'root' -IgnoreExitCode -Script $createScript
        if ($created.Code -ne 0 -or $created.Output -notmatch 'USER_CREATED') {
            $plain = ''; $again = ''
            Write-Err ("创建 Linux 用户 $user 失败（exit $($created.Code)）：$($created.Output)")
            Write-Warn ("下一步：wsl -d {0} -u root -- useradd -m -s /bin/bash -G sudo {1} 后重跑。" -f $Distro, $user)
            return ''
        }
        # 密码走 stdin：chpasswd 从标准输入读 user:password，命令行上没有明文。
        $pw = Invoke-NativeStdIn -FilePath 'wsl.exe' `
            -ArgumentList @('-d', $Distro, '-u', 'root', '--', 'chpasswd') `
            -InputText ("{0}:{1}`n" -f $user, $plain)
        $plain = ''; $again = ''
        if ($pw.Code -ne 0) {
            Write-Err ("设置 $user 的密码失败（chpasswd exit $($pw.Code)）：$((($pw.Lines -join ' ')).Trim())")
            Write-Warn ("下一步：wsl -d {0} -u root -- passwd {1} 手工设密码后重跑。" -f $Distro, $user)
            return ''
        }
        Write-Ok "已创建 Linux 普通用户 $user（sudo 组，密码已设置；明文未进入命令行/日志/报告）"
    }

    $conf = Set-WslConfSystemd -Name $Distro -DefaultUser $user
    if ($conf -eq 'failed') {
        Write-Err '未能写入发行版 /etc/wsl.conf（[boot] systemd=true + [user] default=<user>），systemd 与本用户都不会生效。'
        Write-Warn ("下一步：wsl -d {0} -u root -- bash -lc 'printf ""[boot]\nsystemd=true\n[user]\ndefault={1}\n"" >> /etc/wsl.conf' 后重跑。" -f $Distro, $user)
        return ''
    }
    if ($conf -eq 'changed') {
        # 只重启本发行版：wsl --shutdown 会把整台虚机的所有发行版（含别人的生产 Ubuntu / holder）一起关掉。
        [void](Invoke-Wsl -WslArgs @('--terminate', $Distro) -IgnoreExitCode)
        Start-Sleep -Seconds 2
    }
    if (-not (Wait-DistroConfigured -Name $Distro -TimeoutSeconds 60)) {
        $state = $script:LastDistroUidState
        Write-Err "建完用户后仍探测不到普通用户（uid>=1000）：/etc/wsl.conf 的 [user] default=$user 可能没生效。"
        # 把「看到的原始事实」写进日志：否则下一份报告还是只有一句结论（踩坑 22 的教训）。
        Write-Warn ("最后一次探测：id -u → 「{0}」（exit {1}）" -f $state.Output, $state.Code)
        $confProbe = Invoke-WslBash -AsUser 'root' -IgnoreExitCode `
            -Script "grep -nE '^[[:space:]]*(default|systemd)[[:space:]]*=' /etc/wsl.conf 2>/dev/null || echo NO_MATCH"
        Write-Warn ("/etc/wsl.conf 里的 default/systemd → {0}" -f ((($confProbe.Output -split "`r?`n") | Where-Object { $_ }) -join ' | '))
        $userProbe = Invoke-WslBash -AsUser $user -IgnoreExitCode -Script 'id -u; id -un'
        Write-Warn ("以 {0} 身份跑 id -u / id -un → {1}" -f $user, ((($userProbe.Output -split "`r?`n") | Where-Object { $_ }) -join ' | '))
        $existsProbe = Invoke-WslBash -AsUser 'root' -IgnoreExitCode -Script ("id -u '" + $user + "' 2>/dev/null; getent passwd '" + $user + "' | cut -d: -f1,3,7")
        Write-Warn ("以 root 查 {0} → {1}" -f $user, ((($existsProbe.Output -split "`r?`n") | Where-Object { $_ }) -join ' | '))
        Write-Warn ("下一步：wsl -d {0} -- id -u / wsl -d {0} -u root -- cat /etc/wsl.conf，把上面几行一起发回来。" -f $Distro)
        return ''
    }
    return $user
}

function Install-DistroFromPayload {
    # 离线 A2（DESIGN §3.1 第 2 条）：wsl --import 一个 .wsl 镜像，再交给 New-WslOfflineUser 建用户。
    # 返回 0 成功 / 2 失败（前置不满足）。其后（内核/systemd/断言）全部走现有代码，不复制一份。
    param([hashtable]$Items)
    if (-not $Items.ContainsKey('ubuntu')) {
        Write-Err '载荷缺少 ubuntu\*.wsl 镜像：离线装不了发行版。'
        Write-Warn '下一步：把 Ubuntu 的 WSL 镜像（如 noble-wsl-amd64.wsl）放进 payload\ubuntu\ 后重跑；或去掉 -PayloadDir 走联网安装。'
        return 2
    }
    $root = Get-DistroRootPath
    if (-not (Test-LocalDrivePath $root)) {
        Write-Err "-DistroRoot 必须是本地盘绝对路径（当前：$root）。"
        Write-Warn 'wsl --import 会把 ext4 的 VHDX 建在该目录下：放网络盘（UNC）时跨盘 I/O + 无 POSIX 语义，'
        Write-Warn 'systemd/sqlite/文件权限全部不可靠 —— 这不是洁癖，是会坏（同 setup.sh 的 /mnt 守卫）。'
        Write-Warn '下一步：先把载荷复制到本地盘，再用 -DistroRoot 指定本地目录（例如 C:\WSL\Ubuntu）。'
        return 2
    }
    $image = [string]$Items['ubuntu']
    New-Item -ItemType Directory -Path $root -Force | Out-Null
    Write-Warn "离线导入发行版：wsl --import $Distro $root $image --version 2（首次约 1-3 分钟）…"
    $import = Invoke-Wsl -WslArgs @('--import', $Distro, $root, $image, '--version', '2') -IgnoreExitCode
    if ($import.Code -ne 0) {
        Write-Err "wsl --import 失败（exit $($import.Code)）：$($import.Output)"
        Write-Warn ("下一步：确认镜像完整（payload\SHA256SUMS 用 Get-FileHash 核一遍）、-Distro {0} 没被同名发行版占用、" -f $Distro)
        Write-Warn ("-DistroRoot $root 所在磁盘至少 10GB 空闲。" )
        return 2
    }
    Write-Ok "发行版 $Distro 已从载荷导入：$root"
    $user = New-WslOfflineUser
    if (-not $user) { return 2 }
    Write-Ok "发行版 $Distro 就绪（默认用户 $user；/etc/wsl.conf 已写 systemd + [user] default）"
    return 0
}

function Install-PhaseEnvironment {
    Write-Step 'A 环境：Windows / WSL2 / 发行版 / systemd'
    Write-WslConfigNotice
    # 载荷来源决策的唯一入口：-PayloadDir 为空 = 纯在线（行为与之前完全一致）；
    # 给了就只在「有载荷 / 无载荷」两侧分流，判定、幂等、断言、退出码全部复用现有实现。
    $payloadProblem = Test-PayloadRoot -Root $PayloadDir
    if ($payloadProblem) {
        Write-Err $payloadProblem
        Write-Warn '参数错误：-PayloadDir 要指向载荷根（含 ubuntu\ node\ npm\ apt\ windows\ 子目录），或干脆不传走联网。'
        return 1
    }
    $offline = [bool]$PayloadDir
    $payloadItems = Get-PayloadItems -Root $PayloadDir
    if ($offline) {
        $names = @($payloadItems.Keys | Sort-Object)
        if ($names.Count -gt 0) { Write-Ok ("载荷来源：{0}（{1}）" -f $PayloadDir, ($names -join ', ')) }
        else { Write-Warn "载荷目录里没有任何已知条目（ubuntu/ node/ npm/ apt/ windows/）：$PayloadDir" }
    }
    $build = 0
    try {
        $build = [int](Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').CurrentBuildNumber
    }
    catch {
        throw '读不到 Windows 版本信息（注册表不可读）。'
    }
    if ($build -lt 19041) {
        Write-Err "Windows build $build 过低：WSL2 需要 Windows 10 2004+ 或 Windows 11。"
        return 2
    }
    Write-Ok "Windows build $build"

    # ---- WSL 客户端：wsl.exe 缺失或 wsl --status 失败都算「未就绪」 ----
    $wslPresent = [bool](Get-Command wsl.exe -ErrorAction SilentlyContinue)
    $wslReady = $false
    if ($wslPresent) {
        $wslStatus = Invoke-Wsl -WslArgs @('--status') -IgnoreExitCode
        $wslReady = ($wslStatus.Code -eq 0)
    }
    if (-not $wslReady) {
        if ($offline) {
            $code = Install-WslFromPayload -Items $payloadItems
            if ($code -ne 0) { return $code }
            $wslStatus = Invoke-Wsl -WslArgs @('--status') -IgnoreExitCode
            if ($wslStatus.Code -ne 0) {
                Write-Warn 'WSL 组件已装好，但 wsl --status 仍失败：通常需要重启 Windows 后重跑。'
                Write-Warn '请重启 Windows 后原样重跑（已完成的步骤会跳过）。'
                return 3010
            }
        }
        else {
            if (-not $wslPresent) {
                Write-Err '未找到 wsl.exe：请先启用“适用于 Linux 的 Windows 子系统”可选功能。'
                return 2
            }
            Write-Warn '未检测到可用的 WSL，执行 wsl --install --no-distribution（可能需要重启）'
            $wslInstall = Invoke-Wsl -WslArgs @('--install', '--no-distribution') -IgnoreExitCode
            $installCode = $wslInstall.Code
            if ($installCode -ne 0 -and -not (Test-RebootRequiredCode $installCode)) {
                Write-Err "wsl --install 失败（exit $installCode）：请检查 Windows 更新与 BIOS 虚拟化（VT-x/AMD-V）。"
                return 2
            }
            Write-Warn '请重启 Windows 后原样重跑（已完成的步骤会跳过）。'
            return 3010
        }
    }
    Write-Ok 'WSL 可用'

    # ---- 发行版：注册与否只看 wsl -l -q（和 -Mode Check 同一判据） ----
    $distros = Get-WslDistros
    if ($null -eq $distros) {
        Write-Warn 'WSL 尚未初始化完成：请重启 Windows 后重跑。'
        return 3010
    }
    if ($distros -notcontains $Distro) {
        if ($offline) {
            $code = Install-DistroFromPayload -Items $payloadItems
            if ($code -ne 0) { return $code }
            $distros = Get-WslDistros
            if ($null -eq $distros -or $distros -notcontains $Distro) {
                Write-Err "导入后仍找不到发行版 $Distro（现有：$($distros -join ', ')）。"
                Write-Warn '下一步：wsl -l -v 看导入结果；同名发行版已存在时先用 -Distro 换个名字重跑。'
                return 2
            }
        }
        else {
            Write-Warn "未安装 $Distro，执行 wsl --install -d $Distro --no-launch ..."
            $installDistro = Invoke-Wsl -WslArgs @('--install', '-d', $Distro, '--no-launch') -IgnoreExitCode
            if ($installDistro.Code -ne 0) {
                $installDistro = Invoke-Wsl -WslArgs @('--install', '-d', $Distro) -IgnoreExitCode
                if ($installDistro.Code -ne 0) {
                    Write-Err "安装 $Distro 失败：可在 Microsoft Store 安装 Ubuntu 后用 -Distro 指定名称重试。"
                    return 2
                }
            }
            Start-Sleep -Seconds 3
            $distros = Get-WslDistros
            if ($distros -notcontains $Distro) {
                Write-Err "未找到发行版 $Distro（现有：$($distros -join ', ')）。"
                return 2
            }
        }
    }
    Write-Ok "发行版 $Distro 就绪"

    # ---- Linux 普通用户：导入型发行版没有 Store 版 OOBE，只能由本脚本建（幂等） ----
    if (-not (Test-DistroConfigured $Distro)) {
        if ($offline) {
            Write-Warn "$Distro 还没有 Linux 普通用户：离线路径由本脚本建用户（不打开 Ubuntu 窗口——导入的发行版没有 ubuntu.exe）。"
            $created = New-WslOfflineUser
            if (-not $created) { return 2 }
        }
        elseif ($RootUser) {
            Write-Warn '使用 root 初始化（不推荐）'
            $ubuntu = Get-Command ubuntu.exe -ErrorAction SilentlyContinue
            if (-not $ubuntu) { Write-Err '找不到 ubuntu.exe；请手动打开 Ubuntu 创建普通用户。'; return 2 }
            [void](Invoke-Wsl -Exe 'ubuntu.exe' -WslArgs @('install', '--root') -IgnoreExitCode)
        }
        else {
            Write-Warn "首次运行 $Distro 需要创建 UNIX 用户：即将打开 Ubuntu 窗口，按提示创建普通用户。"
            Write-Warn '不要用 root 装 bridge（$HOME=/root，路径与身份全部对不上）。'
            Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d', $Distro)
            Read-Host '完成 Ubuntu 初始化后按 Enter 继续'
        }
        if (-not (Wait-DistroConfigured -Name $Distro -TimeoutSeconds 60)) {
            Write-Err '仍未检测到 Linux 普通用户：请从开始菜单打开 Ubuntu 完成初始化后重跑。'
            return 2
        }
    }
    Write-Ok 'Linux 用户就绪'

    $kernelRun = Invoke-Wsl -WslArgs @('-d', $Distro, '--', 'uname', '-r') -IgnoreExitCode
    $kernel = (($kernelRun.Output) -replace "`0", '').Trim()
    if (-not $kernel) {
        Write-Err ("读不到 $Distro 的内核版本（exit {0}）：发行版可能还没初始化完。" -f $kernelRun.Code)
        Write-Warn '从开始菜单打开 Ubuntu，完成首次初始化（建用户名/密码）后原样重跑。'
        return 2
    }
    if ($kernel -notmatch 'microsoft-standard|WSL2') {
        Write-Warn "内核不是 WSL2（$kernel），执行 wsl --set-version $Distro 2 ..."
        $convert = Invoke-Wsl -WslArgs @('--set-version', $Distro, '2') -IgnoreExitCode
        if ($convert.Code -ne 0) { Write-Err '转换为 WSL2 失败：确认 BIOS 虚拟化已开启。'; return 2 }
        Start-Sleep -Seconds 5
    }
    Write-Ok "WSL2 内核 $kernel"

    $wslConfState = Set-WslConfSystemd $Distro
    if ($wslConfState -eq 'failed') {
        Write-Err '未能写入发行版 /etc/wsl.conf（[boot] systemd=true），systemd 无法起来。'
        Write-Warn ('手工执行：sudo sh -c ''printf "[boot]\nsystemd=true\n" >> /etc/wsl.conf'' 然后 wsl --shutdown')
        return 3
    }
    if ($wslConfState -eq 'changed') {
        Write-Ok '/etc/wsl.conf 已启用 systemd（需要重启一次虚机才生效）'
        if ($offline) {
            # 离线路径这台机器上可能还有别的发行版在跑（例如已有的生产 Ubuntu + bridge holder）：
            # 只重启本发行版，不 wsl --shutdown 把别人的一起关掉。
            [void](Invoke-Wsl -WslArgs @('--terminate', $Distro) -IgnoreExitCode)
        }
        else {
            [void](Invoke-Wsl -WslArgs @('--shutdown') -IgnoreExitCode)
        }
        Start-Sleep -Seconds 3
    }
    else {
        # systemd 早就配好了：不要关虚机。升级是常态动作，每关一次都要重启整台 VM，
        # 白丢采集窗口、还会让 WSLg 在下次启动时闪一下。
        Write-Ok '/etc/wsl.conf 已启用 systemd（无需重启虚机）'
    }
    # 非 logind 会话里 XDG_RUNTIME_DIR 常为空 → systemctl 报 "Failed to connect to bus" 假失败。
    $systemdProbe = 'export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}; ps -p 1 -o comm= | grep -qx systemd && systemctl show-environment >/dev/null 2>&1 && echo ready'
    for ($attempt = 1; $attempt -le 20; $attempt++) {
        $probe = Invoke-WslBash -Script $systemdProbe -IgnoreExitCode
        if ($probe.Code -eq 0 -and $probe.Output -match 'ready') {
            Write-Ok 'systemd 已就绪'
            $source = if ($offline) { 'payload' } else { 'online' }
            Add-PhaseResult 'A 环境' 'ok' ("build={0} kernel={1} systemd=ready source={2}" -f $build, $kernel, $source)
            return 0
        }
        Start-Sleep -Seconds 2
    }
    Write-Err 'systemd 未就绪（ps -p 1 不是 systemd）。'
    return 3
}

# ---------------------------------------------------------------- 阶段 B：代码

function Install-PhaseCode {
    Write-Step 'B 代码：镜像仓库到 WSL2 ext4 家目录'
    $root = Resolve-SourceRoot
    $problem = Test-SourceTree $root
    if ($problem) {
        Write-Err "代码树不完整：$problem"
        Write-Warn '请用 -SourcePath 指向含本仓工作树的目录（打包发行版里是 <包>\repo）。'
        return 4
    }
    Write-Ok "源：$root"

    $wslSrc = ConvertTo-WslPath $root
    $destName = 'feishu-personal-agent'
    $script = @"
set -eu
SRC='$wslSrc'
DST="`$HOME/$destName"
if [ ! -f "`$SRC/dist/wsl2/setup.sh" ]; then echo COPY_ERROR=source_unreadable; exit 9; fi
# 从 /mnt 解到 ext4 的暂存目录：服务不能跑在 /mnt 下（权限/性能/锁都不成立）
STAGE="`$(mktemp -d "`$HOME/.feishu-bridge-sync.XXXXXX")"
trap 'rm -rf "`$STAGE"' EXIT
( cd "`$SRC" && tar -cf - --exclude='__pycache__' --exclude='.venv' --exclude='node_modules' . ) | ( cd "`$STAGE" && tar -xf - )
# 解压覆盖只加不删：上游删掉的文件会一直留在目标树里，还会被 install.py 打进 release，
# 于是同一份代码在两端算出不同的 release id。B 阶段的语义是"复制仓库"，用镜像落地。
python3 "`$STAGE/dist/wsl2/wsl/mirror-repo.py" "`$STAGE" "`$DST"
test -f "`$DST/dist/wsl2/setup.sh"
test -f "`$DST/bridge/cli.py"
grep -q '_system_scope_installed' "`$DST/bridge/cli.py"
echo COPY_OK
"@
    $result = Invoke-WslBash -Script $script -AsUser (Resolve-LinuxUser) -IgnoreExitCode
    if ($result.Code -ne 0 -or $result.Output -notmatch 'COPY_OK') {
        Write-Err "镜像代码失败：$($result.Output)"
        return 4
    }
    Write-Ok "已就位：~/$destName（含系统作用域补丁）"
    Add-PhaseResult 'B 代码' 'ok' "src=$root dest=~/$destName"
    return 0
}

# ---------------------------------------------------------------- 阶段 C：安装

function Invoke-LarkLogin {
    param([string]$User)
    $status = Invoke-WslBash -Script 'lark-cli auth status --json 2>/dev/null || echo "{}"' -AsUser $User -IgnoreExitCode
    $openId = ''
    try {
        $obj = $status.Output | ConvertFrom-Json
        $openId = $obj.identities.user.openId
    }
    catch { $openId = '' }
    if ($openId) { return $openId }

    Write-Warn 'lark-cli 尚未登录：即将打开一个 WSL 窗口，把打印的授权链接复制到 Windows 浏览器完成登录。'
    Write-Warn '登录完成后关掉该窗口即可（本脚本会自动继续）。'
    Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d', $Distro, '-u', $User, '--', 'bash', '-lc', 'lark-cli auth login; echo; echo "=== 登录流程结束，可关闭窗口 ==="; read -r _')
    Read-Host '完成 lark-cli 登录后按 Enter 继续'

    $status = Invoke-WslBash -Script 'lark-cli auth status --json 2>/dev/null || echo "{}"' -AsUser $User -IgnoreExitCode
    try {
        $obj = $status.Output | ConvertFrom-Json
        return $obj.identities.user.openId
    }
    catch { return '' }
}

function Install-PhaseBridge {
    Write-Step 'C 安装：依赖 / lark-cli / bridge'
    $user = Resolve-LinuxUser
    $installed = Invoke-WslBash -Script 'test -f "$HOME/.feishu-personal-agent/config.json" && test -x "$HOME/.feishu-personal-agent/bin/feishu-bridge" && echo INSTALLED' -AsUser $user -IgnoreExitCode

    $script:SignatureValue = Resolve-SignatureValue -User $user
    if ($script:SignatureValue) {
        $env:SIGNATURE = $script:SignatureValue
        $kept = @(($env:WSLENV -split ':') | Where-Object { $_ -and $_ -notmatch '^SIGNATURE(/|$)' })
        $env:WSLENV = (@($kept) + 'SIGNATURE/u') -join ':'
        Write-Ok ('回复署名：' + $script:SignatureValue)
    }
    else {
        Write-Warn '未指定回复署名：回复末尾使用内置默认署名'
    }

    if ($installed.Output -match 'INSTALLED') {
        Write-Ok '检测到既有安装：走升级路径（保留 config/身份/状态）'
        # 走 wsl/upgrade.sh（薄封装，保留升级路径的历史入口）。内置 analyst 删除后 install.py
        # 的 preflight 不再要求 cursor-agent，也不再需要 CURSOR_BINARY 兼容层。
        $extra = ''
        if ($TailnetJoin -or $TailnetKsHost -or $TailnetLabel -or $EnrollTokenFile) {
            $extra = 'INSTALL_EXTRA_ARGS=' + (ConvertTo-BashQuoted ((Get-TailnetSetupArgs).Trim())) + ' '
        }
        $upgrade = Invoke-WslBash -Script ($extra + 'cd "$HOME/feishu-personal-agent" && bash dist/wsl2/wsl/upgrade.sh') -AsUser $user -IgnoreExitCode
        Write-Host $upgrade.Output
        if ($upgrade.Code -ne 0) { Write-Err "install.py 失败（exit $($upgrade.Code)）"; return 6 }
        Write-Ok 'install.py 完成'
        Add-PhaseResult 'C 安装' 'ok' ("path=upgrade signature=" + $script:SignatureValue)

        return 0
    }

    # 依赖必须先于登录：干净 WSL 上没有 lark-cli，先开登录窗口会直接失败（旧版卡在 exit 5）。
    $depsProbe = Invoke-WslBash -Script 'command -v lark-cli >/dev/null 2>&1 && echo LARK=ok || echo LARK=missing' -AsUser $user -IgnoreExitCode
    if ($depsProbe.Output -notmatch 'LARK=ok') {
        Write-Warn 'WSL 里还没有 lark-cli：先只装依赖（apt/node/lark-cli），再开登录窗口。首次约 3-5 分钟…'
        $sudoProbe = Invoke-WslBash -Script 'sudo -n true 2>/dev/null && echo SUDO=ok || echo SUDO=need-password' -AsUser $user -IgnoreExitCode
        if ($sudoProbe.Output -notmatch 'SUDO=ok') {
            Write-Warn 'WSL 里的 sudo 需要密码：依赖安装会停下等人输入。请在弹出的 WSL 窗口里按提示输入；全程非交互（远程 SSH）时先手工配好 sudo 再跑。'
        }
        $deps = Invoke-WslBash -Script ('cd "$HOME/feishu-personal-agent/dist/wsl2" && bash setup.sh --deps-only' + (Get-SetupPayloadArgs)) -AsUser $user -IgnoreExitCode
        Write-Host $deps.Output
        if ($deps.Code -ne 0) { Write-Err "依赖安装失败（exit $($deps.Code)）"; return 6 }
        Write-Ok '依赖就绪（含 lark-cli）'
    }

    $openId = $TargetOpenId
    if (-not $openId) {
        $link = Invoke-WslBash -Script 'cd "$HOME/feishu-personal-agent" && python3 -B -m bridge.assistant_login' -AsUser $user -IgnoreExitCode
        if ($link.Code -ne 0) { Write-Err '未完成个人连接，请核对飞书登录、网络和配额。'; return 5 }
        if ($link.Output.Trim() -match '^ou_[A-Za-z0-9_-]+$') { $openId = $link.Output.Trim() }
    }
    if (-not $openId) { $openId = Invoke-LarkLogin -User $user }
    if (-not $openId) {
        Write-Err '拿不到飞书 open_id：请先登录 lark-cli，或用 -TargetOpenId 指定。'
        return 5
    }
    Write-Ok "已确认飞书身份"

    Write-Warn '执行 dist/wsl2/setup.sh（apt 依赖 → node/lark-cli → cursor-agent → install.py → 验收），首次约 5-10 分钟…'
    $setup = Invoke-WslBash -Script ("cd `"`$HOME/feishu-personal-agent/dist/wsl2`" && TARGET_OPEN_ID=$openId bash setup.sh" + (Get-SetupPayloadArgs) + (Get-TailnetSetupArgs)) -AsUser $user -IgnoreExitCode
    Write-Host $setup.Output
    if ($setup.Code -ne 0) {
        Write-Err "setup.sh 失败（exit $($setup.Code)）：上面日志是唯一依据，别猜。"
        return 6
    }
    Write-Ok 'setup.sh 完成'
    Add-PhaseResult 'C 安装' 'ok' "path=fresh open_id=$openId signature=$($script:SignatureValue)"
    return 0
}

# ---------------------------------------------------------------- Prereq 阶段：前置资源（C 依赖 / D OpenSSH / E 体检）
#
# 只装「机器能力」，不装 bridge 服务、不登录飞书、不写 ~/.feishu-personal-agent。
# 依赖顺序由 setup.sh --deps-only 内部保证：apt 基础包 → Node ≥18 → lark-cli。
# 不在 PowerShell 里重写一遍 apt/npm：那会变成第二套装机逻辑，和 setup.sh 迟早各自演化。

function Get-WslMissingPrereqs {
    # 只探测、不安装。返回缺失项（空字符串 = 全部就绪）。
    param([string]$User)
    $probe = @'
set -u
missing=""
add() { missing="$missing $1"; }
for pair in "python3:python3" "sqlite3:sqlite3" "curl:curl" "git:git" "npm:npm" "lark-cli:lark-cli"; do
  cmd="${pair%%:*}"
  command -v "$cmd" >/dev/null 2>&1 || add "${pair##*:}"
done
node_major="$(node -v 2>/dev/null | sed 's/^v\([0-9]*\).*/\1/')"
case "${node_major:-}" in
  ''|*[!0-9]*) add "node>=18" ;;
  *) if [ "$node_major" -lt 18 ]; then add "node>=18"; fi ;;
esac
echo "PREREQ_MISSING=${missing# }"
'@
    $result = Invoke-WslBash -Script $probe -AsUser $User -IgnoreExitCode
    $line = (($result.Output -split "`r?`n") | Where-Object { $_ -match '^PREREQ_MISSING=' } | Select-Object -Last 1)
    if (-not $line) { return '无法读取依赖探测结果' }
    return ([string]($line -replace '^PREREQ_MISSING=', '')).Trim()
}

function Install-PhasePrereqDeps {
    Write-Step 'C 依赖：apt 基础包 → Node ≥18 → lark-cli（WSL2 内）'
    $user = Resolve-LinuxUser
    $missing = Get-WslMissingPrereqs -User $user
    if ($missing -like '无法读取*') {
        Write-Err "$missing：先确认 WSL2 能执行 bash（wsl -d $Distro -- bash -lc 'echo ok'）。"
        return 6
    }
    if (-not $missing) {
        Write-Ok 'apt 基础依赖、Node ≥18、lark-cli 均已就绪（跳过安装）'
        Add-PhaseResult 'C 依赖' 'ok' 'already'
        return 0
    }
    Write-Warn "缺少：$missing"
    $setupPayloadArgs = Get-SetupPayloadArgs
    if ($setupPayloadArgs) { Write-Warn "依赖从离线载荷装：$PayloadDir" }
    Write-Warn '执行 dist/wsl2/setup.sh --deps-only（apt → Node → lark-cli；首次约 3-5 分钟）…'

    $depsScript = 'cd "$HOME/feishu-personal-agent/dist/wsl2" && bash setup.sh --deps-only' + $setupPayloadArgs
    if ($null -ne $LinuxPassword) {
        # 无人值守路径：密码由调用方给，sudo 时间戳在同一个 bash 会话里预热，全程不弹窗不等人。
        Write-Ok '已提供 Linux 密码：sudo 用标准输入预授权（不弹 WSL 窗口、不用人工输入）'
        $deps = Invoke-WslBashWithPasswordSudo -Script $depsScript -Password $LinuxPassword
        Write-Host $deps.Output
        if ($deps.Code -ne 0) {
            Write-Err "依赖安装失败（exit $($deps.Code)）：按上面 setup.sh 打印的排查项处理，别改脚本绕过。"
            return 6
        }
    }
    else {
        # sudo 要密码时不能静默卡死：开一个可见的 WSL 窗口让人输密码，装完回车继续。
        $sudo = Invoke-WslBash -Script 'sudo -n true 2>/dev/null && echo SUDO=ok || echo SUDO=need-password' -AsUser $user -IgnoreExitCode
        if ($sudo.Output -match 'SUDO=need-password') {
            Write-Warn 'WSL 里的 sudo 需要密码：即将打开一个 WSL 窗口，请按提示输入密码。'
            Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d', $Distro, '-u', $user, '--', 'bash', '-lc',
                ($depsScript + '; echo; echo "=== 依赖安装结束，可关闭窗口 ==="; read -r _'))
            # 无人值守/远程 SSH 时没有控制台，Read-Host 会抛错：把「等不到人」降级成提示，后面靠重新探测兜底。
            try { Read-Host '依赖安装结束后按 Enter 继续' | Out-Null } catch { Write-Warn '（非交互会话，无法等待回车：按重新探测结果继续）' }
        }
        else {
            $deps = Invoke-WslBash -Script $depsScript -AsUser $user -IgnoreExitCode
            Write-Host $deps.Output
            if ($deps.Code -ne 0) {
                Write-Err "依赖安装失败（exit $($deps.Code)）：按上面 setup.sh 打印的排查项处理，别改脚本绕过。"
                return 6
            }
        }
    }
    $missing = Get-WslMissingPrereqs -User $user
    if ($missing) {
        Write-Err "依赖仍不完整：$missing"
        return 6
    }
    Write-Ok 'apt 基础依赖 / Node ≥18 / lark-cli 就绪'
    Add-PhaseResult 'C 依赖' 'ok' 'apt + node + lark-cli'
    return 0
}

function Get-SshdExePath {
    $winRoot = if ($env:SystemRoot) { $env:SystemRoot } else { 'C:\Windows' }
    $programFiles = if ($env:ProgramFiles) { $env:ProgramFiles } else { 'C:\Program Files' }
    foreach ($candidate in @(
            (Join-Path $winRoot 'System32\OpenSSH\sshd.exe'),
            (Join-Path $programFiles 'OpenSSH\sshd.exe'))) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return ''
}

function Test-SshPortOpen {
    # 只读审计（-Mode Check 也会用），所以必须非提权可用：Get-NetTCPConnection 在非提权会话会
    # 「拒绝访问 CIM 服务器」（实测 10.5s 失败），TcpClient 只依赖网络栈。
    # 「连得上」不等于「Windows 的 sshd 在听」：WSL 的 localhost 转发（wslrelay）同样占着
    # 127.0.0.1:22，WSL 活着时即使 Windows sshd 挂了也会假阳。必须读到真正的 SSH banner（^SSH-）。
    param([string]$TargetHost = '127.0.0.1', [int]$Port = 22, [int]$TimeoutMs = 3000)
    $client = New-Object Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($TargetHost, $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $false }
        $client.EndConnect($iar)
        $stream = $client.GetStream()
        $stream.ReadTimeout = $TimeoutMs
        $buffer = New-Object byte[] 64
        $read = $stream.Read($buffer, 0, $buffer.Length)
        if ($read -le 0) { return $false }
        $banner = [Text.Encoding]::ASCII.GetString($buffer, 0, $read)
        return ($banner -match '^SSH-')
    }
    catch { return $false }
    finally { try { $client.Close() } catch { } }
}

function Install-PhaseOpenSsh {
    Write-Step 'D OpenSSH：Windows OpenSSH Server（仅显式选用时）'
    if (-not $WithOpenSsh) {
        # 首装绝不静默安装/启动远程运维服务：已有 sshd 也只报告，不改启动类型、不拉起。
        $service = Get-Service -Name 'sshd' -ErrorAction SilentlyContinue
        if (-not $service) {
            Write-Warn '未选用 Windows OpenSSH Server：默认不安装（以后需要远程协助时加 -WithOpenSsh）。'
            Add-PhaseResult 'D OpenSSH' 'skip' 'opt-in'
        }
        elseif ($service.Status -eq 'Running') {
            Write-Warn '检测到已存在的 sshd 正在运行；未选用时不改动它（安装器不接管远程运维服务）。'
            Add-PhaseResult 'D OpenSSH' 'skip' 'already-running-not-managed'
        }
        else {
            Write-Warn ('检测到已存在的 sshd（{0}）；未选用时不启动、不改启动类型。' -f $service.Status)
            Add-PhaseResult 'D OpenSSH' 'skip' 'existing-not-started'
        }
        return 0
    }
    $service = Get-Service -Name 'sshd' -ErrorAction SilentlyContinue
    if ((Get-SshdExePath) -and $service -and $service.Status -eq 'Running') {
        if ($service.StartType -ne 'Automatic') {
            try { Set-Service -Name 'sshd' -StartupType Automatic; Write-Warn 'sshd 已改为开机自启（Automatic）' } catch { }
        }
        Write-Ok "sshd 已在运行（$($service.StartType)），跳过安装"
        Add-PhaseResult 'D OpenSSH' 'ok' 'already'
        return 0
    }
    # 唯一实现：tools/windows/install-openssh.ps1（可选功能 → MSI 兜底 → sshd_config → 服务 → 防火墙）。
    # 不在安装器里再写一份：两份装机逻辑迟早各自演化，届时分不清哪份生效。
    $root = Resolve-SourceRoot
    $sshScript = Join-Path $root 'tools\windows\install-openssh.ps1'
    if (-not (Test-Path -LiteralPath $sshScript)) {
        Write-Err "缺少 $sshScript（发行包不完整），OpenSSH 阶段装不了。"
        return 2
    }
    $allow = if ($AllowLanSsh) { 'Tailscale 网段 + 局域网' } else { '仅 Tailscale 网段' }
    # 离线载荷里有 OpenSSH MSI 就优先用它：install-openssh.ps1 仍是唯一的 sshd 安装实现，
    # 这里只告诉它「MSI 在本地哪个路径」，不在安装器里再写一套 sshd 逻辑。
    $sshMsi = ''
    if ($PayloadDir) {
        $sshItems = Get-PayloadItems -Root $PayloadDir
        if ($sshItems.ContainsKey('openssh')) { $sshMsi = [string]$sshItems['openssh'] }
    }
    if ($sshMsi) { Write-Warn "使用离线 OpenSSH MSI：$sshMsi" }
    Write-Warn "调用 install-openssh.ps1（防火墙默认$allow；没有 Tailscale 时只有本机能连 22，要局域网加 -AllowLanSsh）…"
    # 直接 `& script.ps1`（PS 5.1 实测：被调脚本里的 exit 只结束它自己，不终止调用方；
    # $LASTEXITCODE 会被赋值，即使调用前置 $null 也照样拿到 7）。所以不需要再开一个
    # powershell.exe 子进程：少一层进程，配置/转录/输出都留在同一个控制台里。
    $sshArgs = @{ Port = 22; NoPause = $true; AllowLan = [bool]$AllowLanSsh }
    if ($sshMsi) { $sshArgs['MsiPath'] = $sshMsi }
    $LASTEXITCODE = $null
    try { & $sshScript @sshArgs }
    catch { Write-Warn "install-openssh.ps1 抛错：$($_.Exception.Message)" }
    $childCode = $LASTEXITCODE
    if ($null -eq $childCode) {
        Write-Warn 'install-openssh.ps1 没有返回退出码（脚本未写 exit），按后续服务/端口实测判断。'
        $childCode = 0
    }
    $service = Get-Service -Name 'sshd' -ErrorAction SilentlyContinue
    if (-not $service -or $service.Status -ne 'Running') {
        Write-Err "OpenSSH 未就绪（install-openssh.ps1 exit $childCode）：看上面输出与桌面 openssh-install-log.txt。"
        return 2
    }
    if (-not (Test-SshPortOpen -Port 22)) {
        Write-Err 'sshd 服务在跑，但 127.0.0.1:22 读不到 SSH banner：检查 C:\ProgramData\ssh\sshd_config 的 Port、sshd 是否真的在听，以及防火墙规则。'
        return 2
    }
    Write-Ok "OpenSSH Server 已安装并启动（$($service.Status) / $($service.StartType)）"
    Add-PhaseResult 'D OpenSSH' 'ok' ("service=running lan=" + [bool]$AllowLanSsh)
    return 0
}

function ConvertFrom-PrereqProbe {
    # 纯函数（方便单测）：解析 WSL 里 `PREREQ key=value` 行，返回解析值 + 不合规项。
    param([string]$Text)
    $values = @{}
    foreach ($line in ($Text -split "`r?`n")) {
        if ($line -match '^PREREQ\s+([A-Za-z0-9_-]+)=(.*)$') { $values[$Matches[1]] = $Matches[2].Trim() }
    }
    $problems = New-Object System.Collections.Generic.List[string]
    if ($values.Count -eq 0) {
        # 一个 PREREQ 行都没有 = probe 根本没跑起来（wsl 起不来 / 没有那个普通用户），
        # 不能解释成「缺 python3 sqlite3 curl ...」——踩坑 22 的报告就是这样把人带偏到依赖层的。
        $problems.Add('探测不到 WSL 内部状态：probe 没有任何输出（wsl 没跑起来，或发行版里没有该普通用户）')
        return [pscustomobject]@{ Values = $values; Problems = $problems }
    }
    if ($values['pid1'] -ne 'systemd') {
        $problems.Add(("WSL 的 PID 1 是「{0}」不是 systemd（回 -Mode Prereq 的 A 步）" -f $values['pid1']))
    }
    $uid = 0
    if (-not [int]::TryParse([string]$values['uid'], [ref]$uid) -or $uid -lt 1000) {
        $problems.Add(("Linux 用户 uid={0}（root 不算已创建的普通用户）" -f $values['uid']))
    }
    foreach ($cmd in @('python3', 'sqlite3', 'curl', 'git', 'npm', 'lark-cli')) {
        if ($values["cmd_$cmd"] -ne 'ok') { $problems.Add("缺少命令 $cmd") }
    }
    $nodeMajor = 0
    if (-not [int]::TryParse([string]$values['node_major'], [ref]$nodeMajor) -or $nodeMajor -lt 18) {
        $problems.Add(("Node 版本「{0}」低于 18（lark-cli 要求）" -f $values['node_version']))
    }
    if (-not $values['lark_version'] -or $values['lark_version'] -eq 'missing') {
        $problems.Add('lark-cli 不能执行（npm 全局 bin 不在 PATH，或安装失败）')
    }
    return [pscustomobject]@{ Values = $values; Problems = $problems }
}

function Install-PhasePrereqCheck {
    Write-Step 'E 体检：逐项断言前置资源（不通过就是没装好，不是「差不多能用」）'
    $user = Resolve-LinuxUser
    $probe = @'
set -u
emit() { echo "PREREQ $1=$2"; }
emit pid1 "$(ps -p 1 -o comm= 2>/dev/null | tr -d ' ')"
emit uid "$(id -u)"
for c in python3 sqlite3 curl git npm lark-cli; do
  if command -v "$c" >/dev/null 2>&1; then emit "cmd_$c" ok; else emit "cmd_$c" missing; fi
done
node_version="$(node -v 2>/dev/null || true)"
node_major="$(printf '%s' "$node_version" | sed 's/^v\([0-9]*\).*/\1/')"
case "${node_major:-}" in
  ''|*[!0-9]*) node_major=0 ;;
esac
emit node_major "$node_major"
emit node_version "${node_version:-missing}"
if command -v lark-cli >/dev/null 2>&1; then
  emit lark_version "$(lark-cli --version 2>/dev/null | head -n 1)"
else
  emit lark_version missing
fi
'@
    # ---- 先回答「WSL 这一层通不通」，再谈依赖。没这两道门，probe 返回空字符串时
    # 报告会把「wsl 起不来」写成「缺 python3/sqlite3/curl/git/npm/lark-cli + Node 版本为空」共 11 项，
    # 读的人会去查 apt 源，而真正的毛病在 A 阶段（踩坑 22 的真机报告）。
    $wslStatus = Invoke-Wsl -WslArgs @('--status') -IgnoreExitCode
    $distros = Get-WslDistros
    if ($null -eq $distros) {
        Write-Err ("读不到 WSL 的发行版列表（wsl --status exit {0}）：WSL 这一层没起来。" -f $wslStatus.Code)
        Write-Warn '下一步：wsl --status / wsl -l -v；多半需要重启 Windows 或先在 BIOS 打开虚拟化。'
        Add-PhaseResult 'A 环境' 'fail' ("distros_unreadable wsl_status_exit={0}" -f $wslStatus.Code)
        return 2
    }
    if (@($distros) -notcontains $Distro) {
        $existing = if (@($distros).Count) { @($distros) -join ', ' } else { '一个都没有' }
        Write-Err ("WSL 里没有发行版 {0}（现有：{1}）。" -f $Distro, $existing)
        Write-Warn '先回 -Mode Prereq 的 A 步兵把发行版装/导入出来：发行版不存在时，依赖与 sshd 的断言没有意义。'
        Add-PhaseResult 'A 环境' 'fail' ("distro_missing={0} existing={1}" -f $Distro, $existing)
        return 2
    }
    $rootProbe = Invoke-WslBash -Script 'echo WSL_BASH_OK' -AsUser 'root' -IgnoreExitCode
    if ($rootProbe.Code -ne 0 -or -not ($rootProbe.Output -match 'WSL_BASH_OK')) {
        Write-Err ("发行版 {0} 在，但 wsl 连 root 都跑不起 bash（exit {1}）：WSL2 虚机/内核或发行版初始化有问题。" -f $Distro, $rootProbe.Code)
        Write-Warn ("手工确认：wsl -d {0} -u root -- bash -lc 'echo ok'；起不来先重启 Windows 再试。" -f $Distro)
        Add-PhaseResult 'A 环境' 'fail' ("distro={0} root_bash_exit={1}" -f $Distro, $rootProbe.Code)
        return 2
    }
    # 用户是否存在：用 root 问，免得「进不去这个人」被写成「缺一堆命令」。
    $userExists = $null
    if ($user -match '^[a-z_][a-z0-9_-]*$') {
        $idProbe = Invoke-WslBash -Script ("id -u '" + $user + "' 2>/dev/null || echo NO_SUCH_USER") -AsUser 'root' -IgnoreExitCode
        $userExists = ($idProbe.Code -eq 0) -and ($idProbe.Output -notmatch 'NO_SUCH_USER') -and ([bool]$idProbe.Output.Trim())
    }

    $result = Invoke-WslBash -Script $probe -AsUser $user -IgnoreExitCode
    if ($result.Code -ne 0 -or -not ($result.Output -match '(?m)^PREREQ\s')) {
        if ($userExists -eq $false) {
            Write-Err ("发行版 {0} 里没有 Linux 普通用户 {1}：A 阶段没建成功，所以后面每一项都测不到。" -f $Distro, $user)
        }
        else {
            Write-Err ("以 Linux 用户 {0} 跑不通 bash（exit {1}）：默认用户没配对，或该用户没有可用的 shell。" -f $user, $result.Code)
        }
        Write-Warn ("手工确认：wsl -d {0} -u root -- id {1}" -f $Distro, $user)
        Write-Warn '发行版里没有普通用户时：打开 Ubuntu 完成首次初始化（建用户名/密码），或回 -Mode Prereq 的 A 步。'
        Add-PhaseResult 'A 环境' 'fail' ("user={0} user_bash_unusable exit={1} user_exists={2}" -f $user, $result.Code, $userExists)
        return 2
    }
    $parsed = ConvertFrom-PrereqProbe -Text $result.Output
    $problems = @($parsed.Problems)
    if ($problems.Count -eq 0) {
        Write-Ok ("WSL 内：pid1=systemd uid={0} node={1} lark-cli={2}" -f $parsed.Values['uid'], $parsed.Values['node_version'], $parsed.Values['lark_version'])
        Write-Ok 'apt 基础包：python3 sqlite3 curl git npm 全部在位'
    }
    else {
        foreach ($problem in $problems) { Write-Err $problem }
    }

    if (-not $WithOpenSsh) {
        Write-Warn 'Windows sshd：未选用（默认不安装；需要远程协助时加 -WithOpenSsh 重跑）'
    }
    else {
        $service = Get-Service -Name 'sshd' -ErrorAction SilentlyContinue
        if ($service -and $service.Status -eq 'Running') { Write-Ok 'Windows sshd：Running' }
        else {
            Write-Err ("Windows sshd：{0}（回 -Mode Prereq 的 D 步）" -f $(if ($service) { $service.Status } else { '未安装' }))
            $problems += 'Windows sshd 未运行'
        }
        if (Test-SshPortOpen -Port 22) { Write-Ok 'Windows 22 端口读到 SSH banner（是 Windows sshd，不是 WSL 转发）' }
        else { Write-Err 'Windows 22 端口读不到 SSH banner（sshd 没在听，或 127.0.0.1:22 被 WSL 转发占用）'; $problems += 'Windows 22 未提供 SSH banner' }
    }

    if (@($problems).Count -gt 0) {
        Add-PhaseResult 'E 体检' 'fail' (($problems | ForEach-Object { [string]$_ }) -join '；')
        return 7
    }
    Add-PhaseResult 'E 体检' 'ok' 'systemd+apt+node+lark-cli+sshd'
    return 0
}

# ---------------------------------------------------------------- 阶段 D：托管

function Install-PhaseFinalize {
    Write-Step 'D 托管：系统级 systemd unit + scoped sudoers'
    $user = Resolve-LinuxUser
    $result = Invoke-WslBash -Script ('sudo bash "$HOME/feishu-personal-agent/dist/wsl2/wsl/finalize-systemd.sh" --user ' + $user) -AsUser $user -IgnoreExitCode
    Write-Host $result.Output
    if ($result.Code -ne 0) {
        Write-Err "托管失败（exit $($result.Code)）：$($script:UnitName) 未就绪。"
        return 3
    }
    Write-Ok '系统级 unit 已启用并运行'
    Add-PhaseResult 'D 托管' 'ok' "unit=$($script:UnitName) scope=system"
    return 0
}

# ---------------------------------------------------------------- 阶段 E：保活

function Stop-LegacyKeepaliveProcesses {
    # 停用任务只挡住"下次启动"，跑着的旧循环会一直活着：feishu-watchdog.ps1 -Loop 每
    # 300 秒一轮，每轮 Start-Holder 拉起 wsl.exe -> 每 5 分钟闪一个控制台窗口（用户可见）。
    # 这里做进程级收敛 + 把遗留脚本挪进 legacy-<时间戳> 归档目录，避免被残留快捷方式再拉起。
    param([string]$LegacyDir, [string]$ArchiveDir)
    $result = @{ Stopped = 0; Archived = 0; Removed = 0 }
    $patterns = @('feishu-watchdog\.ps1', 'keepalive\.vbs', 'wsl-holder',
                  'feishu-loop-launch', 'feishu-postboot\.ps1')
    foreach ($proc in @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine })) {
        foreach ($pattern in $patterns) {
            if ($proc.CommandLine -match $pattern) {
                try { Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop; $result.Stopped++ } catch { }
                break
            }
        }
    }
    # 同一代 holder 循环多实例：保留最早的一个（它的 wsl 客户端已被复用），其余停掉。
    $loops = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*feishu-holder.ps1*' } |
        Sort-Object CreationDate)
    for ($i = 1; $i -lt $loops.Count; $i++) {
        try { Stop-Process -Id $loops[$i].ProcessId -Force -ErrorAction Stop; $result.Stopped++ } catch { }
    }
    if (Test-Path -LiteralPath $LegacyDir) {
        $legacyFiles = @(Get-ChildItem -LiteralPath $LegacyDir -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match 'feishu-watchdog\.ps1|keepalive\.vbs|wsl-holder|feishu-loop-launch|feishu-postboot\.ps1|create-task\.cmd|run-keepalive\.cmd|setup-boot-task\.cmd|watchdog\.(log|lock)|resident\.log' })
        if ($legacyFiles.Count -gt 0) {
            New-Item -ItemType Directory -Path $ArchiveDir -Force | Out-Null
            foreach ($file in $legacyFiles) {
                try {
                    Move-Item -LiteralPath $file.FullName -Destination (Join-Path $ArchiveDir $file.Name) -Force -ErrorAction Stop
                    $result.Archived++
                }
                catch { }
            }
        }
        # 只保留当前版本：历史备份目录、除最新一代以外的 legacy-* 归档、以及诊断残留都删掉。
        # 保留最新一代 legacy-* 是给回滚留一个抓手（里面是刚被替换掉的那批脚本）。
        $drop = @(Get-ChildItem -LiteralPath $LegacyDir -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like 'backup-*' })
        $archives = @(Get-ChildItem -LiteralPath $LegacyDir -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like 'legacy-*' } | Sort-Object LastWriteTime -Descending)
        if ($archives.Count -gt 1) { $drop += $archives[1..($archives.Count - 1)] }
        foreach ($dir in $drop) {
            try { Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction Stop; $result.Removed++ } catch { }
        }
        $dropFiles = @(Get-ChildItem -LiteralPath $LegacyDir -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match '\.disabled$|^diag.*\.txt$|^(ssh-harden|task-setup)\.log$|^(resident|watchdog)\.log$' })
        foreach ($file in $dropFiles) {
            try { Remove-Item -LiteralPath $file.FullName -Force -ErrorAction Stop; $result.Removed++ } catch { }
        }
    }
    return $result
}

function Install-PhaseHolder {
    Write-Step 'E 保活：Windows 侧 holder（计划任务 + 隐藏 wsl 客户端）'
    if ($SkipHolder) {
        Write-Warn '已按 -SkipHolder 跳过（发行版可能被 WSL 回收，请自行保证有客户端常驻）'
        Add-PhaseResult 'E 保活' 'skip' '-SkipHolder'
        return 0
    }
    $user = Resolve-LinuxUser
    $target = Join-Path $env:LOCALAPPDATA 'feishu-bridge'
    New-Item -ItemType Directory -Path $target -Force | Out-Null
    foreach ($name in @('feishu-holder.ps1', 'feishu-holder-launch.ps1')) {
        $src = Join-Path $PSScriptRoot ("windows\$name")
        if (-not (Test-Path -LiteralPath $src)) {
            Write-Err "缺少 $src（发行包不完整）"
            return 8
        }
        Copy-Item -LiteralPath $src -Destination (Join-Path $target $name) -Force
    }
    Write-Ok "脚本已就位：$target"

    $launcher = Join-Path $target 'feishu-holder-launch.ps1'
    $psArgs = ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -Distro "{1}" -LinuxUser "{2}"' -f $launcher, $Distro, $user)
    # 闪窗根因：任务动作直接起 powershell.exe 时，Windows 会为它创建控制台窗口（Win11 还会
    # 交给 Windows Terminal，弹一个 1129x635 的黑窗约 1 秒）。Settings.Hidden 只隐藏任务列表
    # 里的条目，不隐藏窗口。改成 conhost.exe --headless 包一层：控制台存在但没有窗口。
    if (Test-ConhostHeadless) {
        $action = New-ScheduledTaskAction -Execute $script:ConhostHeadless `
            -Argument ('--headless powershell.exe ' + $psArgs)
        $actionKind = 'conhost --headless（无窗口）'
    }
    else {
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $psArgs
        $actionKind = 'powershell.exe（本机 conhost 不支持 --headless，回退；会有约 1 秒闪窗）'
    }
    # 只保留登录触发：holder 自身是常驻进程、每 15 秒自愈（feishu-holder.ps1）。
    # 曾经加过「每 5 分钟重复触发」想多一层自愈，实测代价是每 5 分钟弹一个控制台窗口
    # （Task Scheduler 起 powershell.exe 时 Settings.Hidden 为空 → 看得见），属于纯回归。
    $triggerLogon = New-ScheduledTaskTrigger -AtLogOn
    $principal = New-ScheduledTaskPrincipal -UserId ("{0}\{1}" -f $env:COMPUTERNAME, $env:USERNAME) -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -Hidden
    try {
        Register-ScheduledTask -TaskName $script:TaskName -Action $action -Trigger $triggerLogon `
            -Principal $principal -Settings $settings -Description 'feishu-bridge: keep the WSL2 distro alive (hidden holder client)' -Force | Out-Null
    }
    catch {
        Write-Err "注册计划任务失败：$($_.Exception.Message)"
        return 8
    }
    Write-Ok "计划任务 $($script:TaskName) 已注册（仅登录触发、$actionKind）"

    # 收敛「三代保活并存」：老任务各自拉起自己的 wsl.exe 持有者，互不知情。
    foreach ($legacy in @('FeishuBridgeWatchdog', 'FeishuBridgePostboot', 'FeishuWslHolder')) {
        $task = Get-ScheduledTask -TaskName $legacy -ErrorAction SilentlyContinue
        if ($task) {
            try {
                Disable-ScheduledTask -TaskName $legacy -ErrorAction Stop | Out-Null
                Write-Warn "已停用遗留保活任务 $legacy（保留定义，便于回滚）"
            }
            catch {
                Write-Warn "遗留任务 $legacy 停用失败：$($_.Exception.Message)"
            }
        }
    }

    # 进程级收敛：停掉旧循环 + 归档遗留脚本（任务停用不会让运行中的循环退出）。
    $purged = Stop-LegacyKeepaliveProcesses -LegacyDir $target `
        -ArchiveDir (Join-Path $target ('legacy-' + (Get-Date -Format 'yyyyMMdd-HHmmss')))
    if ($purged.Stopped -gt 0 -or $purged.Archived -gt 0) {
        Write-Warn ("已清理遗留保活残留：停进程 {0} 个、归档脚本 {1} 个、删除历史 {2} 项（旧 watchdog 每 5 分钟闪一次窗口）" -f $purged.Stopped, $purged.Archived, $purged.Removed)
    }

    Start-ScheduledTask -TaskName $script:TaskName
    $holderSeen = $false
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Seconds 2
        $probe = Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -like "*$Distro*sleep infinity*" }
        if ($probe) { $holderSeen = $true; break }
    }
    if (-not $holderSeen) {
        Write-Err "holder 未起来（任务 $($script:TaskName) 的 LastTaskResult 可查 schtasks /query /tn $($script:TaskName) /v /fo list）"
        return 8
    }
    Write-Ok 'holder 已在位（发行版不会再被回收）'
    $holders = @(Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like "*$Distro*sleep infinity*" })
    if ($holders.Count -gt 1) {
        Write-Warn ("检测到 $($holders.Count) 个 wsl.exe 持有者（遗留任务拉起的老进程）；" +
                    '已停用遗留任务，注销/重新登录后自然收敛为 1 个')
    }
    Add-PhaseResult 'E 保活' 'ok' ("task=$($script:TaskName) holder=running holders=$($holders.Count) " +
        "legacy_stopped=$($purged.Stopped) legacy_archived=$($purged.Archived) legacy_removed=$($purged.Removed)")
    return 0
}

# ---------------------------------------------------------------- 阶段 F：验收

function Invoke-VerifyScript {
    param([string]$User)
    $result = Invoke-WslBash -Script ('bash "$HOME/feishu-personal-agent/dist/wsl2/wsl/verify.sh" --user ' + $User) -AsUser $User -IgnoreExitCode
    $checks = @()
    foreach ($line in ($result.Output -split "`r?`n")) {
        if ($line -match '^VERIFY\s+(\S+)=(\S+)$') {
            $checks += [pscustomobject]@{ Key = $Matches[1]; Value = $Matches[2] }
        }
    }
    return [pscustomobject]@{ Code = $result.Code; Checks = $checks; Raw = $result.Output }
}

function Install-PhaseVerify {
    Write-Step 'F 验收'
    $user = Resolve-LinuxUser
    $verify = Invoke-VerifyScript -User $user
    foreach ($check in $verify.Checks) {
        if ($check.Key -eq 'RESULT') { continue }
        if ($check.Value -in @('missing', 'no', 'failed', 'incomplete')) {
            Write-Err ("{0} = {1}" -f $check.Key, $check.Value)
        }
        elseif ($check.Key -like '*stale*' -or $check.Key -like '*mismatch*') {
            Write-Warn ("{0} = {1}" -f $check.Key, $check.Value)
        }
        else {
            Write-Ok ("{0} = {1}" -f $check.Key, $check.Value)
        }
    }
    if ($verify.Code -ne 0) {
        Write-Err "验收未通过（exit $($verify.Code)）：看上面的 VERIFY 行定位是哪一条。"
        $detail = (($verify.Checks | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join ' ')
        Add-PhaseResult 'F 验收' 'fail' $detail
        return 7
    }
    Write-Ok '全部断言通过'
    Add-PhaseResult 'F 验收' 'ok' 'verify.sh ok'
    return 0
}

# ---------------------------------------------------------------- 报告

function Get-InstallerFingerprint {
    # 「跑的是哪一版安装器」必须有答案：这台机器的三次失败里，我们花了一轮才确定
    # 同事跑的到底是新包还是旧包（报告里没有任何版本信息）。
    # 用脚本自身的文件时间 + 前 12 位 sha256 做指纹：不依赖打包配置，也不可能忘记更新。
    try {
        $path = $PSCommandPath
        if (-not $path) { $path = $MyInvocation.PSCommandPath }
        if (-not $path -or -not (Test-Path -LiteralPath $path)) { return 'unknown' }
        $hash = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLower().Substring(0, 12)
        $stamp = (Get-Item -LiteralPath $path).LastWriteTime.ToString('yyyy-MM-dd HH:mm')
        return ('{0} {1} sha256:{2}' -f (Split-Path -Leaf $path), $stamp, $hash)
    }
    catch { return 'unknown' }
}

function Write-InstallReport {
    param([int]$ExitCode)
    $path = $ReportPath
    if (-not $path) {
        $desktop = [Environment]::GetFolderPath('Desktop')
        if (-not $desktop) { $desktop = $env:USERPROFILE }
        $path = Join-Path $desktop ("feishu-bridge-install-{0:yyyyMMdd-HHmmss}.md" -f (Get-Date))
    }
    $lines = New-Object System.Collections.Generic.List[string]
    if ($Mode -eq 'Prereq') { $lines.Add('# Windows 前置资源安装报告（-Mode Prereq）') }
    elseif ($Mode -eq 'PrereqCheck') { $lines.Add('# Windows 前置资源体检报告（-Mode PrereqCheck，只读）') }
    else { $lines.Add('# feishu-bridge Windows 安装报告') }
    $lines.Add('')
    $lines.Add(('- 时间：{0:yyyy-MM-dd HH:mm:ss}' -f (Get-Date)))
    $lines.Add(('- 主机：{0}（{1}）' -f $env:COMPUTERNAME, $env:USERNAME))
    $lines.Add(('- 模式：{0}' -f $Mode))
    $lines.Add(('- 发行版：{0}' -f $Distro))
    $lines.Add(('- 安装器：{0}' -f (Get-InstallerFingerprint)))
    # 载荷来源是「这次到底是不是离线装完的」的唯一凭据：留痕在报告里，事后可核对。
    if ($PayloadDir) { $lines.Add(('- 载荷来源：离线 {0}' -f $PayloadDir)) }
    else { $lines.Add('- 载荷来源：在线（未给 -PayloadDir）') }
    $lines.Add(('- 退出码：{0}（{1}）' -f $ExitCode, (Get-ExitCodeMeaning $ExitCode)))
    if ($script:LogPath) { $lines.Add(('- 完整日志：{0}' -f $script:LogPath)) }
    if ($script:SignatureValue) { $lines.Add(('- 回复署名：{0}' -f $script:SignatureValue)) }
    $lines.Add('')
    # 失败时阶段表不能空着：空表等于让读报告的人自己去猜（踩坑 21 就是这样）。
    $hasFail = [bool]($script:PhaseResults | Where-Object { $_.Status -eq 'fail' })
    if ($ExitCode -ne 0 -and -not $hasFail) {
        $where = if ($script:CurrentPhase) { $script:CurrentPhase } else { '启动阶段' }
        $why = if ($script:LastErr) { $script:LastErr } else { '没有拿到具体原因（看日志）' }
        Add-PhaseResult ($where + '（在这步中断）') 'fail' $why
    }
    $lines.Add('| 阶段 | 结果 | 明细 |')
    $lines.Add('| --- | --- | --- |')
    foreach ($row in $script:PhaseResults) {
        $lines.Add(('| {0} | {1} | {2} |' -f $row.Phase, $row.Status, $row.Detail))
    }
    $lines.Add('')
    if ($ExitCode -ne 0) {
        $lines.Add('## 停在哪一步')
        $lines.Add('')
        $lines.Add(('退出码 {0}：{1}' -f $ExitCode, (Get-ExitCodeMeaning $ExitCode)))
        $lines.Add('')
        if ($script:LastErr) { $lines.Add(('最后一条错误：`{0}`' -f $script:LastErr)) }
        else { $lines.Add('最后一条错误：没抓到（看下面的日志文件）') }
        if ($script:LogPath) { $lines.Add(('完整日志：`{0}`（把整个文件发给负责的人即可定位）' -f $script:LogPath)) }
        $lines.Add('')
    }
    if ($Mode -eq 'PrereqCheck') {
        # 只读体检不产生「下一步装 bridge」的错觉：它什么都没改，不通过就回 -Mode Prereq 修。
        $lines.Add('## 这是只读体检（没有改任何文件、没有提权）')
        $lines.Add('')
        $lines.Add('上面逐条不通过的项，按 `-Mode Prereq` 的 A/B/C/D 各阶段处理，然后重跑本命令复核。')
    }
    elseif ($Mode -eq 'Prereq') {
        # 前置资源装完还没有 bridge：这里不能给 feishu-bridge 命令，否则读者以为已经装好了。
        $lines.Add('## 下一步：装 bridge 之前还有两件事（都是人做的）')
        $lines.Add('')
        $lines.Add('1. 飞书开放平台建企业自建应用，开 5 个 scope 并发布审批（见 docs/onboard-windows-dsh-colleague.md §1.2）。')
        $lines.Add('2. 在 WSL2 终端绑定应用并登录（`lark-cli config init` → `lark-cli auth login`），拿到自己的 open_id。')
        $lines.Add('')
        $lines.Add('然后重跑安装器装 bridge：')
        $lines.Add('')
        $lines.Add('```powershell')
        $lines.Add('.\install.cmd              # 或在仓库目录：.\repo\dist\wsl2\install-windows.ps1 -Mode Install')
        $lines.Add('```')
    }
    else {
        $lines.Add('## 装机后的运维命令（在 WSL2 终端里）')
        $lines.Add('')
        $lines.Add('```bash')
        $lines.Add('feishu-bridge status     # process_running / receiving_healthy 必须为 true')
        $lines.Add('feishu-bridge restart    # 走系统级 unit（scoped sudoers 免密）')
        $lines.Add('feishu-bridge logs')
        $lines.Add('```')
    }
    try {
        $dir = Split-Path -Parent $path
        if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
        [IO.File]::WriteAllText($path, (($lines -join "`r`n") + "`r`n"), (New-Object Text.UTF8Encoding($true)))
        Write-Host ''
        Write-Host "报告：$path" -ForegroundColor Cyan
    }
    catch {
        Write-Warn "报告写入失败：$($_.Exception.Message)"
    }
}

# ---------------------------------------------------------------- Check / Uninstall

function Invoke-Check {
    Write-Step '只读体检（不改任何东西、不提权）'
    $problems = 0
    $build = 0
    try { $build = [int](Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').CurrentBuildNumber }
    catch { $build = 0 }
    if ($build -ge 19041) { Write-Ok "Windows build $build" } else { Write-Err "Windows build $build（需要 19041+）"; $problems++ }

    $distros = Get-WslDistros
    if ($distros -and ($distros -contains $Distro)) { Write-Ok "发行版 $Distro 已安装" } else { Write-Err "发行版 $Distro 不存在"; $problems++ }

    try {
        $user = Resolve-LinuxUser
        Write-Ok "Linux 用户 $user"
        $unitCheck = Invoke-WslBash -Script ('bash "$HOME/feishu-personal-agent/dist/wsl2/wsl/finalize-systemd.sh" --user ' + $user + ' --check') -AsUser $user -IgnoreExitCode
        foreach ($line in ($unitCheck.Output -split "`r?`n")) {
            if ($line -match '^CHECK\s+(\S+)=(\S+)$') {
                if ($Matches[2] -like '*missing*' -or $Matches[2] -eq 'no' -or $Matches[2] -like '*drifted*' -or $Matches[2] -like '*active*') {
                    Write-Err ("托管 {0} = {1}" -f $Matches[1], $Matches[2]); $problems++
                }
                else { Write-Ok ("托管 {0} = {1}" -f $Matches[1], $Matches[2]) }
            }
        }
        $verify = Invoke-VerifyScript -User $user
        # 退出码是权威结论：只看字符串白名单会把 `lark_login=mismatch(...)`、
        # `heartbeat=stale(999)`、`user_unit=active-should-be-off` 全判成 [ok]。
        if ($null -ne $verify.Code -and $verify.Code -ne 0) {
            if ($verify.Code -eq 127) {
                # 127 = bash 找不到脚本：Check 只认 `~/feishu-personal-agent` 这个路径，
                # 仓库副本放在别处时会走到这里（2026-12-03 真机验证时踩到）。
                Write-Err ("verify.sh 退出码 127：WSL 里没有 ~/feishu-personal-agent/dist/wsl2/wsl/verify.sh" +
                           "（本模式只认这个路径；仓库副本放别处时请 -SourcePath 指向它并先按 Install 镜像过去）")
            }
            else { Write-Err ("verify.sh 退出码 {0}" -f $verify.Code) }
            $problems++
        }
        foreach ($check in $verify.Checks) {
            if ($check.Key -eq 'RESULT') { continue }
            $verdict = [string]$check.Value
            if ($verdict -match '^(missing|no|failed|incomplete|corrupt|error|\?)$' -or
                $verdict -match '(mismatch|stale|should-be-off|not-running|unknown)') {
                Write-Err ("运行 {0} = {1}" -f $check.Key, $verdict); $problems++
            }
            elseif ($check.Key -eq 'sending_enabled' -and $verdict -eq 'local-only') {
                Write-Host '本机可用，未开启飞书发送。请在工作台的设置与连接中按需确认。'
            }
            else { Write-Ok ("运行 {0} = {1}" -f $check.Key, $verdict) }
        }
    }
    catch {
        Write-Err "WSL 内检查失败：$($_.Exception.Message)"
        $problems++
    }

    $task = Get-ScheduledTask -TaskName $script:TaskName -ErrorAction SilentlyContinue
    if ($task) { Write-Ok "计划任务 $($script:TaskName) 已注册" } else { Write-Err "计划任务 $($script:TaskName) 缺失"; $problems++ }
    $holder = Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like "*$Distro*sleep infinity*" }
    if ($holder) { Write-Ok 'holder 在位' } else { Write-Err 'holder 不在位（发行版会被回收）'; $problems++ }

    if ($problems -eq 0) {
        Write-Host ''
        Write-Host '体检结论：全部通过' -ForegroundColor Green
        Add-PhaseResult 'Check' 'ok' 'all assertions passed'
        return 0
    }
    Write-Host ''
    Write-Host "体检结论：$problems 项不通过（跑 -Mode Install 修复）" -ForegroundColor Yellow
    Add-PhaseResult 'Check' 'fail' "$problems problem(s)"
    return 7
}

function Invoke-Uninstall {
    Write-Step '卸载：保活任务 + 系统级托管（保留 ~/.feishu-personal-agent 数据与 config）'
    $script:UninstallProblems = 0
    try {
        Unregister-ScheduledTask -TaskName $script:TaskName -Confirm:$false -ErrorAction Stop
        Write-Ok "计划任务 $($script:TaskName) 已删除"
    }
    catch { Write-Warn "计划任务删除失败：$($_.Exception.Message)"; $script:UninstallProblems++ }
    Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like "*$Distro*sleep infinity*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    try {
        $user = Resolve-LinuxUser
        $result = Invoke-WslBash -Script ('sudo bash "$HOME/feishu-personal-agent/dist/wsl2/wsl/finalize-systemd.sh" --user ' + $user + ' --uninstall') -AsUser $user -IgnoreExitCode
        Write-Host $result.Output
        if ($result.Code -eq 0) { Write-Ok '系统级托管已拆除' }
        else { Write-Warn "拆除返回 $($result.Code)"; $script:UninstallProblems++ }
    }
    catch {
        Write-Warn "WSL 侧拆除失败：$($_.Exception.Message)"; $script:UninstallProblems++
    }
    Write-Warn '数据（~/.feishu-personal-agent）与仓库（~/feishu-personal-agent）已保留；彻底清理请手工删除。'
    if ($script:UninstallProblems -gt 0) {
        Add-PhaseResult 'Uninstall' 'fail' ("problems=" + $script:UninstallProblems)
        return 3
    }
    Add-PhaseResult 'Uninstall' 'ok' 'tasks removed, unit removed, data kept'
    return 0
}

# ---------------------------------------------------------------- 入口

function Test-ConhostHeadless {
    # conhost.exe --headless 会创建一个「没有窗口」的控制台，子进程挂上去，Windows Terminal
    # 不会被调起 —— 这是唯一能消除「计划任务起 powershell → 闪一个黑窗」的办法：
    # 直接把任务动作改成 conhost.exe --headless powershell.exe ...，脚本不用改也不弹窗。
    # 老系统（conhost 不认识 --headless）探测失败 → 调用方回退到普通 powershell 动作。
    if (-not $script:ConhostHeadless) { return $false }
    if ($script:ConhostHeadlessSupported -ne $null) { return [bool]$script:ConhostHeadlessSupported }
    $probeArgs = @('--headless', 'powershell.exe', '-NoProfile', '-NonInteractive',
                   '-ExecutionPolicy', 'Bypass', '-Command', 'exit 0')
    try {
        # 不要用 -NoNewWindow：脚本可能跑在没有控制台的 sshd 会话里，那会直接抛错。
        # conhost 是 GUI 子系统程序，--headless 不产生窗口，-PassThru -Wait 足够判定结果。
        $child = Start-Process -FilePath $script:ConhostHeadless -ArgumentList $probeArgs -PassThru -Wait
        $script:ConhostHeadlessSupported = ($null -ne $child -and $child.ExitCode -eq 0)
    }
    catch {
        $script:ConhostHeadlessSupported = $false
    }
    return [bool]$script:ConhostHeadlessSupported
}

function Invoke-ElevatedSelf {
    param([string[]]$Arguments)
    try {
        $child = Start-Process -FilePath 'powershell.exe' -Verb RunAs -WindowStyle Hidden `
            -ArgumentList $Arguments -PassThru -Wait
    }
    catch {
        Write-Warn '提权被取消或失败，未做任何修改。'
        return 1
    }
    if ($null -eq $child) { return 1 }
    # 子进程对象还没填 ExitCode 时不能当 0：那会把失败静默变成功。
    if ($null -eq $child.ExitCode) { return 1 }
    return [int]$child.ExitCode
}

function Invoke-Main {
    # Check / PrereqCheck 都声明「只读、不改任何东西」，所以都不提权：02 验收（-Mode PrereqCheck）
    # 正是在没有管理员的会话里跑的，要求提权等于它永远跑不起来。
    $needAdmin = $Mode -notin @('Check', 'PrereqCheck')
    if ($needAdmin -and -not (Test-Administrator)) {
        if ($NoElevate) {
            throw '需要管理员权限：请以管理员身份打开 PowerShell 后重试。'
        }
        Write-Warn '需要管理员权限，正在请求提权…'
        $childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $PSCommandPath),
                       '-Mode', $Mode, '-Distro', ('"{0}"' -f $Distro), '-NoElevate')
        if ($TargetOpenId) { $childArgs += @('-TargetOpenId', ('"{0}"' -f $TargetOpenId)) }
        if ($SourcePath) { $childArgs += @('-SourcePath', ('"{0}"' -f $SourcePath)) }
        if ($LinuxUser) { $childArgs += @('-LinuxUser', ('"{0}"' -f $LinuxUser)) }
        if ($Signature) { $childArgs += @('-Signature', ('"{0}"' -f $Signature)) }
        if ($PayloadDir) { $childArgs += @('-PayloadDir', ('"{0}"' -f $PayloadDir)) }
        if ($DistroRoot) { $childArgs += @('-DistroRoot', ('"{0}"' -f $DistroRoot)) }
        if ($SkipHolder) { $childArgs += '-SkipHolder' }
        if ($WithOpenSsh) { $childArgs += '-WithOpenSsh' }
        if ($AllowLanSsh) { $childArgs += '-AllowLanSsh' }
        if ($RootUser) { $childArgs += '-RootUser' }
        if ($ReportPath) { $childArgs += @('-ReportPath', ('"{0}"' -f $ReportPath)) }
        $code = Invoke-ElevatedSelf -Arguments $childArgs
        Write-Host "安装子进程已结束，退出码 $code。"
        return $code
    }

    # 日志落盘：报告里会给路径。控制台一关、窗口一滚，现场就没了 —— 踩坑 21 的同事
    # 只发回一份「阶段表全空」的报告，正是因为没有任何输出被持久化。
    try {
        $logDir = Join-Path $env:ProgramData 'feishu-kit\logs'
        if (-not (Test-Path -LiteralPath $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
        $script:LogPath = Join-Path $logDir ('install-windows-{0:yyyyMMdd-HHmmss}-{1}.log' -f (Get-Date), ([string]$Mode).ToLower())
        Add-Content -LiteralPath $script:LogPath -Encoding UTF8 -Value ("# install-windows.ps1 -Mode {0} 开始 {1:yyyy-MM-dd HH:mm:ss}  主机 {2}" -f $Mode, (Get-Date), $env:COMPUTERNAME)
        # 版本指纹：报告里也有同样一行，两份对得上才能确定「这台机器跑的是哪个包」。
        Add-Content -LiteralPath $script:LogPath -Encoding UTF8 -Value ("# 安装器：{0}" -f (Get-InstallerFingerprint))
        Write-Host ("日志：{0}" -f $script:LogPath) -ForegroundColor DarkGray
    }
    catch {
        $script:LogPath = ''
        Write-Warn ("日志写不到文件（{0}）：只能靠控制台输出。" -f $_.Exception.Message)
    }

    switch ($Mode) {
        'Check' {
            $code = Invoke-Check
            # Check 声明「不改任何东西」：只有显式给了 -ReportPath 才落报告。
            if ($ReportPath) { Write-InstallReport -ExitCode $code }
            return $code
        }
        'PrereqCheck' {
            # 只读验证「前置环境」：就是 -Mode Prereq 的 E 阶段那一段断言，复用同一个函数
            # （不复制一套探针：两套体检迟早对同一台机器给出两个答案）。
            # 退出码：0 通过 / 7 未通过 / 2 前置读不到（WSL 不可用、发行版不存在等）。
            $code = 2
            try { $code = Install-PhasePrereqCheck }
            catch {
                Write-Err ("前置体检读不到环境：{0}" -f $_.Exception.Message)
                Write-Warn '这不是「没装好」：先确认 WSL 可用（wsl -l -v）且发行版存在，再重跑。'
                $code = 2
            }
            if ($ReportPath) { Write-InstallReport -ExitCode $code }
            return $code
        }
        'Uninstall' {
            $code = Invoke-Uninstall
            Write-InstallReport -ExitCode $code
            return $code
        }
        'Prereq' {
            # 顺序 = 依赖顺序：先有 WSL/Ubuntu/systemd 才能装 apt/Node/lark-cli；
            # 代码先落位（ext4）才能跑 setup.sh --deps-only；sshd 是 Windows 侧，放最后。
            $script:CurrentPhase = 'A 环境'
            $code = Install-PhaseEnvironment
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'B 代码'
            $code = Install-PhaseCode
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'C 依赖'
            $code = Install-PhasePrereqDeps
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'D OpenSSH'
            $code = Install-PhaseOpenSsh
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'E 体检'
            $code = Install-PhasePrereqCheck
            Write-InstallReport -ExitCode $code
            if ($code -eq 0) {
                Write-Host ''
                $withSsh = if ($WithOpenSsh) { '/OpenSSH' } else { '' }
                Write-Host ('前置资源就绪（WSL2/Ubuntu/systemd/apt/Node/lark-cli{0}）。' -f $withSsh) -ForegroundColor Green
                if (-not $WithOpenSsh) {
                    Write-Host 'Windows OpenSSH 未安装（默认）：需要远程协助时显式加 -WithOpenSsh 重跑。' -ForegroundColor Yellow
                }
                Write-Host '下一步：由管理员受控执行 lark-cli config init，本人只做 lark-cli auth login → 再跑 -Mode Install 装 bridge（默认不开启飞书发送）。' -ForegroundColor Green
            }
            return $code
        }
        default {
            $script:CurrentPhase = 'A 环境'
            $code = Install-PhaseEnvironment
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'B 代码'
            $code = Install-PhaseCode
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'C 安装'
            $code = Install-PhaseBridge
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'D 托管'
            $code = Install-PhaseFinalize
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'E 保活'
            $code = Install-PhaseHolder
            if ($code -ne 0) { Write-InstallReport -ExitCode $code; return $code }
            $script:CurrentPhase = 'F 验收'
            $code = Install-PhaseVerify
            Write-InstallReport -ExitCode $code
            if ($code -eq 0) {
                Write-Host ''
                Write-Host '安装完成：bridge 已在系统级 systemd 下运行，且发行版有 holder 保活。' -ForegroundColor Green
                Write-Host '验收命令（WSL2 终端）：feishu-bridge status' -ForegroundColor Green
            }
            return $code
        }
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    try {
        exit (Invoke-Main)
    }
    catch {
        # 任何没被阶段函数接住的终止性错误：不能只留一个裸 PowerShell 异常 + 退出码 1，
        # 那对着一台新机器毫无信息量（真机踩过：wsl.exe 的 stderr 异常把这里炸成 exit 1）。
        Write-Err ("安装器意外中止：{0}" -f $_.Exception.Message)
        Write-Warn '这不是你的操作问题：把上面这段（含 Windows 版本与最后一条命令）原样发给对接人。'
        try { Write-InstallReport -ExitCode 1 } catch { }
        exit 1
    }
}
