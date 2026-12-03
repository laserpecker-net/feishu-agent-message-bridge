#!/usr/bin/env bash
# 升级既有安装：跑 install.py。
#
# 曾经这里有一层 "CURSOR_BINARY=/bin/true" 兼容：install.py 的 preflight 硬要求 cursor-agent，
# 而只接外部消费者的机器根本没装它。内置 analyst 删除后 preflight 不再看 cursor-agent
# （见 docs/HISTORY.md §14），这层兼容也就没有存在理由。
set -u
REPO="${BRIDGE_REPO:-$HOME/feishu-personal-agent}"
cd "$REPO" || { echo "upgrade: repo not found: $REPO" >&2; exit 1; }
# `INSTALL_EXTRA_ARGS`：setup.sh/install-windows.ps1 透传的 tailnet/enroll 参数（默认空）。
# 用 shellcheck 友好的读法：按空白拆开是**故意**的（这些值都不含空格）。
if [ -n "${INSTALL_EXTRA_ARGS:-}" ]; then
  # shellcheck disable=SC2086
  exec python3 install.py "$@" $INSTALL_EXTRA_ARGS
fi
exec python3 install.py "$@"
