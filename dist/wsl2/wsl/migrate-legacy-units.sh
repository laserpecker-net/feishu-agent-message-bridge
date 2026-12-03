#!/usr/bin/env bash
# 把旧命名的 systemd unit 迁到新名字：删掉任何**名字里带 feishu、但不是 io.feishu-agent.\*** 的
# unit / timer，以及 user 目录里的 enable 链接。
#
# 为什么必须删（两条独立的理由，都要）：
#   1. 旧 unit 名里有安装器作者的真实姓名拼音 —— 个人信息被写进了系统命名，换人装机后还挂在机器上；
#   2. 旧 unit 还在 enabled/active 时会和新 unit 抢同一个 home：双采集、重复回复、升级后"跑的到底
#      是哪份代码"说不清（`docs/HISTORY.md` §7 记录过同类事故）。
#
# 判据不是"列一张旧名字清单"（那等于把姓名拼音写回仓库），而是**按形态识别**：带 feishu 且不以
# 新前缀开头。这样对任何历史版本的命名都成立，也不需要知道上一个人叫什么。
#
# 用法：
#   sudo bash migrate-legacy-units.sh            # 清理系统级 + 当前用户的 user 级 unit
#   sudo bash migrate-legacy-units.sh --check    # 只报数，不改（有遗留则退出码 3）
#   sudo bash migrate-legacy-units.sh --user <名字>   # 指定"谁的用户级目录"（默认 $SUDO_USER）
#   bash migrate-legacy-units.sh --dir /tmp/x --dir /tmp/y   # 测试用：只看给定目录
set -u

NEW_PREFIX="io.feishu-agent."
CHECK_ONLY=0
ROOTS=()
CUSTOM_DIRS=0
while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK_ONLY=1; shift ;;
    --user) MIGRATE_USER="${2:-}"; shift 2 ;;
    --dir) ROOTS+=("${2:-}"); CUSTOM_DIRS=1; shift 2 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
if [ "${#ROOTS[@]}" -eq 0 ]; then
  # root 的 $HOME 是 /root：直接用它只会清系统级目录，verify 报的那些**用户级**遗留
  # 永远清不掉（脚本被 sudo 调用，这正是文档推荐的方式）。所以按"谁的用户目录"取 home：
  # 优先 $SUDO_USER，其次 --user，最后才是当前 $HOME。
  TARGET_USER="${SUDO_USER:-${MIGRATE_USER:-}}"
  if [ -n "$TARGET_USER" ]; then
    TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
  fi
  [ -n "${TARGET_HOME:-}" ] || TARGET_HOME="$HOME"
  ROOTS=("/etc/systemd/system" "$TARGET_HOME/.config/systemd/user")
fi

say() { printf 'MIGRATE %s\n' "$*"; }
# --dir 是测试模式：只动给定目录，不碰 systemd、也不要 sudo。
if [ "$(id -u)" -eq 0 ] || [ "$CUSTOM_DIRS" -eq 1 ]; then PRIV=""; else PRIV="sudo"; fi

legacy=()
for dir in "${ROOTS[@]}"; do
  [ -d "$dir" ] || continue
  for f in "$dir"/*feishu*.service "$dir"/*feishu*.timer "$dir"/*feishu*.socket; do
    [ -e "$f" ] || continue
    base="$(basename "$f")"
    case "$base" in "$NEW_PREFIX"*) continue ;; esac
    legacy+=("$f")
  done
  for wants in "$dir"/*.wants; do
    [ -d "$wants" ] || continue
    for l in "$wants"/*feishu*; do
      [ -e "$l" ] || continue
      case "$(basename "$l")" in "$NEW_PREFIX"*) continue ;; esac
      legacy+=("$l")
    done
  done
done

if [ "$CHECK_ONLY" -eq 1 ]; then
  say "legacy_count=${#legacy[@]}"
  if [ "${#legacy[@]}" -gt 0 ]; then
    for f in "${legacy[@]}"; do say "legacy $f"; done
    exit 3
  fi
  exit 0
fi

for f in "${legacy[@]}"; do
  base="$(basename "$f")"
  case "$f" in
    *.wants/*) $PRIV rm -f "$f" || true ;;
    *) $PRIV systemctl disable --now "$base" >/dev/null 2>&1 || true
       $PRIV rm -f "$f" || true ;;
  esac
  say "removed $f"
done
if [ "${#legacy[@]}" -gt 0 ]; then
  $PRIV systemctl daemon-reload >/dev/null 2>&1 || true
fi
say "clean_count=${#legacy[@]}"
