#!/usr/bin/env bash
# 只读验收：把「装完了 ≠ 能用」的每条断言变成机器可读输出，给 install-windows.ps1 解析。
# 用法：bash verify.sh [--user <name>] [--unit <name>]
# 退出码：0 全部通过；3 有断言失败（逐条 VERIFY 行说明是哪一条）。
set -u

UNIT="io.feishu-agent.bridge.service"
USER_NAME="$(id -un)"
while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME="${2:-}"; shift 2 ;;
    --unit) UNIT="${2:-}"; shift 2 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
BRIDGE="$HOME_DIR/.feishu-personal-agent/bin/feishu-bridge"
CONFIG="$HOME_DIR/.feishu-personal-agent/config.json"
STATUS="$HOME_DIR/.feishu-personal-agent/status.json"
rc=0
emit() { printf 'VERIFY %s=%s\n' "$1" "$2"; }
bad()  { emit "$1" "$2"; rc=3; }

[ -x "$BRIDGE" ] && emit launcher ok || bad launcher missing

target=""
if [ -f "$CONFIG" ]; then
  target="$(python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get("target_open_id") or "")
except Exception: print("")' "$CONFIG" 2>/dev/null)"
fi
case "$target" in ou_*) emit target_open_id ok ;; *) bad target_open_id missing ;; esac

login_open_id="$(cd "$HOME_DIR/.feishu-personal-agent/current" && python3 -B - "$CONFIG" 2>/dev/null <<'PYCHECK'
import json,sys
from bridge import access,assistant_login,host
cfg=json.load(open(sys.argv[1]))
binary=cfg.get('lark_binary') or host.default_lark_binary()
if access.private(cfg):
    print(assistant_login.verify_profile(cfg['assistant_channel'],binary))
else:
    print(assistant_login.local_status(binary)[1])
PYCHECK
)"
if [ -n "$login_open_id" ]; then
  if [ -n "$target" ] && [ "$login_open_id" != "$target" ]; then
    bad lark_login "mismatch($login_open_id)"
  else
    emit lark_login ok
  fi
else
  bad lark_login missing
fi

if [ -f "/etc/systemd/system/$UNIT" ]; then emit system_unit present; else bad system_unit missing; fi
if systemctl is-enabled "$UNIT" >/dev/null 2>&1; then emit system_enabled yes; else bad system_enabled no; fi
if systemctl is-active "$UNIT" >/dev/null 2>&1; then emit system_active yes; else bad system_active no; fi
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" systemctl --user is-active "$UNIT" >/dev/null 2>&1 \
  && bad user_unit active-should-be-off || emit user_unit off
[ -f "/etc/sudoers.d/feishu-bridge-$USER_NAME" ] && emit sudoers yes || bad sudoers missing

# 期望的 worker 名单只能有一个答案：`bridge/service.py:WORKER_NAMES`。这里抄一份名单，
# worker 增减时"旧包验新代码"就会假红（2026-11-05 真机：旧 verify.sh 断言 4 个、代码 3 个）。
# 优先读目标树（发行包镜像到 ~/feishu-personal-agent），退而读本脚本所在的同一棵树。
WORKER_TREE=""
for candidate in "$HOME_DIR/.feishu-personal-agent/current" "$HOME_DIR/feishu-personal-agent" "$(cd "$(dirname "$0")/../../.." && pwd)"; do
  if [ -f "$candidate/bridge/service.py" ]; then WORKER_TREE="$candidate"; break; fi
done
EXPECTED_WORKERS=""
if [ -n "$WORKER_TREE" ]; then
  EXPECTED_WORKERS="$(cd "$WORKER_TREE" && python3 -c 'import bridge.service as s; print(" ".join(s.WORKER_NAMES))' 2>/dev/null)"
fi

if [ -f "$STATUS" ]; then
  # 解析失败必须硬失败：旧版回退成 "False False 0 999 unknown running 0" 会把坏 status
  # 后半段仍打印成健康（release=unknown、mode=running），check 因此会假阴性。
  parsed="$(python3 - "$STATUS" "$EXPECTED_WORKERS" <<'PY' 2>/dev/null
import json, sys, time
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    print("CORRUPT"); raise SystemExit
if not isinstance(d, dict):
    print("CORRUPT"); raise SystemExit
workers = d.get('workers') or {}
expected = [name for name in str(sys.argv[2] if len(sys.argv) > 2 else "").split() if name]
if expected:
    missing = [name for name in expected if name not in workers]
    dead = [name for name in expected if workers.get(name) is False]
    extra = sorted(name for name in workers if name not in expected)
    ok = not missing and not dead and not extra
    detail = ','.join(filter(None, [
        'missing=' + '/'.join(missing) if missing else '',
        'dead=' + '/'.join(dead) if dead else '',
        'extra=' + '/'.join(extra) if extra else '',
    ])) or 'ok'
else:
    # 拿不到名单（树里没有 bridge/service.py）：只能退到"报了谁是活的就都得活"。
    ok = bool(workers) and all(bool(v) for v in workers.values())
    detail = 'ok(fallback)' if ok else 'incomplete(fallback)'
age = round(time.time() - float(d.get('heartbeat_at') or 0), 1)
search_age = round(time.time() - float(d.get('last_search_at') or 0), 1)
# 已装 release **不在 status.json 里**（那是服务写的，只写 running_release）；
# 唯一事实是 installation.json 的 release_id。以前这里读 d['installed_release']，
# 永远拿到 '?'，于是 release_match 是空断言（2026-11-30 圆桌 P1）。
import os
installed = '?'
receipt_path = os.path.join(os.path.dirname(os.path.dirname(sys.argv[1])), 'installation.json')
try:
    installed = json.load(open(receipt_path)).get('release_id') or '?'
except Exception:
    installed = '?'
print("OK", bool(d.get('pid')), bool(d.get('authenticated')), detail, age, search_age,
      d.get('running_release') or '?', d.get('mode') or 'running',
      d.get('dropped_during_hold') or 0, d.get('sending_enabled') if type(d.get('sending_enabled')) is bool else '?',
      installed)
PY
)"
  if [ "${parsed%% *}" != "OK" ]; then
    bad status_json corrupt
  else
    read -r _tag running auth workers_detail hb search_age release_id mode dropped sending installed <<EOF2
$parsed
EOF2
    [ "$running" = "True" ] && emit process_running yes || bad process_running no
    [ "$auth" = "True" ] && emit authenticated yes || bad authenticated no
    [ "$workers_detail" = "ok" ] && emit workers ok || bad workers "$workers_detail"
    python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) < 30 else 1)" "$hb" 2>/dev/null \
      && emit heartbeat_ok "$hb" || bad heartbeat_stale "$hb"
    # 采集活性：CLI 的 receiving_healthy 要求 last_search_at < 120s；挂起时有意不采集，跳过。
    # 刚装完/刚重启时 status.json 里可能还是上一个进程的 last_search_at：先等最多 20s 让它刷新，
    # 否则首次安装会在 F 阶段误报 search_stale（真机上出现过一次 exit 7）。
    if [ "$mode" = "running" ]; then
      i=0
      while [ "$i" -lt 20 ]; do
        fresh="$(python3 - "$STATUS" <<'PY' 2>/dev/null
import json, sys, time
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    print("0"); raise SystemExit
print("1" if time.time() - float(d.get('last_search_at') or 0) < 120 else "0")
PY
)"
        [ "$fresh" = "1" ] && break
        sleep 1; i=$((i + 1))
      done
    fi
    if [ "$mode" = "held" ] || [ "$mode" = "local" ]; then
      emit search_fresh "$mode(不采集)"
    else
      python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) < 120 else 1)" "$search_age" 2>/dev/null \
        && emit search_fresh "$search_age" || bad search_stale "$search_age"
    fi
    case "$release_id" in ''|'?'|unknown) bad release missing ;; *) emit release "$release_id" ;; esac
    if [ "$installed" != '?' ] && [ "$release_id" != "$installed" ]; then
      bad release_match "installed=$installed running=$release_id"
    else
      emit release_match ok
    fi
    # 本机使用和外发就绪分开判定。缺状态仍需报错。
    case "$sending" in
      True) emit sending_enabled true ;;
      False) emit sending_enabled local-only ;;
      *) bad sending_enabled missing ;;
    esac
    # 挂起（下班）不是故障：进程健康、心跳正常，只是有意不采集。
    emit mode "$mode"
    hold_file="$HOME_DIR/.feishu-personal-agent/hold.json"
    # 键名只能有一个答案：hold.json 的 schema 由 bridge/hold.py 写（`active`，不是 `held`）。
    # 读错键不会"少报一条"——挂起中升级会判成 inconsistent → F 阶段把装好的机器报成安装失败。
    hold_state="$(python3 - "$hold_file" <<'PY' 2>/dev/null
import json, sys
try:
    print('held' if json.load(open(sys.argv[1])).get('active') else 'running')
except Exception:
    print('absent')
PY
)"
    if [ "$hold_state" = "absent" ]; then
      emit hold "none(mode=$mode)"
    elif [ "$hold_state" = running ] && [ "$mode" = local ]; then
      emit hold none
    elif [ "$hold_state" != "$mode" ]; then
      bad hold "inconsistent(file=$hold_state mode=$mode)"
    elif [ "$mode" = "held" ]; then
      emit hold "dropped=${dropped:-0}"
    else
      emit hold none
    fi
  fi
else
  bad status_json missing
fi

# 按进程登记的加载版本检查两个角色。重启时间无法证明执行的代码版本。
CONSUMER_UNIT="io.feishu-agent.dsh-consumer.service"

# 判据：系统里不许残留旧命名的 unit（旧名字里有作者姓名拼音，且会和新 unit 抢同一个 home）。
legacy_units="$(bash "$(dirname "${BASH_SOURCE[0]}")/migrate-legacy-units.sh" --check 2>/dev/null | sed -n 's/^MIGRATE legacy_count=//p')"
legacy_units="${legacy_units:-0}"
case "$legacy_units" in
  ''|0) emit legacy_units 0 ;;
  *) bad legacy_units "$legacy_units（旧命名 unit 没清干净：sudo bash dist/wsl2/wsl/migrate-legacy-units.sh）" ;;
esac
# unit 目录可覆盖（只为在无 systemd 的机器上测这条断言；生产永远走默认值）
SYSTEMD_UNIT_DIR="${SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
if [ -f "$SYSTEMD_UNIT_DIR/$CONSUMER_UNIT" ]; then
  check="$(cd "$WORKER_TREE" && python3 - "$HOME_DIR/.feishu-personal-agent" <<'PY' 2>/dev/null
import sys
from bridge.consumerctl import status
data = status(sys.argv[1])
release = data.get('installed_release')
if not release or data.get('read_error'):
    print('unknown')
elif data.get('hold', {}).get('active') and not data['version_mismatch']:
    print('held')
else:
    live = {(row['consumer'], row['role']): row.get('running_release') for row in data['live_consumers']}
    stale = [name for name, role in [('dsh-main', 'replier'), ('dsh-worker', 'worker')]
             if live.get((name, role)) != release]
    print('stale(' + ','.join(stale) + ')' if stale else 'ok')
PY
)"
  case "$check" in
    ok|held) emit consumer_release "$check" ;;
    *) bad consumer_release "${check:-unknown}" ;;
  esac
else
  # 没有 canonical 单元 ≠ 没事：如果数据库里还有消费者在最近 5 分钟领过事件，说明它跑在
  # **别的单元名**下（2026-11-04 真机：`com.<人名>.feishu-dsh-consumer.service` 一直在跑，
  # 这里只找 canonical → not-installed → 假绿，于是"升级成功、回复链路跑旧代码"）。
  live_consumer="$(python3 - "$HOME_DIR/.feishu-personal-agent/state.sqlite3" <<'PY' 2>/dev/null
import sqlite3, sys, time
try:
    db = sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True)
    rows = [row[0] for row in db.execute(
        'SELECT name FROM consumers WHERE last_seen_at > ?', (time.time() - 300,))]
except Exception:
    rows = []
print(','.join(rows))
PY
)"
  if [ -n "$live_consumer" ]; then
    bad consumer_release "unmanaged(live=$live_consumer 但 $CONSUMER_UNIT 未安装：消费者在别的单元名下，升级不会换它的代码)"
  else
    emit consumer_release not-installed
  fi
fi

# ---- KS 接入（共享教材）：与 mac 同一套判据，别再让 Windows 装完"看起来绿、其实没有 KS" ----
# 语义：knowledge 没开 = not-enabled（不算失败）；开了就必须**真的查得通**（enabled 却从没成功
# 过在 doctor 里也是 warn，这里按 failed 处理，避免"验收通过但共享教材永远读不到"）。
knowledge_verdict="$(python3 - "$HOME_DIR/.feishu-personal-agent" <<'VERDICT_PY' 2>/dev/null
import json, os, subprocess, sys
home = sys.argv[1]
try:
    cfg = json.load(open(os.path.join(home, 'config.json')))
except Exception:
    print('not-enabled'); raise SystemExit
knowledge = cfg.get('knowledge') or {}
if not knowledge.get('enabled'):
    print('not-enabled'); raise SystemExit
host = str(knowledge.get('host') or '')
label = str(knowledge.get('label') or '')
if host not in ('127.0.0.1', 'localhost', '::1'):
    try:
        out = subprocess.run(['tailscale', 'status', '--json'], capture_output=True, text=True, timeout=20)
        data = json.loads(out.stdout or '{}')
        if data.get('BackendState') != 'Running':
            print('tailnet-down(%s)' % data.get('BackendState')); raise SystemExit
    except Exception as error:
        print('tailnet-unknown(%s)' % type(error).__name__); raise SystemExit
try:
    out = subprocess.run([os.path.expanduser('~/.local/bin/feishu-bridge'), 'knowledge', 'report'],
                         capture_output=True, text=True, timeout=60)
    if out.returncode == 0:
        print('ok(host=%s label=%s)' % (host, label))
    else:
        print('failed(rc=%d)' % out.returncode)
except Exception as error:
    print('failed(%s)' % type(error).__name__)
VERDICT_PY
)"
case "$knowledge_verdict" in
  ok*) emit knowledge "$knowledge_verdict" ;;
  not-enabled) emit knowledge not-enabled ;;
  ''|unknown*) emit knowledge "unknown(读不到 knowledge 配置：先跑 doctor)" ;;
  *) bad knowledge "$knowledge_verdict（KS 接入没通：feishu-bridge knowledge status / doctor）" ;;
esac

if [ "$rc" -eq 0 ]; then emit RESULT ok; else emit RESULT failed; fi
exit "$rc"
