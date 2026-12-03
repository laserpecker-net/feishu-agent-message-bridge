#!/usr/bin/env bash
# 开机自检：验证 4 个 system 级服务、端口、健康、总线、队列、凭据，并写报告。
# 退出码：0 全部通过；1 有失败项。
set -uo pipefail

# 以 root 调用时自动降权到 pc 再跑：lark-cli 的状态在 ~/.lark-cli，
# 用 root 会读到 /root 下空配置并误报 "auth json unreadable"。
if [ "$(id -u)" = "0" ]; then
  exec sudo -u pc env HOME=~ USER=pc PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash "$0" "$@"
fi

REPORT_DIR=/mnt/c/Users/<WinUser>/Downloads/feishu-personal-agent/dist/wsl2/reports
mkdir -p "$REPORT_DIR"
STAMP=$(date +%Y%m%d-%H%M%S)
OUT="$REPORT_DIR/postboot-$STAMP.txt"
FAIL=0

say() { printf '%s\n' "$*" | tee -a "$OUT"; }
ok()   { say "  [PASS] $*"; }
bad()  { say "  [FAIL] $*"; FAIL=1; }

say "===== 飞书桥接开机自检  $STAMP ====="
say "distro uptime : $(uptime -s) / $(uptime -p)"
say "kernel        : $(uname -r)"
say ""

say "-- 1) system 级服务 --"
for u in feishu-bridge.service feishu-bridge-gateway.service feishu-bot-lane.service feishu-bot-bus.service feishu-timeout-replier.service feishu-dsh-consumer@main.service feishu-dsh-consumer@2.service; do
  a=$(systemctl is-active "$u" 2>/dev/null)
  e=$(systemctl is-enabled "$u" 2>/dev/null)
  r=$(systemctl show -p NRestarts --value "$u" 2>/dev/null)
  if [ "$a" = "active" ] && [ "$e" = "enabled" ]; then ok "$u active/enabled (restarts=$r)"
  else bad "$u active=$a enabled=$e (restarts=$r)"; fi
done

say ""
say "-- 1a) 用户级单元必须让位（install.py 每次会 enable 它，Linger=yes 时会和系统单元抢 8766）--"
USER_UNIT=com.<owner>.feishu-personal-agent.service
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
UACT=$(systemctl --user is-active "$USER_UNIT" 2>/dev/null || true)
UENA=$(systemctl --user is-enabled "$USER_UNIT" 2>/dev/null || true)
if [ "$UACT" = "active" ] || [ "$UACT" = "activating" ]; then
  bad "用户单元 $USER_UNIT 正在运行（会与 feishu-bridge.service 抢 8766；监督器会在 2 分钟内纠正）"
elif [ "$UENA" = "enabled" ]; then
  ok "用户单元未运行（enabled 状态由监督器每分钟纠正，属正常）"
else
  ok "用户单元未运行且未 enable"
fi

say ""
say "-- 1b) 常驻消费者的领取心跳（设计入口 dsh-consumer.py，竞争消费者 dsh-main / dsh-2）--"
BRIDGE=$(command -v feishu-bridge 2>/dev/null || true)
[ -n "$BRIDGE" ] || BRIDGE="$HOME/.local/bin/feishu-bridge"
if [ -x "$BRIDGE" ]; then
  if "$BRIDGE" events status >/tmp/pb-events.json 2>/dev/null; then
    hb=$(python3 - <<'PY'
import json, time
try:
    d = json.load(open('/tmp/pb-events.json'))
except Exception:
    print('parse-error'); raise SystemExit
want = ('dsh-main', 'dsh-2')
cs = [c for c in d.get('events', {}).get('consumers', []) if c.get('name') in want]
missing = [n for n in want if n not in {c.get('name') for c in cs}]
if missing:
    print('missing:' + ','.join(missing)); raise SystemExit
print('%d' % min(time.time() - (c.get('last_seen_at') or 0) for c in cs))
PY
)
    case "$hb" in
      missing:*)  bad "消费者未注册：${hb#missing:}（feishu-dsh-consumer@* 可能没起来）";;
      parse-error) bad "feishu-bridge events status 输出无法解析";;
      *) if [ "$hb" -lt 300 ]; then ok "两个消费者心跳都在 ${hb}s 内（轮询正常）"
         else bad "消费者已 ${hb}s 没有 Poll（卡住或没在跑）"; fi;;
    esac
  else
    bad "feishu-bridge events status 执行失败"
  fi
else
  say "  [SKIP] 找不到 feishu-bridge CLI"
fi

say ""
say "-- 2) 端口与健康 --"
for p in 8766 8768; do
  if ss -lnt "sport = :$p" 2>/dev/null | grep -q LISTEN; then ok "port $p listening"; else bad "port $p NOT listening"; fi
done
H1=$(curl -s -m 8 http://127.0.0.1:8766/health || true)
case "$H1" in *'"ok": true'*|*'"ok":true'*) ok "8766 /health -> $H1";; *) bad "8766 /health -> ${H1:-<empty>}";; esac
H2=$(curl -s -m 8 http://127.0.0.1:8768/health || true)
case "$H2" in *'"ok": true'*|*'"ok":true'*) ok "8768 /health -> $H2";; *) bad "8768 /health -> ${H2:-<empty>}";; esac

say ""
say "-- 3) 事件总线（Peggy 长连接）--"
BUS=$(lark-cli event status --json 2>/dev/null)
case "$BUS" in
  *'"running": true'*) ok "bus running: $(printf '%s' "$BUS" | tr -d '\n' | head -c 160)";;
  *) bad "bus not running: $(printf '%s' "${BUS:-<empty>}" | tr -d '\n' | head -c 160)";;
esac

say ""
say "-- 4) 队列可达性 --"
python3 - <<'PY' | tee -a "$OUT"
import json, urllib.request
def get(port, tp, name):
    try:
        tok = open(tp).read().strip()
        req = urllib.request.Request(f'http://127.0.0.1:{port}/v1/events/status',
                                     headers={'Authorization': f'Bearer {tok}'})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        st = (d.get('events') or {}).get('states') or {}
        print(f'  [PASS] {name} lane queue reachable: states={st}')
        return True
    except Exception as exc:
        print(f'  [FAIL] {name} lane queue: {exc}')
        return False
ok1 = get(8766, '~/.feishu-personal-agent/gateway-token', 'user')
ok2 = get(8768, '~/.feishu-bot-lane/gateway-token', 'bot')
raise SystemExit(0 if (ok1 and ok2) else 1)
PY
[ $? -ne 0 ] && FAIL=1

say ""
say "-- 5) 凭据 --"
AUTH=$(lark-cli auth status --json 2>/dev/null)
case "$AUTH" in *'"available": true'*) ok "auth status available=true";; *) bad "auth status: $(printf '%s' "${AUTH:-<empty>}" | tr -d '\n' | head -c 200)";; esac
for f in ~/.feishu-personal-agent/gateway-token ~/.feishu-bot-lane/gateway-token; do
  if [ -f "$f" ]; then ok "$(basename "$(dirname "$f")")/gateway-token mode=$(stat -c %a "$f")"; else bad "$f missing"; fi
done
python3 - "$AUTH" <<'PY' | tee -a "$OUT"
import json, sys
raw = sys.argv[1] if len(sys.argv) > 1 else ''
try:
    d = json.loads(raw)
except Exception:
    print('  [FAIL] auth json unreadable'); raise SystemExit(0)
u = (d.get('identities') or {}).get('user') or {}
b = (d.get('identities') or {}).get('bot') or {}
mark = 'PASS' if (u.get('available') and b.get('available')) else 'FAIL'
print(f"  [{mark}] user={u.get('userName')} status={u.get('status')} tokenStatus={u.get('tokenStatus')} | bot available={b.get('available')}")
print(f"         refreshExpiresAt={u.get('refreshExpiresAt')}")
PY

say ""
say "-- 6) 进程唯一性（防重复实例）--"
for pat in bot_bus.py bot_lane.py 'event consume'; do
  n=$(pgrep -fc "$pat" 2>/dev/null || echo 0)
  # event consume 有 node 包装层，正常为 2
  if [ "$pat" = "event consume" ]; then want=2; else want=1; fi
  if [ "$n" -eq "$want" ]; then ok "$pat 进程数=$n"; else bad "$pat 进程数=$n（期望 $want）"; fi
done

say ""
say "-- 7) 事件归一化回归测试（防 live 事件被丢弃）--"
if TM=$(mktemp) && python3 ~/feishu-personal-agent/dist/wsl2/bot-lane/test_to_message.py >"$TM" 2>&1; then
  ok "to_message 回归测试通过（$(grep -c PASS "$TM") 项）"
else
  bad "to_message 回归测试失败：$(tail -2 "$TM" | tr '\n' ' ')"
fi
rm -f "${TM:-/dev/null}" 2>/dev/null || true

say ""
say "-- 8) 日志与留存机制 --"
if systemctl is-enabled --quiet feishu-bridge-prune.timer 2>/dev/null; then
  ok "prune 定时器已启用（$(systemctl show -p NextElapseUSecRealtime --value feishu-bridge-prune.timer 2>/dev/null | cut -c1-16)）"
else
  bad "prune 定时器未启用（日志将无人轮转）"
fi
PRUNE_RESULT=$(systemctl show -p Result --value feishu-bridge-prune.service 2>/dev/null)
if [ "$PRUNE_RESULT" = "success" ]; then
  ok "上次留存任务结果=success"
else
  bad "上次留存任务结果=$PRUNE_RESULT"
fi
# 任一受管日志超过 10 MB 说明轮转没跟上
BIG=""
for f in ~/.feishu-personal-agent/bridge.log \
         ~/.feishu-personal-agent/bridge.log.1 \
         ~/.lark-cli/events/cli_example00000000/bus.log; do
  [ -f "$f" ] || continue
  sz=$(stat -c %s "$f" 2>/dev/null || echo 0)
  [ "$sz" -gt $((10 * 1024 * 1024)) ] && BIG="$BIG $(basename "$f")=$((sz / 1024 / 1024))MB"
done
if [ -z "$BIG" ]; then ok "受管日志均未超 10 MB（轮转跟得上）"; else bad "日志超限，轮转未生效:$BIG"; fi
JD=$(journalctl --disk-usage 2>/dev/null | grep -oE '[0-9.]+[MG]' | head -1)
ok "journald 占用 ${JD:-未知}（上限 200M）"
if [ -f ~/.feishu-personal-agent/bin/feishu-bridge-quiet ]; then
  ok "日志噪音过滤器已安装"
else
  bad "日志噪音过滤器缺失（bridge.log 会被空轮询刷屏）"
fi

say ""
say "-- 9) 自愈机制 --"
if systemctl is-enabled --quiet feishu-bridge-supervisor.timer 2>/dev/null; then
  ok "监督器定时器已启用（每 2 分钟）"
else
  bad "监督器定时器未启用（故障将无人修复）"
fi
SUP_RESULT=$(systemctl show -p Result --value feishu-bridge-supervisor.service 2>/dev/null)
if [ "$SUP_RESULT" = "success" ]; then
  ok "上次监督器结果=success"
else
  bad "上次监督器结果=$SUP_RESULT"
fi
# 持有者：distro 在最后一个 wsl.exe 客户端退出后几秒就会关闭，
# 所以至少要有 1 个 `/bin/sleep infinity` 撑着（在 WSL 内直接数进程最可靠）。
HOLDERS=$(pgrep -fc 'sleep infinity' 2>/dev/null || echo 0)
if [ "${HOLDERS:-0}" -ge 1 ]; then
  ok "持有者进程 ${HOLDERS} 个（distro 不会被闲置关闭）"
else
  bad "没有持有者进程——空闲后 distro 会自动关闭"
fi
# Windows 看护任务（通过 interop 查询；查不到不算致命，只提示）
WDTASK=$(powershell.exe -NoProfile -Command 'if (Get-ScheduledTask -TaskName FeishuBridgeWatchdog -ErrorAction SilentlyContinue) { "yes" } else { "no" }' 2>/dev/null | tr -d '\r')
if [ "$WDTASK" = "yes" ]; then
  ok "Windows 看护任务已注册（每 5 分钟）"
else
  bad "Windows 看护任务缺失（持有者死后无人重建）"
fi

say ""
if [ "$FAIL" -eq 0 ]; then say '===== 结果：全部通过 ====='; else say '===== 结果：存在失败项（见上）====='; fi
cp -f "$OUT" "$REPORT_DIR/postboot-latest.txt"
exit "$FAIL"
