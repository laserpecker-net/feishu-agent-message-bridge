#!/usr/bin/env bash
# 自愈监督器：每 2 分钟检查一次，发现异常**自己修**，全程不告警、不弹窗。
#
# 设计哲学：不要"出问题通知人"，要"出问题自己好"。
#  - 服务死了 → 重启（systemd 本身已配 StartLimitIntervalSec=0 无限重试，这里兜底 stop/failed）
#  - 端口没监听 → 重启属主 unit
#  - 长连接断了但进程还活着（最隐蔽）→ 重启 feishu-bot-bus
#  - 留存任务 failed → 清失败状态并补跑
#
# 两个防误伤设计：
#  1. systemd 正在切换（activating/deactivating/reloading）时整体跳过——否则会把正常启动当成故障；
#  2. 同一对象冷却期内只修一次（默认 10 分钟，总线 2 分钟），避免振荡。
set -uo pipefail

HOME_DIR=~/.feishu-personal-agent
LOG=$HOME_DIR/supervisor.log
STATE=$HOME_DIR/.supervisor
KEEP_LINES=500
COOLDOWN=600
BUS_COOLDOWN=120
UNITS='feishu-bridge feishu-bridge-gateway feishu-bot-lane feishu-bot-bus'

mkdir -p "$STATE"
log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }

acting() {  # $1=key $2=cooldown(可选)
  local key=$1 cd=${2:-$COOLDOWN} stamp="$STATE/$1"
  if [ -f "$stamp" ] && [ $(( $(date +%s) - $(stat -c %Y "$stamp") )) -lt "$cd" ]; then
    return 1
  fi
  touch "$stamp"
  return 0
}

repair_unit() {  # $1=unit $2=reason
  if acting "$1"; then
    systemctl reset-failed "$1" >/dev/null 2>&1 || true
    systemctl restart "$1" >/dev/null 2>&1 || true
    log "REPAIRED unit=$1 reason=$2"
    return 0
  fi
  log "SKIPPED  unit=$1 reason=$2 (cooldown)"
  return 1
}

# ---------- 0) systemd 正在切换就整体跳过，避免误伤 ----------
for u in $UNITS; do
  st=$(systemctl is-active "$u" 2>/dev/null || echo unknown)
  case "$st" in
    activating|deactivating|reloading)
      log "SKIPPED all (unit $u is $st — systemd 正在启动/停止，本轮不动手)"
      exit 0
      ;;
  esac
done

changed=0

# ---------- 0b) 不许用户级单元跟系统单元抢同一个 home / 8766 ----------
# install.py 每次安装都会 `systemctl --user enable` 一份用户单元；本机 Linger=yes，
# 它会在开机时和系统单元同时绑定 8766，谁先绑谁赢，另一个进重启循环。
# 这里静默纠正：active 就 stop，enabled 就 disable（不告警，符合"自己修"的原则）。
USER_UNIT=com.<owner>.feishu-personal-agent.service
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
UACT=$(systemctl --user is-active "$USER_UNIT" 2>/dev/null || true)
UENA=$(systemctl --user is-enabled "$USER_UNIT" 2>/dev/null || true)
if [ "$UACT" = "active" ] || [ "$UACT" = "activating" ]; then
  systemctl --user stop "$USER_UNIT" >/dev/null 2>&1 || true
  log "REPAIRED user-unit=$USER_UNIT stopped（避免与 feishu-bridge.service 抢 8766）"
  changed=1
fi
if [ "$UENA" = "enabled" ]; then
  systemctl --user disable "$USER_UNIT" >/dev/null 2>&1 || true
  log "REPAIRED user-unit=$USER_UNIT disabled（install.py 会反复 enable，这里持续纠正）"
  changed=1
fi

# ---------- 1) 四个常驻服务 ----------
for u in $UNITS; do
  st=$(systemctl is-active "$u" 2>/dev/null || echo unknown)
  if [ "$st" != "active" ]; then
    repair_unit "$u" "state=$st"
    changed=1
  fi
done

# ---------- 2) 端口 ----------
port_listening() { ss -lntH 2>/dev/null | awk '{print $4}' | grep -qE ":$1$"; }

if ! port_listening 8766; then
  repair_unit feishu-bridge-gateway 'port 8766 not listening'
  changed=1
fi
if ! port_listening 8768; then
  repair_unit feishu-bot-lane 'port 8768 not listening'
  changed=1
fi

# ---------- 3) HTTP 健康 ----------
health_ok() { curl -fsS -m 5 "http://127.0.0.1:$1/health" >/dev/null 2>&1; }

if port_listening 8766 && ! health_ok 8766; then
  repair_unit feishu-bridge-gateway 'health 8766 failed'
  changed=1
fi
if port_listening 8768 && ! health_ok 8768; then
  repair_unit feishu-bot-lane 'health 8768 failed'
  changed=1
fi

# ---------- 4) 事件总线长连接（进程活着但连接断了 = 最隐蔽的故障）----------
# 启动宽限期：bot_bus 起来后要 30~40 秒才能完成 daemon 拉起 + WebSocket 握手，
# 这期间 `event status` 会返回 "bus not found"(exit 3)。不设宽限期会把它当故障反复重启（实测踩到抖动）。
bus_unit_age() {
  local ts
  ts=$(systemctl show feishu-bot-bus -p ActiveEnterTimestamp --value 2>/dev/null)
  [ -z "$ts" ] && { echo 99999; return; }
  local epoch
  epoch=$(date -d "$ts" +%s 2>/dev/null) || { echo 99999; return; }
  echo $(( $(date +%s) - epoch ))
}

BUS_AGE=$(bus_unit_age)
if [ "$BUS_AGE" -lt 90 ]; then
  log "SKIPPED bus check (feishu-bot-bus 仅启动 ${BUS_AGE}s，仍在宽限期)"
else
  BUS_OUT=$(python3 ~/feishu-personal-agent/dist/wsl2/bot-lane/bus-health.py 2>&1)
  BUS_RC=$?
  if [ "$BUS_RC" -ne 0 ]; then
    case "$BUS_OUT" in
      down*)  # 完全没起来（且已过宽限期），立即修
        if acting feishu-bot-bus 0; then
          systemctl restart feishu-bot-bus >/dev/null 2>&1 || true
          log "REPAIRED unit=feishu-bot-bus reason=${BUS_OUT}"
        fi
        ;;
      *)      # 半死状态（running=False / consumers=0），给 2 分钟冷却
        repair_unit feishu-bot-bus "bus unhealthy: ${BUS_OUT}"
        ;;
    esac
    changed=1
  fi
fi

# ---------- 5) 留存任务：failed 就清状态并补跑 ----------
if systemctl is-failed --quiet feishu-bridge-prune.service 2>/dev/null; then
  systemctl reset-failed feishu-bridge-prune.service >/dev/null 2>&1 || true
  systemctl start feishu-bridge-prune.service >/dev/null 2>&1 || true
  log 'REPAIRED prune service was failed → reset & rerun'
  changed=1
fi

# ---------- 6) 自身日志不膨胀 ----------
if [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt "$KEEP_LINES" ]; then
  tail -n "$KEEP_LINES" "$LOG" > "$LOG.tmp" && cat "$LOG.tmp" > "$LOG" && rm -f "$LOG.tmp"
fi

if [ "$changed" = "0" ]; then
  log "OK bus=${BUS_OUT}"
fi

if [ "$changed" = "1" ]; then
  echo "supervisor: repaired this round"
fi
exit 0
