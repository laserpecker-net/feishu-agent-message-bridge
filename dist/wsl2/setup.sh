#!/usr/bin/env bash
# 在 WSL2 (Ubuntu) 里准备依赖并安装 feishu-personal-agent 桥接服务。
# 用法：TARGET_OPEN_ID=ou_xxx bash setup.sh [--payload <载荷目录>]
#       bash setup.sh --deps-only [--payload <载荷目录>]   # 只装 apt/node/lark-cli 就退出
#   · 首次安装必须显式给 TARGET_OPEN_ID（取 lark-cli auth status --json 的 identities.user.openId）；
#   · 升级/重装可以省略，会沿用 ~/.feishu-personal-agent/config.json 里已有的 target_open_id；
#   · 公司模型通道零密钥：显式 FEISHU_ASSISTANT_CHANNEL_FILE 或本人默认
#     ~/.feishu-personal-agent-channel.json；只传路径给 install.py，不读取/复制凭据；已装默认保留；
#   · --payload 给离线载荷根（DESIGN §2 布局）：每一步都是「先探测 → 已就绪跳过 → 缺了先试载荷 →
#     载荷不可用/没给才联网」。载荷给了但缺项会明确失败（exit 6），不静默回退成联网。
# 前置：Windows 侧已 wsl --install -d Ubuntu，且发行版内 /etc/wsl.conf 启用了 systemd。
# 拓扑决策：见仓库根 WINDOWS-DECISION.md（本脚本只覆盖形态 A：WSL2 全内）。
# 任一断言不通过就 exit 1 —— 不要绕过，先看输出的「下一步」。
set -euo pipefail

# 源码目录：默认取本脚本所在仓库（<repo>/dist/wsl2/setup.sh → 仓库根），
# 这样把仓库 clone 到 /mnt/c 再跑时也能被下面的 /mnt 守卫拦住，而不是在 install.py 处报 No such file。
SRC="${BRIDGE_SOURCE:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
export FEISHU_BRIDGE_HOME="${BRIDGE_HOME:-$HOME/.feishu-personal-agent}"
BRIDGE_BIN="$FEISHU_BRIDGE_HOME/bin/feishu-bridge"
CONFIG_JSON="$FEISHU_BRIDGE_HOME/config.json"

say()  { printf '\n=== %s ===\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
# 依赖类失败统一 exit 6（install-windows.ps1 的既有语义：6 = 依赖安装失败；1 留给参数/前置错）。
# 两条路都必须打印「下一步」——静默降级不是修复。
die6() { printf '\nERROR: %s\n下一步：%s\n' "$1" "${2:-按上面提示处理后重跑}" >&2; exit 6; }

# --deps-only：只装 apt/node/lark-cli 就退出。给 install-windows.ps1 用 ——
# 干净 WSL 上必须先有 lark-cli 再开登录窗口，否则「先登录、后安装」会死锁在 exit 5。
# --payload <dir>：离线载荷根（可与 --deps-only 同用）。
DEPS_ONLY=0
PAYLOAD_DIR=""
# tailnet / 自上报（2026-12-01）：与 mac 的 install.py 走同一组参数，差一个就是"两台平台不同答案"。
TAILNET_JOIN=0
TAILNET_KS_HOST=""
TAILNET_LABEL=""
TAILNET_HOSTNAME=""
TAILNET_TAG=""
ONBOARD_FILE=""
ENROLL=0
ENROLL_TOKEN_FILE=""
ENROLL_URL=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --deps-only) DEPS_ONLY=1 ;;
    --tailnet-join) TAILNET_JOIN=1 ;;
    --tailnet-ks-host)
      [ "$#" -ge 2 ] || die "参数 --tailnet-ks-host 需要一个 MagicDNS 名"
      TAILNET_KS_HOST="$2"; shift ;;
    --tailnet-ks-host=*) TAILNET_KS_HOST="${1#--tailnet-ks-host=}" ;;
    --tailnet-label)
      [ "$#" -ge 2 ] || die "参数 --tailnet-label 需要一个标签"
      TAILNET_LABEL="$2"; shift ;;
    --tailnet-label=*) TAILNET_LABEL="${1#--tailnet-label=}" ;;
    --tailnet-hostname)
      [ "$#" -ge 2 ] || die "参数 --tailnet-hostname 需要一个主机名"
      TAILNET_HOSTNAME="$2"; shift ;;
    --tailnet-hostname=*) TAILNET_HOSTNAME="${1#--tailnet-hostname=}" ;;
    --tailnet-tag)
      [ "$#" -ge 2 ] || die "参数 --tailnet-tag 需要一个 tag（形如 tag:feishu-kb-client）"
      TAILNET_TAG="$2"; shift ;;
    --tailnet-tag=*) TAILNET_TAG="${1#--tailnet-tag=}" ;;
    --onboard-file)
      [ "$#" -ge 2 ] || die "参数 --onboard-file 需要一个文件"
      ONBOARD_FILE="$2"; shift ;;
    --onboard-file=*) ONBOARD_FILE="${1#--onboard-file=}" ;;
    --enroll) ENROLL=1 ;;
    --enroll-token-file)
      [ "$#" -ge 2 ] || die "参数 --enroll-token-file 需要一个文件路径"
      ENROLL_TOKEN_FILE="$2"; shift ;;
    --enroll-token-file=*) ENROLL_TOKEN_FILE="${1#--enroll-token-file=}" ;;
    --enroll-url)
      [ "$#" -ge 2 ] || die "参数 --enroll-url 需要一个 URL"
      ENROLL_URL="$2"; shift ;;
    --enroll-url=*) ENROLL_URL="${1#--enroll-url=}" ;;
    --payload)
      [ "$#" -ge 2 ] || die "参数 --payload 需要一个目录"
      PAYLOAD_DIR="$2"; shift ;;
    --payload=*) PAYLOAD_DIR="${1#--payload=}" ;;
    --help|-h) sed -n '2,12p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) die "未知参数：$1（支持 --deps-only / --payload <dir> / --tailnet-join / --tailnet-ks-host / --tailnet-label / --tailnet-hostname / --enroll / --enroll-token-file / --enroll-url）" ;;
  esac
  shift
done
export DEPS_ONLY

if [ -n "$PAYLOAD_DIR" ]; then
  # Windows 侧传进来的盘符路径能转就转（wslpath 是 WSL 自带的，不额外依赖）。
  if command -v wslpath >/dev/null 2>&1 && printf '%s' "$PAYLOAD_DIR" | grep -Eq '^[A-Za-z]:'; then
    PAYLOAD_DIR="$(wslpath -a -u "$PAYLOAD_DIR")"
  fi
  [ -d "$PAYLOAD_DIR" ] || die "载荷目录不存在或 WSL 读不到：${PAYLOAD_DIR}（UNC 路径要先在 WSL 里挂载；或去掉 --payload 走联网安装）"
  echo "载荷目录：$PAYLOAD_DIR"
fi
export PAYLOAD_DIR

# 组装给 install.py 的透传参数（**只加显式给了的那几项**，默认一个都不加 → 行为与以前逐字节一致）
# 注意：本脚本 `set -euo pipefail`，所以这里一律用 if（`[ cond ] && cmd` 在条件为假时返回 1 → 直接退出）。
INSTALL_ARGS=()
if [ "$TAILNET_JOIN" = "1" ]; then INSTALL_ARGS+=(--tailnet-join); fi
if [ -n "$TAILNET_KS_HOST" ]; then INSTALL_ARGS+=(--tailnet-ks-host "$TAILNET_KS_HOST"); fi
if [ -n "$TAILNET_LABEL" ]; then INSTALL_ARGS+=(--tailnet-label "$TAILNET_LABEL"); fi
if [ -n "$TAILNET_HOSTNAME" ]; then INSTALL_ARGS+=(--tailnet-hostname "$TAILNET_HOSTNAME"); fi
if [ -n "$TAILNET_TAG" ]; then INSTALL_ARGS+=(--tailnet-tag "$TAILNET_TAG"); fi
if [ -n "$ONBOARD_FILE" ]; then INSTALL_ARGS+=(--onboard-file "$ONBOARD_FILE"); fi
if [ "$ENROLL" = "1" ]; then INSTALL_ARGS+=(--enroll); fi
if [ -n "$ENROLL_TOKEN_FILE" ]; then
  [ -f "$ENROLL_TOKEN_FILE" ] || die "登记令牌文件不存在：${ENROLL_TOKEN_FILE}"
  INSTALL_ARGS+=(--enroll-token-file "$ENROLL_TOKEN_FILE")
fi
if [ -n "$ENROLL_URL" ]; then INSTALL_ARGS+=(--enroll-url "$ENROLL_URL"); fi
export INSTALL_EXTRA_ARGS="${INSTALL_ARGS[*]}"
if [ "${#INSTALL_ARGS[@]}" -gt 0 ]; then
  say "透传给 install.py 的参数：${INSTALL_ARGS[*]}"
fi

say "0. 前置检查"

# 0.1 /mnt 守卫：历史事故来源，直接拒绝。
case "$SRC" in
  /mnt/*)
    warn "拒绝安装：源码目录不能位于 /mnt/*（当前：${SRC}）"
    cat >&2 <<'EOF'
请在 WSL2 的 ext4 家目录里重新克隆，再重跑本脚本：
  cd ~ && git clone <本仓库> ~/feishu-personal-agent
  cd ~/feishu-personal-agent/dist/wsl2 && TARGET_OPEN_ID=ou_xxx bash setup.sh

4 条原因（不是洁癖，是会坏）：
  1) DrvFs 跨盘 I/O 比 ext4 慢一个量级：安装、测试、日志轮转都明显变慢；
  2) Windows 侧没有 POSIX 权限语义：0600/umask/软链在 /mnt 上是模拟的，密钥文件保护失真；
  3) 沙箱（bwrap/landlock）在跨盘路径上行为不确定，workspace-write 可能失效或误拒；
  4) SQLite WAL 在 DrvFs 上多写者可能损坏数据库，且不可回滚。
EOF
    exit 1
    ;;
esac
case "$FEISHU_BRIDGE_HOME" in
  /mnt/*) die "FEISHU_BRIDGE_HOME 不能位于 /mnt/*（当前：${FEISHU_BRIDGE_HOME}）；SQLite/日志必须在 ext4 家目录。" ;;
esac

# 0.2 TARGET_OPEN_ID：首次安装必填；升级/重装按 install.py 的取值顺序沿用 config.json。
if [ "${DEPS_ONLY}" = "1" ]; then
  : # 只装依赖：open_id 在登录之后再要，这里不拦
elif [ -z "${TARGET_OPEN_ID:-}" ]; then
  if [ -f "$CONFIG_JSON" ] && python3 -c 'import json,sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
sys.exit(0 if str(d.get("target_open_id") or "").startswith("ou_") else 1)' "$CONFIG_JSON" 2>/dev/null; then
    echo "未传 TARGET_OPEN_ID：沿用 $CONFIG_JSON 里已有的 target_open_id（升级/重装场景）。"
    unset TARGET_OPEN_ID || true
  else
    warn "首次安装必须显式提供你自己的飞书 open_id"
    cat >&2 <<'EOF'
  TARGET_OPEN_ID=ou_xxx bash setup.sh

取值（在 WSL2 终端里，见 INSTALL-WINDOWS.md §2 第 ③ 步）：
  lark-cli auth login
  lark-cli auth status --json | python3 -c 'import json,sys;print(json.load(sys.stdin)["identities"]["user"]["openId"])'
必须是 ou_ 开头，且等于登录用户的 openId —— 否则 bridge 每 60s 校验失败，authenticated 永远是 false。
EOF
    exit 1
  fi
fi
if [ -n "${TARGET_OPEN_ID:-}" ]; then export TARGET_OPEN_ID; fi

# 0.3 systemd：发行版配置在 /etc/wsl.conf，不是 %USERPROFILE%\.wslconfig。
# 缺 XDG_RUNTIME_DIR 时 systemctl --user 会报 "Failed to connect to bus" 假失败：门禁里显式补上。
if ! command -v systemctl >/dev/null 2>&1 \
   || ! XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" systemctl --user show-environment >/dev/null 2>&1; then
  warn "systemd --user 不可用"
  cat <<'EOF'
systemd 是「发行版」配置，正确位置是 /etc/wsl.conf 的 [boot]，不是 %USERPROFILE%\.wslconfig：

  # 在 Windows PowerShell 里执行：
  wsl -d Ubuntu -- bash -lc 'printf "[boot]\nsystemd=true\n" | sudo tee /etc/wsl.conf'
  wsl --shutdown

  # 再自查（在 Windows PowerShell 里执行，期望输出两行：systemd / USER_SYSTEMD_OK）：
  wsl -d Ubuntu -- bash -lc 'ps -p 1 -o comm=; systemctl --user show-environment >/dev/null && echo USER_SYSTEMD_OK'

注：Ubuntu 23.04+ 的 WSL 镜像默认已开 systemd，先跑上面第三条自查再改配置。
    %USERPROFILE%\.wslconfig 是全局 WSL 设置，[boot] systemd 不属于其中；install-windows.ps1 已不再写它（兜底已删除）。
若 ps -p 1 已经是 systemd 但仍失败：export XDG_RUNTIME_DIR=/run/user/$(id -u) 后重跑（setup.sh 的门禁已自动补该变量）。
EOF
  exit 1
fi

# 0.4 磁盘：Node + lark-cli + release 快照约需 5GB。
AVAIL_KB="$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2{print $4}' || true)"
if [ "${AVAIL_KB:-0}" -lt 5242880 ]; then
  warn "家目录剩余约 $(( ${AVAIL_KB:-0} / 1024 )) MB，建议 ≥5GB（Node + lark-cli + Cursor CLI + release 快照）。"
fi
echo "源码目录：$SRC"
echo "数据目录：$FEISHU_BRIDGE_HOME"
echo "公司个人版：只从公司指定渠道获取安装包；lark-cli config init（应用/域）由管理员受控配置，本人只做 auth login；默认不开启飞书发送。"

say "0.5 公司模型通道（零密钥：只记录路径，不读取或复制其中凭据）"
# 显式值允许前后空格；默认只认本人固定路径。已装的默认通道保留不动（升级不覆盖）。
unset DEEPSEEK_API_KEY
CHANNEL_RAW="${FEISHU_ASSISTANT_CHANNEL_FILE:-}"
CHANNEL_FILE="$(printf '%s' "$CHANNEL_RAW" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
CHANNEL_EXPLICIT=0
if [ -n "$CHANNEL_FILE" ]; then CHANNEL_EXPLICIT=1; fi
CHANNEL_DEFAULT="$HOME/.feishu-personal-agent-channel.json"
if [ -n "$CHANNEL_FILE" ]; then
  case "$CHANNEL_FILE" in
    "~/"*) CHANNEL_FILE="$HOME/${CHANNEL_FILE#\~/}" ;;
  esac
  if [ -L "$CHANNEL_FILE" ] || { [ -e "$CHANNEL_FILE" ] && [ ! -f "$CHANNEL_FILE" ]; }; then
    die "公司模型通道不能是链接或特殊文件：${CHANNEL_FILE}。请让 IT 放一份本人专用的普通文件。"
  fi
  [ -f "$CHANNEL_FILE" ] && [ -r "$CHANNEL_FILE" ] \
    || die "找不到公司模型通道文件：${CHANNEL_FILE}。请让 IT 把本人专用的通道配置放到该路径，或取消 FEISHU_ASSISTANT_CHANNEL_FILE 后重试；不要复制同事的配置。"
  export FEISHU_ASSISTANT_CHANNEL_FILE="$CHANNEL_FILE"
  echo "公司模型通道：使用显式指定的本人文件（凭据由 DSH 引用，本脚本不读取内容）"
elif [ "$CHANNEL_EXPLICIT" = "0" ] && [ -L "$CHANNEL_DEFAULT" ]; then
  die "公司模型通道不能是链接：${CHANNEL_DEFAULT}。请让 IT 放一份本人专用的普通文件。"
elif [ "$CHANNEL_EXPLICIT" = "0" ] && [ -f "$CHANNEL_DEFAULT" ]; then
  if [ -f "$CONFIG_JSON" ]; then
    echo "已安装：保留现有模型通道（需要更新时再显式设置 FEISHU_ASSISTANT_CHANNEL_FILE）。"
  else
    export FEISHU_ASSISTANT_CHANNEL_FILE="$CHANNEL_DEFAULT"
    echo "公司模型通道：使用本人默认配置（凭据由 DSH 引用，本脚本不读取内容）"
  fi
else
  echo "未找到公司模型通道文件；若安装时提示缺少模型通道，请让 IT 准备 ~/.feishu-personal-agent-channel.json（本人专用）。"
fi

say "1. 基础依赖（python3 sqlite3 curl ca-certificates git npm）"
# 判据是「命令能不能跑」，不是 dpkg 认不认：
#   · 离线路径里 npm 由 Node 官方 tarball 带进 /usr/local/bin，dpkg 永远不认识它；
#   · 安装器 E 阶段断言的也是 command -v —— 同一事实只能有一个判据。
# dpkg -s 只在「这个 deb 要不要装」时有意义，**不要**拿它当最终判据（nodejs / npm 尤其不行）。
APT_CMDS="python3 sqlite3 curl git"
CA_BUNDLE="/etc/ssl/certs/ca-certificates.crt"   # ca-certificates 没有同名命令，它的产物就是这份 bundle
probe_missing_cmds() {
  # 打印当前还缺的命令（空格分隔；空 = 齐了）。含 npm：它影响「要不要做这一步」。
  probe_out=""
  for probe_cmd in $APT_CMDS; do
    command -v "$probe_cmd" >/dev/null 2>&1 || probe_out="$probe_out $probe_cmd"
  done
  command -v npm >/dev/null 2>&1 || probe_out="$probe_out npm"
  [ -f "$CA_BUNDLE" ] || probe_out="$probe_out ca-certificates"
  printf '%s' "${probe_out# }"
}
probe_missing_hard() {
  # 这一步**必须自己**解决的缺项：不含 npm。原因：离线路径里 npm 由第 2 步的 Node 官方
  # tarball 带进 /usr/local/bin，apt 侧没有对应 deb（也不该为它去联网）。
  probe_out=""
  for probe_cmd in $APT_CMDS; do
    command -v "$probe_cmd" >/dev/null 2>&1 || probe_out="$probe_out $probe_cmd"
  done
  [ -f "$CA_BUNDLE" ] || probe_out="$probe_out ca-certificates"
  printf '%s' "${probe_out# }"
}
apt_missing="$(probe_missing_cmds)"
if [ -z "$apt_missing" ]; then
  echo "DEPS source=skip step=apt reason=already"
  echo "apt 基础依赖已齐（python3 sqlite3 curl git npm ca-certificates；跳过）"
else
  echo "缺少：$apt_missing"
  payload_debs=()
  if [ -n "$PAYLOAD_DIR" ]; then
    shopt -s nullglob
    payload_debs=("$PAYLOAD_DIR"/apt/*.deb)
    shopt -u nullglob
  fi
  if [ "${#payload_debs[@]}" -gt 0 ]; then
    # 先整批 dpkg -i。只有「装完仍缺」时才动依赖修复（apt-get -f）——全新镜像可能连
    # apt lists 都没有，apt 会直接拒，所以它不是主路径、只是补齐依赖的最后一步。
    if ! sudo dpkg -i "${payload_debs[@]}"; then
      warn "dpkg -i 未能一次装完（常见于依赖顺序）"
    fi
    hash -r 2>/dev/null || true
    still_cmds="$(probe_missing_hard)"
    if [ -n "$still_cmds" ]; then
      warn "dpkg -i 之后仍缺：$still_cmds —— 尝试用本地缓存补齐依赖（--no-download，不联网）"
      if ! sudo apt-get -y -f install --no-download; then
        die6 "离线安装 apt 基础依赖失败：dpkg -i 后仍缺 ${still_cmds}，且 apt-get -f install --no-download 也失败" \
             "把缺的 .deb 及其依赖补进 payload/apt/ 后重跑（全新镜像没有 apt lists，apt-get 补依赖可能直接报错）；或去掉 --payload 走联网安装"
      fi
    fi
    echo "DEPS source=payload step=apt"
  else
    if [ -n "$PAYLOAD_DIR" ]; then warn "载荷里没有 apt/*.deb：本步改走 apt-get（联网）"; fi
    # 联网兜底也失败时必须落回 exit 6（依赖安装失败的唯一退出码），不能漏成 apt 的 100。
    sudo apt-get update -qq \
      || die6 "apt-get update 失败（联网兜底也失败了）" "检查网络或 apt 源；离线请把 deb 放进 payload/apt/"
    sudo apt-get install -y -qq python3 sqlite3 curl ca-certificates git npm \
      || die6 "apt-get install 基础依赖失败" "检查 apt 源与网络后重跑；离线请把 deb 放进 payload/apt/"
    echo "DEPS source=online step=apt"
  fi
  hash -r 2>/dev/null || true
  # 复验用 command -v / bundle 文件（不是 dpkg -s）：npm 可能来自 Node tarball。
  hard_still=""
  for probe_cmd in $APT_CMDS; do
    command -v "$probe_cmd" >/dev/null 2>&1 || hard_still="$hard_still $probe_cmd"
  done
  [ -f "$CA_BUNDLE" ] || hard_still="$hard_still ca-certificates"
  if [ -n "$hard_still" ]; then
    die6 "apt 基础依赖仍缺：${hard_still# }" "补齐 payload/apt/*.deb（或联网安装）后重跑"
  fi
  if ! command -v npm >/dev/null 2>&1; then
    warn "npm 还不在 PATH 里：交给第 2 步的 Node（载荷 tarball / NodeSource 都自带 npm），那里是硬断言"
  fi
fi

say "2. Node 版本（lark-cli 需要 >= 18）"
# npm 也算进去：只有 node 没有 npm 时（Ubuntu 的 apt nodejs 不带 npm）同样必须补装，
# 否则 E 阶段的 `command -v npm` 断言会在几十分钟后才炸。
NODE_MAJOR=$(node -v 2>/dev/null | sed 's/^v\([0-9]*\).*/\1/' || echo 0)
if [ "${NODE_MAJOR:-0}" -ge 18 ] && command -v npm >/dev/null 2>&1; then
  echo "DEPS source=skip step=node reason=already"
  echo "Node 已达标：$(node -v)（npm $(command -v npm)）（跳过）"
else
  node_tar=""
  if [ -n "$PAYLOAD_DIR" ]; then
    shopt -s nullglob
    node_tars=("$PAYLOAD_DIR"/node/node-*.tar.xz)
    shopt -u nullglob
    node_tar="${node_tars[0]:-}"
  fi
  if [ -n "$node_tar" ]; then
    echo "用载荷里的 Node：$node_tar"
    if command -v xz >/dev/null 2>&1; then
      if ! sudo tar -xJf "$node_tar" -C /usr/local --strip-components=1; then
        die6 "解压 Node 载荷失败：$node_tar" "核对 payload/SHA256SUMS（Get-FileHash）后重跑"
      fi
    else
      # 最小镜像不一定带 xz-utils。这不是另一套安装逻辑：同一个 tar.xz，换一个解压器
      # （python3 镜像自带，且 lzma 是标准库）。
      warn "系统没有 xz，用 python3 的 lzma 解同一个 tar.xz"
      if ! sudo python3 - "$node_tar" <<'PY'
import sys
import tarfile

path = sys.argv[1]
with tarfile.open(path, 'r:xz') as archive:
    members = []
    for member in archive.getmembers():
        parts = member.name.split('/', 1)
        if len(parts) < 2 or not parts[1]:
            continue
        member.name = parts[1]
        members.append(member)
    try:
        # 3.12 起建议显式声明安全策略；老版本没有该参数就退回默认行为。
        archive.extractall('/usr/local', members=members, filter='data')
    except TypeError:
        archive.extractall('/usr/local', members=members)
PY
      then
        die6 "用 python3 解压 Node 载荷失败：$node_tar" "把 xz-utils 加进 payload/apt/；或核对 Node 包完整性后重跑"
      fi
    fi
    hash -r 2>/dev/null || true
    echo "DEPS source=payload step=node"
  else
    if [ -n "$PAYLOAD_DIR" ]; then warn "载荷里没有 node/node-*.tar.xz：本步改走 NodeSource（联网）"; fi
    echo "当前 node 版本过低（或缺 npm），安装 Node 22（NodeSource）"
    curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - \
      || die6 "NodeSource 安装脚本取不到/执行失败（联网兜底也失败了）" "检查网络或代理后重跑；离线包请把 Node 放进 payload/node/"
    sudo apt-get install -y -qq nodejs \
      || die6 "apt-get install nodejs 失败" "检查 apt 源与网络后重跑"
    hash -r 2>/dev/null || true
    echo "DEPS source=online step=node"
  fi
  # 硬门禁：Node >= 18 且 npm 可用（lark-cli 两个都要）。
  NODE_MAJOR=$(node -v 2>/dev/null | sed 's/^v\([0-9]*\).*/\1/' || echo 0)
  if [ "${NODE_MAJOR:-0}" -lt 18 ]; then
    die6 "装完 Node 仍低于 18（当前 $(node -v 2>/dev/null || echo missing)）" \
         "核对 payload/node/node-*.tar.xz 是 linux-x64 且完整（payload/SHA256SUMS）后重跑"
  fi
  if ! command -v npm >/dev/null 2>&1; then
    die6 "装完 Node 仍找不到 npm（当前 $(node -v 2>/dev/null || echo missing)）" \
         "载荷 tarball 应自带 bin/npm；缺了就换完整的 node-v*-linux-x64.tar.xz 后重跑"
  fi
fi

say "3. 安装 lark-cli（飞书官方 CLI，正确包名 @larksuite/cli）"
# 旧版本这里把组织名写成 @larksuiteoapi（正确组织名是 @larksuite），该包在 npm 上 404，配合 set -e 会中断整条安装。
if command -v lark-cli >/dev/null 2>&1; then
  echo "DEPS source=skip step=lark-cli reason=already"
  echo "lark-cli 已安装：$(command -v lark-cli)（跳过）"
else
  lark_tar=""
  if [ -n "$PAYLOAD_DIR" ]; then
    shopt -s nullglob
    lark_tars=("$PAYLOAD_DIR"/npm/lark-cli-*.tar.gz)
    shopt -u nullglob
    lark_tar="${lark_tars[0]:-}"
  fi
  if [ -n "$lark_tar" ]; then
    echo "用载荷里的 lark-cli：$lark_tar"
    # 载荷是「预装好的 npm 全局树」，布局与 /usr/local 一致：bin/lark-cli + lib/node_modules/@larksuite/cli。
    if ! sudo tar -xzf "$lark_tar" -C /usr/local; then
      die6 "解压 lark-cli 载荷失败：$lark_tar" "核对 payload/SHA256SUMS 后重跑"
    fi
    hash -r 2>/dev/null || true
    if ! command -v lark-cli >/dev/null 2>&1; then
      die6 "载荷解压后找不到 lark-cli（期望 /usr/local/bin/lark-cli）" \
           "检查 tarball 布局：应含 bin/lark-cli 与 lib/node_modules/@larksuite/cli"
    fi
    if ! lark-cli --version >/dev/null 2>&1; then
      die6 "lark-cli --version 执行失败（载荷里的 npm 树不完整，或 Node < 18）" \
           "核对 payload/npm 与 payload/node 是否配套，然后重跑"
    fi
    echo "DEPS source=payload step=lark-cli"
  else
    if [ -n "$PAYLOAD_DIR" ]; then warn "载荷里没有 npm/lark-cli-*.tar.gz：本步改走 npm install（联网）"; fi
    if ! sudo npm install -g @larksuite/cli; then
      warn "npm install -g @larksuite/cli 失败"      cat >&2 <<'EOF'
KNOWN ISSUE：若上面是 404，旧版脚本把包名写成了 `@larksuiteoapi` + `/lark-cli`（该组合 npm 上不存在），正确包名是 @larksuite/cli。
按下面三条排查，不要自己换包名或换方案（见 WINDOWS-DECISION.md「不要做的 6 件事」）：
  1) 包名：npm view @larksuite/cli version        # 正常应打印版本号，如 1.0.98
  2) 代理/私有镜像：npm config get registry
     若配了镜像，确认镜像里有这个包，或直连官方源：
     sudo npm install -g @larksuite/cli --registry https://registry.npmjs.org
  3) Node 版本：node -v                           # 必须 >= 18（第 2 步已尝试升级）
仍失败就把这三条的输出原样贴出来报告。
EOF
      exit 6
    fi
    # npm 把 shim 装到全局 bin 目录后要清掉 bash 的命令缓存（前面刚查过「没有」，
    # 不清缓存的话同一个路径下的新文件还会被当成不存在）。
    hash -r 2>/dev/null || true
    if ! command -v lark-cli >/dev/null 2>&1; then
      warn "装完却找不到 lark-cli（npm 全局 bin 不在 PATH 里）"
      cat >&2 <<'EOF'
排查三条（不要绕过）：
  1) 包名是否正确：npm ls -g --depth=0 | grep -i lark      # 期望 @larksuite/cli
  2) npm 全局 bin 是否在 PATH：npm bin -g 2>/dev/null || npm config get prefix
     若是 /usr/local/bin 之外，把该目录加进 PATH 后重开终端
  3) Node 版本：node -v（<18 时装出来的 shim 可能不可用）
EOF
      exit 6
    fi
    echo "DEPS source=online step=lark-cli"
  fi
fi
export LARK_BINARY="$(command -v lark-cli)"
LARK_VERSION="$(lark-cli --version 2>/dev/null | head -n 1 || true)"
echo "lark-cli: $LARK_BINARY ${LARK_VERSION:-（--version 无输出，继续）}"

if [ "${DEPS_ONLY}" = "1" ]; then
  say "依赖就绪（--deps-only）"
  echo "lark-cli: $(command -v lark-cli)"
  cat <<'EOF'
下一步（Windows 安装器会自动接上，手工跑时按这两步）：
  lark-cli auth login                                            # 登录（需要交互窗口）
  lark-cli auth status --json | python3 -c 'import json,sys;print(json.load(sys.stdin)["identities"]["user"]["openId"])'
然后重跑：TARGET_OPEN_ID=ou_xxx bash setup.sh
EOF
  exit 0
fi

# 桌面试点只用 WSL 本人账号的直接调用。复用安装器判据，不碰旧服务。
say "3.5 检查公司网关和本人的模型凭据"
LARK_OPEN_ID="$(cd "$SRC" && python3 -B - "$FEISHU_BRIDGE_HOME" <<'PYMODEL'
from pathlib import Path
import sys
import install
from bridge import access, company, assistant_login, host
home = Path(sys.argv[1])
try:
    cfg = install._read_config(home / 'config.json')
    install._dsh_binary()
    company.provision(home, cfg, True)
    binary = host.default_lark_binary()
    if access.private(cfg):
        owner = assistant_login.verify_profile(cfg['assistant_channel'],binary)
    else:
        _,owner = assistant_login.local_status(binary)
    if not owner or cfg.get('target_open_id') not in (None, '', owner):
        raise ValueError('飞书登录未完成或与已有工作台账号不匹配。')
    print(owner)
except (OSError, ValueError, RuntimeError) as error:
    raise SystemExit(str(error))
PYMODEL
)" || die "请核对本人的飞书登录、DSH 与公司通道，原服务未切换。"
say "4. 核对个人账号"
if [ -n "${TARGET_OPEN_ID:-}" ] && [ "$TARGET_OPEN_ID" != "$LARK_OPEN_ID" ]; then
  die "登录账号和指定账号不一致，原服务未切换。"
fi
export TARGET_OPEN_ID="$LARK_OPEN_ID"

say "5. 确认 lark-cli 可用（桥不需要 Cursor：内置 analyst 已删除，回复由外部消费者负责）"
# 以前的这一步会用 curl 装 cursor-agent，装不上就整机安装失败。现在桥里没有任何生成器，
# 所以这里只确认 lark-cli 在（发送/读取都靠它），不再安装、也不再因 cursor-agent 失败中断。
if [ ! -x "$LARK_BINARY" ] && ! command -v lark-cli >/dev/null 2>&1; then
  warn "lark-cli 不可执行：$LARK_BINARY"
  cat >&2 <<'EOF'
桥只负责收发，lark-cli 是唯一的硬依赖（发送/读取都靠它）。
  先登录：lark-cli auth login
装完还要接一个外部消费者，否则没人回答：dist/wsl2/wsl/install-dsh-consumer.sh
EOF
  exit 1
fi

say "6. 安装 bridge（先写用户级 systemd unit；WSL2 由随后的 finalize-systemd.sh 改成系统级）"
# 先开 linger，确保 install 时的 systemctl --user enable 与登录前启动都可用。
if command -v loginctl >/dev/null; then
  sudo loginctl enable-linger "$USER" || warn "loginctl enable-linger 失败，开机自启可能不可用（稍后可手动重试）"
fi
# 退出码：0 = 已装并激活；3 = 代码已提交但没跑起来（激活失败）；其它 = 前置检查/构建失败。
# 3 不在这里 die —— WSL2 的系统级 unit 由随后的 D 托管（finalize-systemd.sh）真正 enable/restart，
# 但必须说出来，否则又回到"装完没人知道它没在跑"。
install_rc=0
FEISHU_PERSONAL_SETUP=1 python3 "$SRC/install.py" "${INSTALL_ARGS[@]}" || install_rc=$?
if [ "$install_rc" -eq 3 ]; then
  say "install.py 已提交代码但未能自行激活（exit 3）：D 托管阶段会负责真正启动"
elif [ "$install_rc" -ne 0 ]; then
  die "install.py 失败（exit ${install_rc}）：代码没有提交，修好后重跑本脚本"
fi

say "7. 启用并启动服务"
[ -x "$BRIDGE_BIN" ] || die "找不到 ${BRIDGE_BIN}：第 6 步 install.py 没成功，请回看那一步的报错。"
"$BRIDGE_BIN" start

say "7.5 装两个消费者（回话端 + 干活端）——装完就启动，并等它们真的登记"
# 为什么合并进安装器：2026-11-20 真机验收时，回话端「enable 了但没 start」（桥在跑、没人回话），
# 干活端单元干脆是手写的。判据只有一条：consumer status 里两个都 live。
WSL_DIR="$SRC/dist/wsl2/wsl"
[ -f "$WSL_DIR/install-dsh-consumer.sh" ] || die "缺 $WSL_DIR/install-dsh-consumer.sh：源码树不完整"
[ -f "$WSL_DIR/install-dsh-worker.sh" ] || die "缺 $WSL_DIR/install-dsh-worker.sh：源码树不完整"
consumer_rc=0
sudo bash "$WSL_DIR/install-dsh-consumer.sh" --user "$USER" || consumer_rc=$?
if [ "$consumer_rc" -ne 0 ]; then
  die "回话端安装/启动失败（exit ${consumer_rc}）：按上面 DSH_CONSUMER_FAIL 的下一步处理后重跑"
fi
worker_rc=0
sudo bash "$WSL_DIR/install-dsh-worker.sh" --user "$USER" || worker_rc=$?
if [ "$worker_rc" -ne 0 ]; then
  die "干活端安装/启动失败（exit ${worker_rc}）：按上面 DSH_WORKER_FAIL 的下一步处理后重跑"
fi

say '8. 验收（任一断言不通过就 exit 1；安装没完成 ≠ 差不多能用）'
# status.json 只由心跳循环写（heartbeat_seconds 默认 3），start 后立刻读只会得到空对象；
# 因此先轮询最多 30 秒等 process_running 变 true，再交给下面的断言逐项检查失败原因。
STATUS_TMP="$(mktemp)"
for _ in $(seq 1 30); do
  "$BRIDGE_BIN" status >"$STATUS_TMP" 2>&1 || true
  python3 -c 'import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if data.get("process_running") is True else 1)' "$STATUS_TMP" && break
  sleep 1
done
cat "$STATUS_TMP"

CONSUMERS_TMP="$(mktemp)"
WORKER_CHECK_TMP="$(mktemp)"
trap 'rm -f "$STATUS_TMP" "$CONSUMERS_TMP" "$WORKER_CHECK_TMP"' EXIT
"$BRIDGE_BIN" consumer status >"$CONSUMERS_TMP" 2>&1 || true
sudo -u "$USER" -H env "HOME=$HOME" "PATH=/usr/local/bin:/usr/bin:/bin:/mnt/c/WINDOWS/system32:/mnt/c/WINDOWS" \
  python3 "$FEISHU_BRIDGE_HOME/current/dsh-worker.py" --home "$FEISHU_BRIDGE_HOME" --check \
  >"$WORKER_CHECK_TMP" 2>&1 || true

python3 - "$STATUS_TMP" "$FEISHU_BRIDGE_HOME" "${TARGET_OPEN_ID:-}" "$SRC" "$CONSUMERS_TMP" "$WORKER_CHECK_TMP" <<'PY'
import json
import os
import stat
import subprocess
import sys

status_path, home, target, src = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
consumers_path, worker_check_path = sys.argv[5], sys.argv[6]
problems = []


def fail(what, next_step):
    problems.append((what, next_step))


try:
    data = json.load(open(status_path, encoding='utf-8'))
except Exception as exc:  # noqa: BLE001 - 不是 JSON 就是失败
    print('FAIL 无法解析 `feishu-bridge status` 的 JSON：%s' % exc)
    print('下一步：看 %s/bridge.log 里的第一个 Traceback。' % home)
    sys.exit(1)

if data.get('process_running') is not True:
    fail('process_running != true（服务进程没起来）',
         '在 WSL2 终端执行 systemctl --user list-units | grep -i feishu，再看 %s/bridge.log' % home)
if data.get('authenticated') is not True:
    fail('authenticated != true（lark-cli 没登录，或登录账号不是 config 里的 target_open_id）',
         'lark-cli auth login → lark-cli auth status --json 取 identities.user.openId → 与 %s/config.json 的 target_open_id 比对' % home)

workers = data.get('workers') or {}
# worker 名单只能有一个答案：它由代码定义（bridge/service.py:WORKER_NAMES），run() 用它起线程。
# 这里抄一份，worker 一增减就会把健康的机器报成"线程已退出"（2026-11-05 真机踩过一次）。
sys.path.insert(0, src)
try:
    from bridge.service import WORKER_NAMES
except Exception as exc:  # noqa: BLE001 - 树不完整就是安装没完成，不静默降级
    fail('读不到代码里的 worker 名单（%s/bridge/service.py）：%s' % (src, exc),
         '代码没同步完整：确认第 6 步 install.py 成功后重跑本脚本；不要只看 status 里有 workers 就当过了')
    WORKER_NAMES = ()
for name in WORKER_NAMES:
    if workers.get(name) is not True:
        fail('worker %s 不是 true（线程已退出）' % name,
             '看 %s/bridge.log 里该线程的 Traceback，修完执行 feishu-bridge restart' % home)

open_id = None
try:
    disk = json.load(open(home + '/status.json', encoding='utf-8'))
    open_id = (disk.get('identity') or {}).get('openId')
except Exception as exc:  # noqa: BLE001
    fail('读不到 %s/status.json 的 identity.openId：%s' % (home, exc),
         '服务还没写过 status.json：先确认 collector 线程活着（上面 workers 检查）')

cfg_target = target
try:
    cfg = json.load(open(home + '/config.json', encoding='utf-8'))
    cfg_target = cfg.get('target_open_id') or target
except Exception:
    pass

if open_id:
    if not str(open_id).startswith('ou_'):
        fail('identity.openId 不是 ou_ 开头：%r' % open_id,
             '重新 lark-cli auth login，确认登录的是个人账号')
    elif cfg_target and open_id != cfg_target:
        fail('身份不是你本人：status.json identity.openId=%s，config target_open_id=%s' % (open_id, cfg_target),
             '用你自己的 open_id 重装（首次安装必须传）：TARGET_OPEN_ID=ou_xxx bash setup.sh')

# ---- 两个消费者必须都 live（"装了不启动"不算安装完成） --------------------
def consumer_rows():
    try:
        return json.load(open(consumers_path, encoding='utf-8')).get('consumers') or []
    except Exception as exc:  # noqa: BLE001
        fail('读不到 consumer status：%s' % exc,
             '跑 %s/bin/feishu-bridge consumer status 看原始输出（这一步不能"看起来成功"）' % home)
        return []


rows = consumer_rows()
installed = data.get('installed_release')
if not installed or installed != data.get('running_release'):
    fail('桥的运行版本与安装版本不符或未上报', '重启桥并核对 feishu-bridge status')
for name, hint, unit in (('dsh-main', '回话端', 'io.feishu-agent.dsh-consumer'),
                         ('dsh-worker', '干活端', 'io.feishu-agent.dsh-worker')):
    row = next((r for r in rows if r.get('consumer') == name), None)
    if row is None:
        fail('%s %s 没登记（consumer status 里没有这一行）' % (hint, name),
             'sudo systemctl status %s --no-pager；没装就跑 dist/wsl2/wsl/install-%s.sh --user $(whoami)'
             % (unit, unit.rsplit('.', 1)[-1]))
    elif row.get('role') != ('worker' if name == 'dsh-worker' else 'replier') or row.get('running_release') != installed:
        fail('%s %s 角色或启动版本不符' % (hint, name), 'sudo systemctl restart %s' % unit)
    elif row.get('live') is not True:
        fail('%s %s 已登记但 live != true（进程没在领事件）' % (hint, name),
             'sudo journalctl -u %s -n 50 --no-pager' % unit)

# ---- 干活端自检必须过 ------------------------------------------------------
try:
    check_text = open(worker_check_path, encoding='utf-8').read()
except Exception:
    check_text = ''
if '干活端可用' not in check_text or 'FAIL' in check_text:
    first_fail = next((ln.strip() for ln in check_text.splitlines() if 'FAIL' in ln),
                      (check_text.splitlines() or [''])[0])
    fail('干活端自检没过：%s' % first_fail,
         'python3 %s/current/dsh-worker.py --home %s --check（按第一条 FAIL 行修；'
         'Windows 上最常见是 worker.work_root 没指到 /mnt/<盘符>/...）' % (home, home))

if problems:
    print('\n验收未通过（%d 项）：' % len(problems))
    for i, (what, nxt) in enumerate(problems, 1):
        print('  %d) %s' % (i, what))
        print('     下一步：%s' % nxt)
    print('\n这是安装没完成，不是"差不多能用"。不要绕过或另造方案，把上面输出原样贴出来报告。')
    sys.exit(1)

# ---- 身份：一台机器一种身份；as_bot 的 sidecar 必须真的在跑 ----------------
try:
    with open(home + '/config.json', encoding='utf-8') as handle:
        identity_cfg = (json.load(handle).get('identity') or {})
except Exception:
    identity_cfg = {}
identity_mode = (identity_cfg.get('mode') or 'user')

def unit_active(name):
    for argv in (['systemctl', '--user', 'is-active', name], ['systemctl', 'is-active', name]):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return True
    return False

if identity_mode == 'bot':
    if unit_active('io.feishu-agent.identity-sidecar'):
        print('身份 sidecar（as_bot 长连接）：active')
    else:
        fail('as_bot 的 sidecar 没在跑（长连接收不到事件，等于没人回话）',
             'systemctl --user status io.feishu-agent.identity-sidecar --no-pager；'
             '没装就重跑 install.py --identity-mode bot --bot-app-id ... --bot-app-secret-file ...')
    # sidecar 把事件 POST 给回环 ingest 网关；网关没起 = 事件到了也进不了桥（"机器人不回话"）。
    if unit_active('io.feishu-agent.ingest-gateway'):
        print('ingest 网关（sidecar → 桥的唯一入口）：active')
    else:
        fail('as_bot 的 ingest 网关没在跑（sidecar 发的事件送不进桥，表现为机器人不回话）',
             'systemctl --user status io.feishu-agent.ingest-gateway --no-pager；'
             '没装就重跑 install.py --identity-mode bot（安装器会自动起它并生成 gateway-token）')
    token_file = os.path.join(home, 'gateway-token')
    if os.path.isfile(token_file):
        mode_bits = stat.S_IMODE(os.stat(token_file).st_mode)
        if mode_bits & 0o077:
            fail('gateway-token 权限过宽（%o，应为 600）' % mode_bits,
                 'chmod 600 %s；文件里是 sidecar 与网关的共享 token' % token_file)
        else:
            print('gateway-token：存在且 0600')
    else:
        fail('缺少 %s（sidecar 启动就要求它可读）' % token_file,
             '重跑 install.py --identity-mode bot，安装器会生成它')
elif unit_active('io.feishu-agent.identity-sidecar'):
    # 硬原则：一台机器一种身份。user 模式下 sidecar 还在跑 = 两个通道同时收事件。
    fail('user 模式下 sidecar 仍在运行（一台机器只能有一种身份）',
         '跑 install.py --identity-mode user 让它退场；再确认 systemctl --user is-active '
         'io.feishu-agent.identity-sidecar 为空')
if identity_mode == 'user' and unit_active('io.feishu-agent.ingest-gateway'):
    fail('user 模式下 ingest 网关仍在运行（它只服务 as_bot 的 sidecar）',
         '跑 install.py --identity-mode user 让它退场；再确认 systemctl --user is-active '
         'io.feishu-agent.ingest-gateway 为空')

print('\n验收通过：authenticated=true、worker 全 true（%s）、两个消费者都 live（dsh-main/dsh-worker）、干活端自检过、identity.openId=%s == config target_open_id。' % ('/'.join(WORKER_NAMES), open_id))
PY

say "完成：里程碑与后续"
cat <<'EOF'
M1 systemd OK（第 0 步） → M2 lark-cli 已登录（第 3–4 步） → M3 服务 active（第 7 步）
→ M4 两个消费者都 live（第 7.5 步：回话端 dsh-main + 干活端 dsh-worker）
→ M5 飞书 @ 一次只回一条（INSTALL-WINDOWS.md §7）。

装完就是"能用"的状态：三个单元（bridge / dsh-consumer / dsh-worker）都已 enable 并 running，
两个消费者都登记为 live。想复核就重跑这一条（只读，不改系统）：
  sudo bash ~/feishu-personal-agent/dist/wsl2/wsl/check-consumers.sh --user "$USER"

日常开关（WSL2 终端里，用绝对路径）：
  /home/$USER/.local/bin/feishu-bridge resume      # 打开自动回复（sending_enabled=true）
  /home/$USER/.local/bin/feishu-bridge pause       # 暂停

开机自启：本脚本已试 sudo loginctl enable-linger "$USER"（仅用户级 unit 需要；WSL2 的托管由 finalize-systemd.sh 用系统级 unit + holder 完成）。
消费者怎么接：INSTALL-WINDOWS.md §6。Windows 拓扑决策：WINDOWS-DECISION.md。
EOF
