#Requires -Version 5.1
<#
Windows 发行物（dist/wsl2）的结构性测试：断言模板/脚本/安装器的关键契约，防止「改一处、坏一片」。

Run:  powershell -NoProfile -ExecutionPolicy Bypass -File dist\wsl2\tests\WindowsDistribution.Tests.ps1
      pwsh -NoProfile -File dist/wsl2/tests/WindowsDistribution.Tests.ps1

只做静态与纯函数断言，不动真实 WSL / 服务 / 计划任务。
#>
$ErrorActionPreference = 'Stop'

$here = $PSScriptRoot
$repoRoot = (Resolve-Path (Join-Path $here '..\..\..')).Path
$distRoot = Join-Path $repoRoot 'dist\wsl2'

$script:failures = 0
function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) {
        $script:failures++
        Write-Host "FAIL: $Message" -ForegroundColor Red
    }
    else {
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

function Read-Utf8([string]$Path) {
    return [IO.File]::ReadAllText($Path)
}

Write-Host ''
Write-Host '--- 发行物文件齐备 ---' -ForegroundColor Cyan
foreach ($rel in @(
        'install-windows.ps1',
        'setup.sh',
        'wsl\feishu-bridge.service.template',
        'wsl\finalize-systemd.sh',
        'wsl\verify.sh',
        'wsl\install-dsh-consumer.sh',
        'wsl\enable-reply.sh',
        'wsl\upgrade.sh',
        'windows\feishu-holder.ps1',
        'windows\feishu-holder-launch.ps1',
        'windows\quiet-wsl-flash.ps1',
        'README.md')) {
    Assert-True (Test-Path -LiteralPath (Join-Path $distRoot $rel)) "存在 dist/wsl2/$rel"
}

Write-Host ''
Write-Host '--- systemd 模板契约 ---' -ForegroundColor Cyan
$template = Read-Utf8 (Join-Path $distRoot 'wsl\feishu-bridge.service.template')
foreach ($placeholder in @('@UNIT_NAME@', '@USER@', '@HOME@')) {
    Assert-True ($template -match [regex]::Escape($placeholder)) "模板含占位符 $placeholder"
}
Assert-True ($template -match '(?m)^User=@USER@') '模板以 User=<user> 运行（不是 root）'
Assert-True ($template -match '(?m)^Restart=always') '崩溃自动重启'
Assert-True ($template -match '(?m)^RestartSec=5') '重启间隔 5s'
Assert-True ($template -match '(?m)^StartLimitIntervalSec=0') '不因重启次数进入 failed'
Assert-True ($template -match '(?m)^WantedBy=multi-user\.target') '系统级 target 才会开机自起'
Assert-True ($template -match 'feishu-bridge foreground') 'ExecStart 用 foreground（systemd 要跟踪主进程）'
Assert-True ($template -match 'StandardOutput=append:') '日志追加到文件（WSL 里 journal 不可靠）'
foreach ($hardening in @('NoNewPrivileges=yes', 'PrivateTmp=yes', 'ProtectSystem=full')) {
    Assert-True ($template -match [regex]::Escape($hardening)) "含加固项 $hardening"
}
Assert-True ($template -notmatch '~') '模板不写死具体用户名'

Write-Host ''
Write-Host '--- finalize-systemd.sh 契约 ---' -ForegroundColor Cyan
$finalize = Read-Utf8 (Join-Path $distRoot 'wsl\finalize-systemd.sh')
Assert-True ($finalize -match '(?m)^set -u') '未定义变量即退出'
Assert-True ($finalize -match '--check') '提供 --check 只读校验'
Assert-True ($finalize -match '--uninstall') '提供 --uninstall 回滚'
Assert-True ($finalize -match 'visudo -cf') '写 sudoers 前用 visudo 校验（写坏会锁死 sudo）'
Assert-True ($finalize -match 'NOPASSWD:') '提供免密启停'
Assert-True ($finalize -match 'NOPASSWD:[^\r\n]*\$UNIT') '免密范围限定到本 unit（不是 ALL）'
Assert-True ($finalize -notmatch 'NOPASSWD:\s*ALL') '不存在 NOPASSWD: ALL'
Assert-True ($finalize -match 'getent passwd') '家目录从 getent 取（不假设 /home/<user>）'
Assert-True ($finalize -match 'systemctl --user disable --now') '安装时停用用户级 unit（避免抢同一 home）'
Assert-True ($finalize -match 'is-enabled') '校验开机自启状态'
Assert-True ($finalize -notmatch 'rm -rf') '不含 rm -rf'

Write-Host ''
Write-Host '--- verify.sh 契约 ---' -ForegroundColor Cyan
$verify = Read-Utf8 (Join-Path $distRoot 'wsl\verify.sh')
Assert-True ($verify -match 'VERIFY_RESULT|RESULT ok|RESULT=ok|emit RESULT') '输出机器可读的总体结论'
Assert-True ($verify -match 'target_open_id') '断言 config 里的 target_open_id'
Assert-True ($verify -match 'lark-cli auth status') '断言 lark 登录态'
# worker 名单现在来自 bridge/service.py:WORKER_NAMES（verifier 不再写死四个名字），
# 这里只断言"体检会检查 worker 存活"，具体名单由下面那条读 WORKER_NAMES 的断言钉住。
Assert-True ($verify -match 'emit workers|bad workers') '体检输出 worker 存活结论（名单来自代码）'
Assert-True ($verify -match 'emit mode') '体检输出 mode（区分 running / held）'
Assert-True ($verify -match 'hold') '挂起时输出 hold 明细，不被误判为故障'
Assert-True ($verify -match 'heartbeat') '断言心跳新鲜度'
Assert-True ($verify -match 'systemctl is-active') '断言系统级 unit 在跑'
Assert-True ($verify -match 'is-active "\$UNIT".*user|--user is-active') '断言用户级 unit 未运行'

Write-Host ''
Write-Host '--- DSH consumer 安装脚本契约 ---' -ForegroundColor Cyan
$dshInstaller = Read-Utf8 (Join-Path $distRoot 'wsl\install-dsh-consumer.sh')
Assert-True ($dshInstaller -match 'dsh-consumer\.service') '单元名 io.feishu-agent.dsh-consumer.service'
Assert-True ($dshInstaller -match 'WantedBy=multi-user\.target') '系统级单元（WSL 断开也不停）'
Assert-True ($dshInstaller -match 'node-addon-require-builtin-') '缺原生绑定时自动补装'
Assert-True ($dshInstaller -match 'NODE_MAJOR') '检查 Node 主版本（DSH 需 >= 20.12）'
Assert-True ($dshInstaller -match 'DEEPSEEK_API_KEY') '凭据来源 /etc/feishu-bridge/dsh.env'
Assert-True ($dshInstaller -match 'doctor --assert') '提示最后一步用 doctor --assert 验消费者在线'

$enableReply = Read-Utf8 (Join-Path $distRoot 'wsl\enable-reply.sh')
Assert-True ($enableReply -match '--check') 'enable-reply.sh 支持 --check 只读体检'
Assert-True ($enableReply -match '--disable') 'enable-reply.sh 支持 --disable 回退'
Assert-True ($enableReply -match 'MISSING_CREDENTIAL') '启用前用真实 headless 调用验凭证（不通不开闸）'
Assert-True ($enableReply -match 'systemctl stop') '停回复 = 停消费者单元（external 开关已删除）'
Assert-True (-not ($enableReply -match 'events enable|events disable')) '不再调用已删除的 events enable/disable'

$upgrade = Read-Utf8 (Join-Path $distRoot 'wsl\upgrade.sh')
# 静态判据只看**代码行**：upgrade.sh 的注释里解释了这层兼容为什么被删，注释提到 CURSOR_BINARY
# 不是"残留"（2026-11-05 真机跑这套测试时在这里假红——判据把注释也算了）。
$upgradeCode = (($upgrade -split "`n") | Where-Object { $_ -notmatch '^\s*#' }) -join "`n"
Assert-True (-not ($upgradeCode -match 'CURSOR_BINARY')) 'upgrade.sh 不再需要 cursor 兼容层（内置 analyst 已删除）'
Assert-True ($upgrade -match 'install\.py') 'upgrade.sh 仍然调用 install.py'


Write-Host '--- holder 契约（保活是 WSL 形态的生存前提）---' -ForegroundColor Cyan
$holder = Read-Utf8 (Join-Path $distRoot 'windows\feishu-holder.ps1')
$launcher = Read-Utf8 (Join-Path $distRoot 'windows\feishu-holder-launch.ps1')
$quietWsl = Read-Utf8 (Join-Path $distRoot 'windows\quiet-wsl-flash.ps1')
Assert-True ($holder -match 'sleep infinity') 'holder 用一个常驻 wsl 客户端顶住发行版'
Assert-True ($holder -match 'CreateNoWindow') '用 CreateNoWindow（不是 -WindowStyle Hidden，否则 Win11 会弹终端窗）'
Assert-True ($holder -notmatch 'WindowStyle\s+Hidden') '不使用 -WindowStyle Hidden'
Assert-True ($holder -match 'Mutex') '单实例（互斥锁）'
Assert-True ($holder -match 'Test-HolderAlive|Get-CimInstance') '能判断 holder 是否已在位'
Assert-True ($launcher -match 'CreateNoWindow') '启动器也无窗口'
Assert-True ($launcher -match 'feishu-holder\.ps1') '启动器指向 holder 脚本'
Assert-True ($launcher -match 'already running') '启动器幂等：holder 在跑就不再起第二个（避免每代循环叠加）'
Assert-True ($quietWsl -match 'guiApplications') '关掉 WSLg（GUI 应用），msrdc 不再被拉起'
Assert-True ($quietWsl -match 'vmIdleTimeout') '关掉虚拟机空闲回收，切断「回收→保活拉起→闪窗」循环'
Assert-True ($quietWsl -match '\.wslconfig') '改的是 %USERPROFILE%\.wslconfig（WSL 全局设置）'
Assert-True ($quietWsl -match 'bak-') '写前留备份，可 -Restore 回滚'
Assert-True ($quietWsl -match 'wsl\.exe" --shutdown|wsl\.exe --shutdown') '写后重启 WSL 才生效'
Assert-True ($quietWsl -match '-Check') '支持 -Check 只读体检'
Assert-True ($quietWsl -match 'RESULT=') '输出机器可读结论'
Assert-True ($quietWsl -match 'Merge-Config') '保留 .wslconfig 其它键（合并而不是覆盖）'
# ASCII-only：计划任务/无窗口场景里，代码页不确定，非 ASCII 会带来意外
foreach ($pair in @(@('feishu-holder.ps1', $holder), @('feishu-holder-launch.ps1', $launcher), @('quiet-wsl-flash.ps1', $quietWsl))) {
    $nonAscii = ([char[]]$pair[1] | Where-Object { [int]$_ -gt 127 }).Count
    Assert-True ($nonAscii -eq 0) "$($pair[0]) 是纯 ASCII（当前非 ASCII 字符 $nonAscii 个）"
}

Write-Host ''
Write-Host '--- install-windows.ps1 契约 ---' -ForegroundColor Cyan
$installer = Read-Utf8 (Join-Path $distRoot 'install-windows.ps1')
Assert-True ($installer -match "ValidateSet\('Install', 'Prereq', 'PrereqCheck', 'Check', 'Uninstall'\)") '提供 Install/Prereq/PrereqCheck/Check/Uninstall 五种模式'
Assert-True ($installer -notmatch 'Bootstrap') 'Bootstrap 模式已并入 Prereq（不允许两个同义模式）'
# PrereqCheck：02 验收用它（只读、不要管理员）。只调 E 段那一个函数，不跑 A/B/C/D。
$prereqCheckBranch = [regex]::Match($installer, "(?s)'PrereqCheck' \{(.*?)\r?\n        \}").Groups[1].Value
Assert-True ($prereqCheckBranch -match 'Install-PhasePrereqCheck') 'PrereqCheck 复用 Install-PhasePrereqCheck（不复制一套断言）'
Assert-True ($prereqCheckBranch -notmatch 'Install-Phase(Environment|Code|Bridge|PrereqDeps|OpenSsh|Finalize|Holder|Verify|Uninstall)') 'PrereqCheck 不跑任何安装阶段（只读）'
Assert-True ($installer -match '-notin @\(''Check'', ''PrereqCheck''\)') 'Check/PrereqCheck 都不提权（02 验收没有管理员）'
# 离线载荷：在同一个安装器上加「来源」维度，不新增第二个安装器/第二套依赖逻辑。
Assert-True ($installer -match '\[string\]\$PayloadDir') '新增 -PayloadDir（空 = 纯在线，行为不变）'
Assert-True ($installer -match '\[string\]\$DistroRoot') '新增 -DistroRoot（离线 import 的落盘目录）'
Assert-True ($installer -match 'function Get-PayloadItems') '载荷路径解析只有一处（Get-PayloadItems）'
Assert-True ($installer -match 'function Install-WslFromPayload') '离线装 WSL 客户端是单一分支函数'
Assert-True ($installer -match 'function Install-DistroFromPayload') '离线装发行版是单一分支函数'
Assert-True ($installer -match "'--import'") '离线发行版走 wsl --import'
Assert-True ($installer -match "'--terminate'") '离线 import 后只重启本发行版（wsl --shutdown 会连别人的生产发行版一起关）'
Assert-True ($installer -notmatch '--unregister') '安装器从不 unregister 发行版'
Assert-True ($installer -match 'Invoke-NativeStdIn') '密码只经 stdin 进 chpasswd（命令行/日志/报告里没有明文）'
Assert-True ($installer -match 'Test-LocalDrivePath') '发行版落盘目录必须本地盘（UNC → exit 2）'
# Prereq 分支的边界：只装前置资源，绝不许顺手装 bridge（否则「只装环境」是假话）。
$prereqBranch = [regex]::Match($installer, "(?s)'Prereq' \{(.*?)\r?\n        default \{").Groups[1].Value
Assert-True ($prereqBranch -match 'Install-PhasePrereqDeps') 'Prereq 分支含依赖阶段'
Assert-True ($prereqBranch -match 'Install-PhaseOpenSsh') 'Prereq 分支含 OpenSSH 阶段'
Assert-True ($prereqBranch -match 'Install-PhasePrereqCheck') 'Prereq 分支含体检阶段'
Assert-True ($prereqBranch -notmatch 'Install-PhaseBridge|Install-PhaseFinalize|Install-PhaseHolder|Install-PhaseVerify') 'Prereq 分支不跑 bridge 阶段（只装前置资源）'
# 提权子进程参数必须带上 Prereq 的开关，否则提权后静默丢失。
Assert-True ($installer -match '\$childArgs \+= ''-WithOpenSsh''') '提权子进程透传 -WithOpenSsh'
Assert-True ($installer -match '\$childArgs \+= ''-AllowLanSsh''') '提权子进程透传 -AllowLanSsh'
Assert-True ($installer -match 'Install-PhaseEnvironment') '有环境阶段'
Assert-True ($installer -match 'Install-PhaseCode') '有代码落位阶段'
Assert-True ($installer -match 'Install-PhaseBridge') '有安装阶段'
Assert-True ($installer -match 'Install-PhaseFinalize') '有托管阶段'
Assert-True ($installer -match 'Install-PhaseHolder') '有保活阶段'
Assert-True ($installer -match 'Install-PhaseVerify') '有验收阶段'
Assert-True ($installer -match 'Install-PhasePrereqDeps') '有前置资源依赖阶段（Prereq）'
Assert-True ($installer -match 'Install-PhaseOpenSsh') '有 Windows OpenSSH 阶段（Prereq）'
Assert-True ($installer -match 'Install-PhasePrereqCheck') '有前置资源体检阶段（Prereq）'
# 依赖只许由 setup.sh --deps-only 安装：在 PowerShell 里再写一份 apt-get/npm 就是第二套装机逻辑。
Assert-True ($installer -notmatch 'apt-get (install|update)') '安装器不重写 apt 逻辑（依赖交给 setup.sh）'
Assert-True ($installer -notmatch 'npm install -g') '安装器不重写 npm 全局安装逻辑（lark-cli 交给 setup.sh）'
Assert-True ($installer -match 'tools\\windows\\install-openssh\.ps1') 'OpenSSH 复用 tools/windows/install-openssh.ps1（单一实现）'
Assert-True ($installer -match '-WithOpenSsh') 'OpenSSH 只在显式选用时安装'
Assert-True ($installer -match 'if \(-not \$WithOpenSsh\) \{') '默认分支先于安装/启动 OpenSSH'
Assert-True ($installer -notmatch 'SkipOpenSsh') '已移除无效的 -SkipOpenSsh 兼容参数'
Assert-True ($installer -match '-AllowLanSsh') 'OpenSSH 防火墙可显式放行局域网'
Assert-True ($installer -match 'finalize-systemd\.sh') '调用 finalize-systemd.sh'
Assert-True ($installer -match 'verify\.sh') '调用 verify.sh'
Assert-True ($installer -match '_system_scope_installed') '安装前校验「WSL 系统作用域补丁」在位'
Assert-True ($installer -match 'New-ScheduledTaskTrigger -AtLogOn') '保活任务登录触发'
Assert-True ($installer -notmatch 'RepetitionInterval') '保活任务无 5 分钟重复触发（弹窗回归）'
Assert-True ($installer -match 'CreateNoWindow|feishu-holder-launch') '保活通过无窗口启动器'
Assert-True ($installer -match 'Test-ConhostHeadless') '任务动作探测 conhost --headless'
Assert-True ($installer -match "--headless powershell") '任务动作用 conhost --headless（闪窗回归）'
Assert-True ($launcher -match 'GetConsoleWindow') '启动器兜底隐藏自己的控制台窗口'
Assert-True ($launcher -match 'ShowWindow') '启动器调用 ShowWindow 隐藏窗口'

Assert-True ($installer -match 'exit \(Invoke-Main\)') '入口透传退出码'
Assert-True ($installer -match 'InvocationName -ne') '可被测试 dot-source（不执行主流程）'
Assert-True ($installer -notmatch '&\s*wsl\.exe\s+--update') '安装器不执行 wsl --update'
Assert-True ($installer -match '3010') '重启需求有明确退出码'
Assert-True ($installer -match 'base64 -d') '多行 bash 经 base64 传入（PS 5.1 引号转义不可靠）'
Assert-True ($installer -match 'tar -cf -') '从 /mnt 复制到 ext4（服务不能跑在 /mnt）'
Assert-True ($installer -match '\[string\]\$Signature') '署名可由安装者指定（-Signature 参数）'
Assert-True ($installer -match 'SIGNATURE/u') '署名经 WSLENV 传入 WSL（其余环境不外泄）'
Assert-True ($installer -match 'Resolve-SignatureValue') '未指定时当场提问 / 沿用既有署名'
Assert-True ($installer -match '回复署名') '安装过程显式回显署名，装完可核对'

Write-Host ''
Write-Host '--- 纯函数：路径转换 / 源树校验 ---' -ForegroundColor Cyan
. (Join-Path $distRoot 'install-windows.ps1')
Assert-True ((Get-Command ConvertTo-WslPath -ErrorAction SilentlyContinue) -ne $null) 'ConvertTo-WslPath 存在'
Assert-Equal '/mnt/c/Users/<WinUser>/repo' (ConvertTo-WslPath 'C:\Users\<WinUser>\repo') 'C 盘路径转 /mnt/c'
Assert-Equal '/mnt/d/feishu/repo' (ConvertTo-WslPath 'd:\feishu\repo') '盘符大小写归一'
Assert-Equal '~/x' (ConvertTo-WslPath '~/x') 'Linux 路径原样返回'

$tmp = Join-Path ([IO.Path]::GetTempPath()) ('feishu-dist-' + [guid]::NewGuid().ToString('N'))
try {
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    foreach ($rel in @('dist\wsl2\setup.sh', 'dist\wsl2\wsl\finalize-systemd.sh', 'dist\wsl2\wsl\verify.sh', 'dist\wsl2\windows\feishu-holder.ps1')) {
        $full = Join-Path $tmp $rel
        New-Item -ItemType Directory -Path (Split-Path -Parent $full) -Force | Out-Null
        Set-Content -LiteralPath $full -Value '#' -Encoding ascii
    }
    New-Item -ItemType Directory -Path (Join-Path $tmp 'bridge') -Force | Out-Null
    $cli = Join-Path $tmp 'bridge\cli.py'
    Set-Content -LiteralPath $cli -Value @(
        'def _system_scope_installed(unit): return True',
        'from . import hold') -Encoding ascii
    # 挂起开关与安装器是强依赖：漏拷 bridge/hold.py 会在验收阶段才 ImportError，必须在校验期挡住。
    Set-Content -LiteralPath (Join-Path $tmp 'bridge\hold.py') -Value '# hold switch' -Encoding ascii
    Set-Content -LiteralPath (Join-Path $tmp 'install.py') -Value '# installer' -Encoding ascii
    Assert-Equal '' (Test-SourceTree $tmp) '完整且带补丁的源树通过校验'

    Remove-Item -LiteralPath (Join-Path $tmp 'bridge\hold.py')
    $problem = Test-SourceTree $tmp
    Assert-True ([bool]($problem -match 'hold\.py')) "缺 bridge/hold.py 的源树被拒绝（实际：$problem）"
    Set-Content -LiteralPath (Join-Path $tmp 'bridge\hold.py') -Value '# hold switch' -Encoding ascii

    Set-Content -LiteralPath $cli -Value 'def systemd_status(): pass' -Encoding ascii
    $problem = Test-SourceTree $tmp
    Assert-True ([bool]($problem -match '补丁')) "缺补丁的源树被拒绝（实际：$problem）"

    Set-Content -LiteralPath $cli -Value 'def _system_scope_installed(): pass' -Encoding ascii
    Remove-Item -LiteralPath (Join-Path $tmp 'dist\wsl2\wsl\verify.sh')
    $problem = Test-SourceTree $tmp
    Assert-True ([bool]($problem -match 'verify\.sh')) "缺 verify.sh 的源树被拒绝（实际：$problem）"

    $script:SourcePath = $tmp
    Assert-Equal $tmp (Resolve-SourceRoot) 'SourcePath 优先于自动推导'
    $script:SourcePath = ''
    Assert-Equal $repoRoot (Resolve-SourceRoot) '无 SourcePath 时从脚本位置推导出仓库根'

    Assert-Equal '' (Test-SourceTree $repoRoot) '本仓库当前工作树通过发行校验'
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
Write-Host '--- 回归：提权透传与 Check 判定 ---' -ForegroundColor Cyan
$mainBody = Read-Utf8 (Join-Path $distRoot 'install-windows.ps1')
Assert-True ($mainBody -match 'childArgs') '提权分支用 childArgs 组装子进程参数'
Assert-True ($mainBody -match 'Signature') '安装器保留 -Signature（提权后不丢署名）'
Assert-True ($mainBody -match '\$verify\.Code') 'Check 使用 verify.sh 退出码作为权威结论'
Assert-True ($mainBody -match 'mismatch\|stale\|should-be-off') 'Check 把 mismatch/stale/active-should-be-off 判为失败'
Assert-True ($mainBody -match 'LARK=ok') '首次安装先装依赖（含 lark-cli）再开登录窗口'
Assert-True ($mainBody -match '--deps-only') '安装器调用 setup.sh --deps-only 预装依赖'
Assert-True ($mainBody -match 'bridge\\hold\.py') '源码校验包含 bridge/hold.py'
$setupBody = Read-Utf8 (Join-Path $distRoot 'setup.sh')
Assert-True ($setupBody -match 'DEPS_ONLY') 'setup.sh 支持 --deps-only'
# 离线载荷：每步「先探测 → 已就绪跳过 → 缺了先试载荷 → 载荷不可用/没给才联网」。--deps-only 语义不变。
Assert-True ($setupBody -match '--payload') 'setup.sh 支持 --payload <dir>（可与 --deps-only 同用）'
Assert-True ($setupBody -match 'PAYLOAD_DIR') 'setup.sh 把载荷根做成一个变量贯穿三步'
Assert-True ($setupBody -match 'dpkg -i') 'apt 缺项先试载荷里的 .deb'
Assert-True ($setupBody -match 'apt-get -y -f install --no-download') 'dpkg 缺依赖时用本地缓存补齐（不联网）'
Assert-True ($setupBody -match 'tar -xJf') 'Node 缺项先试载荷里的 tar.xz'
Assert-True ($setupBody -match 'lark-cli --version') 'lark-cli 载荷解压后硬断言 --version'
foreach ($step in @('apt', 'node', 'lark-cli')) {
    Assert-True ($setupBody -match ('DEPS source=\S+ step=' + [regex]::Escape($step))) "每步打印 DEPS source=... step=$step（供上层验收）"
}
# 判据是「命令能不能跑」（安装器 E 阶段同一判据），不是 dpkg 认不认：离线路径里 npm 来自 Node tarball。
Assert-True (-not ($setupBody -match 'dpkg -s npm')) '不得用 dpkg -s npm 作为判据（npm 可能来自 Node tarball）'
Assert-True (-not ($setupBody -match 'dpkg -s nodejs')) '不得用 dpkg -s nodejs 作为判据'
Assert-True ($setupBody -match 'command -v npm') 'npm 的判据是 command -v'
$verifyBody = Read-Utf8 (Join-Path $distRoot 'wsl\verify.sh')
Assert-True ($verifyBody -match 'sending_enabled') 'verify.sh 断言 sending_enabled（新装默认 false 会静默不回复）'
# worker 名单的唯一事实在 bridge/service.py:WORKER_NAMES：verify.sh 抄一份，worker 一增减就假红
Assert-True ($verifyBody -match 'WORKER_NAMES') 'verify.sh 从 bridge/service.py 读 worker 名单'
Assert-True (-not ($verifyBody -match "\('collector', 'details', 'sender'\)")) 'verify.sh 不再自己写死 worker 名单'
# 同一事实两条通道必须一个结论：verify.sh 判失败，-Mode Check 不能只 warning
$installerBody = Read-Utf8 (Join-Path $distRoot 'install-windows.ps1')
Assert-True ($installerBody -match '已安装但没 resume') 'Check 模式对 sending_enabled=false 报错并提示 resume'
Assert-True (-not ($installerBody -match '已安装但处于暂停')) '旧的警告文案已删（同一台机器不再两个结论）'
Assert-True ($verifyBody -match 'release_match') 'verify.sh 断言 installed==running release'
Assert-True ($verifyBody -match 'search_stale') 'verify.sh 断言采集活性'
Assert-True ($verifyBody -match 'corrupt') 'verify.sh 对坏 status.json 硬失败'

Write-Host ''
Write-Host '--- 回归：脚本编码与 22 端口判据（PS 5.1 真机教训） ---' -ForegroundColor Cyan
# PS 5.1 对「无 BOM 的 UTF-8」按 ANSI(CP936) 解码：中文会把引号吞掉 → 整脚本语法错误，
# 在真机上表现为 ParserError，而 macOS 的 pwsh 完全看不出来。所以这是硬约束，不是风格问题。
$psFiles = @()
foreach ($dir in @($distRoot, (Join-Path $repoRoot 'tools\windows'))) {
    $psFiles += @(Get-ChildItem -Path $dir -Filter '*.ps1' -Recurse -File -ErrorAction SilentlyContinue)
}
$missingBom = @()
foreach ($file in $psFiles) {
    $bytes = [IO.File]::ReadAllBytes($file.FullName)
    $hasBom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
    $nonAscii = $false
    for ($i = 0; $i -lt $bytes.Length; $i++) {
        if ($bytes[$i] -gt 0x7F) { $nonAscii = $true; break }
    }
    if ($nonAscii -and -not $hasBom) { $missingBom += $file.FullName }
}
Assert-True ($missingBom.Count -eq 0) ("非 ASCII 的 .ps1 必须带 UTF-8 BOM（缺：{0}）" -f ($missingBom -join ', '))
Assert-True ($mainBody -match 'Test-SshPortOpen') '22 端口判据用 TcpClient（非提权可用，不依赖 Get-NetTCPConnection）'
Assert-True ($mainBody -match '\^SSH-') '22 端口判据要求读到真正的 SSH banner（避免 WSL localhost 转发假阳）'
$sshInstaller = Read-Utf8 (Join-Path $repoRoot 'tools\windows\install-openssh.ps1')
Assert-True ($sshInstaller -match 'OpenSSH-Server-In-TCP') '装 sshd 时停用系统自带的全来源防火墙规则'
Assert-True ($sshInstaller -match '\^SSH-') 'install-openssh 自检同样校验 SSH banner（不是只看 connect）'
Assert-True ($sshInstaller -match 'function Test-FirewallRuleCoversPort') '全来源规则的判据抽成纯函数（只看端口/协议，不按名字猜）'
Assert-True (-not ($sshInstaller -match 'portFilters\[')) '不得把一批规则的端口过滤按下标配回规则（下标错位会误停无关规则）'
Assert-True ($sshInstaller -match '-ne ''TCP''') '只收敛 TCP 规则（同端口的 UDP 规则不属于 22/tcp 的范围）'
Assert-True (-not ($sshInstaller -match 'OpenSSH SSH Server \(sshd\)')) '不再把 DisplayName 当 -Name 查规则'
# 离线 MSI 只是「MSI 从哪来」不同：msiexec 安装逻辑仍然只有一处（本仓教训 574953b：两份 sshd 逻辑）。
Assert-True ($sshInstaller -match '\[string\]\$MsiPath') 'install-openssh.ps1 新增可选 -MsiPath'
Assert-True ($sshInstaller -match 'function Install-FromMsi') 'MSI 静默安装抽成唯一实现 Install-FromMsi'
Assert-True ([regex]::Matches($sshInstaller, 'msiexec\.exe').Count -eq 1) '全脚本只有一处 msiexec 调用（在线/离线共用）'
Assert-True ($sshInstaller -match 'Install-FromMsi -Path \$MsiPath') '离线 MSI 走同一个 Install-FromMsi'
Assert-True ($sshInstaller -match 'Unblock-File') '装 MSI 前解除 MOTW（网络位置拷来的文件不解除会无提示失败）'
Assert-True (-not ($sshInstaller -match 'function Install-SshdServer.*function Install-SshdServer')) '不得出现第二个 sshd 安装函数'

$bootstrap = Read-Utf8 (Join-Path $repoRoot 'tools\windows\setup-remote-debug.ps1')
Assert-True ($bootstrap -match 'install-openssh\.ps1') 'setup-remote-debug 的 sshd 阶段调用唯一实现 install-openssh.ps1'
Assert-True (-not ($bootstrap -match 'function Install-SshdServer')) 'setup-remote-debug 不得再自带一份 sshd 安装实现（两套并行 = 未完成的重构）'
Assert-True (-not ($bootstrap -match 'function Ensure-Firewall')) 'setup-remote-debug 不得再自带一份防火墙收敛逻辑'

Write-Host ''
if ($script:failures -gt 0) {
    Write-Host "$($script:failures) test(s) failed" -ForegroundColor Red
    exit 1
}
Write-Host 'ALL WINDOWS DISTRIBUTION TESTS PASSED' -ForegroundColor Green
exit 0
