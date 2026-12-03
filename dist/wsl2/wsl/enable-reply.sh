#!/usr/bin/env bash
# 一条命令把「收消息」变成「能回复」：确认 DSH 凭证 → 重启消费者 → 证明它在轮询。
#
# 桥自己没有大脑，也没有"开闸"这步：消费者单元 active 就开始 claim（external 开关已删除，
# 见 docs/HISTORY.md §14）。停回复 = 停消费者单元，收件不停、消息会排队等下一次开工。
#
# 前提：已跑过 install-dsh-consumer.sh（单元在位、consumer 已注册）并有 DSH 凭证。
#
# 用法：
#   sudo bash enable-reply.sh --user pc            # 检查凭证 + 重启消费者
#   sudo bash enable-reply.sh --user pc --check    # 只体检，不改任何状态
#   sudo bash enable-reply.sh --user pc --disable  # 停消费者（消息排队，不再回复）
#
# 凭证三选一（本脚本只看有没有，不打印值）：
#   1) /etc/feishu-bridge/dsh.env 里的 DEEPSEEK_API_KEY=...
#   2) 该用户登录过 dsh：$DSH_HOME/.credentials.yaml
#   3) $DSH_HOME/.env 或工作区 .env 里的 DEEPSEEK_API_KEY=...
set -u

UNIT="io.feishu-agent.dsh-consumer.service"
CONSUMER="dsh-main"
USER_NAME="${SUDO_USER:-$(id -un)}"
CHECK_ONLY=0
DISABLE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME="${2:-}"; shift 2 ;;
    --consumer) CONSUMER="${2:-}"; shift 2 ;;
    --check) CHECK_ONLY=1; shift ;;
    --disable) DISABLE=1; shift ;;
    -h|--help) sed -n '2,17p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

emit() { printf 'REPLY %s=%s\n' "$1" "$2"; }
fail() { printf 'REPLY_FAIL: %s\n' "$*" >&2; exit 3; }
say() { printf '== %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || fail "需要 root：sudo bash $0 --user $USER_NAME"
HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -n "$HOME_DIR" ] || fail "找不到用户 $USER_NAME"
BRIDGE_HOME="$HOME_DIR/.feishu-personal-agent"
BIN="$BRIDGE_HOME/bin/feishu-bridge"
[ -x "$BIN" ] || fail "缺 $BIN（先跑安装）"
ENV_FILE="/etc/feishu-bridge/dsh.env"
DSH_HOME="${DSH_HOME:-$HOME_DIR/.dsh}"
WORKSPACE="$HOME_DIR/dsh-workspace"

as_user() { sudo -u "$USER_NAME" -H "$@"; }

# 只判断“有没有配置来源”，不保证 key 真能用：
#   env:/dotenv: 拿得到明文的 key；signin: 只是 credentials.yaml 里提到了它，
#   实际可用性由 probe_agent() 跑一次真实 dsh headless 来判定（见下）。
cred_source() {
  if [ -s "$ENV_FILE" ] && grep -q '^[[:space:]]*DEEPSEEK_API_KEY=.\+' "$ENV_FILE" 2>/dev/null; then
    printf 'env:%s' "$ENV_FILE"; return 0
  fi
  if [ -f "$DSH_HOME/.credentials.yaml" ] && grep -q 'DEEPSEEK_API_KEY' "$DSH_HOME/.credentials.yaml" 2>/dev/null; then
    printf 'signin:%s' "$DSH_HOME/.credentials.yaml"; return 0
  fi
  for dotenv in "$DSH_HOME/.env" "$WORKSPACE/.env"; do
    if [ -f "$dotenv" ] && grep -q '^[[:space:]]*DEEPSEEK_API_KEY=.\+' "$dotenv" 2>/dev/null; then
      printf 'dotenv:%s' "$dotenv"; return 0
    fi
  done
  printf 'missing'
}

# 用一次真实的 headless 调用验证凭证（DSH 缺凭证会在调模型之前就失败，代价很小）。
#
# 关键：`dsh headless` **默认关闭**已保存的登录（headless 安全默认），所以裸跑
# `dsh headless` 会报 `MISSING_CREDENTIAL`，即使 DSH Desktop 已登录也一样。
# 消费者侧是靠 dsh-consumer.py 的 overlay（credentials / authorization /
# deepseek-account 三个插件 disabled:false）把登录恢复回来的，探针必须复刻这一层，
# 否则会得出"没凭证"的错误结论（本次真机踩过）。
# 如果 /etc/feishu-bridge/dsh.env 里有 key，则同时通过 0600 临时文件注入环境变量
# （不走 argv，避免 ps 泄漏）。
probe_agent() {
  local overlay keyfile key out
  overlay="$(mktemp /etc/feishu-bridge/.probe-overlay.XXXXXX)" || return 2
  keyfile="$(mktemp /tmp/.dsh-probe.XXXXXX)" || return 2
  chmod 0644 "$overlay"; chmod 0600 "$keyfile"
  cat > "$overlay" <<'YML'
# 由 enable-reply.sh 生成：复刻 dsh-consumer.py 的 _overlay_text('stored')
- id: credentials
  disabled: false
- id: authorization
  disabled: false
- id: deepseek-account
  disabled: false
YML
  case "$CRED_SOURCE" in
    env:*) key="$(sed -n 's/^[[:space:]]*DEEPSEEK_API_KEY=//p' "$ENV_FILE" | head -1)"
           key="${key%$'\r'}"
           [ -n "$key" ] && printf '%s' "$key" > "$keyfile" ;;
  esac
  chown "$USER_NAME" "$keyfile" 2>/dev/null || true
  out="$(as_user env DSH_PROBE_KEYFILE="$keyfile" bash -c '
      cd "'"$WORKSPACE"'" 2>/dev/null || cd "$HOME"
      if [ -s "$DSH_PROBE_KEYFILE" ]; then
        DEEPSEEK_API_KEY="$(cat "$DSH_PROBE_KEYFILE")"; export DEEPSEEK_API_KEY
      fi
      printf "只回复两个字：正常" | timeout 150 dsh headless --patch "'"$overlay"'" --json - 2>&1' 2>&1 || true)"
  rm -f "$keyfile" "$overlay"
  case "$out" in
    *MISSING_CREDENTIAL*) PROBE_DETAIL='dsh 拿不到 deepseek 凭证（key 或桌面登录）'; return 1 ;;
    *'"type":"final"'*)   return 0 ;;
    *) PROBE_DETAIL="$(printf '%s' "$out" | tail -2 | tr '\n' ' ')"; return 2 ;;
  esac
}

consumer_seen() {
  python3 - "$BRIDGE_HOME/state.sqlite3" "$CONSUMER" <<'PY' 2>/dev/null || printf 'unknown'
import sqlite3, sys, time
db, name = sys.argv[1], sys.argv[2]
c = sqlite3.connect('file:' + db + '?mode=ro', uri=True)
row = c.execute('select last_seen_at from consumers where name=?', (name,)).fetchone()
print('never' if not row or not row[0] else int(time.time() - row[0]))
PY
}

CRED_SOURCE="$(cred_source)"
emit credential "$CRED_SOURCE"
emit consumer_unit_active "$(systemctl is-active "$UNIT" 2>/dev/null || echo inactive)"
emit consumer_last_seen_age "$(consumer_seen)"

if [ "$DISABLE" = "1" ]; then
  # 停消费者 = 停回复。桥继续收、事件排队；再跑一次本脚本（不带 --disable）就恢复。
  say '停消费者（消息继续排队，不再回复）'
  systemctl stop "$UNIT" || fail "stop $UNIT 失败"
  emit consumer_unit_active "$(systemctl is-active "$UNIT" 2>/dev/null || echo inactive)"
  emit RESULT stopped
  exit 0
fi

if [ "$CHECK_ONLY" = "1" ]; then
  [ "$CRED_SOURCE" = "missing" ] && emit RESULT pending_credential || emit RESULT ok
  exit 0
fi

[ "$CRED_SOURCE" = "missing" ] || true
if [ "$CRED_SOURCE" = "missing" ]; then
  cat <<EOF

缺 DSH 凭证，先做其中一步（只需要一次）：

  A) 写 API key（推荐）：
     sudo bash -c 'printf "DEEPSEEK_API_KEY=%s\n" "sk-<你的key>" > $ENV_FILE'
     sudo chmod 0600 $ENV_FILE
  B) 用 $USER_NAME 登录一次 dsh（DSH Desktop 登录过就已有 $DSH_HOME/.credentials.yaml）：
     sudo -u $USER_NAME -H dsh

然后重跑：sudo bash $0 --user $USER_NAME
EOF
  emit RESULT pending_credential
  exit 3
fi

say '用一次真实调用验证凭证（不通就不开闸）'
if probe_agent; then
  emit credential_verified ok
else
  rc=$?
  if [ "$rc" = "1" ]; then
    emit credential_verified missing
    cat <<EOF

凭证文件在，但 DSH 实际拿不到 deepseek key。请二选一：
  A) 写 API key：sudo bash -c 'printf "DEEPSEEK_API_KEY=%s\n" "sk-<你的key>" > $ENV_FILE' && sudo chmod 0600 $ENV_FILE
  B) 用 $USER_NAME 登录一次 dsh（或用 DSH Desktop 登录同一账号）：sudo -u $USER_NAME -H dsh
然后重跑：sudo bash $0 --user $USER_NAME
EOF
  else
    emit credential_verified error
    printf 'REPLY_FAIL: 凭证探测失败：%s\n' "${PROBE_DETAIL:-未知错误}" >&2
  fi
  emit RESULT blocked
  exit 3
fi

say '重启 DSH 消费者（让它用新凭证启动）'
systemctl restart "$UNIT" || fail "restart $UNIT 失败"
for _ in $(seq 1 15); do
  sleep 2
  [ "$(systemctl is-active "$UNIT" 2>/dev/null)" = active ] && break
done
[ "$(systemctl is-active "$UNIT" 2>/dev/null)" = active ] || fail "$UNIT 没起来：journalctl -u $UNIT -n 50"
emit consumer_unit_active active

say '等消费者心跳（证明它在轮询事件队列）'
FRESH=0
for _ in $(seq 1 15); do
  sleep 2
  age="$(consumer_seen)"
  if [ "$age" != "unknown" ] && [ "$age" != "never" ] && [ "$age" -lt 60 ] 2>/dev/null; then
    FRESH=1
    emit consumer_last_seen_age "$age"
    break
  fi
done
[ "$FRESH" = "1" ] || fail "消费者没有心跳：journalctl -u $UNIT -n 50 看是不是凭证/headless 报错"
emit consumer_heartbeat ok

echo
cat <<EOF
已启用（消费者 active 就在领事件，没有开关要打开）。接下来：
  · 观察回复：feishu-bridge logs -n 50     （或 journalctl -u $UNIT -n 50）
  · 临时停回复：sudo bash $0 --user $USER_NAME --disable
  · 体检：      sudo bash $0 --user $USER_NAME --check
  · 消费者掉线时：feishu-bridge doctor --assert 的 consumer_offline 会 fail（这是有意的）
EOF
emit RESULT enabled
exit 0
