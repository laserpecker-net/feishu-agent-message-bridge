#!/bin/bash
# 把当前工作树"同步"到公开仓库的**干净快照**历史（不推送本地 522 条历史）。
#
# 背景：本机仓库有完整历史（含早期真实标识）；公开仓库只有**一个干净的初始提交**。
# 直接 `git push origin main` 会被拒绝（两边历史无关），而 `--force` 会把早期标识重新公开。
# 这个脚本用 plumbing 造一个"父提交 = 公开 tip、树 = 当前 HEAD 树"的新提交，再推送：
#   * 不留任何本地历史；
#   * 快速前进（不 force），不会破坏别人的克隆。
#
# 用法：bash tools/sync-public.sh "提交说明"        # 只造提交并打印
#       bash tools/sync-public.sh "提交说明" --push  # 造好并推送到 origin/main
set -euo pipefail
MESSAGE="${1:-sync: public snapshot}"
PUSH="${2:-}"
cd "$(dirname "$0")/.."

git fetch origin main --quiet
PUBLIC_TIP="$(git rev-parse origin/main)"

# 公开前必须过门禁：脱敏 + 真密钥形状
# 用系统 python（homebrew 的 python 可能没装 pytest）；没有就跳过门禁并提示
if /usr/bin/python3 -c "import pytest" >/dev/null 2>&1; then
  /usr/bin/python3 -m pytest -q tests/test_repo_hygiene.py >/dev/null
else
  echo "警告：/usr/bin/python3 没有 pytest，跳过门禁（请先手动跑测试）" >&2
fi

TREE="$(git rev-parse HEAD^{tree})"
SYNC="$(git commit-tree "$TREE" -p "$PUBLIC_TIP" -m "$MESSAGE")"
git update-ref refs/heads/public-sync "$SYNC"
echo "已生成同步提交：$SYNC（父=$PUBLIC_TIP，树=HEAD 树）"
echo "差异文件数：$(git diff --name-only "$PUBLIC_TIP" "$SYNC" | wc -l | tr -d ' ')"
if [ "$PUSH" = "--push" ]; then
  git push origin public-sync:main
  echo "已推送：origin/main -> $SYNC"
fi
