#!/bin/bash
# 管理员一条命令备齐"给某位同事装一台机"的全部东西，并打出双击包。
#
# 做的事（按顺序，任何一步失败就停，不留半套）：
#   1) 发一把带 tag 的 Tailscale 预授权 key（调管理 API）
#   2) 到 KS 云主机签发一次性登记令牌（ssh 过去调 ks-enroll-admin.py）
#   3) 打"双击就装"的 zip（含 onboard.json + 三个 0600 凭据 + 仓库树 + 双击入口）
#   4) 打印对方要做的**唯一一步**，以及你装完后要跑的那条 ACL 刷新命令
#
# 用法（在你自己的 mac 上跑；先准备好 Tailscale API token 文件与 KS 的 ssh key）：
#   bash tools/onboard-host.sh \
#     --label colleague-01 --name 张三 --open-id ou_xxx \
#     --ks-host feishu-ks.,<tailnet>.ts.net \
#     --bot-app-id cli_xxx --bot-open-id ou_bot --bot-app-secret-file ~/.feishu-app-secret \
#     --api-token-file ~/Documents/dsh-ops/tailscale-api-token \
#     --ks-ssh root@<ks-host> --ks-ssh-key ~/.ssh/ks-47-119-44-13.pem
#   加 --dry-run 只打印将要执行的命令。
set -euo pipefail
cd "$(dirname "$0")/.."

LABEL=""; NAME=""; OPEN_ID=""; KS_HOST=""
BOT_APP_ID=""; BOT_OPEN_ID=""; BOT_SECRET=""
API_TOKEN_FILE=""; KS_SSH=""; KS_SSH_KEY=""; OUT="${HOME}/Documents/dsh-ops/bundles"
IDENTITY_MODE=""; DRY=0; TTL=3600

die() { echo "错误：$*" >&2; exit 2; }
run() { if [ "$DRY" = "1" ]; then echo "[dry-run] $*"; else "$@"; fi; }

print_handoff() {
  local zip="$1"
  cat <<EOF

──────────────────────────────────────────────
✅ 把这个文件发给同事：${zip}

下面这段话可以直接复制到飞书发给他（也可以只发 zip，让他看包里的 README）：

┌─ 复制从这里开始 ──────────────────────────────
这是给你电脑装的「飞书助手」安装包，双击就能装，不用敲任何命令。

Mac：解压后双击「双击我安装.app」→ 点「开始安装」→ 输一次开机密码
Windows：解压后双击「双击我安装.cmd」→ 点「开始安装」→ 授权弹窗点「是」
（Windows 第一次装可能要重启一次电脑：重启后双击同一个文件继续就行，装好的部分不会重来）

装完在飞书里 @ 机器人 发一句「帮助」，就知道它能干什么了。
装的过程中任何弹窗看不懂，截图发我就行。
└─ 复制到这里结束 ──────────────────────────────

他装完，你在本机跑这一条刷新 ACL（新设备才进白名单）：
  python3 tools/tailnet-acl.py --ks-host ${KS_HOST} --token-file ${API_TOKEN_FILE} --enumerate-devices --apply

⚠️ 两个时效：Tailscale key ${TTL} 秒、登记令牌 15 分钟——今天就发，别隔夜。
EOF
}


while [ "$#" -gt 0 ]; do
  case "$1" in
    --label) LABEL="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --open-id) OPEN_ID="$2"; shift 2 ;;
    --ks-host) KS_HOST="$2"; shift 2 ;;
    --bot-app-id) BOT_APP_ID="$2"; shift 2 ;;
    --bot-open-id) BOT_OPEN_ID="$2"; shift 2 ;;
    --bot-app-secret-file) BOT_SECRET="$2"; shift 2 ;;
    --identity-mode) IDENTITY_MODE="$2"; shift 2 ;;
    --api-token-file) API_TOKEN_FILE="$2"; shift 2 ;;
    --ks-ssh) KS_SSH="$2"; shift 2 ;;
    --ks-ssh-key) KS_SSH_KEY="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --ttl) TTL="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    *) die "未知参数：$1（--help 看用法）" ;;
  esac
done

[ -n "$LABEL" ] || die "缺 --label"
[ -n "$KS_HOST" ] || die "缺 --ks-host（KS 的 MagicDNS 名）"
[ -n "$OPEN_ID" ] || die "缺 --open-id（对方飞书 open_id）"
[ -n "$API_TOKEN_FILE" ] || die "缺 --api-token-file（Tailscale API token，0600）"
[ -n "$KS_SSH" ] || die "缺 --ks-ssh（如 root@<ks-host>）"

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
KEY="$WORK/${LABEL}.authkey"; TOKEN="$WORK/${LABEL}.enroll.token"
mkdir -p "$OUT"

echo "① 发 Tailscale 预授权 key（带 tag:feishu-kb-client）"
KEY_ARGS=(python3 tools/tailnet-new-host.py --label "$LABEL" --name "${NAME:-$LABEL}"
          --token-file "$API_TOKEN_FILE" --out "$KEY" --ttl "$TTL" --apply)
if [ "$DRY" = "1" ]; then
  echo "[dry-run] ${KEY_ARGS[*]}"
else
  "${KEY_ARGS[@]}" >/dev/null
fi

echo "② 到 KS 主机签登记令牌（绑定 ${OPEN_ID}，ttl 900s）"
ISSUE=(ssh ${KS_SSH_KEY:+-i "$KS_SSH_KEY"} -o BatchMode=yes "$KS_SSH"
       "python3 /opt/ks-enroll/ks-enroll-admin.py issue --label '$LABEL' --name '${NAME:-$LABEL}' --open-id '$OPEN_ID' --ttl 900")
if [ "$DRY" = "1" ]; then
  echo "[dry-run] ${ISSUE[*]} > ${TOKEN}（0600）"
else
  "${ISSUE[@]}" | tr -d '\r' > "$TOKEN"
  chmod 600 "$TOKEN"
fi

echo "③ 打双击包"
BUNDLE_ARGS=(--label "$LABEL" --name "${NAME:-$LABEL}" --ks-host "$KS_HOST"
             --authkey-file "$KEY" --enroll-token-file "$TOKEN" --out "$OUT"
             --owner-open-id "$OPEN_ID")
if [ -n "$BOT_APP_ID" ]; then
  BUNDLE_ARGS+=(--identity-mode bot --bot-app-id "$BOT_APP_ID")
  [ -n "$BOT_OPEN_ID" ] && BUNDLE_ARGS+=(--bot-open-id "$BOT_OPEN_ID")
  [ -n "$BOT_SECRET" ] && BUNDLE_ARGS+=(--bot-app-secret-file "$BOT_SECRET")
fi
[ -n "$IDENTITY_MODE" ] && BUNDLE_ARGS+=(--identity-mode "$IDENTITY_MODE")
if [ "$DRY" = "1" ]; then
  echo "[dry-run] python3 tools/make-onboard-bundle.py ${BUNDLE_ARGS[*]}"
  echo "[dry-run] 到此为止：没有发 key、没有签令牌、没有打包"
  print_handoff "(dry-run) $OUT/feishu-onboard-${LABEL}.zip"
  exit 0
fi
python3 tools/make-onboard-bundle.py "${BUNDLE_ARGS[@]}"

ZIP="$OUT/feishu-onboard-${LABEL}.zip"
print_handoff "$ZIP"
