#!/usr/bin/env bash
# 装"干活端"（dsh-worker）成 systemd 系统级单元，并**启动 + 等它真的登记**。
#
# 为什么必须有这一步：2026-11-20 真机验收时，Windows 开发机上的干活端单元是**手写**的——
# dist 安装器从来没生成过它。手写的东西不算交付；同理，"装了但没启动"也不算。
# 判据只有一条：`feishu-bridge consumer status` 里 dsh-worker 的 live 为 true。
#
# 跑的是 release 里的副本（current/dsh-worker.py），升级后重启本单元即可吃到新代码。
#
# 用法（需要 root / sudo）：
#   sudo bash install-dsh-worker.sh --user pc                 # 装 + 启动 + 等登记
#   sudo bash install-dsh-worker.sh --user pc --check         # 只检查，不改系统
#   sudo bash install-dsh-worker.sh --user pc --restart       # 只重启（升级后）
#   sudo bash install-dsh-worker.sh --user pc --consumer w-2  # 自定义消费者名（默认 dsh-worker）
set -u

UNIT_PREFIX="io.feishu-agent"
CONSUMER="dsh-worker"
CHECK_ONLY=0
RESTART_ONLY=0
USER_NAME="${SUDO_USER:-$(id -un)}"
WAIT_SECONDS=45

while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME="${2:-}"; shift 2 ;;
    --consumer) CONSUMER="${2:-}"; shift 2 ;;
    --check) CHECK_ONLY=1; shift ;;
    --restart) RESTART_ONLY=1; shift ;;
    -h|--help) sed -n '2,18p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

emit() { printf 'DSH_WORKER %s=%s\n' "$1" "$2"; }
fail() { printf 'DSH_WORKER_FAIL: %s\n' "$*" >&2; exit 3; }

[ "$(id -u)" -eq 0 ] || fail "需要 root：sudo bash $0 --user $USER_NAME"
HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -n "$HOME_DIR" ] || fail "找不到用户 $USER_NAME"
HOME_BRIDGE="$HOME_DIR/.feishu-personal-agent"
ENTRY="$HOME_BRIDGE/current/dsh-worker.py"
BRIDGE_BIN="$HOME_BRIDGE/bin/feishu-bridge"
CONFIG="$HOME_BRIDGE/config.json"
UNIT_NAME="$UNIT_PREFIX.dsh-worker.service"
UNIT_PATH="/etc/systemd/system/$UNIT_NAME"
SYSTEMCTL="$(command -v systemctl || echo /bin/systemctl)"

[ -f "$ENTRY" ] || fail "缺 $ENTRY：先跑 install.py / setup.sh（每个 release 都自带干活端入口）"
[ -x "$BRIDGE_BIN" ] || fail "缺 $BRIDGE_BIN：先跑 install.py / setup.sh"
[ -f "$CONFIG" ] || fail "缺 $CONFIG：桥还没装好"

as_user() { sudo -u "$USER_NAME" -H env "HOME=$HOME_DIR" "PATH=/usr/local/bin:/usr/bin:/bin:/mnt/c/WINDOWS/system32:/mnt/c/WINDOWS" "$@"; }

# ---- 干活目录根：interop（WSL→Windows）必须在 Windows 可见的盘上 ----------
# 没配就给一个默认值并落进 config.json；已配不覆盖（运维可能指到别的盘）。
WORK_ROOT="$(python3 - "$CONFIG" <<'PY'
import json, sys
try:
    cfg = json.load(open(sys.argv[1], encoding='utf-8'))
except Exception:
    raise SystemExit(0)
w = (cfg.get('worker') or {}).get('work_root')
print(w or '')
PY
)"
if [ -z "$WORK_ROOT" ]; then
  LAUNCH="$(python3 - "$CONFIG" <<'PY'
import json, sys
try:
    cfg = json.load(open(sys.argv[1], encoding='utf-8'))
except Exception:
    raise SystemExit(0)
print(((cfg.get('workbench') or {}).get('launch')) or 'direct')
PY
)"
  if [ "$LAUNCH" = "cmd-interop" ]; then
    WINPROFILE="$(cmd.exe /c "echo %USERPROFILE%" 2>/dev/null | tr -d '\r' | tail -1)"
    if [ -n "$WINPROFILE" ] && [ "${WINPROFILE#*:\\}" != "$WINPROFILE" ]; then
      DRIVE="$(printf '%s' "$WINPROFILE" | cut -c1 | tr '[:upper:]' '[:lower:]')"
      REST="$(printf '%s' "$WINPROFILE" | cut -c4- | tr '\\' '/')"
      WORK_ROOT="/mnt/$DRIVE/$REST/feishu-work"
    else
      WORK_ROOT="/mnt/c/Users/$USER_NAME/feishu-work"
    fi
  else
    WORK_ROOT="$HOME_BRIDGE/work"
  fi
  as_user python3 - "$CONFIG" "$WORK_ROOT" <<'PY'
import json, sys
path, root = sys.argv[1], sys.argv[2]
cfg = json.load(open(path, encoding='utf-8'))
cfg.setdefault('worker', {})['work_root'] = root
json.dump(cfg, open(path, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
PY
  emit work_root_default "$WORK_ROOT"
fi
mkdir -p "$WORK_ROOT" 2>/dev/null || true
chown "$USER_NAME:$(id -gn "$USER_NAME")" "$WORK_ROOT" 2>/dev/null || true
emit work_root "$WORK_ROOT"

if [ "$CHECK_ONLY" = "1" ]; then
  [ -f "$UNIT_PATH" ] && emit unit_file installed || emit unit_file missing
  "$SYSTEMCTL" is-enabled "$UNIT_NAME" >/dev/null 2>&1 && emit enabled yes || emit enabled no
  "$SYSTEMCTL" is-active "$UNIT_NAME" >/dev/null 2>&1 && emit active yes || emit active no
  as_user python3 "$ENTRY" --home "$HOME_BRIDGE" --check >/dev/null 2>&1 && emit self_check ok || emit self_check fail
  emit RESULT ok
  exit 0
fi

if [ "$RESTART_ONLY" = "1" ]; then
  "$SYSTEMCTL" restart "$UNIT_NAME" || fail "重启 $UNIT_NAME 失败"
  sleep 2
  emit RESULT restarted
  exit 0
fi

# ---- 先自检再启动：起不来就别留一个 Restart=always 的死亡循环 ------------------
if ! out="$(as_user python3 "$ENTRY" --home "$HOME_BRIDGE" --check 2>&1)"; then
  printf '%s\n' "$out" | sed 's/^/  /' >&2
  fail "干活端自检没过，未安装单元。按上面第一条 FAIL 行修（多半是 workbench.cli / home / work_root），
       常见修法：把 config.json 的 worker.work_root 指到 /mnt/<盘符>/...（Windows 可见），
       或确认 workbench.launch/cli 与桌面版一致。改完重跑本脚本。"
fi
emit self_check ok

TMP_UNIT="$(mktemp)"
cat > "$TMP_UNIT" <<EOF
# 由 dist/wsl2/wsl/install-dsh-worker.sh 生成；改配置请改脚本后重跑，不要手改本文件。
# ExecStart 走 current/：与回话端一致，release 是唯一可运行副本；换 release 后 restart 本单元。
[Unit]
Description=Feishu bridge worker ($CONSUMER) — claims work events, runs dsh via cmd.exe
After=network-online.target $UNIT_PREFIX.bridge.service
Wants=$UNIT_PREFIX.bridge.service

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$HOME_DIR
# cmd.exe 与它调起的 Windows 工具要在 PATH 里；/usr/local/bin 留给 direct 形态的 dsh。
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/mnt/c/WINDOWS/system32:/mnt/c/WINDOWS:/mnt/c/WINDOWS/System32/Wbem:/mnt/c/WINDOWS/System32/WindowsPowerShell/v1.0
Environment=HOME=$HOME_DIR
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 $ENTRY --consumer $CONSUMER --home $HOME_BRIDGE
Restart=on-failure
RestartSec=15
KillMode=control-group
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF
install -m 0644 -o root -g root "$TMP_UNIT" "$UNIT_PATH" || { rm -f "$TMP_UNIT"; fail "写 $UNIT_PATH 失败"; }
rm -f "$TMP_UNIT"
emit unit_file installed

# 用户级同名单元如果存在就停掉：两个干活端抢同一批 work 事件会互相干扰。
if sudo -u "$USER_NAME" XDG_RUNTIME_DIR="/run/user/$(id -u "$USER_NAME")" \
     systemctl --user disable --now "$UNIT_NAME" >/dev/null 2>&1; then
  emit user_unit disabled
fi

"$SYSTEMCTL" daemon-reload || fail 'daemon-reload 失败'
"$SYSTEMCTL" enable "$UNIT_NAME" >/dev/null || fail "enable $UNIT_NAME 失败"
emit enabled yes
"$SYSTEMCTL" restart "$UNIT_NAME" || fail "启动 $UNIT_NAME 失败（journalctl -u $UNIT_NAME -n 50）"
emit started yes

# ---- 等它真的登记：判据是 live=true，不是"单元 active" -------------------------
live=0
for _ in $(seq 1 "$WAIT_SECONDS"); do
  sleep 1
  if as_user "$BRIDGE_BIN" consumer status 2>/dev/null | python3 -c '
import json, sys
name = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
for row in data.get("consumers") or []:
    if row.get("consumer") == name and row.get("live") is True:
        raise SystemExit(0)
raise SystemExit(1)
' "$CONSUMER"; then
    live=1
    break
  fi
done
if [ "$live" != "1" ]; then
  "$SYSTEMCTL" status "$UNIT_NAME" --no-pager -l 2>&1 | tail -20 >&2 || true
  fail "干活端单元是 active，但 ${WAIT_SECONDS}s 内没看到 $CONSUMER 登记（consumer status 里 live != true）。
       下一步：sudo journalctl -u $UNIT_NAME -n 50 --no-pager（多半是 workbench 自检在运行时又失败了）"
fi
emit live yes
emit RESULT installed
