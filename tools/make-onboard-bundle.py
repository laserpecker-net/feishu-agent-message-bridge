#!/usr/bin/env python3
"""给一台同事机打"双击就装"的包（管理员在本机跑一次）。

目标：**同事不跑命令**。包解开后只有一个入口——
* macOS：双击 `开始安装.command`（会弹一次系统密码框，输完就装）；
* Windows：双击 `开始安装.cmd`（会弹一次 UAC「是」，点完就装）。

包里有什么：

    onboard.json        这台机的参数（label / KS 地址 / 身份 / 发 key 时用的 tag…）
    authkey             Tailscale 单次预授权 key（0600；zip 会丢权限，入口脚本启动时会 chmod）
    enroll.token        KS 登记令牌（0600，同上）
    bot-app-secret      仅 as_bot 机型：应用 secret（0600）
    开始安装.command     macOS 入口
    开始安装.cmd + start-install.ps1   Windows 入口
    README-同事.txt      两句话说明

用法::

    python3 tools/make-onboard-bundle.py --label colleague-01 --name 张三 \
        --ks-host <ks-magicdns> --authkey-file ~/colleague-01.authkey \
        --enroll-token-file ~/colleague-01.enroll.token \
        --identity-mode bot --bot-app-id cli_xxx --bot-open-id ou_xxx \
        --owner-open-id ou_xxx --bot-app-secret-file ~/secret \
        --out ~/Documents/dsh-ops/bundles
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: 不放进包里的东西：仓库元数据、缓存、运行期产物、以及本机专用目录（真值/取证/大文件）。
EXCLUDE = {'.git', '__pycache__', '.pytest_cache', 'var', 'releases', 'coverage', 'node_modules',
           '.codegraph', '.DS_Store', 'research', 'coordination', 'reviews', 'acceptance'}

MAC_INSTALLER = r'''#!/bin/bash
# 非技术同事版安装入口：只弹对话框、不用终端、不用记命令。
# 被「双击我安装.app」和「开始安装.command」共用；ONBOARD_DRY_RUN=1 时只检查不安装。
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE" || exit 1
DRY="${ONBOARD_DRY_RUN:-0}"
LOG="$HOME/Desktop/飞书助手-安装日志-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1
echo "日志：$LOG"

dialog() {   # dialog <标题图标 note|caution|stop> <正文> [按钮...]
  local icon="$1"; shift
  local body="$1"; shift
  if [ "$DRY" = "1" ]; then echo "[dialog] $body"; return 0; fi
  /usr/bin/osascript - "$body" "$icon" "$@" <<'OSA' >/dev/null 2>&1
on run argv
  set body to item 1 of argv
  set iconKind to item 2 of argv
  set buttonList to {}
  repeat with i from 3 to (count of argv)
    set end of buttonList to item i of argv
  end repeat
  if (count of buttonList) is 0 then set buttonList to {"好"}
  set result to display dialog body buttons buttonList default button 1 with icon iconKind
  return button text of result
end run
OSA
}

ask() {  # ask <正文> <按钮1> <按钮2> → 打印按钮名
  local body="$1"; local yes="$2"; local no="$3"
  if [ "$DRY" = "1" ]; then echo "$yes"; return 0; fi
  /usr/bin/osascript - "$body" "$yes" "$no" <<'OSA' 2>/dev/null
on run argv
  set result to display dialog (item 1 of argv) buttons {item 2 of argv, item 3 of argv} default button 1 with icon note
  return button text of result
end run
OSA
}

note() {    # 系统通知（不打断）
  if [ "$DRY" = "1" ]; then echo "[notify] $1"; return 0; fi
  /usr/bin/osascript - "$1" <<'OSA' >/dev/null 2>&1
on run argv
  display notification (item 1 of argv) with title "飞书助手"
end run
OSA
}

admin_ok() {  # 弹一次系统管理员密码框（原生对话框，不用在终端里输）
  if [ "$DRY" = "1" ]; then echo "[admin] 预授权"; return 0; fi
  /usr/bin/osascript -e 'do shell script "true" with administrator privileges' >/dev/null 2>&1
}

fail() {
  note "安装没成功，正在准备日志"
  pbcopy < "$LOG" 2>/dev/null || true
  if [ "$DRY" != "1" ]; then open -R "$LOG" >/dev/null 2>&1 || true; fi
  dialog stop "没装成功。日志已经复制到剪贴板（也放到了桌面），把它发给管理员就行。

原因：$1"
  exit 1
}

chmod 600 authkey enroll.token bot-app-secret 2>/dev/null || true
[ -f onboard.json ] || fail "安装包里缺 onboard.json"

if [ "$DRY" != "1" ]; then
  answer="$(ask "要在这台 Mac 上安装「飞书助手」吗？

安装过程约 3 分钟，期间需要输入一次开机密码。" "开始安装" "取消")"
  [ "$answer" = "开始安装" ] || exit 0
fi

PY="${ONBOARD_PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  dialog note "第一次安装需要苹果的一个开发工具（官方组件，约 1GB）。

接下来会弹出苹果的安装窗口：点「安装」，等它跑完，再双击本文件一次。"
  xcode-select --install >/dev/null 2>&1 || true
  exit 0
fi

# 飞书命令行工具：没有就自动装（Node → lark-cli），没登录就弹浏览器登录。
# 依据：as_user 模式要求本机 lark-cli 已登录本人；干净的新 mac 上这两样都没有。
NODE_PKG=""
ensure_node() {
  if [ "${ONBOARD_SIMULATE_MISSING:-0}" = "1" ]; then
    echo "[simulate] 将下载并安装 Node.js LTS（官方 pkg）"
    return 0
  fi
  command -v node >/dev/null 2>&1 && return 0
  note "正在准备 Node.js（飞书命令行工具的运行环境）…"
  local version
  version="$("$PY" - <<'PYNODE'
import json, urllib.request
data = json.load(urllib.request.urlopen("https://nodejs.org/dist/index.json", timeout=20))
for item in data:
    if item.get("lts"):
        print(item["version"])
        break
PYNODE
)"
  [ -n "$version" ] || return 1
  NODE_PKG="$(mktemp -d)/node.pkg"
  curl -fsSL --retry 2 -o "$NODE_PKG" "https://nodejs.org/dist/${version}/node-${version}-darwin-$(uname -m | sed 's/x86_64/x64/').pkg" || return 1
  admin_ok
  sudo -n /usr/sbin/installer -pkg "$NODE_PKG" -target / >/dev/null 2>&1
}

ensure_lark_cli() {
  if [ "${ONBOARD_SIMULATE_MISSING:-0}" = "1" ]; then
    echo "[simulate] 缺 Node.js 时先装官方 pkg，然后 npm install -g @larksuite/cli"
    return 0
  fi
  if command -v lark-cli >/dev/null 2>&1; then return 0; fi
  ensure_node || { fail "装 Node.js 失败（网络问题？）。也可以先自己装 Node 再双击我。"; }
  note "正在安装飞书命令行工具（约 1 分钟）…"
  admin_ok
  if ! sudo -n env "PATH=$PATH" npm install -g @larksuite/cli >/dev/null 2>&1; then
    fail "装飞书命令行工具失败（npm 报错）。"
  fi
  hash -r
  command -v lark-cli >/dev/null 2>&1 || fail "装完了但找不到 lark-cli（PATH 问题）。"
}

ensure_lark_login() {
  if [ "${ONBOARD_SIMULATE_MISSING:-0}" = "1" ]; then
    echo "[simulate] 将打开浏览器登录飞书"
    return 0
  fi
  local status
  status="$(lark-cli auth status --json 2>/dev/null || true)"
  echo "$status" | "$PY" -c 'import json,sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except ValueError:
    sys.exit(1)
user = ((data.get("identities") or {}).get("user") or {})
sys.exit(0 if str(user.get("openId") or "").startswith("ou_") else 1)' && return 0
  dialog note "接下来会打开浏览器，用**你自己的飞书账号**登录并授权。

点「继续」后会跳到飞书登录页。"
  lark-cli auth login || fail "飞书登录没完成（浏览器里点取消/超时）。重新双击我再来一次即可。"
}

ensure_lark_cli
ensure_lark_login

# Tailscale：没有就自动装（省掉"先去官网下载"这一步）
if [ ! -d "/Applications/Tailscale.app" ]; then
  note "正在下载 Tailscale 客户端…"
  PKG="$(mktemp -d)/Tailscale.pkg"
  if ! curl -fsSL --retry 2 -o "$PKG" "https://pkgs.tailscale.com/stable/Tailscale-latest-macos.pkg"; then
    fail "下载 Tailscale 失败（网络问题？）。也可以先自己去 tailscale.com/download/mac 装好，再双击本文件。"
  fi
  admin_ok
  if ! sudo -n /usr/sbin/installer -pkg "$PKG" -target / >/dev/null 2>&1; then
    fail "Tailscale 安装失败（可能没给管理员授权）。"
  fi
  rm -rf "$(dirname "$PKG")"
fi

if [ "$DRY" = "1" ]; then
  echo "[dry-run] 将执行：python3 install.py --onboard-file onboard.json"
  echo "[dry-run] 到此为止（没有安装）"
  exit 0
fi

admin_ok
note "正在安装飞书助手，请稍等…"
if ! TARGET_OPEN_ID="${TARGET_OPEN_ID:-}" "$PY" install.py --onboard-file onboard.json; then
  fail "安装脚本报错了（日志里最后 30 行就是原因）。"
fi

answer="$(ask "装好了！

现在去飞书里 @ 我，发一句「帮助」，就知道能干什么了。" "打开飞书" "好")"
if [ "$answer" = "打开飞书" ]; then
  open -a Feishu >/dev/null 2>&1 || open -a Lark >/dev/null 2>&1 || true
fi
exit 0
'''

WIN_ENTRY = r'''@echo off
chcp 65001 >nul
rem 双击我安装：先开图形界面（不用看黑窗口）；GUI 起不来再退回控制台版
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0start-install-gui.ps1"
if errorlevel 2 powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-install.ps1"
'''

WIN_PS1 = r'''# Windows 入口：读 onboard.json，调用现成的 install-windows.ps1（同一套经过真机验证的参数）
param([switch]$DryRun)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfg = Get-Content -LiteralPath (Join-Path $here 'onboard.json') -Raw | ConvertFrom-Json

$distro = 'Ubuntu-24.04'
if ($cfg.distro) { $distro = $cfg.distro }
$script = Join-Path $here 'dist/wsl2/install-windows.ps1'
if (-not (Test-Path -LiteralPath $script)) {
    Write-Host '包里缺少 dist/wsl2/install-windows.ps1：请重新打包' -ForegroundColor Red
    exit 1
}
# 用**哈希表 splatting**（数组 splatting 对 [CmdletBinding()] 脚本会踩参数绑定错误，真机验证过）
$installArgs = @{ Mode = 'Install'; Distro = $distro; TailnetJoin = $true;
                  TailnetKsHost = $cfg.ks_host; TailnetLabel = $cfg.label }
if ($cfg.tailnet_tag) { $installArgs['TailnetTag'] = $cfg.tailnet_tag }
if ($cfg.enroll_token) { $installArgs['EnrollTokenFile'] = (Join-Path $here 'enroll.token') }
if ($cfg.linux_user) { $installArgs['LinuxUser'] = $cfg.linux_user }
$pretty = ($installArgs.GetEnumerator() | ForEach-Object { '-' + $_.Key + ' ' + $_.Value }) -join ' '
Write-Host ('将要执行：install-windows.ps1 ' + $pretty)
if ($DryRun -or $env:ONBOARD_DRY_RUN -eq '1') {
    Write-Host '[dry-run] 到此为止，没有安装'
    exit 0
}
& $script @installArgs
exit $LASTEXITCODE
'''

APP_INFO_PLIST = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>安装飞书助手</string>
  <key>CFBundleDisplayName</key><string>双击我安装</string>
  <key>CFBundleIdentifier</key><string>io.feishu-agent.onboard</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleExecutable</key><string>feishu-onboard</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSUIElement</key><true/>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
</dict>
</plist>
'''

WIN_GUI = r'''# 给非技术同事的 Windows 入口：一个窗口、一个按钮，不用看命令行。
param([switch]$DryRun)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfg = Get-Content -LiteralPath (Join-Path $here 'onboard.json') -Raw | ConvertFrom-Json
$script = Join-Path $here 'dist/wsl2/install-windows.ps1'
$log = Join-Path ([Environment]::GetFolderPath('Desktop')) ('飞书助手-安装日志-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.log')

$distro = 'Ubuntu-24.04'
if ($cfg.distro) { $distro = $cfg.distro }
$installArgs = @{ Mode = 'Install'; Distro = $distro; TailnetJoin = $true;
                  TailnetKsHost = $cfg.ks_host; TailnetLabel = $cfg.label }
if ($cfg.tailnet_tag) { $installArgs['TailnetTag'] = $cfg.tailnet_tag }
if ($cfg.enroll_token_file) { $installArgs['EnrollTokenFile'] = (Join-Path $here 'enroll.token') }
if ($cfg.linux_user) { $installArgs['LinuxUser'] = $cfg.linux_user }

if ($DryRun) {
    $pretty = ($installArgs.GetEnumerator() | ForEach-Object { '-' + $_.Key + ' ' + $_.Value }) -join ' '
    Write-Output ('install-windows.ps1 ' + $pretty)
    Write-Output ('日志将写到：' + $log)
    Write-Output '[dry-run] 到此为止'
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$form = New-Object System.Windows.Forms.Form
$form.Text = '安装飞书助手'
$form.Size = New-Object System.Drawing.Size(560, 300)
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false

$title = New-Object System.Windows.Forms.Label
$title.Text = '要在这台电脑上安装「飞书助手」吗？'
$title.Font = New-Object System.Drawing.Font('Microsoft YaHei', 14, [System.Drawing.FontStyle]::Bold)
$title.AutoSize = $true
$title.Location = New-Object System.Drawing.Point(24, 20)
$form.Controls.Add($title)

$status = New-Object System.Windows.Forms.Label
$status.Text = '点「开始安装」，过程中可能弹一次管理员授权，点「是」即可。' + "`r`n" + '大约 5–10 分钟；如果提示需要重启，重启后双击本文件继续。'
$status.Size = New-Object System.Drawing.Size(500, 90)
$status.Location = New-Object System.Drawing.Point(24, 60)
$form.Controls.Add($status)

$start = New-Object System.Windows.Forms.Button
$start.Text = '开始安装'
$start.Size = New-Object System.Drawing.Size(140, 40)
$start.Location = New-Object System.Drawing.Point(24, 200)
$form.Controls.Add($start)

$openLog = New-Object System.Windows.Forms.Button
$openLog.Text = '查看日志'
$openLog.Size = New-Object System.Drawing.Size(110, 40)
$openLog.Location = New-Object System.Drawing.Point(180, 200)
$openLog.Enabled = $false
$form.Controls.Add($openLog)

$exit = New-Object System.Windows.Forms.Button
$exit.Text = '退出'
$exit.Size = New-Object System.Drawing.Size(110, 40)
$exit.Location = New-Object System.Drawing.Point(306, 200)
$form.Controls.Add($exit)

$state = @{ proc = $null; timer = $null }
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 1500
$state.timer = $timer

$timer.Add_Tick({
    $proc = $state.proc
    if ($null -eq $proc) { return }
    if (-not $proc.HasExited) {
        if (Test-Path -LiteralPath $log) {
            $tail = Get-Content -LiteralPath $log -Tail 1 -ErrorAction SilentlyContinue
            if ($tail) { $status.Text = "正在安装…`r`n" + [string]$tail }
        }
        return
    }
    $timer.Stop()
    $code = $proc.ExitCode
    $openLog.Enabled = $true
    $start.Enabled = $true
    if ($code -eq 0) {
        $status.Text = '装好了！去飞书里 @ 机器人发一句「帮助」即可。'
        [System.Windows.Forms.MessageBox]::Show('装好了！`r`n`r`n现在打开飞书，@ 机器人发「帮助」看看能做什么。', '安装完成',
            [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information) | Out-Null
    }
    elseif ($code -eq 3010) {
        $status.Text = '需要重启一次电脑，重启后再双击本文件继续。'
        $answer = [System.Windows.Forms.MessageBox]::Show('Windows 需要重启一次才能继续。`r`n`r`n点「是」立刻重启（30 秒后），重启完再双击本文件；点「否」自己稍后重启。',
            '需要重启', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Warning)
        if ($answer -eq 'Yes') { shutdown.exe /r /t 30 /c '安装飞书助手：重启后继续' | Out-Null }
    }
    else {
        $status.Text = '没装成功（退出码 ' + $code + '）。日志已经放到桌面，发给管理员即可。'
        [System.Windows.Forms.MessageBox]::Show('没装成功，退出码 ' + $code + '。`r`n`r`n桌面上有一份「飞书助手-安装日志」文件，把它发给管理员就行。',
            '安装未完成', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error) | Out-Null
    }
})

$start.Add_Click({
    $start.Enabled = $false
    $status.Text = '正在启动安装…如果弹出管理员授权，请点「是」。'
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $script + '"'))
    foreach ($key in $installArgs.Keys) {
        $value = $installArgs[$key]
        if ($value -is [bool] -or $value -is [switch]) {
            if ($value) { $argList += ('-' + $key) }
        } else {
            $argList += ('-' + $key); $argList += ('"' + [string]$value + '"')
        }
    }
    $argLine = $argList -join ' '
    $state.proc = Start-Process -FilePath 'powershell.exe' -ArgumentList $argLine -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $log -RedirectStandardError ($log + '.err')
    $timer.Start()
})

$openLog.Add_Click({ if (Test-Path -LiteralPath $log) { Start-Process notepad.exe $log } })
$exit.Add_Click({ $form.Close() })
$form.Add_Shown({ $form.Activate() })

[void]$form.ShowDialog()
exit 0
'''

README = '''这是一台机器的"一键安装包"。

macOS：双击「双击我安装.app」，按提示点「开始安装」，输入一次开机密码，等 3 分钟。
  · 如果提示"来自身份不明的开发者"：**右键点它 → 打开 → 再点"打开"**（只需一次）。
  · 解压请用系统自带的"归档实用工具"（双击 zip 就是），不要用第三方解压工具。
Windows：双击「双击我安装.cmd」，点「开始安装」，管理员授权点「是」，等它跑完。
  · 第一次装 Windows 会先补 WSL2 组件，**可能要重启一次电脑**：重启后再双击同一个文件继续，
    已经装好的步骤会跳过（不会从头来一遍）。

全程不用打开终端、不用敲任何命令。装完在飞书里 @ 机器人发「帮助」即可。
'''


def copy_repo(destination):
    """把仓库复制进包里（排除 .git/缓存/运行期目录）。"""
    destination = Path(destination)
    for item in REPO.iterdir():
        if item.name in EXCLUDE or item.name.startswith('.'):
            continue
        target = destination / item.name
        if item.is_dir():
            shutil.copytree(item, target,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.pytest_cache',
                                                          '.DS_Store', '*.sqlite3', '*.log'))
        else:
            shutil.copy2(item, target)
    return destination


def write_secret(path, source):
    shutil.copyfile(source, path)
    os.chmod(path, 0o600)
    return path


def _inside_repo(path):
    try:
        Path(path).expanduser().resolve().relative_to(REPO.resolve())
        return True
    except ValueError:
        return False


def build_bundle(*, label, name, ks_host, authkey_file, enroll_token_file, out_dir,
                 identity_mode=None, bot_app_id=None, bot_open_id=None, owner_open_id=None,
                 bot_app_secret_file=None, tailnet_tag='tag:feishu-kb-client',
                 enroll_url=None, signature=None, linux_user=None,
                 distro='Ubuntu-24.04', with_dsh_consumer=True):
    out_dir = Path(out_dir).expanduser()
    # 包里含 authkey / enroll token / 应用 secret：产物**绝不许**落在仓库里（哪怕 .gitignore 兜着，
    # 也难保证对方不漏 `git add -f`）。这里直接拒绝，把"密钥不进 git"变成代码约束。
    if _inside_repo(out_dir):
        raise RuntimeError('输出目录在仓库里（%s）：包里含密钥，必须放到仓库外（如 ~/Documents/dsh-ops/bundles）'
                           % out_dir)
    for secret in (authkey_file, enroll_token_file) + ((bot_app_secret_file,) if bot_app_secret_file else ()):
        if secret and _inside_repo(secret):
            raise RuntimeError('输入密钥文件在仓库里（%s）：请先移到仓库外' % secret)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='onboard-%s-' % label))
    bundle_dir = work / ('feishu-onboard-%s' % label)
    bundle_dir.mkdir()
    copy_repo(bundle_dir)
    write_secret(bundle_dir / 'authkey', authkey_file)
    write_secret(bundle_dir / 'enroll.token', enroll_token_file)
    if bot_app_secret_file:
        write_secret(bundle_dir / 'bot-app-secret', bot_app_secret_file)
    config = {'label': label, 'name': name, 'ks_host': ks_host,
              'authkey_file': 'authkey', 'enroll_token_file': 'enroll.token',
              'enroll_url': enroll_url or ('http://%s:8478' % ks_host),
              'tailnet_tag': tailnet_tag, 'identity_mode': identity_mode,
              'target_open_id': owner_open_id, 'signature': signature,
              'with_dsh_consumer': with_dsh_consumer,
              'linux_user': linux_user, 'distro': distro}
    identity = {}
    if identity_mode:
        identity['mode'] = identity_mode
    if bot_app_id:
        identity['app_id'] = bot_app_id
    if bot_open_id:
        identity['bot_open_id'] = bot_open_id
    if owner_open_id:
        identity['owner_open_ids'] = [owner_open_id]
    if bot_app_secret_file:
        identity['app_secret_file'] = 'bot-app-secret'
    if identity:
        config['identity'] = identity
    (bundle_dir / 'onboard.json').write_text(json.dumps(config, ensure_ascii=False, indent=2),
                                             encoding='utf-8')
    installer = bundle_dir / 'install-mac.sh'
    installer.write_text(MAC_INSTALLER, encoding='utf-8')
    os.chmod(installer, 0o755)
    # 双击 .app：不弹终端窗口，全程用系统对话框（给市场/运营同事看的那一面）
    app = bundle_dir / '双击我安装.app'
    (app / 'Contents' / 'MacOS').mkdir(parents=True)
    (app / 'Contents' / 'Info.plist').write_text(APP_INFO_PLIST, encoding='utf-8')
    launcher = app / 'Contents' / 'MacOS' / 'feishu-onboard'
    launcher.write_text('#!/bin/bash\nexec "$(dirname "$0")/../../../install-mac.sh" "$@"\n',
                        encoding='utf-8')
    os.chmod(launcher, 0o755)
    # 兜底入口：万一 Finder 不认 .app，双击这个（终端里跑同一个脚本）
    entry = bundle_dir / '开始安装.command'
    entry.write_text('#!/bin/bash\nexec "$(dirname "$0")/install-mac.sh" "$@"\n', encoding='utf-8')
    os.chmod(entry, 0o755)
    (bundle_dir / '双击我安装.cmd').write_text(WIN_ENTRY.replace('\n', '\r\n'), encoding='utf-8')
    (bundle_dir / 'start-install-gui.ps1').write_text(WIN_GUI, encoding='utf-8-sig')
    # PowerShell 5.1 读 UTF-8 **必须带 BOM**，否则中文注释会把字符串解析弄坏（真机踩过）
    (bundle_dir / 'start-install.ps1').write_text(WIN_PS1, encoding='utf-8-sig')
    (bundle_dir / 'README-同事.txt').write_text(README, encoding='utf-8')
    archive = out_dir / ('feishu-onboard-%s.zip' % label)
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(bundle_dir.rglob('*')):
            if not path.is_file():
                continue
            # Python 的 zipfile 默认不存 unix 权限：`.command` 解压后没有 +x 就双击没反应。
            # 把权限写进 external_attr，macOS 解压时能还原（真机要验）。
            mode = path.stat().st_mode & 0o777
            info = zipfile.ZipInfo(str(path.relative_to(work)))
            info.external_attr = (mode & 0xFFFF) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, path.read_bytes())
    shutil.rmtree(work, ignore_errors=True)
    return {'archive': str(archive), 'config': config}


def main(argv=None):
    parser = argparse.ArgumentParser(description='给一台同事机打"双击就装"的包（管理员跑一次）')
    parser.add_argument('--label', required=True)
    parser.add_argument('--name', default='')
    parser.add_argument('--ks-host', required=True, help='KS 的 MagicDNS 名')
    parser.add_argument('--authkey-file', required=True, help='tools/tailnet-new-host.py 生成的 key 文件')
    parser.add_argument('--enroll-token-file', required=True, help='KS 主机签发的登记令牌文件')
    parser.add_argument('--out', default='~/Documents/dsh-ops/bundles')
    parser.add_argument('--identity-mode', choices=('user', 'bot'), default=None)
    parser.add_argument('--bot-app-id', default=None)
    parser.add_argument('--bot-open-id', default=None)
    parser.add_argument('--owner-open-id', default=None)
    parser.add_argument('--bot-app-secret-file', default=None)
    parser.add_argument('--tailnet-tag', default='tag:feishu-kb-client')
    parser.add_argument('--enroll-url', default=None)
    parser.add_argument('--signature', default=None)
    parser.add_argument('--without-dsh-consumer', action='store_true',
                        help='不装消费者（默认装：不装=收得到、没人回）')
    parser.add_argument('--linux-user', default=None)
    parser.add_argument('--distro', default='Ubuntu-24.04')
    args = parser.parse_args(argv)
    for path in (args.authkey_file, args.enroll_token_file) + ((args.bot_app_secret_file,)
                                                               if args.bot_app_secret_file else ()):
        if not Path(path).expanduser().exists():
            print('找不到文件：%s' % path, file=sys.stderr)
            return 2
    result = build_bundle(
        label=args.label, name=args.name, ks_host=args.ks_host,
        authkey_file=Path(args.authkey_file).expanduser(),
        enroll_token_file=Path(args.enroll_token_file).expanduser(),
        out_dir=args.out, identity_mode=args.identity_mode,
        bot_app_id=args.bot_app_id, bot_open_id=args.bot_open_id,
        owner_open_id=args.owner_open_id,
        bot_app_secret_file=Path(args.bot_app_secret_file).expanduser()
        if args.bot_app_secret_file else None,
        tailnet_tag=args.tailnet_tag, enroll_url=args.enroll_url,
        signature=args.signature, linux_user=args.linux_user, distro=args.distro,
        with_dsh_consumer=not args.without_dsh_consumer)
    result['note'] = ('把这个 zip 给对方：mac 双击「开始安装.command」，Windows 双击「开始安装.cmd」。'
                      '对方装完记得回来刷新一次 ACL 设备枚举。')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
