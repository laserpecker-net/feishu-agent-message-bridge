#!/usr/bin/env bash
# 在 WSL 里装 DSH（DeepSeek Harness）并把「AI 渠道」的三项配置落到 profile。
#
# 配置落点与 Mac 侧完全一致（同一份 cordis.patch.yml 可以在两台机器间直接搬）：
#   ~/.dsh/profiles/web/cordis.patch.yml
#     - id: llm-pi-ai          → config.providers.<provider>.{apiKeyEnv,api,baseURL,models}
#     - id: agent-default-model → config.{provider, model}
#     models 是**问网关** GET <base>/v1/models 得到的清单（网关服务哪些就写哪些）；
#     取不到该端点时才退回 --model 那一个（并打 warning）。
#   /etc/feishu-bridge/dsh.env（0600 root）
#     DEEPSEEK_API_KEY=<key>          ← 仓库既有 bridge 脚本只认这个名字
#     <CHANNEL_VAR>=<key>             ← DSH provider 的 apiKeyEnv
#
# 用法（由 setup.exe 的 PowerShell 侧调用，人工排查时也可直接用）：
#   wsl -d Ubuntu -u root -- bash /mnt/c/.../install-dsh.sh \
#       --user demo --provider <渠道名> --channel-var <ENV名> \
#       --base-url https://<网关>/v1 --model <默认模型id> [--dsh-version 0.2.2-rc.1] [--api-key-stdin]
#   --model 只是**默认模型**；可选模型清单由网关 /v1/models 决定，不在这里指定。
#   密码/key 从标准输入读一行（--api-key-stdin）：不进命令行、不进环境变量。
#
# 退出码：0 完成；2 参数/前置；6 安装失败；7 断言未通过。
set -euo pipefail

PROVIDER=''
CHANNEL_VAR=''
BASE_URL=''
MODEL=''
RUN_USER=''
DSH_VERSION='0.2.2-rc.1'
PAYLOAD=''
API_KEY_STDIN=0

die() { echo "install-dsh: $*" >&2; exit "${2:-2}"; }
say() { echo "  $*"; }
step() { echo ""; echo "=== $* ==="; }

while [ $# -gt 0 ]; do
  case "$1" in
    --user) RUN_USER="$2"; shift 2 ;;
    --provider) PROVIDER="$2"; shift 2 ;;
    --channel-var) CHANNEL_VAR="$2"; shift 2 ;;
    --base-url) BASE_URL="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --dsh-version) DSH_VERSION="$2"; shift 2 ;;
    --payload) PAYLOAD="$2"; shift 2 ;;
    --api-key-stdin) API_KEY_STDIN=1; shift ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) die "未知参数：$1（--help 看用法）" 2 ;;
  esac
done

[ -n "$RUN_USER" ] || die '缺少 --user（DSH 要在哪个 Linux 用户下跑）' 2
[ -n "$PROVIDER" ] || die '缺少 --provider（渠道名，对应 cordis.patch.yml 里的 provider key）' 2
[ -n "$CHANNEL_VAR" ] || die '缺少 --channel-var（apiKeyEnv 变量名）' 2
[ -n "$BASE_URL" ] || die '缺少 --base-url（渠道的 OpenAI 兼容端点）' 2
[ -n "$MODEL" ] || die '缺少 --model（默认模型 id；可选清单由网关 /v1/models 决定）' 2
id -u "$RUN_USER" >/dev/null 2>&1 || die "Linux 用户不存在：$RUN_USER" 2
DSH_HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
[ -n "$DSH_HOME_DIR" ] || die "读不到 $RUN_USER 的家目录" 2

API_KEY=''
if [ "$API_KEY_STDIN" = 1 ]; then
  IFS= read -r API_KEY || true
fi

export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"

step '1/7 Node 与 npm'
command -v node >/dev/null 2>&1 || die 'node 未安装：先跑 install-windows.ps1 -Mode Prereq 的 C 阶段' 2
NODE_MAJOR="$(node -v | sed 's/^v\([0-9]*\).*/\1/')"
[ "${NODE_MAJOR:-0}" -ge 20 ] 2>/dev/null || die "node $NODE_MAJOR 太旧：DSH 需要 ≥20" 2
say "node $(node -v) / npm $(npm -v 2>/dev/null || echo '?')"

step "2/7 安装 DSH $DSH_VERSION"
CURRENT=''
if command -v dsh >/dev/null 2>&1; then
  CURRENT="$(dsh --version 2>/dev/null | tail -1 | tr -d '\r')"
fi
if [ "$CURRENT" = "$DSH_VERSION" ]; then
  say "已安装 $CURRENT：跳过"
else
  say "npm i -g @deepseek-ai/dsh@$DSH_VERSION（首次约 1-2 分钟）…"
  npm i -g "@deepseek-ai/dsh@$DSH_VERSION" 2>&1 | tail -5
  command -v dsh >/dev/null 2>&1 || die 'npm 装完但找不到 dsh：检查 npm prefix 是否在 PATH 里' 6
  CURRENT="$(dsh --version 2>/dev/null | tail -1 | tr -d '\r')"
  [ "$CURRENT" = "$DSH_VERSION" ] || die "DSH 版本不对：期望 $DSH_VERSION，实际 $CURRENT" 6
fi
say "dsh $CURRENT"

step '3/7 bubblewrap（DSH 的 bash 工具在 Linux 上要靠它做沙箱）'
if command -v bwrap >/dev/null 2>&1; then
  say 'bwrap 已安装：跳过'
else
  LOCAL_DEB=''
  if [ -n "$PAYLOAD" ]; then
    LOCAL_DEB="$(find "$PAYLOAD" -maxdepth 2 -name 'bubblewrap*.deb' 2>/dev/null | head -1 || true)"
  fi
  if [ -n "$LOCAL_DEB" ]; then
    say "从载荷装：$(basename "$LOCAL_DEB")"
    dpkg -i "$LOCAL_DEB" >/dev/null 2>&1 || apt-get install -y -f >/dev/null 2>&1 || true
  fi
  if ! command -v bwrap >/dev/null 2>&1; then
    # 镜像里的 apt 索引可能已经过期：直接 install 会去下早就被替换掉的版本号，报 404。
    # 所以先 update 再装；离线机器上 update 会失败，那就把 apt 的原始报错打出来，别猜。
    say '载荷里没有 bubblewrap：走 apt（需要网络，先更新索引）…'
    apt-get update -qq >/tmp/feishu-bwrap.log 2>&1 || true
    if ! apt-get install -y bubblewrap >>/tmp/feishu-bwrap.log 2>&1; then
      tail -6 /tmp/feishu-bwrap.log | sed 's/^/    /' >&2
      die 'bubblewrap 装不上：DSH 的 bash 工具会不可用（离线机器请把 bubblewrap 的 .deb 放进载荷）' 6
    fi
  fi
  command -v bwrap >/dev/null 2>&1 || die 'bubblewrap 装不上：DSH 的 bash 工具会不可用' 6
  say "bwrap $(command -v bwrap)"
fi

step "4/7 生成 $RUN_USER 的 web profile（DSH 自己写默认骨架）"
PROFILE_DIR="$DSH_HOME_DIR/.dsh/profiles/web"
[ -d "$PROFILE_DIR" ] || su - "$RUN_USER" -s /bin/bash -c "PATH=/usr/local/bin:\$PATH dsh --profile web --dump-config >/dev/null 2>&1" </dev/null || true
# 首次生成 profile 时 DSH 会自己装 bundle（可能需要一点时间和网络）：给两次机会，
# 还不行就把它自己的报错打出来，别让后面断言报一个看不懂的「没有 provider」。
for attempt in 1 2; do
  [ -d "$PROFILE_DIR" ] && break
  su - "$RUN_USER" -s /bin/bash -c "PATH=/usr/local/bin:\$PATH dsh --profile web --dump-config >/dev/null 2>&1" </dev/null || true
done
[ -d "$PROFILE_DIR" ] || die "profile 没生成：$PROFILE_DIR（手工跑一次 dsh --profile web --dump-config 看报错）" 6
say "profile：$PROFILE_DIR"

step '5/7 写渠道配置（含模型清单）+ /etc/feishu-bridge/dsh.env'

# 模型清单的唯一来源是网关自己（GET <base>/v1/models，OpenAI 约定）：机器上该有哪些模型 =
# 网关现在服务哪些。抄一份到脚本/配置里迟早和网关不一致（真机见 docs/HISTORY.md 踩坑 22）。
# 取不到（网关不提供该端点 / key 无权限 / 网络）就退回 --model 那一个，并且打 warning —— 静默少给最难查。
discover_models() {
  local url="${BASE_URL%/v1}/v1/models" raw
  [ -n "$API_KEY" ] || return 1
  command -v curl >/dev/null 2>&1 || return 1
  raw="$(curl -sS --max-time 15 -H "Authorization: Bearer $API_KEY" "$url" 2>/dev/null || true)"
  [ -n "$raw" ] || return 1
  printf '%s' "$raw" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("\n".join(str(m["id"]) for m in (d.get("data") or []) if m.get("id")))' 2>/dev/null || return 1
}
MODELS="$(discover_models || true)"
if [ -n "$MODELS" ]; then
  # 去重 + 保证默认模型在清单里（agent-default-model 指向清单外的 id = 选择器里一个永远选不中的模型）
  MODELS="$(printf '%s\n' "$MODELS" | awk 'NF && !seen[$0]++')"
  case $'\n'"$MODELS"$'\n' in
    *$'\n'"$MODEL"$'\n'*) : ;;
    *) MODELS="$MODEL"$'\n'"$MODELS" ;;
  esac
  say "网关模型清单 $(printf '%s\n' "$MODELS" | grep -c .) 个：$(printf '%s ' $MODELS)"
else
  MODELS="$MODEL"
  echo "  [warn] 取不到 ${BASE_URL%/v1}/v1/models 的模型清单，只写默认模型 $MODEL" >&2
fi

MODEL_LINES=''
while IFS= read -r _mid; do
  [ -n "$_mid" ] || continue
  MODEL_LINES="${MODEL_LINES}          - id: ${_mid}
            name: ${_mid}
"
done <<<"$MODELS"

PATCH_TMP="$(mktemp)"
cat > "$PATCH_TMP" <<YAML
# 由安装程序生成：AI 渠道（provider / apiKeyEnv / baseURL）+ 模型清单 + 默认模型。
# 模型清单取自网关的 /v1/models（网关加/删模型后重跑安装即可同步）。
# 改这里就够了，不要同时改 cordis.yml（那是 profile 根，注释里写明只放空数组）。
- id: llm-pi-ai
  config:
    providers:
      $PROVIDER:
        apiKeyEnv: $CHANNEL_VAR
        api: openai-completions
        baseURL: $BASE_URL
        models:
${MODEL_LINES}- id: agent-default-model
  config:
    provider: $PROVIDER
    model: $MODEL
YAML
install -m 644 -o "$RUN_USER" -g "$(id -gn "$RUN_USER")" "$PATCH_TMP" "$PROFILE_DIR/cordis.patch.yml"
rm -f "$PATCH_TMP"
say "已写 $PROFILE_DIR/cordis.patch.yml"

ENV_FILE='/etc/feishu-bridge/dsh.env'
mkdir -p /etc/feishu-bridge
touch "$ENV_FILE"
chmod 600 "$ENV_FILE"
chown root:root "$ENV_FILE"
if [ -n "$API_KEY" ]; then
  # 两个变量名、同一个值：仓库既有 bridge 脚本只认 DEEPSEEK_API_KEY，DSH provider 认渠道变量名。
  set_env_line() {
    local name="$1" value="$2"
    if grep -q "^${name}=" "$ENV_FILE" 2>/dev/null; then
      # 用 | 作分隔符：key 里可能有 / 和 &
      sed -i "s|^${name}=.*|${name}=${value}|" "$ENV_FILE"
    else
      printf '%s=%s\n' "$name" "$value" >> "$ENV_FILE"
    fi
  }
  set_env_line 'DEEPSEEK_API_KEY' "$API_KEY"
  set_env_line "$CHANNEL_VAR" "$API_KEY"
  unset API_KEY
  say "已写 $ENV_FILE（DEEPSEEK_API_KEY + $CHANNEL_VAR，0600 root）"
else
  say '未提供 API key（--api-key-stdin 未给内容）：只写配置，不写 key'
fi

step '6/7 装 /usr/local/bin/dsh-web（从 Windows 起本地 GUI 的入口）'
# 为什么需要包装：密钥在 /etc/feishu-bridge/dsh.env（0600 root），普通用户读不到。
# 少了这几个变量的 `dsh web` 界面照样能开，但第一次调模型就 401 / 证书报错 ——
# 「能开不能用」是最难查的一类。包装把「载入密钥 + 切成运行用户」固化成一条命令。
cat > /usr/local/bin/dsh-web <<'WRAP'
#!/bin/bash
# 由安装程序生成；重新安装会覆盖。用法：
#   wsl.exe -d Ubuntu -u root -- dsh-web [额外的 dsh web 参数]
set -eu
ENV_FILE=/etc/feishu-bridge/dsh.env
[ -r "$ENV_FILE" ] || { echo "读不到 $ENV_FILE：这个命令要用 root 跑" >&2; exit 1; }
set -a
. "$ENV_FILE"
set +a
# 这里必须是 `su 用户`（不带 -）：`su -` 是 login shell，会把刚载入的变量清掉。
exec su __RUN_USER__ -c "cd ~ && exec dsh web $*"
WRAP
sed -i "s/__RUN_USER__/$RUN_USER/" /usr/local/bin/dsh-web
chmod 0755 /usr/local/bin/dsh-web
[ -x /usr/local/bin/dsh-web ] || die 'dsh-web 没装上' 6
say '已装 /usr/local/bin/dsh-web'

step '7/7 断言'

DUMP_ERR="$(mktemp)"
DUMP="$(su - "$RUN_USER" -s /bin/bash -c "PATH=/usr/local/bin:\$PATH dsh --profile web --dump-config" </dev/null 2>"$DUMP_ERR" || true)"
fail=0
# 不能用 `echo "$DUMP" | grep -q …`：grep -q 一匹配上就退出，上游 echo 收到 SIGPIPE，
# 在 `set -o pipefail` 下这个管道算失败（141）—— 明明匹配上了却报「没有」。
# 用 bash 的模式匹配，不起子进程、不受 SIGPIPE 影响。
[[ $DUMP == *"$PROVIDER"* ]] || { echo '  [fail] dump 里没有 provider' >&2; fail=1; }
[[ $DUMP == *"$BASE_URL"* ]] || { echo '  [fail] dump 里没有 baseURL' >&2; fail=1; }
[[ $DUMP == *"model: $MODEL"* ]] || { echo '  [fail] dump 里没有默认模型' >&2; fail=1; }
# 清单里的每个模型都要真的进到合成后的配置里（写了但没生效 = 选择器里还是没有）
while IFS= read -r _mid; do
  [ -n "$_mid" ] || continue
  [[ $DUMP == *"$_mid"* ]] || { echo "  [fail] dump 里没有模型 $_mid" >&2; fail=1; }
done <<<"$MODELS"
[ -f "$PROFILE_DIR/cordis.patch.yml" ] || { echo '  [fail] cordis.patch.yml 不存在' >&2; fail=1; }
if [ -n "$CHANNEL_VAR" ] && grep -q "^${CHANNEL_VAR}=" "$ENV_FILE" 2>/dev/null; then
  say "env 文件含 $CHANNEL_VAR"
fi
[ -x /usr/local/bin/dsh-web ] || { echo '  [fail] /usr/local/bin/dsh-web 缺失' >&2; fail=1; }
grep -q '^exec su ' /usr/local/bin/dsh-web || { echo '  [fail] dsh-web 里没有 exec su（写法被改坏了）' >&2; fail=1; }
if [ "$fail" != 0 ]; then
  echo "  --- dump 长度 ${#DUMP}，前 6 行 ---" >&2
  awk 'NR<=6 {print "    " $0}' <<<"$DUMP" >&2
  echo '  --- dsh --profile web --dump-config 的报错 ---' >&2
  tail -8 "$DUMP_ERR" | sed 's/^/    /' >&2
  rm -f "$DUMP_ERR"
  exit 7
fi
rm -f "$DUMP_ERR"

echo ""
echo "DSH_INSTALL ok=1 version=$CURRENT provider=$PROVIDER model=$MODEL models=$(printf '%s\n' "$MODELS" | grep -c .) user=$RUN_USER"
