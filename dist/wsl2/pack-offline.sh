#!/usr/bin/env bash
# 打「离线优先」的 Windows 前置环境安装包（NAS 交付物）。
#
# 与 dist/wsl2/pack-windows.sh 的关系：**不重复实现打包**。本脚本先调它产出一份
# 普通发行包（repo 快照 + install/check/prereq.cmd + 校验和），解包后再叠加：
#   1) 三步离线脚本：00-自检 / 01-装前置环境 / 02-验收（来自 dist/wsl2/offline/）
#   2) payload/：离线依赖（本脚本**只核对**，不下载；采集见 reviews/win-prereq-offline-DESIGN.md）
#   3) 同事看的 README.md（来自 dist/wsl2/offline/README.md）
#   4) MANIFEST.sha256（全包校验和）与 payload/SHA256SUMS（载荷子集，装前自检用）
#
# 用法（在仓库根或任意位置）：
#   bash dist/wsl2/pack-offline.sh \
#     --payload /Volumes/<卷名>/feishu-bridge-win-prereq-<日期>/payload \
#     --out     /Volumes/<卷名>/feishu-bridge-win-prereq-<日期>
#
#   bash dist/wsl2/pack-offline.sh --payload DIR --out DIR --zip     # 额外产出一个可整体复制的 zip
#   bash dist/wsl2/pack-offline.sh --payload DIR --out DIR --dry-run # 只校验 payload，不写目标目录
#
# 退出码：0 成功；2 参数错误；3 打包/校验失败（会指出缺哪个文件）。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PAYLOAD_DIR=""
OUT_DIR=""
VERSION="$(date -u +%Y%m%d)"
MAKE_ZIP=0
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --payload) PAYLOAD_DIR="${2:?--payload 需要目录}"; shift 2 ;;
    --out) OUT_DIR="${2:?--out 需要目录}"; shift 2 ;;
    --version) VERSION="${2:?--version 需要标签}"; shift 2 ;;
    --zip) MAKE_ZIP=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) printf '未知参数：%s\n' "$1" >&2; exit 2 ;;
  esac
done

[ -n "$PAYLOAD_DIR" ] || { printf '缺少 --payload <目录>\n' >&2; exit 2; }
[ -n "$OUT_DIR" ] || { printf '缺少 --out <目录>\n' >&2; exit 2; }
[ -d "$PAYLOAD_DIR" ] || { printf '载荷目录不存在：%s\n' "$PAYLOAD_DIR" >&2; exit 3; }

say()  { printf '\n=== %s ===\n' "$*"; }
die()  { printf '失败：%s\n' "$*" >&2; exit 3; }

# ---------------------------------------------------------------- 1. 载荷齐不齐（先验，别白打）
say '1. 核对载荷'

# 这些文件名是 dist/wsl2/offline/scripts/preflight.ps1 硬依赖的：改名就等于包里自检失败。
EXPECTED=(
  "ubuntu/noble-wsl-amd64.wsl"
  "node/node-v22.23.4-linux-x64.tar.xz"
  "npm/lark-cli-1.0.98-x64.tar.gz"
  "windows/OpenSSH-Win64-v10.4.0.0.msi"
  "windows/wsl.3.0.3.0.x64.msi"
)
missing=0
for rel in "${EXPECTED[@]}"; do
  if [ -f "$PAYLOAD_DIR/$rel" ]; then
    printf '  [ok]   %-45s %s\n' "$rel" "$(du -h "$PAYLOAD_DIR/$rel" | cut -f1)"
  else
    printf '  [缺]   %s\n' "$rel" >&2
    missing=$((missing + 1))
  fi
done
apt_count=$(find "$PAYLOAD_DIR/apt" -maxdepth 1 -name '*.deb' 2>/dev/null | wc -l | tr -d ' ')
if [ "${apt_count:-0}" -gt 0 ]; then
  printf '  [ok]   apt/*.deb 共 %s 个\n' "$apt_count"
else
  printf '  [缺]   apt/*.deb 一个都没有（sqlite3 依赖闭包）\n' >&2
  missing=$((missing + 1))
fi
[ "$missing" -eq 0 ] || die "载荷缺 ${missing} 项，先补齐再打包（见 reviews/win-prereq-offline-DESIGN.md §2）"

# SHA256SUMS 是「装前自检」的唯一依据：必须与磁盘上的真实文件一致。
SUMS="$PAYLOAD_DIR/SHA256SUMS"
python3 - "$PAYLOAD_DIR" "$SUMS" <<'PY' || exit 3
import hashlib, os, sys

payload, sums = sys.argv[1], sys.argv[2]
expected = {}
if os.path.exists(sums):
    for line in open(sums, encoding='utf-8'):
        line = line.strip()
        if not line:
            continue
        digest, _, rel = line.partition(' ')
        expected[rel.lstrip('*').strip()] = digest.lower()
problems = []
actual = {}
for root, _dirs, files in os.walk(payload):
    for name in files:
        full = os.path.join(root, name)
        rel = os.path.relpath(full, payload).replace(os.sep, '/')
        if rel in ('SHA256SUMS', 'PROVENANCE.md'):
            continue
        h = hashlib.sha256()
        with open(full, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b''):
                h.update(chunk)
        actual[rel] = h.hexdigest()
missing = sorted(set(expected) - set(actual))
extra = sorted(set(actual) - set(expected))
mismatch = [r for r in sorted(set(expected) & set(actual)) if expected[r] != actual[r]]
if missing:
    problems.append('SHA256SUMS 里列了但磁盘上没有：' + ', '.join(missing))
if extra:
    problems.append('磁盘上有但 SHA256SUMS 没列（自检会漏掉它们）：' + ', '.join(extra))
if mismatch:
    problems.append('sha256 不匹配：' + ', '.join(mismatch))
if problems:
    print('\n'.join('  [x] ' + p for p in problems), file=sys.stderr)
    raise SystemExit(3)
print('  [ok]   SHA256SUMS 与磁盘 %d 个文件逐一对齐' % len(actual))
PY

if [ "$DRY_RUN" -eq 1 ]; then
  say 'dry-run：载荷核对通过，未写目标目录'
  exit 0
fi

# ---------------------------------------------------------------- 2. 普通发行包（复用唯一打包实现）
say '2. 生成仓库快照（调用 dist/wsl2/pack-windows.sh）'
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
bash "$REPO_ROOT/dist/wsl2/pack-windows.sh" --out "$STAGE" --version "$VERSION" >/dev/null
ZIP="$(find "$STAGE" -maxdepth 1 -name 'feishu-bridge-windows-*.zip' | head -n 1)"
[ -n "$ZIP" ] || die 'pack-windows.sh 没有产出 zip'
unzip -q "$ZIP" -d "$STAGE/unz"
SNAP="$(find "$STAGE/unz" -maxdepth 1 -mindepth 1 -type d | head -n 1)"
[ -d "$SNAP" ] || die 'zip 里没有发行包目录'

# ---------------------------------------------------------------- 3. 叠加离线脚本与载荷
say "3. 写入目标目录 $OUT_DIR"
mkdir -p "$OUT_DIR"
# 只覆盖本包负责的路径；payload/ 若与 --payload 同一个目录就不动它（避免 800MB 自我复制）。
for entry in "$SNAP"/*; do
  name="$(basename "$entry")"
  if [ "$name" = "payload" ]; then continue; fi
  rm -rf "$OUT_DIR/$name"
  cp -R "$entry" "$OUT_DIR/$name"
done

# 普通发行包根上的三个入口（install/check/prereq.cmd）与 CHECKSUMS.txt 在这里**删掉**：
# 本包的顺序入口是 00/01/02 三个编号文件，两份入口并存只会让人问「我该点哪个」；
# 而 install.cmd 会装 bridge —— 与「只装前置环境」的交付范围不符。需要的入口在 repo\ 里仍有。
rm -f "$OUT_DIR/install.cmd" "$OUT_DIR/check.cmd" "$OUT_DIR/prereq.cmd" "$OUT_DIR/CHECKSUMS.txt"

mkdir -p "$OUT_DIR/scripts"
rm -rf "$OUT_DIR/scripts"; cp -R "$REPO_ROOT/dist/wsl2/offline/scripts" "$OUT_DIR/scripts"
for f in "$REPO_ROOT"/dist/wsl2/offline/*.cmd; do cp -f "$f" "$OUT_DIR/$(basename "$f")"; done
cp -f "$REPO_ROOT/dist/wsl2/offline/README.md" "$OUT_DIR/README.md"

if [ "$(cd "$(dirname "$PAYLOAD_DIR")" && pwd)/$(basename "$PAYLOAD_DIR")" != "$(cd "$OUT_DIR" && pwd)/payload" ]; then
  printf '  复制载荷 %s -> %s/payload（约 800MB，耐心等）…\n' "$PAYLOAD_DIR" "$OUT_DIR"
  rm -rf "$OUT_DIR/payload"
  mkdir -p "$OUT_DIR/payload"
  ( cd "$PAYLOAD_DIR" && tar -cf - . ) | ( cd "$OUT_DIR/payload" && tar -xf - )
else
  printf '  载荷已在目标目录内，跳过复制\n'
fi

# ---------------------------------------------------------------- 4. 编码：.ps1 必须带 BOM，.cmd 必须 ASCII + CRLF
say '4. 规范编码（PowerShell 5.1 + CP936 的历史坑）'
python3 - "$OUT_DIR" <<'PY' || exit 3
import os, sys

root = sys.argv[1]
BOM = b'\xef\xbb\xbf'
problems = []
for base, _dirs, files in os.walk(root):
    for name in files:
        full = os.path.join(base, name)
        rel = os.path.relpath(full, root)
        if name.lower().endswith('.ps1'):
            data = open(full, 'rb').read()
            if not data.startswith(BOM):
                # 仓库里的 .ps1 约定是 UTF-8 with BOM；掉 BOM 会让 PS 5.1 按 GBK 解码成乱码。
                open(full, 'wb').write(BOM + data)
                print('  [fix] 补 BOM：%s' % rel)
        elif name.lower().endswith('.cmd') or name.lower().endswith('.bat'):
            data = open(full, 'rb').read()
            try:
                data.decode('ascii')
            except UnicodeDecodeError:
                problems.append('.cmd 必须是纯 ASCII（cmd.exe 按 OEM 代码页解析）：%s' % rel)
            if b'\r\n' not in data:
                fixed = data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
                open(full, 'wb').write(fixed)
                print('  [fix] 转 CRLF：%s' % rel)
if problems:
    print('\n'.join('  [x] ' + p for p in problems), file=sys.stderr)
    raise SystemExit(3)
print('  [ok]   .ps1 全部带 BOM；.cmd 全部 ASCII + CRLF')
PY

# ---- PowerShell 解析门禁：.ps1 语法错误会直接进包，装的时候才炸（真机踩过一次） ----
if command -v pwsh >/dev/null 2>&1; then
  printf '  用 pwsh 解析检查所有 .ps1 …\n'
  pwsh -NoProfile -Command '
    $bad = 0
    Get-ChildItem -LiteralPath $args[0] -Recurse -Filter *.ps1 -File | ForEach-Object {
      $errs = $null; $tokens = $null
      [void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$tokens, [ref]$errs)
      if ($errs -and $errs.Count -gt 0) { $bad++; Write-Host ("  [x] " + $_.FullName + ": " + $errs[0].Message) }
    }
    if ($bad -gt 0) { exit 3 } else { Write-Host "  [ok]   所有 .ps1 解析通过"; exit 0 }
  ' "$OUT_DIR" || die '包里有 .ps1 语法错误（见上）'
else
  printf '  [skip] 本机没有 pwsh：解析门禁必须在 Windows 侧跑（参照机执行，见 reviews/win-prereq-offline-DESIGN.md §4）\n'
fi

# ---------------------------------------------------------------- 5. 版本与校验和
say '5. 版本标记与校验和'
{
  printf 'package=%s\n' "feishu-bridge-win-prereq-$VERSION"
  printf 'kind=offline-prereq\n'
  printf 'repo_head=%s\n' "$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  printf 'repo_worktree=%s\n' "$(if [ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]; then echo dirty; else echo clean; fi)"
  printf 'built_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf 'payload_ubuntu=noble-wsl-amd64.wsl\n'
  printf 'payload_node=node-v22.23.4-linux-x64\n'
  printf 'payload_lark_cli=1.0.98\n'
  printf 'payload_wsl_msi=3.0.3.0\n'
  printf 'payload_openssh_msi=10.4.0.0\n'
  printf 'stages=00-preflight 01-install-prereq 02-verify\n'
} > "$OUT_DIR/VERSION.txt"

python3 - "$OUT_DIR" <<'PY' || exit 3
import hashlib, os, sys

root = sys.argv[1]
skip = {'MANIFEST.sha256'}
rows = []
for base, dirs, files in os.walk(root):
    dirs.sort()
    for name in sorted(files):
        full = os.path.join(base, name)
        rel = os.path.relpath(full, root).replace(os.sep, '/')
        if rel in skip:
            continue
        h = hashlib.sha256()
        with open(full, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b''):
                h.update(chunk)
        rows.append('%s  %s' % (h.hexdigest(), rel))
open(os.path.join(root, 'MANIFEST.sha256'), 'w', encoding='utf-8', newline='\n').write('\n'.join(rows) + '\n')
print('  [ok]   MANIFEST.sha256：%d 个文件' % len(rows))
PY

# ---------------------------------------------------------------- 6. 汇报
say '6. 成果'
printf '目标目录：%s\n' "$OUT_DIR"
printf '体积：    %s\n' "$(du -sh "$OUT_DIR" | cut -f1)"
printf '文件数：  %s\n' "$(find "$OUT_DIR" -type f | wc -l | tr -d ' ')"
printf '根目录：\n'
( cd "$OUT_DIR" && ls -1 | sed 's/^/  /' )

if [ "$MAKE_ZIP" -eq 1 ]; then
  ZIPNAME="$OUT_DIR.zip"
  say "7. 打 zip：$ZIPNAME"
  rm -f "$ZIPNAME"
  # 同上：非 ASCII 文件名必须带 UTF-8 标志位，否则 Windows 解压端只按 CP936 猜。
  python3 "$REPO_ROOT/dist/wsl2/make-zip.py" --stage "$(dirname "$OUT_DIR")" \
    --name "$(basename "$OUT_DIR")" --out "$ZIPNAME" >/dev/null \
    || die "打 zip 失败：$ZIPNAME"
  printf 'zip：%s（%s）\n' "$ZIPNAME" "$(du -h "$ZIPNAME" | cut -f1)"
  printf 'zip sha256：%s\n' "$(shasum -a 256 "$ZIPNAME" | cut -d' ' -f1)"
fi

cat <<'EOF'

同事侧三步（在**本机磁盘**上，不要在 NAS 共享里双击）：
  1) 右键 00-自检（先跑这个）.cmd        -> 以管理员身份运行，看到 PREFLIGHT ... bad=0
  2) 右键 01-装前置环境（...）.cmd      -> 以管理员身份运行，看到 PREREQ_DONE ... exit=0
  3) 右键 02-验收（...）.cmd            -> 看到 VERIFY ... exit=0
EOF
