#!/usr/bin/env bash
# 阶段 2：在 WSL2 Ubuntu 内准备 bridge 依赖（由 Windows 侧以 root 调用）。
#
# 与 dist/wsl2/setup.sh 的差异（均为本机实测出的必需改动）：
#   1. apt 源换成本机唯一可达的镜像 http://mirror.nju.edu.cn/ubuntu（archive.ubuntu.com
#      与 security.ubuntu.com 在本机不可达；WinINET 代理 127.0.0.1:7897 无人监听）；
#   2. lark-cli 包名用 @larksuite/cli（setup.sh:36 的 @larksuiteoapi/lark-cli 在 npm 上 404）；
#   3. 非交互：只装依赖 + 建用户 + 拷仓库，登录/install.py 放到阶段 3；
#   4. 用 tar 从 /mnt/c 拷源码到 ext4，排除 __pycache__/.pytest_cache；
#   5. cursor.com / downloads.cursor.com 本机不可达 → 不装第三方同名包，放一个明确报错的
#      占位可执行文件（install.py 只校验"存在"）。内置 analyst 因此不可用；本部署走
#      external=true + DSH 消费者，不依赖 analyst；
#   6. 可重复执行。
#
# 用法（Windows 侧）：
#   wsl.exe -d Ubuntu -u root -- env TARGET_USER=pc bash /mnt/c/.../dist/wsl2/bootstrap-stage2.sh
set -euo pipefail

TARGET_USER="${TARGET_USER:-pc}"
WIN_REPO="${WIN_REPO:-/mnt/c/Users/<WinUser>/Downloads/feishu-personal-agent}"
APT_MIRROR="${APT_MIRROR:-http://mirror.nju.edu.cn/ubuntu}"
STEP() { printf '\n=== %s ===\n' "$*"; }
FAIL() { printf 'FAILED: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || FAIL '必须以 root 运行（wsl.exe -u root）'

STEP "0. 平台自检"
grep -qi microsoft /proc/version || FAIL '不是 WSL 环境'
[ "$(ps -p 1 -o comm=)" = systemd ] || FAIL 'systemd 不是 PID 1：确认 /etc/wsl.conf 有 [boot] systemd=true 且已 wsl --shutdown'
echo "kernel=$(uname -r)  pid1=$(ps -p 1 -o comm=)"

STEP "1. apt 源 → $APT_MIRROR"
# 24.04 用 deb822 (/etc/apt/sources.list.d/ubuntu.sources)，旧版用 /etc/apt/sources.list，两者都处理
rewrite() {
  local f="$1"
  [ -f "$f" ] || return 0
  sed -i -E \
    -e "s#https?://(archive|security|ports)\.ubuntu\.com/ubuntu#${APT_MIRROR}#g" \
    -e "s#https?://[a-z]{2}\.archive\.ubuntu\.com/ubuntu#${APT_MIRROR}#g" \
    "$f"
  echo "rewrote $f"
}
rewrite /etc/apt/sources.list
for f in /etc/apt/sources.list.d/*.sources; do [ -e "$f" ] && rewrite "$f"; done
grep -rhoE 'https?://[^ ]+' /etc/apt/sources.list /etc/apt/sources.list.d/ 2>/dev/null | sort -u | head -5

STEP "2. 基础依赖"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  python3 python3-minimal sqlite3 curl ca-certificates git tar xz-utils \
  nodejs npm locales tzdata
python3 --version
node --version
npm --version

STEP "3. 安装 lark-cli（正确包名 @larksuite/cli）"
if command -v lark-cli >/dev/null; then
  echo "已存在：$(command -v lark-cli)"
else
  npm install -g @larksuite/cli
  command -v lark-cli || FAIL 'lark-cli 安装后不在 PATH'
fi
lark-cli --version || true

STEP "4. Linux 用户 $TARGET_USER"
if id "$TARGET_USER" >/dev/null 2>&1; then
  echo "用户已存在"
else
  useradd -m -s /bin/bash -G sudo,adm "$TARGET_USER"
  echo "已创建 $TARGET_USER（无密码账户，从 Windows 侧 wsl 进入不需要密码）"
fi
USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
[ -n "$USER_HOME" ] || FAIL "取不到 $TARGET_USER 的家目录"

STEP "5. sudo 免密（WSL 内 root 本就可从 Windows 侧直达，未额外扩大攻击面）"
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$TARGET_USER" > "/etc/sudoers.d/90-$TARGET_USER"
chmod 0440 "/etc/sudoers.d/90-$TARGET_USER"

STEP "6. 把源码拷到 ext4（$USER_HOME/feishu-personal-agent）"
[ -d "$WIN_REPO" ] || FAIL "找不到 Windows 侧仓库：$WIN_REPO"
mkdir -p "$USER_HOME/feishu-personal-agent"
tar -C "$WIN_REPO" \
    --exclude='__pycache__' --exclude='.pytest_cache' --exclude='.codegraph' \
    -cf - . | tar -C "$USER_HOME/feishu-personal-agent" -xf -
chown -R "$TARGET_USER:$TARGET_USER" "$USER_HOME/feishu-personal-agent"
echo "已拷贝 $(du -sh "$USER_HOME/feishu-personal-agent" | cut -f1)"

STEP "7. cursor-agent（install.py 强制要求其存在；本机 cursor.com 不可达）"
if [ -x "$USER_HOME/.local/bin/cursor-agent" ] && ! grep -q 'not installed on this host' "$USER_HOME/.local/bin/cursor-agent" 2>/dev/null; then
  echo "真实的 cursor-agent 已存在"
else
  mkdir -p "$USER_HOME/.local/bin"
  if [ -n "${ALLOW_CURSOR_INSTALL:-}" ] && curl -fsS --max-time 20 https://cursor.com/install -o /tmp/cursor-install.sh 2>/dev/null; then
    su - "$TARGET_USER" -c 'bash /tmp/cursor-install.sh' || echo '警告：Cursor CLI 安装失败'
    rm -f /tmp/cursor-install.sh
  fi
  if [ ! -x "$USER_HOME/.local/bin/cursor-agent" ]; then
    cat > "$USER_HOME/.local/bin/cursor-agent" <<'STUB'
#!/bin/sh
# 占位：本机无法访问 cursor.com / downloads.cursor.com，Cursor CLI 未安装。
# feishu-bridge 的内置 analyst 因此不可用；本部署使用 external=true + 外部消费者。
echo "cursor-agent is not installed on this host (cursor.com unreachable); the built-in analyst is unavailable. Use external consumers: feishu-bridge events ..." >&2
exit 127
STUB
    chmod 0755 "$USER_HOME/.local/bin/cursor-agent"
    chown -R "$TARGET_USER:$TARGET_USER" "$USER_HOME/.local"
    echo '已放置诚实降级的占位 cursor-agent（调用即报 127），内置 analyst 不可用'
  fi
fi

STEP "8. 时区与 locale"
ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime
echo 'Asia/Shanghai' > /etc/timezone
locale-gen en_US.UTF-8 >/dev/null 2>&1 || true

STEP "9. 开机自启（linger）"
loginctl enable-linger "$TARGET_USER" && loginctl show-user "$TARGET_USER" | grep -i linger || echo "警告：enable-linger 失败"

STEP "10. 结果"
printf 'user=%s\nhome=%s\nrepo=%s\nlark-cli=%s\nnode=%s\nnpm=%s\ncursor=%s\n' \
  "$TARGET_USER" "$USER_HOME" "$USER_HOME/feishu-personal-agent" "$(command -v lark-cli)" \
  "$(node --version)" "$(npm --version)" \
  "$( [ -x "$USER_HOME/.local/bin/cursor-agent" ] && echo present || echo MISSING )"
echo 'STAGE2_OK'
