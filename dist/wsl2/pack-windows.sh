#!/usr/bin/env bash
# 打一个「能直接复制给同事」的 Windows 发行包。
#
# 产物结构（解压后）：
#   feishu-bridge-windows-<版本>/
#   ├─ 打开工作台.cmd    # 同事一键入口：只读 check 通过才打开工作台
#   ├─ install.cmd      # 安装/升级（自动提权；IT 或本人按 README 执行）
#   ├─ check.cmd        # 只读体检（运维入口）
#   ├─ prereq.cmd       # 只装前置环境（运维入口；默认不装 OpenSSH）
#   ├─ README.md        # 面向同事的中文安装/升级/排障手册
#   ├─ CHECKSUMS.txt    # 文件校验和
#   └─ repo/            # 仓库快照（含本次 WSL2 全部脚本与补丁）
#
# 用法（在仓库任意位置执行）：
#   bash dist/wsl2/pack-windows.sh                 # 输出到 dist/windows/
#   bash dist/wsl2/pack-windows.sh --out /tmp      # 指定输出目录
#   bash dist/wsl2/pack-windows.sh --version v1.2  # 指定版本标签（默认 UTC 日期）
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT_DIR="$REPO_ROOT/dist/windows"
VERSION="$(date -u +%Y%m%d)"

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT_DIR="${2:?--out 需要目录}"; shift 2 ;;
    --version) VERSION="${2:?--version 需要标签}"; shift 2 ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) printf '未知参数：%s\n' "$1" >&2; exit 2 ;;
  esac
done

NAME="feishu-bridge-windows-$VERSION"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
PKG="$STAGE/$NAME"
mkdir -p "$PKG/repo"

cd "$REPO_ROOT"

# 快照 = 已跟踪文件 + 未忽略的新文件（工作树现状，含未提交的补丁）；跳过 .git/缓存/构建产物
git ls-files -z -co --exclude-standard \
  | while IFS= read -r -d '' f; do
      case "$f" in
        .git/*|*/node_modules/*|*/__pycache__/*|*/.venv/*|*.pyc|dist/windows/*|archive/*|reviews/*|tools/office_service.py|office-url.txt) continue ;;
      esac
      printf '%s\0' "$f"
    done \
  | tar -cf - --null -T - 2>/dev/null | tar -xf - -C "$PKG/repo"

if [ -n "${FPA_OFFICE_URL:-}" ]; then
  python3 -B -c 'import os; from bridge.access import office_origin; print(office_origin(os.environ["FPA_OFFICE_URL"]))' > "$PKG/repo/office-url.txt"
fi

# 必检：发行包少了这些文件就等于装不上
for required in \
  repo/dist/wsl2/install-windows.ps1 \
  repo/dist/wsl2/setup.sh \
  repo/dist/wsl2/wsl/finalize-systemd.sh \
  repo/dist/wsl2/wsl/verify.sh \
  repo/dist/wsl2/wsl/install-dsh-consumer.sh \
  repo/dist/wsl2/wsl/enable-reply.sh \
  repo/dist/wsl2/wsl/upgrade.sh \
  repo/dist/wsl2/wsl/mirror-repo.py \
  repo/dist/wsl2/wsl/feishu-bridge.service.template \
  repo/dist/wsl2/windows/workspace.ps1 \
  repo/dist/wsl2/windows/workspace_entry.py \
  repo/dist/wsl2/windows/workspace.cmd \
  repo/dist/wsl2/windows/feishu-holder.ps1 \
  repo/dist/wsl2/windows/feishu-holder-launch.ps1 \
  repo/dist/wsl2/windows/quiet-wsl-flash.ps1 \
  repo/bridge/cli.py \
  repo/bridge/hold.py \
  repo/install.py \
  repo/tools/bridge-remote.sh \
  repo/tools/windows/install-openssh.ps1 \
  repo/docs/ops-remote-manage.md \
  repo/docs/windows-prereq-install.md ; do
  [ -f "$PKG/$required" ] || { printf '打包失败：缺 %s\n' "$required" >&2; exit 3; }
done
grep -q '_system_scope_installed' "$PKG/repo/bridge/cli.py" \
  || { printf '打包失败：repo/bridge/cli.py 不含 WSL 系统作用域补丁\n' >&2; exit 3; }
grep -q 'from . import hold' "$PKG/repo/bridge/cli.py" \
  || { printf '打包失败：repo/bridge/cli.py 没有引用 bridge/hold.py（挂起开关）\n' >&2; exit 3; }
# B 阶段必须走镜像（只加不删会把上游删掉的文件留在目标树里，release id 也会两端不一致）
grep -q 'mirror-repo.py' "$PKG/repo/dist/wsl2/install-windows.ps1" \
  || { printf '打包失败：install-windows.ps1 的 B 阶段没有走 mirror-repo.py\n' >&2; exit 3; }
# worker 名单只能有一个答案（bridge/service.py:WORKER_NAMES）；verify.sh 自己抄一份，
# worker 一增减就会出现"旧包验新代码"假红。
grep -q 'WORKER_NAMES' "$PKG/repo/dist/wsl2/wsl/verify.sh" \
  || { printf '打包失败：verify.sh 没有从 bridge/service.py 读 worker 名单（WORKER_NAMES）\n' >&2; exit 3; }
grep -q "('collector', 'details', 'sender', 'knowledge')" "$PKG/repo/dist/wsl2/wsl/verify.sh" \
  && { printf '打包失败：verify.sh 又写死了 worker 名单\n' >&2; exit 3; }
grep -q 'reviews' "$PKG/repo/reviews" 2>/dev/null && { printf '打包失败：reviews/ 不该进发行包\n' >&2; exit 3; }
# 凭据/公司通道是本人私有文件，只在本机固定路径，不允许跟着发行包走。
# 只认普通文件（目录同名不是凭据）；通道文件有前导点，两种写法都要挡住。
if find "$PKG/repo" -type f \( -name 'feishu-personal-agent-channel.json' -o -name '.feishu-personal-agent-channel.json' -o -name '.credentials.yaml' -o -name '.env' \) -print -quit | grep -q .; then
  printf '打包失败：发行包不能包含本机凭据或公司通道文件\n' >&2
  exit 3
fi

# 非 ASCII 的 .ps1 必须带 UTF-8 BOM：Windows PowerShell 5.1 对无 BOM 文件按 ANSI(CP936) 解码，
# 中文注释会把引号吞掉 → 整脚本 ParserError（2026-11-05 真机：升级在解析阶段就失败，机器上什么都没装）。
if ! python3 - "$PKG" <<'PY'
import sys
from pathlib import Path
root = Path(sys.argv[1])
bad = []
for path in sorted(root.rglob('*.ps1')):
    data = path.read_bytes()
    if data[:3] == b'\xef\xbb\xbf':
        continue
    if any(byte > 0x7f for byte in data):
        bad.append(str(path.relative_to(root)))
if bad:
    print('打包失败：含非 ASCII 的 .ps1 缺少 UTF-8 BOM -> %s' % ', '.join(bad), file=sys.stderr)
    raise SystemExit(1)
PY
then exit 3; fi

# 包根 README 与仓库里的相对链接不同：zip 根没有 dist/，`..` 会指到解压目录之外。
# 这里把链接改写成包内真实路径，同时把决策文档复制到包根，避免「点开是死链」。
# 链接重写顺序很重要：先吃掉 `../../`，再 `../`，否则会拼出 `repo/../docs/...` 这种死链。
sed -e 's#](\../../#](repo/#g' \
    -e 's#](\../#](repo/#g' \
    -e 's#](docs/#](repo/docs/#g' \
    "$REPO_ROOT/dist/wsl2/README.md" > "$PKG/README.md"
# 兜底断言：包根 README 里不允许残留包外链接
if python3 - "$PKG" <<'PY'
import os, re, sys
root = sys.argv[1]
text = open(os.path.join(root, 'README.md'), encoding='utf-8').read()
bad = []
for m in re.finditer(r'\]\(([^)]+)\)', text):
    target = m.group(1).split('#')[0]
    if not target or target.startswith('http'):
        continue
    if not os.path.exists(os.path.join(root, target)):
        bad.append(target)
if bad:
    print('打包失败：README 链接指到包外 -> ' + ', '.join(bad), file=sys.stderr)
    raise SystemExit(1)
PY
then :; else exit 3; fi
cp -f "$REPO_ROOT/WINDOWS-DECISION.md" "$PKG/WINDOWS-DECISION.md" 2>/dev/null || true

# 版本标识：同事报障时，「装的哪一版」必须是可回答的问题
{
  printf 'package=%s\n' "$NAME"
  printf 'built_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf 'repo_head=%s\n' "$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
  printf 'repo_branch=%s\n' "$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
  printf 'worktree=%s\n' "$(if [ -n "$(git status --porcelain 2>/dev/null)" ]; then echo dirty; else echo clean; fi)"
  printf 'cli_patch_systemd_scope=%s\n' "$(grep -c '_system_scope_installed' "$PKG/repo/bridge/cli.py")"
} > "$PKG/VERSION.txt"

cp "$PKG/repo/dist/wsl2/windows/workspace.cmd" "$PKG/workspace.cmd"
cat > "$PKG/install.cmd" <<'CMD'
@echo off
rem feishu-bridge Windows 安装：一条命令。会自己请求管理员权限。
setlocal
chcp 65001 >NUL
set "PS=powershell.exe -NoProfile -ExecutionPolicy Bypass"
%PS% -File "%~dp0repo\dist\wsl2\install-windows.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (echo 安装完成，退出码 0：详情见桌面报告。) else (echo 安装未完成，退出码 %RC%，向上翻看最后一段 [fail]。)
pause
exit /b %RC%
CMD

cat > "$PKG/check.cmd" <<'CMD'
@echo off
rem 只读体检：不改任何东西，不需要管理员。运维入口。
setlocal
chcp 65001 >NUL
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0repo\dist\wsl2\install-windows.ps1" -Mode Check %*
set "RC=%ERRORLEVEL%"
echo.
if defined FEISHU_NO_PAUSE goto :eof
pause
exit /b %RC%
CMD

cat > "$PKG/打开工作台.cmd" <<'CMD'
@echo off
rem 同事一键入口：先只读判安装（-Mode Check），通过才打开工作台；不改设置、不提权。
rem 新机尚未启用工作台不阻挡启动：workspace.ps1 会在窗口里询问并完成启用。
setlocal
chcp 65001 >NUL
set "PS=powershell.exe -NoProfile -ExecutionPolicy Bypass"
%PS% -File "%~dp0repo\dist\wsl2\install-windows.ps1" -Mode Check %*
if errorlevel 1 goto :notready
%PS% -File "%~dp0repo\dist\wsl2\windows\workspace.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [提示] 工作台没有打开。请在本机运行 check.cmd 查看第一条 [fail]，按提示联系公司 IT 在本机处理；
  echo 不要上传含个人消息或安装报告的文件。
  pause
)
exit /b %RC%

:notready
echo.
echo 这台电脑还没有装好可用的飞书助理，或当前不可用。
echo 请联系公司 IT 处理；不要自己安装远程运维软件，也不要复制同事的配置或密钥。
echo 如需查看详细原因，可运行同目录的 check.cmd；安装/升级由 IT 按 README 执行。
pause
exit /b 7
CMD

cat > "$PKG/prereq.cmd" <<'CMD'
@echo off
rem 只装前置资源和环境（WSL2/Ubuntu/systemd/apt 依赖/Node/lark-cli），不装 bridge；默认不装 OpenSSH。
rem 会自己请求管理员权限；可以反复运行（已完成的只校验）。
setlocal
chcp 65001 >NUL
set "PS=powershell.exe -NoProfile -ExecutionPolicy Bypass"
%PS% -File "%~dp0repo\dist\wsl2\install-windows.ps1" -Mode Prereq %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (echo 前置资源就绪，退出码 0：下一步按 README 装 bridge。详情见桌面报告。) else (echo 前置资源未装完，退出码 %RC%，向上翻看最后一段 [fail]。)
pause
exit /b %RC%
CMD

# .cmd 必须是 CRLF：cmd.exe 对纯 LF 的批处理在旧系统上会漏掉最后一行/标签解析异常。
for cmd_file in "$PKG/install.cmd" "$PKG/check.cmd" "$PKG/打开工作台.cmd" "$PKG/prereq.cmd"; do
  python3 - "$cmd_file" <<'PY'
import sys
path = sys.argv[1]
data = open(path, 'rb').read().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
open(path, 'wb').write(data)
PY
done

# 校验和（zip 之外的独立文件，便于复制后先校验）
( cd "$PKG" && find . -type f ! -name CHECKSUMS.txt -print0 | sort -z | xargs -0 shasum -a 256 > CHECKSUMS.txt )

mkdir -p "$OUT_DIR"
ZIP="$OUT_DIR/$NAME.zip"
rm -f "$ZIP"
# 用 make-zip.py 而不是 `zip -qr`：Info-ZIP 不给非 ASCII 文件名置 UTF-8 标志位，
# Windows 侧解压会报 Invalid empty pathname（2026-11-04 真机连跑三次都没装上的根因）。
python3 "$REPO_ROOT/dist/wsl2/make-zip.py" --stage "$STAGE" --name "$NAME" --out "$ZIP" >/dev/null \
  || { printf '打包失败：%s\n' "$ZIP" >&2; exit 1; }

printf '发行包：%s\n' "$ZIP"
printf '体积：  %s\n' "$(du -h "$ZIP" | cut -f1)"
printf '文件数：%s\n' "$(find "$PKG" -type f | wc -l | tr -d ' ')"
printf '校验和：%s\n' "$(shasum -a 256 "$ZIP" | cut -d' ' -f1)"
printf '\n同事侧：解压 → 双击「打开工作台.cmd」（只读体检通过才打开）→ 未装好时按提示联系 IT。\n'
printf '首次由 IT 执行 prereq.cmd / install.cmd（均需管理员），按窗口提示完成建用户与本人飞书登录。\n'
