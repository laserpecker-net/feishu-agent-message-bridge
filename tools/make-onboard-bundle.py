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

MAC_ENTRY = r'''#!/bin/bash
# 双击运行：装好桥 + 入网 + 登记。只需要输一次系统密码（供安装器内部 sudo 用）。
set -uo pipefail
cd "$(dirname "$0")" || exit 1
LOG="$HOME/feishu-onboard-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1
echo "日志：$LOG"

if [ "${ONBOARD_DRY_RUN:-0}" = "1" ]; then
  echo "[dry-run] 参数检查模式，不会真的安装"
fi

chmod 600 authkey enroll.token bot-app-secret 2>/dev/null || true

PY="${ONBOARD_PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "需要 python3（macOS 命令行工具）。正在尝试打开安装引导…"
  xcode-select --install 2>/dev/null || true
  echo "装好命令行工具后，再双击本文件一次。"
  read -r -p "按回车关闭…" _
  exit 1
fi

ARGS_JSON=$("$PY" - <<'PYEOF'
import json, pathlib
cfg = json.loads(pathlib.Path("onboard.json").read_text())
print(json.dumps(cfg, ensure_ascii=False))
PYEOF
)

# 用 python 解析参数并拼命令（避免在这里再写一遍 JSON 解析）
CMD=$("$PY" - <<'PYEOF'
import json, pathlib
cfg = json.loads(pathlib.Path("onboard.json").read_text())
args = ["--tailnet-join", "--tailnet-authkey-file", "authkey",
        "--tailnet-ks-host", cfg["ks_host"], "--tailnet-label", cfg["label"],
        "--enroll", "--enroll-token-file", "enroll.token",
        "--enroll-url", cfg.get("enroll_url") or "http://%s:8478" % cfg["ks_host"]]
if cfg.get("tailnet_tag"):
    args += ["--tailnet-tag", cfg["tailnet_tag"]]
if cfg.get("identity_mode"):
    args += ["--identity-mode", cfg["identity_mode"]]
for key, flag in (("owner_open_id", "--owner-open-id"), ("bot_app_id", "--bot-app-id"),
                  ("bot_open_id", "--bot-open-id")):
    if cfg.get(key):
        args += [flag, cfg[key]]
if pathlib.Path("bot-app-secret").exists():
    args += ["--bot-app-secret-file", "bot-app-secret"]
if cfg.get("signature"):
    args += ["--signature", cfg["signature"]]
print(" ".join(args))
PYEOF
)

echo "将执行：python3 install.py $CMD"
if [ "${ONBOARD_DRY_RUN:-0}" = "1" ]; then
  echo "[dry-run] 到此为止，没有安装"
  exit 0
fi

# 预授权 sudo（会弹系统密码框），然后**用本人身份**跑安装器
sudo -v || { echo "没拿到管理员授权，安装中止。"; read -r -p "按回车关闭…" _; exit 1; }
set -- $CMD
"$PY" install.py "$@"
rc=$?
if [ $rc -ne 0 ]; then
  echo "安装失败（退出码 $rc），把上面的日志发给我。"
else
  echo "装好了。第一次用：在飞书里 @ 机器人 发一句话试试；发「帮助」看命令。"
fi
read -r -p "按回车关闭…" _
exit $rc
'''

WIN_ENTRY = r'''@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-install.ps1"
if errorlevel 1 pause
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

README = '''这是一台机器的"一键安装包"。

macOS：双击「开始安装.command」，输入一次开机密码，等它跑完。
  · 如果 mac 提示"无法打开/来自身份不明的开发者"：右键点它 → 打开 → 再点"打开"。
  · 如果双击完全没反应：在"访达"里右键 → 显示简介 → 打开方式选"终端"，或者先解压时用
    "归档实用工具"（不要用第三方解压工具，它会丢权限）。
Windows：双击「开始安装.cmd」，在 UAC 弹窗点「是」，等它跑完。

不需要你打开终端、不需要敲命令。跑完后在飞书里 @ 机器人发一句话试试；
发「帮助」能看它支持哪些命令。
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
                 distro='Ubuntu-24.04'):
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
              'enroll_url': enroll_url or ('http://%s:8478' % ks_host),
              'tailnet_tag': tailnet_tag, 'identity_mode': identity_mode,
              'bot_app_id': bot_app_id, 'bot_open_id': bot_open_id,
              'owner_open_id': owner_open_id, 'signature': signature,
              'linux_user': linux_user, 'distro': distro}
    (bundle_dir / 'onboard.json').write_text(json.dumps(config, ensure_ascii=False, indent=2),
                                             encoding='utf-8')
    entry = bundle_dir / '开始安装.command'
    entry.write_text(MAC_ENTRY, encoding='utf-8')
    os.chmod(entry, 0o755)
    (bundle_dir / '开始安装.cmd').write_text(WIN_ENTRY.replace('\n', '\r\n'), encoding='utf-8')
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
        signature=args.signature, linux_user=args.linux_user, distro=args.distro)
    result['note'] = ('把这个 zip 给对方：mac 双击「开始安装.command」，Windows 双击「开始安装.cmd」。'
                      '对方装完记得回来刷新一次 ACL 设备枚举。')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
