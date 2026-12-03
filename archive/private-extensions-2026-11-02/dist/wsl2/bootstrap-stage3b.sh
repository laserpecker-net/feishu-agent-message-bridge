#!/usr/bin/env bash
# 阶段 3b：以 Linux 普通用户安装并启动 feishu-bridge（在 lark-cli 已登录之后执行）。
#   TARGET_OPEN_ID 未显式给出时，从 `lark-cli auth status --json` 的 identity.openId 读取。
# 用法（Windows 侧）：
#   wsl.exe -d Ubuntu -- bash /mnt/c/.../dist/wsl2/bootstrap-stage3b.sh
set -euo pipefail

SRC="${BRIDGE_SOURCE:-$HOME/feishu-personal-agent}"
export LARK_BINARY="${LARK_BINARY:-$(command -v lark-cli || true)}"
export CURSOR_BINARY="${CURSOR_BINARY:-$HOME/.local/bin/cursor-agent}"
BRIDGE="$HOME/.feishu-personal-agent/bin/feishu-bridge"
STEP() { printf '\n=== %s ===\n' "$*"; }
FAIL() { printf 'FAILED: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" != 0 ] || FAIL '不要用 root/sudo 跑 install.py（unit 的 HOME/PATH 会变成 root 的）'

STEP '0. 前置检查'
[ -x "$LARK_BINARY" ] || FAIL "lark-cli 不可执行：${LARK_BINARY:-<empty>}"
[ -e "$CURSOR_BINARY" ] || FAIL "cursor-agent 缺失：$CURSOR_BINARY（install.py 强制要求）"
[ -f "$SRC/install.py" ] || FAIL "源码目录不对：$SRC"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info>=(3,9) else 1)' || FAIL '需要 python3 >= 3.9'
systemctl --user show-environment >/dev/null 2>&1 || FAIL 'systemd --user 不可用（先确认 systemd 与 XDG_RUNTIME_DIR）'
echo "lark-cli=$LARK_BINARY"
echo "cursor-agent=$CURSOR_BINARY"

STEP '1. lark-cli 认证状态'
if [ -z "${TARGET_OPEN_ID:-}" ]; then
  status_json="$(lark-cli auth status --json 2>/dev/null || true)"
  TARGET_OPEN_ID="$(printf '%s' "$status_json" | python3 -c '
import json,sys
raw=sys.stdin.read().strip()
if not raw: print(""); raise SystemExit(0)
try: d=json.loads(raw)
except Exception: print(""); raise SystemExit(0)
ident=d.get("identity") or {}
print(ident.get("openId") or ident.get("open_id") or (d.get("user") or {}).get("openId") or "")
')"
fi
[ -n "${TARGET_OPEN_ID:-}" ] || FAIL '取不到 open_id：先跑 lark-cli auth login，或显式 TARGET_OPEN_ID=ou_xxx 再执行'
echo "TARGET_OPEN_ID=$TARGET_OPEN_ID"
export TARGET_OPEN_ID

STEP '2. install.py（写 release + config + systemd user unit）'
cd "$SRC"
python3 install.py

STEP '3. 启动并验收'
"$BRIDGE" start || true
sleep 3
"$BRIDGE" status || true
"$BRIDGE" doctor || true

STEP '4. 注册 Windows 侧消费者（原生 DSH 会话，走 HTTP 网关）'
"$BRIDGE" events register --consumer win-dsh --kind dsh || true
"$BRIDGE" events claim --consumer win-dsh --limit 5 --lease 900 --kind message || true

STEP '5. 网关 token 与 systemd 单元'
"$BRIDGE" events token
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/feishu-bridge-gateway.service" <<EOF
[Unit]
Description=feishu-bridge HTTP event gateway for Windows consumers
After=com.<owner>.feishu-personal-agent.service

[Service]
Type=simple
ExecStart=$BRIDGE events serve --host 0.0.0.0 --port 8766 --allow-remote
Restart=on-failure
RestartSec=10
WorkingDirectory=$HOME

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now feishu-bridge-gateway.service
sleep 2
systemctl --user status feishu-bridge-gateway.service --no-pager | head -12 || true
curl -s http://127.0.0.1:8766/health || true
printf '\n'
printf 'code(expect 401)=%s\n' "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8766/v1/events/status)"

STEP '6. 结果'
echo 'STAGE3B_OK'
