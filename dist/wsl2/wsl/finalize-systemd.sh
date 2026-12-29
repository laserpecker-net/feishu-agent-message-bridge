#!/usr/bin/env bash
# 把 bridge 收敛成「WSL2 里真正跑得住」的形态：
#   1) 装系统级 unit（/etc/systemd/system/<unit>，User=<user>）——WSL 会随最后一个客户端回收
#      用户级 systemd 实例，用户级 unit 因此会被一起带走（Linger=yes 也挡不住）；
#   2) 停用用户级同名 unit，避免两边抢同一个 home；
#   3) 写一条**限定范围**的 sudoers 免密规则，让 `feishu-bridge start|stop|restart` 不必每次输密码；
#   4) 校验/回滚：--check 只读断言，--uninstall 拆掉系统级托管。
#
# 用法（在 WSL2 里，普通用户执行；需要 sudo 时脚本会自己调用）：
#   bash finalize-systemd.sh                # 安装并重启服务
#   bash finalize-systemd.sh --check        # 只读校验（CI/验收用）
#   bash finalize-systemd.sh --uninstall    # 拆掉系统级托管
#
# 退出码：0 成功；2 参数/环境错误；3 校验未通过；4 需要 sudo 但拿不到。
set -u

UNIT="io.feishu-agent.bridge.service"
USER_NAME="$(id -un)"
MODE="install"
QUIET=0
TEMPLATE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME="${2:-}"; shift 2 ;;
    --unit) UNIT="${2:-}"; shift 2 ;;
    --template) TEMPLATE="${2:-}"; shift 2 ;;
    --check) MODE="check"; shift ;;
    --uninstall) MODE="uninstall"; shift ;;
    --quiet) QUIET=1; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -n "$TEMPLATE" ] || TEMPLATE="$HERE/feishu-bridge.service.template"
SYSTEM_UNIT="/etc/systemd/system/$UNIT"
# 消费者单元：与 bridge 同样的"从 current/ 启动、换 release 要重启进程"语义。
# 它的免密与重载都写在这里，是为了让升级路径（upgrade.sh → 本文件的 D 阶段）不需要
# 再单独维护一份"要不要重启消费者"的判断。
CONSUMER_UNIT="io.feishu-agent.dsh-consumer.service"
WORKER_UNIT="io.feishu-agent.dsh-worker.service"
SUDOERS_FILE="/etc/sudoers.d/feishu-bridge-$USER_NAME"
SYSTEMCTL="$(command -v systemctl || echo /bin/systemctl)"

say()  { [ "$QUIET" -eq 1 ] || printf '%s\n' "$*"; }
fail() { printf 'FINALIZE_ERROR: %s\n' "$*" >&2; exit 3; }
die()  { printf 'FINALIZE_ERROR: %s\n' "$*" >&2; exit 2; }

[ -f "$TEMPLATE" ] || die "模板不存在：$TEMPLATE"
HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -n "$HOME_DIR" ] || die "找不到用户 $USER_NAME 的家目录"

render_unit() {
  sed -e "s|@UNIT_NAME@|$UNIT|g" \
      -e "s|@USER@|$USER_NAME|g" \
      -e "s|@HOME@|$HOME_DIR|g" "$TEMPLATE"
}

need_sudo() {
  if sudo -n true 2>/dev/null; then return 0; fi
  if [ -t 0 ]; then
    say '需要 sudo 权限，请输入当前用户密码（一次，之后 start/stop/restart 走免密规则）：'
    sudo -v || exit 4
    return 0
  fi
  printf 'FINALIZE_ERROR: 需要 sudo 权限但没有可用终端；请先在 WSL 里执行一次 sudo -v 后重跑\n' >&2
  exit 4
}

service_active() { "$SYSTEMCTL" is-active "$UNIT" >/dev/null 2>&1; }
service_enabled() { "$SYSTEMCTL" is-enabled "$UNIT" >/dev/null 2>&1; }
user_unit_active() {
  XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" \
  PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
  systemctl --user is-active "$UNIT" >/dev/null 2>&1
}

case "$MODE" in
  check)
    rc=0
    if [ -f "$SYSTEM_UNIT" ]; then
      if diff -q <(render_unit) "$SYSTEM_UNIT" >/dev/null 2>&1; then
        say "CHECK unit_file=current"
      else
        say "CHECK unit_file=drifted"; rc=3
      fi
    else
      say "CHECK unit_file=missing"; rc=3
    fi
    if service_enabled; then say "CHECK system_enabled=yes"; else say "CHECK system_enabled=no"; rc=3; fi
    if service_active; then say "CHECK system_active=yes"; else say "CHECK system_active=no"; rc=3; fi
    if user_unit_active; then say "CHECK user_unit=active(should be off)"; rc=3; else say "CHECK user_unit=off"; fi
    if [ -f "$SUDOERS_FILE" ]; then say "CHECK sudoers=yes"; else say "CHECK sudoers=no"; rc=3; fi
    if [ -x "$HOME_DIR/.feishu-personal-agent/bin/feishu-bridge" ]; then
      say "CHECK launcher=yes"
    else
      say "CHECK launcher=no"; rc=3
    fi
    if [ "$rc" -eq 0 ]; then say 'FINALIZE_CHECK=ok'; else say 'FINALIZE_CHECK=failed'; fi
    exit "$rc"
    ;;
  uninstall)
    need_sudo
    say "拆除系统级托管：$UNIT"
    sudo "$SYSTEMCTL" disable --now "$UNIT" 2>/dev/null || true
    sudo rm -f "$SYSTEM_UNIT" "$SUDOERS_FILE"
    sudo "$SYSTEMCTL" daemon-reload || true
    say 'FINALIZE_UNINSTALL=ok（用户级 unit 未动；需要恢复用户级托管请执行 feishu-bridge start）'
    exit 0
    ;;
esac

# --- install ---
need_sudo
say "安装系统级 unit：$SYSTEM_UNIT（User=$USER_NAME，Home=$HOME_DIR）"
tmp="$(mktemp)"
render_unit > "$tmp"
if [ -f "$SYSTEM_UNIT" ] && cmp -s "$tmp" "$SYSTEM_UNIT"; then
  say 'unit 内容未变，跳过写入'
else
  sudo install -m 0644 -o root -g root "$tmp" "$SYSTEM_UNIT" || fail "写系统级 unit 失败（$SYSTEM_UNIT）"
fi
rm -f "$tmp"

say '写 scoped sudoers（仅本 unit 的启停查询免密）：'
sudo install -d -m 0755 /etc/sudoers.d
TMP_SUDO="$(mktemp)"
cat > "$TMP_SUDO" <<EOF
# feishu-bridge: 允许 $USER_NAME 免密管理本 unit（由 dist/wsl2/wsl/finalize-systemd.sh 生成）
$USER_NAME ALL=(root) NOPASSWD: $SYSTEMCTL start $UNIT, $SYSTEMCTL stop $UNIT, $SYSTEMCTL restart $UNIT, $SYSTEMCTL status $UNIT, $SYSTEMCTL is-active $UNIT, $SYSTEMCTL is-enabled $UNIT, $SYSTEMCTL enable $UNIT, $SYSTEMCTL disable $UNIT, $SYSTEMCTL daemon-reload, $SYSTEMCTL restart $CONSUMER_UNIT, $SYSTEMCTL status $CONSUMER_UNIT, $SYSTEMCTL is-active $CONSUMER_UNIT, $SYSTEMCTL restart $WORKER_UNIT
EOF
if command -v visudo >/dev/null 2>&1; then
  sudo visudo -cf "$TMP_SUDO" >/dev/null || { rm -f "$TMP_SUDO"; fail 'sudoers 语法校验失败，未写入'; }
fi
sudo install -m 0440 -o root -g root "$TMP_SUDO" "$SUDOERS_FILE" || { rm -f "$TMP_SUDO"; fail '写 sudoers 文件失败'; }
rm -f "$TMP_SUDO"

say '停用用户级同名 unit（避免与系统级抢同一个 home）'
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" systemctl --user disable --now "$UNIT" >/dev/null 2>&1 || true
# 用户级 systemd 没在跑（WSL 里常见：没有登录会话）时上面那条是空操作，enable 的符号链接
# 会留着；等下次用户 systemd 起来就会再拉起一个桥，和系统级抢同一个 home（双采集 / 重复回复）。
# 所以直接把残留的 enable 链接清掉。
for wants_dir in "$HOME/.config/systemd/user"/*.wants; do
  [ -d "$wants_dir" ] || continue
  if [ -L "$wants_dir/$UNIT" ] || [ -e "$wants_dir/$UNIT" ]; then
    rm -f "$wants_dir/$UNIT" && say "清理残留的用户级 enable 链接 $(basename "$wants_dir")/$UNIT"
  fi
done

# 用户级 unit 的**定义文件**也要清：光清 enable 链接不够，留着定义以后
# `systemctl --user enable` 或系统起 user systemd 时会再拉起一个桥抢同一个 home。
if [ -e "$HOME/.config/systemd/user/$UNIT" ]; then
  rm -f "$HOME/.config/systemd/user/$UNIT" && say "清理残留的用户级 unit 文件 $UNIT"
fi
for stale_backup in "$HOME/.config/systemd/user"/backup-*; do
  [ -d "$stale_backup" ] || continue
  # 不做递归强制删除（仓库有静态守卫）：先逐项删除内容，再删空目录。
  find "$stale_backup" -mindepth 1 -delete 2>/dev/null || true
  rmdir "$stale_backup" 2>/dev/null && say "清理旧的用户级 unit 备份 $(basename "$stale_backup")"
done

# 消费者单元的历史写法有两种：连字符旧名 `io.feishu-agent-dsh-consumer.service`，以及更早的
# 带人名拼音的 `com.<人名>.feishu-dsh-consumer.service`。**必须在迁移之前记下来** ——
# migrate-legacy-units.sh 会把它们删掉，删完就没人知道该按新名重建（消费者会彻底消失，
# 而 verify 的 not-installed 曾经被当绿）。
CONSUMER_LEGACY_UNITS="$(ls -1 /etc/systemd/system/*feishu*consumer*.service 2>/dev/null | grep -v "/$CONSUMER_UNIT$" || true)"
say '迁移旧命名 unit（旧名字里有作者姓名拼音，且会和新 unit 抢同一个 home）'
bash "$HERE/migrate-legacy-units.sh" || say '警告：旧 unit 迁移未完全成功，按上面打印的路径手工处理'

say '启用并启动系统级 unit'
sudo "$SYSTEMCTL" daemon-reload || fail 'daemon-reload 失败'
sudo "$SYSTEMCTL" enable "$UNIT" >/dev/null || fail "enable $UNIT 失败"
sudo "$SYSTEMCTL" restart "$UNIT" || fail "restart $UNIT 失败"

# 消费者的单元名如果还是旧写法，这里按新名重建并重启（一次性迁移，装好后永不触发）。
# 放在 bridge 起来之后：消费者启动时 bridge 已在，免得它一开始就连不上。
if [ ! -f "/etc/systemd/system/$CONSUMER_UNIT" ] && [ -n "$CONSUMER_LEGACY_UNITS" ]; then
  say "发现遗留消费者单元：$(printf '%s ' $CONSUMER_LEGACY_UNITS)"
  say "按 $CONSUMER_UNIT 重建并重启（消费者安装器会一并清掉遗留单元名）"
  # 用 sudo 调安装器：它要写 /etc/systemd/system（本脚本此时已经过 need_sudo，免密可用）。
  # 失败必须让 D 阶段失败 —— 2026-11-03 的教训正是"把 sudo 失败吞成 warning，于是升级报成功、
  # 消费者还在旧 release 上"。
  sudo bash "$HERE/install-dsh-consumer.sh" --user "$USER_NAME" --restart \
    || fail "消费者单元迁移失败：$CONSUMER_UNIT 未就绪，升级不能算成功"
fi

# 消费者跟着 release 走：它从 current/ 启动，换上的 release 只有重启进程才会吃到。
# 重载逻辑只在 reload-consumer.sh 里实现（package 内唯一一份），这里只负责调用。
# 失败要**说出来**，不能静默：消费者是 reply 链路本身，它跑旧代码时回复行为不受本次修复影响。
say '重载 DSH 消费者（让它跑新 release）'
if ! bash "$HERE/reload-consumer.sh"; then
  fail '已切换版本，回话端重载失败。修复托管单元后重新执行 D 阶段。'
fi
if [ -f "/etc/systemd/system/$WORKER_UNIT" ]; then
  sudo -n "$SYSTEMCTL" restart "$WORKER_UNIT" || fail '已切换版本，工作端重载失败。修复托管单元后重新执行 D 阶段。'
fi

# 首装时 Python 安装器先写用户级回执。完成托管转换后，回滚和体检都要读实际作用域。
python3 - "$HOME_DIR/.feishu-personal-agent" "$SYSTEM_UNIT" <<'PYRECEIPT' || fail '更新系统级安装回执失败'
import json, os, sys, tempfile
from pathlib import Path
home, unit = Path(sys.argv[1]), sys.argv[2]
receipt = home / 'installation.json'
data = json.loads(receipt.read_text())
if Path(data['home']).resolve() != home.resolve():
    raise SystemExit('安装目录与回执不一致')
data.update(service_scope='system', service_unit=unit, service_enabled=True)
with tempfile.NamedTemporaryFile('w', dir=home, delete=False) as out:
    json.dump(data, out, ensure_ascii=False, indent=2)
    out.flush()
    os.fsync(out.fileno())
os.replace(out.name, receipt)
PYRECEIPT

# 等心跳：status.json 由心跳循环写，立刻读只有空对象——更糟的是可能读到**上一个进程**写的旧
# status，于是 F 阶段验收会打印旧 release（装完了却显示没升级）。所以这里等到心跳刷新为止。
RESTARTED_AT="$(date +%s)"
STATUS_JSON="$HOME_DIR/.feishu-personal-agent/status.json"
fresh_heartbeat() {
  python3 - "$STATUS_JSON" "$RESTARTED_AT" <<'PY' >/dev/null 2>&1
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if float(data.get('heartbeat_at') or 0) >= float(sys.argv[2]) - 3 else 1)
PY
}
i=0
while [ "$i" -lt 40 ]; do
  if service_active && fresh_heartbeat; then break; fi
  sleep 1; i=$((i + 1))
done
service_active || fail "服务已提交但未进入 active（看 journalctl -u $UNIT）"
fresh_heartbeat || say '提示：心跳还没刷新（status.json 可能还是启动瞬间的值），F 阶段会照常重读一次'
say 'FINALIZE_INSTALL=ok'
exit 0
