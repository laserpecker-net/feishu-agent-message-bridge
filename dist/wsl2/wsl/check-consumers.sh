#!/usr/bin/env bash
# 只读复核：三个单元在跑、两个消费者 live、干活端自检过。
# 与 setup.sh 第 8 步的判据一一对应，可随时重放（不改任何东西）。
#
#   sudo bash check-consumers.sh --user pc
# 退出码：0 = 四条全过；1 = 有不过的（每条都打印"下一步"）。
set -u

USER_NAME="${SUDO_USER:-$(id -un)}"
[ "$(id -u)" -eq 0 ] || { printf '需要 root：sudo bash %s --user %s\n' "$0" "$USER_NAME" >&2; exit 3; }
while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,8p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
HOME_BRIDGE="$HOME_DIR/.feishu-personal-agent"
BRIDGE_BIN="$HOME_BRIDGE/bin/feishu-bridge"
SYSTEMCTL="$(command -v systemctl || echo /bin/systemctl)"
fails=0
ok()   { printf '  PASS  %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n        下一步：%s\n' "$1" "$2"; fails=$((fails + 1)); }

printf '复核对象：user=%s home=%s\n' "$USER_NAME" "$HOME_BRIDGE"

# 单元可能在**系统级**也可能在**用户级**：bridge 是本安装装的用户级单元，
# 消费者是系统级（历史原因）。两个作用域都认，否则会出现"桥明明在跑、判据说没跑"的假失败。
unit_active() {
  local unit="$1"
  if "$SYSTEMCTL" is-active "$unit" >/dev/null 2>&1; then return 0; fi
  sudo -u "$USER_NAME" -H env XDG_RUNTIME_DIR="/run/user/$(id -u "$USER_NAME")" \
    systemctl --user is-active "$unit" >/dev/null 2>&1
}

for unit in io.feishu-agent.bridge io.feishu-agent.dsh-consumer io.feishu-agent.dsh-worker; do
  if unit_active "$unit"; then
    ok "单元 $unit active"
  else
    bad "单元 $unit 不是 active" "sudo systemctl status $unit --no-pager -l；sudo journalctl -u $unit -n 50（用户级单元用 systemctl --user status $unit）"
  fi
done

rows="$(sudo -u "$USER_NAME" -H env "HOME=$HOME_DIR" "$BRIDGE_BIN" consumer status 2>/dev/null || true)"
for name in dsh-main dsh-worker; do
  if printf '%s' "$rows" | python3 -c '
import json, sys
name = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if any(r.get("consumer") == name and r.get("live") is True
                          for r in data.get("consumers") or []) else 1)
' "$name"; then
    ok "消费者 $name live"
  else
    bad "消费者 $name 没登记或 live != true" "sudo systemctl status io.feishu-agent.${name/dsh-main/dsh-consumer} --no-pager；看 journalctl"
  fi
done

if sudo -u "$USER_NAME" -H env "HOME=$HOME_DIR" "PATH=/usr/local/bin:/usr/bin:/bin:/mnt/c/WINDOWS/system32:/mnt/c/WINDOWS" \
     python3 "$HOME_BRIDGE/current/dsh-worker.py" --home "$HOME_BRIDGE" --check >/tmp/worker-check.$$ 2>&1; then
  ok "干活端自检（dsh-worker --check）"
else
  bad "干活端自检没过" "python3 $HOME_BRIDGE/current/dsh-worker.py --home $HOME_BRIDGE --check（看第一条 FAIL 行）"
  sed 's/^/        /' /tmp/worker-check.$$ | head -12
fi
rm -f /tmp/worker-check.$$

if [ "$fails" -eq 0 ]; then printf '\n结果：四条全过（一装就能用）。\n'; exit 0; fi
printf '\n结果：%d 条未通过——这不是"差不多能用"。\n' "$fails" >&2
exit 1
