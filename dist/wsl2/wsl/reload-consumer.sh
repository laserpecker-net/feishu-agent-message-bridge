#!/usr/bin/env bash
# 换 release 之后，让**已经装了**的 DSH 消费者重启到新代码。幂等，只重启不重写 unit。
#
# 为什么需要单独一件事：消费者从 `current/dsh-consumer.py` 启动，和 bridge 一样在 import 时
# 把 release 定死；换完 release 不重启进程，它就一直跑旧代码。真实事故：某次修复上线后，
# 同事机的 bridge 已经换成新 release，消费者却还是 3 小时前那个 pid —— 于是
# "升级成功"只对 bridge 成立，回复链路（消费者）还在跑旧代码（docs/HISTORY.md §4 同款陷阱）。
#
# 为什么只有这一份实现：**两条路径都要重载消费者**——首次安装走 finalize-systemd.sh（D 托管，
# root），升级走 upgrade.sh（普通用户）。各写一遍"要不要重启、怎么重启"迟早各自演化，
# 所以统一在这里，两边都只调这个脚本。
#
# 用法（不需要参数）：
#   bash dist/wsl2/wsl/reload-consumer.sh          # 没装消费者 → 跳过；装了 → 重启并报证据
# 退出码：0 = 已重载或本来没装；1 = 装了但重启失败（附下一步命令）。
set -u

UNIT="io.feishu-agent.dsh-consumer.service"
SYSTEM_UNIT_FILE="/etc/systemd/system/$UNIT"
SYSTEMCTL="$(command -v systemctl || echo /bin/systemctl)"

say() { printf '%s\n' "$*"; }

if [ ! -f "$SYSTEM_UNIT_FILE" ]; then
    LEGACY_UNIT_FILE="/etc/systemd/system/io.feishu-agent-dsh-consumer.service"
    if [ -f "$LEGACY_UNIT_FILE" ]; then
        # 旧名单元（连字符）存在 = 消费者在跑，只是名字不对：说"未安装"就是谎报，
        # 而静默 exit 0 会让升级方以为已重载（2026-11-04 审计的正是这条）。
        say "消费者仍用旧单元名 $LEGACY_UNIT_FILE：本次没重载，它跑的还是旧 release。"
        say "下一步：以 root 重跑安装器的 D 托管（finalize-systemd.sh，会按新名重建单元并重启）"
        say "RELOAD_CONSUMER=legacy-unit-name"
        exit 1
    fi
    say "消费者未安装（没有 $SYSTEM_UNIT_FILE）：跳过重载，bridge 行为不受影响"
    exit 0
fi

before="$($SYSTEMCTL show -p ActiveEnterTimestamp --value "$UNIT" 2>/dev/null || echo unknown)"
# -n：非交互。没有免密规则时立刻失败，而不是卡在密码提示上（远程升级没有 tty）。
if ! sudo -n "$SYSTEMCTL" restart "$UNIT"; then
    say "RELOAD_CONSUMER=failed 重启 $UNIT 需要 root，但没有免密规则。"
    say "下一步（任选其一）："
    say "  1) 以 root 重跑安装器的 D 托管：sudo bash $(dirname "$0")/finalize-systemd.sh --user \$USER"
    say "  2) 只重载消费者：sudo systemctl restart $UNIT"
    exit 1
fi

active="$($SYSTEMCTL is-active "$UNIT" 2>/dev/null || echo unknown)"
after="$($SYSTEMCTL show -p ActiveEnterTimestamp --value "$UNIT" 2>/dev/null || echo unknown)"
say "RELOAD_CONSUMER=$active 启动时间：$after（重载前 $before）"
if [ "$active" != "active" ]; then
    say "RELOAD_CONSUMER=failed 重启后 $UNIT 不是 active：journalctl -u $UNIT -n 50"
    exit 1
fi
if [ "$after" = "$before" ]; then
    say "RELOAD_CONSUMER=failed 重启后启动时间没变（$after）：说明进程没真正重启，别当成已生效"
    exit 1
fi
