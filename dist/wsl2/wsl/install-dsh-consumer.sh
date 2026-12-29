#!/usr/bin/env bash
# 在 WSL2/Linux 上把 DSH 装成 bridge 的常驻事件消费者（systemd 系统级单元）。
#
# 跑的是 **release 里的副本**（$HOME/.feishu-personal-agent/current/dsh-consumer.py），
# 不是仓库工作树：与 macOS 的消费者一致，`releases/<id>/` 才是唯一可运行副本。
# 因此升级后要**重启本单元**才会吃到新代码（`--restart` 或 `enable-reply.sh`）。
#
# 为什么是系统级：WSL2 会在最后一个客户端断开后回收发行版，用户级 systemd 随之消失
# （bridge 本身也同理，见 finalize-systemd.sh）。所以 consumer 必须挂在系统级 unit 上。
#
# 用法（需要 root / sudo）：
#   sudo bash install-dsh-consumer.sh --user pc [--consumer dsh-main] [--workspace ~/dsh-workspace]
#   sudo bash install-dsh-consumer.sh --user pc --check        # 只检查，不改系统
#   sudo bash install-dsh-consumer.sh --user pc --start        # 装完立刻启动（凭证已就绪时用）
#   sudo bash install-dsh-consumer.sh --user pc --restart      # 换了 release：重写单元并重启
#
# 凭证（三选一，DSH 自己决定优先级）：
#   1) sudo 把 DEEPSEEK_API_KEY 写进 /etc/feishu-bridge/dsh.env（本脚本创建模板，权限 0600）
#   2) 用该用户登录一次 dsh，生成 $DSH_HOME/.credentials.yaml
#   3) 在 $DSH_HOME 或工作区放 .env（内含 DEEPSEEK_API_KEY=...）
# 没有凭证时 consumer 会在领取事件之前就失败，所以本脚本默认只 enable 不 start。
set -u

UNIT_PREFIX="io.feishu-agent"
CONSUMER="dsh-main"
WORKSPACE=""
START=0
RESTART=0
CHECK_ONLY=0
USER_NAME="${SUDO_USER:-$(id -un)}"

while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME="${2:-}"; shift 2 ;;
    --consumer) CONSUMER="${2:-}"; shift 2 ;;
    --workspace) WORKSPACE="${2:-}"; shift 2 ;;
    --start) START=1; shift ;;
    --restart) RESTART=1; shift ;;
    --check) CHECK_ONLY=1; shift ;;
    -h|--help) sed -n '2,24p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

emit() { printf 'DSH_CONSUMER %s=%s\n' "$1" "$2"; }
fail() { printf 'DSH_CONSUMER_FAIL: %s\n' "$*" >&2; exit 3; }

[ "$(id -u)" -eq 0 ] || fail "需要 root：sudo bash $0 --user $USER_NAME"

HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -n "$HOME_DIR" ] || fail "找不到用户 $USER_NAME"
HOME_BRIDGE="$HOME_DIR/.feishu-personal-agent"
# 消费者入口来自 release（current 软链），不来自仓库树：升级只需重启单元，不需要重新装包。
CONSUMER_ENTRY="$HOME_BRIDGE/current/dsh-consumer.py"
[ -f "$CONSUMER_ENTRY" ] || fail "缺 ${CONSUMER_ENTRY}：先跑 install.py（每个 release 都自带消费者运行时）"
[ -x "$HOME_BRIDGE/bin/feishu-bridge" ] || fail "缺 $HOME_BRIDGE/bin/feishu-bridge（先跑 install-windows.ps1 / setup.sh）"
[ -n "$WORKSPACE" ] || WORKSPACE="$HOME_DIR/dsh-workspace"
# 旧命名的 unit（含作者姓名拼音）在装新 unit 之前先清掉：留着会和新单元抢同一个 home。
bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/migrate-legacy-units.sh" >/dev/null 2>&1 || true

# 单元名的唯一答案：点号形态 io.feishu-agent.dsh-consumer.service。
# 曾经这里用连字符（$UNIT_PREFIX-dsh-consumer.service），而 finalize-systemd.sh /
# reload-consumer.sh / verify.sh / enable-reply.sh 全用点号 —— 于是升级时
# reload-consumer.sh 判定"消费者未安装"、静默 exit 0，消费者留在旧 release 上，
# verify.sh 的 consumer_release=not-installed 又被 F 阶段当绿（2026-11-04 审计）。
# 连字符旧名会被 migrate-legacy-units.sh 按"不以 io.feishu-agent. 开头"识别并删掉。
UNIT_NAME="$UNIT_PREFIX.dsh-consumer.service"
UNIT_PATH="/etc/systemd/system/$UNIT_NAME"
ENV_DIR="/etc/feishu-bridge"
ENV_FILE="$ENV_DIR/dsh.env"

# ---- 前置检查 ---------------------------------------------------------------
DSH_BIN="$(command -v dsh || true)"
[ -n "$DSH_BIN" ] || DSH_BIN="/usr/local/bin/dsh"
[ -x "$DSH_BIN" ] || fail "没装 DSH CLI：sudo npm install -g @deepseek-ai/dsh（需要 Node ≥ 20.12）"
NODE_BIN="$(command -v node || true)"
NODE_MAJOR=0
if [ -n "$NODE_BIN" ]; then
  NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
fi
[ "${NODE_MAJOR:-0}" -ge 20 ] || fail "Node 太旧（当前 ${NODE_MAJOR:-0}.x）：DSH 需要 ≥ 20.12；用 nodesource setup_22.x 升级"
# ---- DSH 原生绑定：Linux 上常缺 node-addon-require-builtin-<os>-<arch>-<libc> ----------
# 现象：`dsh --version` 正常，但一跑 `dsh headless` 就报
#   host preparation failed: No usable native binding found for node-addon-require-builtin-linux-x64-gnu
# 原因：全局安装时该平台包（optionalDependencies）没落到与 dsh 相同的 prefix 下。
# 处理：按 dsh 自己的 prefix 补装同名同版本的平台包（版本从 node-addon-require-builtin 读）。
DSH_HEADLESS="auto"
if ! "$DSH_BIN" headless --help >/dev/null 2>&1; then
  DSH_PREFIX="$(node -e 'const fs=require("fs");const p=fs.realpathSync(process.argv[1]);const i=p.indexOf("/lib/node_modules/");if(i>0)process.stdout.write(p.slice(0,i))' "$(command -v dsh || echo "$DSH_BIN")" 2>/dev/null || true)"
  if [ -n "$DSH_PREFIX" ]; then
    OS_KEY="$(uname -s | tr '[:upper:]' '[:lower:]')"
    ARCH_KEY="$(uname -m)"
    case "$ARCH_KEY" in x86_64) ARCH_KEY=x64 ;; aarch64|arm64) ARCH_KEY=arm64 ;; esac
    LIBC_KEY=gnu
    if ldd --version 2>/dev/null | head -1 | grep -qi musl; then LIBC_KEY=musl; fi
    PLATFORM_PKG="node-addon-require-builtin-${OS_KEY}-${ARCH_KEY}-${LIBC_KEY}"
    PLATFORM_VER="$(node -e 'try{const b=require(process.argv[1]+"/lib/node_modules/@deepseek-ai/dsh/node_modules/node-addon-require-builtin/package.json");process.stdout.write((b.optionalDependencies||{})[process.argv[2]]||"")}catch(e){}' "$DSH_PREFIX" "$PLATFORM_PKG" 2>/dev/null || true)"
    if [ -n "$PLATFORM_VER" ]; then
      emit native_binding installing "$PLATFORM_PKG@$PLATFORM_VER (prefix $DSH_PREFIX)"
      npm install -g --prefix "$DSH_PREFIX" "$PLATFORM_PKG@$PLATFORM_VER" >/dev/null 2>&1 || true
      if "$DSH_BIN" headless --help >/dev/null 2>&1; then
        DSH_HEADLESS="repaired"
      fi
    fi
  fi
fi
[ "$DSH_HEADLESS" = "auto" ] && DSH_HEADLESS="ok"
[ "$DSH_HEADLESS" = "repaired" ] || "$DSH_BIN" headless --help >/dev/null 2>&1 || fail \
  "dsh headless 起不来（原生绑定缺失）：sudo npm install -g --prefix <dsh 的 prefix> node-addon-require-builtin-$(uname -s | tr '[:upper:]' '[:lower:]')-x64-gnu"

DSH_HOME="${DSH_HOME:-$HOME_DIR/.dsh}"
CRED=""
UNIT_ENV="EnvironmentFile=-$ENV_FILE"
if python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("company_required") else 3)' "$HOME_BRIDGE/config.json"; then
  UNIT_ENV=""
  DSH_HOME="$HOME_DIR/.dsh"
  PROFILE="$(python3 -c 'import json,re,sys
v = (json.load(open(sys.argv[1])).get("assistant_channel") or {}).get("provider","")
if re.fullmatch(r"fpa-[a-f0-9]{20}",v): print(v)' "$HOME_BRIDGE/config.json")"
  [ -z "$PROFILE" ] || DSH_HOME="$HOME_DIR/.feishu-assistant-access/$PROFILE/model"
  [ -f "$DSH_HOME/.credentials.yaml" ] || fail "请 IT 为本人配置公司通道引用的受管凭据，然后重试"
  CRED="signin:$DSH_HOME/.credentials.yaml"
elif [ "$?" -ne 3 ]; then
  fail "无法核对模型通道，请修复配置后重试"
elif [ -s "$ENV_FILE" ] && grep -q '^DEEPSEEK_API_KEY=.\+' "$ENV_FILE" 2>/dev/null; then
  CRED="env:$ENV_FILE"
elif [ -f "$DSH_HOME/.credentials.yaml" ]; then
  CRED="signin:$DSH_HOME/.credentials.yaml"
elif [ -f "$DSH_HOME/.env" ] && grep -q '^DEEPSEEK_API_KEY=.\+' "$DSH_HOME/.env" 2>/dev/null; then
  CRED="dotenv:$DSH_HOME/.env"
elif [ -f "$WORKSPACE/.env" ] && grep -q '^DEEPSEEK_API_KEY=.\+' "$WORKSPACE/.env" 2>/dev/null; then
  CRED="dotenv:$WORKSPACE/.env"
fi

emit dsh_binary "$DSH_BIN"
emit node "v${NODE_MAJOR}"
emit dsh_headless "$DSH_HEADLESS"
emit workspace "$WORKSPACE"
emit unit "$UNIT_PATH"
emit credential "${CRED:-missing}"

if [ "$CHECK_ONLY" = "1" ]; then
  [ -f "$UNIT_PATH" ] && emit unit_file installed || emit unit_file missing
  emit unit_execstart "$(sed -n 's/^ExecStart=//p' "$UNIT_PATH" 2>/dev/null | head -1)"
  emit current_release "$(basename "$(readlink -f "$HOME_BRIDGE/current" 2>/dev/null || echo missing)")"
  systemctl is-enabled "$UNIT_NAME" >/dev/null 2>&1 && emit enabled yes || emit enabled no
  systemctl is-active "$UNIT_NAME" >/dev/null 2>&1 && emit active yes || emit active no
  emit RESULT ok
  exit 0
fi

# ---- 安装单元 ---------------------------------------------------------------
mkdir -p "$ENV_DIR"
chmod 0755 "$ENV_DIR"
if [ -n "$UNIT_ENV" ] && [ ! -f "$ENV_FILE" ]; then
  cat > "$ENV_FILE" <<'EOF'
# feishu-bridge DSH consumer 的凭证（root 可读，0600）。二选一：
#   1) DEEPSEEK_API_KEY=sk-xxxx
#   2) 不用这个文件，改用该用户的 dsh 登录（$DSH_HOME/.credentials.yaml）
EOF
  chmod 0600 "$ENV_FILE"
  emit env_file created
fi
install -d -m 0755 -o "$USER_NAME" -g "$(id -gn "$USER_NAME")" "$WORKSPACE"

TMP_UNIT="$(mktemp)"
cat > "$TMP_UNIT" <<EOF
# 由 dist/wsl2/wsl/install-dsh-consumer.sh 生成；改配置请改脚本后重跑，不要手改本文件。
# ExecStart 走 current/：与 macOS 一致，release 是唯一可运行副本；换 release 后 systemctl restart 本单元。
[Unit]
Description=Feishu bridge DSH consumer ($CONSUMER)
After=network-online.target $UNIT_PREFIX.bridge.service
Wants=$UNIT_PREFIX.bridge.service

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$HOME_DIR
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=DSH_HOME=$DSH_HOME
# release 是不可变副本：禁止写 __pycache__，否则一次运行后目录内容就与 receipt 不一致。
Environment=PYTHONDONTWRITEBYTECODE=1
$UNIT_ENV
ExecStart=/usr/bin/python3 $CONSUMER_ENTRY --consumer $CONSUMER --kind dsh --home $HOME_BRIDGE --workspace $WORKSPACE
Restart=always
RestartSec=10
# consumer 会 fork dsh 子进程：让整个 cgroup 一起收，避免重启时留下孤儿进程。
KillMode=control-group
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF
install -m 0644 -o root -g root "$TMP_UNIT" "$UNIT_PATH" || { rm -f "$TMP_UNIT"; fail "写 $UNIT_PATH 失败"; }
rm -f "$TMP_UNIT"
emit unit_file installed

systemctl daemon-reload || fail 'daemon-reload 失败'
systemctl enable "$UNIT_NAME" >/dev/null || fail "enable $UNIT_NAME 失败"
emit enabled yes

# 用户级同名单元如果存在就停掉（与 bridge 同理，避免两个 consumer 抢同一个 home）
if sudo -u "$USER_NAME" XDG_RUNTIME_DIR="/run/user/$(id -u "$USER_NAME")" \
     systemctl --user disable --now "$UNIT_NAME" >/dev/null 2>&1; then
  emit user_unit disabled
fi

if [ -z "$CRED" ]; then
  cat <<EOF

下一步（必须先有凭证，否则 consumer 会在领事件前就失败）：
  A) 写 API key（推荐，非交互）：
       sudo editor $ENV_FILE        # 填 DEEPSEEK_API_KEY=sk-...
  B) 用 $USER_NAME 登录一次 dsh：
       sudo -u $USER_NAME -H dsh        # 走一次交互登录，生成 $DSH_HOME/.credentials.yaml
然后：
  sudo systemctl start $UNIT_NAME
  sudo systemctl status --no-pager $UNIT_NAME
  sudo -u $USER_NAME $HOME_BRIDGE/bin/feishu-bridge events status
  sudo -u $USER_NAME $HOME_BRIDGE/bin/feishu-bridge doctor --assert  # consumer_offline 不该是 fail
EOF
  emit RESULT pending_credential
  exit 0
fi

# ---- 默认就启动，并等它真的登记 -------------------------------------------
# 只 enable 不 start = "装了没人回话"：2026-11-20 真机就是栽在这里（桥在跑、消息堆成
# `No external consumer replied within timeout`）。判据必须是 live=true，不是"单元 active"。
emit starting yes
systemctl restart "$UNIT_NAME" || fail "启动 $UNIT_NAME 失败：sudo journalctl -u $UNIT_NAME -n 50 --no-pager"
sleep 2
systemctl is-active "$UNIT_NAME" >/dev/null 2>&1 || fail \
  "$UNIT_NAME 没起来（单元文件已装）。下一步：sudo journalctl -u $UNIT_NAME -n 50 --no-pager"
emit active yes

WAIT_SECONDS="${WAIT_SECONDS:-45}"
live=0
for _ in $(seq 1 "$WAIT_SECONDS"); do
  sleep 1
  if sudo -u "$USER_NAME" -H env "HOME=$HOME_DIR" \
       "$HOME_BRIDGE/bin/feishu-bridge" consumer status 2>/dev/null | python3 -c '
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
[ "$live" = "1" ] || fail "回话端单元是 active，但 ${WAIT_SECONDS}s 内没看到 $CONSUMER 登记（live != true）。
       下一步：sudo journalctl -u $UNIT_NAME -n 50 --no-pager；再看 $HOME_BRIDGE/state.sqlite3 里 consumers 表"
emit live yes
emit RESULT installed
exit 0
