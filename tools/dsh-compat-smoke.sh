#!/usr/bin/env bash
# DSH 升级前的兼容冒烟：在一个**隔离的** prefix + DSH_HOME + 端口里装上目标版本，
# 把本仓库的面板插件 link 进去、起一次 web，确认"面板还能加载"。
#
# 用法：
#   tools/dsh-compat-smoke.sh 0.2.2-rc.5            # 装到 /tmp/dsh-smoke 并测
#   tools/dsh-compat-smoke.sh 0.2.2-rc.5 8899       # 指定端口
#   KEEP=1 tools/dsh-compat-smoke.sh 0.2.2-rc.5     # 测完保留安装（下次快）
#
# 判据（任一不满足就退出非 0）：
#   1. 目标版本能装、能 `dsh --version`；
#   2. 面板 Host 半在目标版本里加载成功（日志出现 `[feishu-bridge] host half ready`）；
#   3. 目标版本的文档里仍有我们依赖的注入服务名（缺了就是破坏性变更，要改 compat.js）。
#
# 全程不碰正在跑的宿主：独立 DSH_HOME、独立端口、`env -i` 干净环境。
set -euo pipefail

VERSION="${1:?用法: tools/dsh-compat-smoke.sh <dsh版本> [端口]}"
PORT="${2:-8899}"
PREFIX="${DSH_SMOKE_PREFIX:-/tmp/dsh-smoke-$VERSION}"
HOME_DIR="/tmp/dsh-smoke-home-$VERSION"
PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)/dsh-plugin"
# `env -i` 会把 node 从 PATH 里去掉，但 dsh 的 bin 是 `#!/usr/bin/env node`。
NODE_BIN="$(command -v node || true)"
[ -n "$NODE_BIN" ] || { echo "FAIL: 找不到 node" >&2; exit 1; }
PNPM_BIN="$(command -v pnpm || true)"
[ -n "$PNPM_BIN" ] || { echo "FAIL: 找不到 pnpm（dsh plugin 需要它）" >&2; exit 1; }
CLEAN_PATH="/usr/bin:/bin:/usr/sbin:/sbin:$(dirname "$NODE_BIN"):$(dirname "$PNPM_BIN")"

fail() { echo "FAIL: $*" >&2; exit 1; }

echo "== 1) 安装 dsh@$VERSION 到 $PREFIX =="
if [ ! -x "$PREFIX/node_modules/.bin/dsh" ]; then
  rm -rf "$PREFIX" && mkdir -p "$PREFIX"
  ( cd "$PREFIX" && npm init -y >/dev/null 2>&1 && npm i "@deepseek-ai/dsh@$VERSION" >/tmp/dsh-smoke-install.log 2>&1 ) \
    || { tail -5 /tmp/dsh-smoke-install.log >&2; fail "安装失败"; }
fi
DSH_BIN="$PREFIX/node_modules/.bin/dsh"
GOT="$("$DSH_BIN" --version 2>/dev/null | head -1)"
[ "$GOT" = "$VERSION" ] || fail "版本对不上：装的是 $GOT，要 $VERSION"
echo "   ok dsh $GOT"

echo "== 2) 隔离 home 里 link 面板插件 =="
rm -rf "$HOME_DIR" && mkdir -p "$HOME_DIR"
env -i HOME="$HOME" PATH="$CLEAN_PATH" DSH_HOME="$HOME_DIR" \
  "$DSH_BIN" plugin --profile web add "$PLUGIN_DIR" >/tmp/dsh-smoke-plugin.log 2>&1 \
  || { tail -10 /tmp/dsh-smoke-plugin.log >&2; fail "插件装不进目标版本"; }
echo "   ok 插件已 link"

# 端口被占就往后找一个空的（冒烟不该因为端口冲突失败）。
while lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; do
  PORT=$((PORT + 1))
  [ "$PORT" -lt 9000 ] || { echo "FAIL: 8890-8999 都被占用" >&2; exit 1; }
done

echo "== 3) 起一次 web（端口 $PORT，不打开浏览器）=="
LOG="/tmp/dsh-smoke-web-$VERSION.log"
: > "$LOG"
env -i HOME="$HOME" PATH="$CLEAN_PATH" DSH_HOME="$HOME_DIR" \
  "$DSH_BIN" web --port "$PORT" --no-open > "$LOG" 2>&1 &
WEB_PID=$!
cleanup() { kill "$WEB_PID" 2>/dev/null || true; wait "$WEB_PID" 2>/dev/null || true; }
trap cleanup EXIT

for _ in $(seq 1 40); do
  grep -q "host half ready" "$LOG" && break
  grep -qiE "error|failed" "$LOG" && { tail -20 "$LOG" >&2; fail "启动日志里出现 error"; }
  sleep 1
done
grep -q "host half ready" "$LOG" || { tail -20 "$LOG" >&2; fail "面板 Host 半没有加载（40s 超时）"; }
echo "   ok 面板已加载：$(grep 'host half ready' "$LOG" | tail -1)"

echo "== 3.5) 功能探针：面板能不能把工作区登记进去（title 必须是字符串）=="
WS_JSON="$HOME_DIR/storages/workspace.json"
PROBE_OK=0
for _ in $(seq 1 20); do
  if [ -f "$WS_JSON" ] && grep -q 'feishu-bridge-worker' "$WS_JSON"; then
    if python3 - "$WS_JSON" <<'PROBE'
import json, sys
data = json.load(open(sys.argv[1]))
workspaces = (data.get('tables') or {}).get('workspaces') or {}
for record in workspaces.values():
    if str(record.get('path', '')).endswith('feishu-bridge-worker'):
        ok = isinstance(record.get('title'), str) and record.get('title') != ''
        print('   workspace title:', repr(record.get('title')), 'ok' if ok else 'BAD')
        sys.exit(0 if ok else 1)
sys.exit(1)
PROBE
    then PROBE_OK=1; break; fi
  fi
  sleep 1
done
[ "$PROBE_OK" -eq 1 ] || { echo "   FAIL: 隔离实例没有登记出形状正确的工作区（title 不是字符串）" >&2; tail -5 "$LOG" >&2; exit 1; }

echo "== 4) 我们依赖的注入服务名在目标版本里还在吗 =="
DOCS="$PREFIX/node_modules/@deepseek-ai/dsh/docs"
MISSING=0
for svc in webServer connection workspaceRegistry sessionController workingDirectory; do
  if grep -rq "\`$svc\`" "$DOCS/config-catalog.md" 2>/dev/null; then
    echo "   ok $svc"
  else
    echo "   MISSING $svc" >&2
    MISSING=1
  fi
done
[ "$MISSING" -eq 0 ] || fail "有注入服务名不见了：要改 dsh-plugin/compat.js 并更新 README 的适配说明"

if [ "${KEEP:-0}" = "1" ]; then
  echo "== 保留安装（KEEP=1）：$PREFIX / $HOME_DIR =="
else
  rm -rf "$PREFIX" "$HOME_DIR"
fi
echo "PASS: dsh@$VERSION 上面板能加载、依赖面完整"
