#!/usr/bin/env bash
# tools/check-ks.sh —— 「共享教材」全量门禁（Q-02）：一条命令复跑 G6 的全部判据。
#
# 为什么要有这个脚本：判据必须可复跑，而且**退出码不能被骗**。本仓踩过的坑是
# `pytest ... | tail -1` 把段错误（rc=139）吃成 0，看起来全绿（AGENTS §2）。这里所有步骤都是
# `命令 > log 2>&1; rc=$?`，不看管道、不看 tail，只看真实退出码。
#
# 步骤（与 TASKS-KS-V1.md Q-02 / G6 一一对应）：
#   pytest         Python 全量单测（1745+ 条）           —— 慢，--fast 跳过
#   corpus         跨语言一致性语料未被手改（Q-01）        —— tools/gen_token_corpus.py --check
#   go-vet         Go 静态检查                             —— cd knowledge && go vet ./...
#   go-test        Go 全量单测                             —— CGO_ENABLED=0 go test ./... -count=1
#   go-mod-verify  Go 依赖没被替换                         —— go mod verify
#   corpus-go      Go 侧语料副本与 Python 侧一致            —— make -C knowledge corpus-check
#   hygiene        脱敏门禁：进 git 的东西不带个人信息      —— tests/test_repo_hygiene.py
#   git-status     工作树干净（G6 要求，提交后才有意义）    —— git status --porcelain 为空
#
# 三种结果严格区分（**PENDING / SKIP 不是绿**）：
#   PASS     跑过并通过
#   FAIL     跑过且失败                                → 退出码 1
#   PENDING  代码还没写完（如 B-08 的 textnorm 未落地）  → 退出码 3
#   SKIP     本次参数主动跳过（--fast）                 → 退出码 3
#   退出码：0 全绿 / 1 有失败 / 2 用法错 / 3 无失败但未完成（或跳过）
#
# 用法：
#   bash tools/check-ks.sh                 # 全量门禁（提交前跑这个）
#   bash tools/check-ks.sh --fast          # 跳过慢步骤（pytest / go-test），仍是退出码 3，不是绿
#   bash tools/check-ks.sh --strict        # PENDING/SKIP 也按失败算（G6 上线闸门用这个）
#   bash tools/check-ks.sh --only corpus,hygiene
#   bash tools/check-ks.sh --allow-dirty   # 集成分支上工作树必然脏：git-status 记 PENDING
#   bash tools/check-ks.sh --list
#   bash tools/check-ks.sh --repo /path/to/repo   # 在别的工作树里跑（CI / 临时验证）
#
# 环境变量：CHECK_KS_PYTHON（默认 /usr/bin/python3）、CHECK_KS_GO、CHECK_KS_LOG_DIR。
# 日志落在 var/check-ks/<步骤>.log（var/ 被 .gitignore 挡住；仓库没忽略 var/ 时退回临时目录）。
# 兼容 macOS 自带 bash 3.2（不用关联数组、不用 ${var,,}）。

set -uo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DEFAULT_REPO=$(cd "$SCRIPT_DIR/.." && pwd)

REPO_ROOT=$DEFAULT_REPO
PYTHON=${CHECK_KS_PYTHON:-/usr/bin/python3}
LOG_DIR=${CHECK_KS_LOG_DIR:-}
MODE_FAST=0
STRICT=0
ALLOW_DIRTY=0
FAIL_FAST=0
LIST_ONLY=0
ONLY=""

ALL_STEPS='pytest corpus go-vet go-test go-mod-verify corpus-go hygiene git-status'
FAST_SKIP_STEPS='pytest go-test'
TAB=$(printf '\t')

usage() {
    cat <<'EOF'
用法: tools/check-ks.sh [选项]

  --fast           跳过慢步骤（pytest / go-test）；其余照跑，结果里有 SKIP（退出码 3）
  --strict         PENDING / SKIP 也按失败算（退出码 1）——G6 上线闸门用这个
  --allow-dirty    git-status 记为 PENDING（集成分支上工作树必然脏；**不是**通过）
  --fail-fast      第一个失败就停（默认跑完全部步骤，一次看到所有问题）
  --only a,b,c     只跑指定步骤（见 --list）
  --list           列出步骤及哪些属于 --fast 跳过项
  --repo DIR       在 DIR 里的工作树上跑（默认本脚本所在仓库）
  -h, --help       本说明

退出码: 0 全绿 / 1 有失败 / 2 用法错 / 3 无失败但未完成（PENDING 或 SKIP）
EOF
}

log() { printf '%s\n' "$*"; }
err() { printf '%s\n' "$*" >&2; }
die_usage() { err "check-ks: $*"; err "用 --help 看用法"; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --fast) MODE_FAST=1 ;;
        --strict) STRICT=1 ;;
        --allow-dirty) ALLOW_DIRTY=1 ;;
        --fail-fast) FAIL_FAST=1 ;;
        --list) LIST_ONLY=1 ;;
        --repo) shift; [ $# -gt 0 ] || die_usage "--repo 需要一个目录"; REPO_ROOT=$1 ;;
        --repo=*) REPO_ROOT=${1#--repo=} ;;
        --only) shift; [ $# -gt 0 ] || die_usage "--only 需要一个步骤列表"; ONLY=$1 ;;
        --only=*) ONLY=${1#--only=} ;;
        -h|--help) usage; exit 0 ;;
        *) die_usage "未知参数：$1" ;;
    esac
    shift
done

# ---- 环境校验 ---------------------------------------------------------------

[ -d "$REPO_ROOT" ] || die_usage "目录不存在：$REPO_ROOT"
REPO_ROOT=$(cd "$REPO_ROOT" && pwd)
git -C "$REPO_ROOT" rev-parse --show-toplevel >/dev/null 2>&1 \
    || die_usage "不是 git 工作树：$REPO_ROOT（git-status 这一步没有意义）"

if [ ! -x "$PYTHON" ]; then
    die_usage "Python 解释器不可用：$PYTHON（可用 CHECK_KS_PYTHON 覆盖）"
fi

GO_BIN=${CHECK_KS_GO:-}
if [ -z "$GO_BIN" ]; then
    if command -v go >/dev/null 2>&1; then
        GO_BIN=$(command -v go)
    elif [ -x "$HOME/.local/bin/go" ]; then
        GO_BIN=$HOME/.local/bin/go
    fi
fi

if [ -z "$LOG_DIR" ]; then
    if git -C "$REPO_ROOT" check-ignore -q var/check-ks 2>/dev/null; then
        LOG_DIR=$REPO_ROOT/var/check-ks
    else
        # 仓库没忽略 var/：日志放临时目录，否则 git-status 会被自己的日志搞脏。
        tmpbase=${TMPDIR:-/tmp}
        LOG_DIR=${tmpbase%/}/check-ks-$(basename "$REPO_ROOT")
    fi
fi
mkdir -p "$LOG_DIR" || die_usage "日志目录建不出来：$LOG_DIR"

RESULTS_FILE=$(mktemp "${TMPDIR:-/tmp}/check-ks-results.XXXXXX") || exit 2
cleanup() { rm -f "$RESULTS_FILE"; }
trap cleanup EXIT

if [ "$LIST_ONLY" = 1 ]; then
    log "步骤（* = --fast 会跳过）："
    for step in $ALL_STEPS; do
        mark=' '
        for skipped in $FAST_SKIP_STEPS; do
            [ "$skipped" = "$step" ] && mark='*'
        done
        log "  $mark $step"
    done
    exit 0
fi

step_selected() {
    [ -z "$ONLY" ] && return 0
    case ",$ONLY," in
        *",$1,"*) return 0 ;;
        *) return 1 ;;
    esac
}

step_is_fast_skipped() {
    [ "$MODE_FAST" = 1 ] || return 1
    for skipped in $FAST_SKIP_STEPS; do
        [ "$skipped" = "$1" ] && return 0
    done
    return 1
}

# ---- 环境信息（进日志，出问题时先看这几行）----------------------------------

log "check-ks: 共享教材全量门禁（Q-02）"
log "  仓库      : $REPO_ROOT"
log "  HEAD      : $(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo '(无提交)')"
log "  Python    : $PYTHON ($("$PYTHON" -V 2>&1))"
if [ -n "$GO_BIN" ]; then
    log "  Go        : $GO_BIN ($("$GO_BIN" version 2>&1))"
else
    log "  Go        : 不可用（go 相关步骤会记 PENDING）"
fi
log "  日志目录  : $LOG_DIR"
log "  模式      : fast=$MODE_FAST strict=$STRICT allow-dirty=$ALLOW_DIRTY${ONLY:+ only=$ONLY}"
log ""

# ---- 步骤实现 ---------------------------------------------------------------
# 每个步骤函数：成功 rc=0；失败 rc!=0。输出全部由 run_step 重定向到日志。

step_pytest() {
    cd "$REPO_ROOT" || return 2
    "$PYTHON" -m pytest -q
}

step_corpus() {
    cd "$REPO_ROOT" || return 2
    "$PYTHON" tools/gen_token_corpus.py --check
}

step_go_vet() {
    cd "$REPO_ROOT/knowledge" || return 2
    "$GO_BIN" vet ./...
}

step_go_test() {
    cd "$REPO_ROOT/knowledge" || return 2
    CGO_ENABLED=0 "$GO_BIN" test ./... -count=1
}

step_go_mod_verify() {
    cd "$REPO_ROOT/knowledge" || return 2
    "$GO_BIN" mod verify
}

step_corpus_go() {
    cd "$REPO_ROOT/knowledge" || return 2
    make corpus-check GO="$GO_BIN" PYTHON="$PYTHON"
}

step_hygiene() {
    cd "$REPO_ROOT" || return 2
    "$PYTHON" -m pytest tests/test_repo_hygiene.py -q
}

step_git_status() {
    cd "$REPO_ROOT" || return 2
    dirty=$(git status --porcelain)
    if [ -n "$dirty" ]; then
        printf '%s\n' "$dirty"
        count=$(printf '%s\n' "$dirty" | wc -l | tr -d ' ')
        printf '\n工作树不干净：%s 个文件有改动/未跟踪（提交后才可能为空）\n' "$count"
        return 1
    fi
    echo "工作树干净（git status --porcelain 为空）"
}

# ---- PENDING 判定：把"代码没写完"与"门禁失败"分开 --------------------------
# 有理由就 echo 出来并 return 0（→ PENDING）；不属于 pending 就 return 1。

pending_reason() {
    case "$1" in
        pytest|hygiene)
            [ -d "$REPO_ROOT/tests" ] || { echo "tests/ 不存在"; return 0; }
            ;;
        corpus)
            [ -f "$REPO_ROOT/tools/gen_token_corpus.py" ] \
                || { echo "tools/gen_token_corpus.py 不存在（Q-01 未落地）"; return 0; }
            ;;
        go-vet|go-test|go-mod-verify)
            if [ -z "$GO_BIN" ]; then echo "go 不可用（PATH 与 ~/.local/bin 都没有）"; return 0; fi
            [ -f "$REPO_ROOT/knowledge/go.mod" ] \
                || { echo "knowledge/go.mod 不存在（B-01 未落地）"; return 0; }
            ;;
        corpus-go)
            if [ -z "$GO_BIN" ]; then echo "go 不可用（PATH 与 ~/.local/bin 都没有）"; return 0; fi
            [ -f "$REPO_ROOT/knowledge/go.mod" ] \
                || { echo "knowledge/go.mod 不存在（B-01 未落地）"; return 0; }
            if [ ! -f "$REPO_ROOT/knowledge/internal/textnorm/corpus.jsonl" ]; then
                echo "B-08 未落地：knowledge/internal/textnorm/corpus.jsonl 不存在（Go 侧还没 embed 语料）"
                return 0
            fi
            ;;
        git-status)
            if [ "$ALLOW_DIRTY" = 1 ]; then
                echo "--allow-dirty：工作树脏是预期（集成期），这一步**没有验证** G6 的干净要求"
                return 0
            fi
            ;;
    esac
    return 1
}

# ---- 执行 -------------------------------------------------------------------

record() {  # record 状态 步骤 耗时 日志
    printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" >> "$RESULTS_FILE"
}

print_failure_tail() {  # print_failure_tail 日志 行数
    [ -f "$1" ] || return 0
    tail -n "${2:-40}" "$1" | sed 's/^/    /'
}

summary() {
    log ""
    log "=========================== 门禁结果 ==========================="
    printf '  %-16s %-8s %-6s %s\n' '步骤' '状态' '耗时' '日志'
    while IFS="$TAB" read -r status step seconds logfile; do
        printf '  %-16s %-8s %-6s %s\n' "$step" "$status" "${seconds}s" "$logfile"
    done < "$RESULTS_FILE"
    counts=$(awk -F'\t' '{c[$1]++} END {printf "PASS=%d FAIL=%d PENDING=%d SKIP=%d", c["PASS"]+0, c["FAIL"]+0, c["PENDING"]+0, c["SKIP"]+0}' "$RESULTS_FILE")
    log ""
    log "  $counts"
}

run_step() {  # run_step 步骤 标题
    step=$1
    title=$2
    step_selected "$step" || return 0
    if step_is_fast_skipped "$step"; then
        log "[SKIP]    $step —— --fast 跳过（不是通过）"
        record SKIP "$step" 0 "-"
        return 0
    fi
    reason=$(pending_reason "$step")
    if [ -n "$reason" ]; then
        log "[PENDING] $step —— $reason"
        record PENDING "$step" 0 "-"
        return 0
    fi
    logfile=$LOG_DIR/$step.log
    # 步骤 id 里有连字符（go-vet），函数名必须是 step_go_vet：这里做一次映射再调用。
    step_fn=$(printf 'step_%s' "$step" | tr '-' '_')
    started=$SECONDS
    ( "$step_fn" ) > "$logfile" 2>&1
    rc=$?
    duration=$((SECONDS - started))
    if [ "$rc" -eq 0 ]; then
        log "[PASS]    $step（${duration}s）$title"
        record PASS "$step" "$duration" "$logfile"
        return 0
    fi
    log "[FAIL]    $step（${duration}s，rc=$rc）$title"
    log "          日志：$logfile"
    print_failure_tail "$logfile" 40
    record FAIL "$step" "$duration" "$logfile"
    if [ "$FAIL_FAST" = 1 ]; then
        log "  --fail-fast：停在第一个失败"
        summary
        exit 1
    fi
    return 0
}

run_step pytest "Python 全量单测"
run_step corpus "跨语言一致性语料未被手改"
run_step go-vet "Go 静态检查"
run_step go-test "Go 全量单测"
run_step go-mod-verify "Go 依赖未被替换"
run_step corpus-go "Go 侧语料副本一致"
run_step hygiene "脱敏门禁"
run_step git-status "工作树干净"

summary

fail_count=$(awk -F'\t' '$1=="FAIL"' "$RESULTS_FILE" | wc -l | tr -d ' ')
pending_count=$(awk -F'\t' '$1=="PENDING"||$1=="SKIP"' "$RESULTS_FILE" | wc -l | tr -d ' ')

if [ "$fail_count" -gt 0 ]; then
    log ""
    log "结论：FAIL $fail_count 项 —— 门禁未过（上面每个 FAIL 都打印了日志尾部）"
    exit 1
fi
if [ "$pending_count" -gt 0 ]; then
    if [ "$STRICT" = 1 ]; then
        log ""
        log "结论：--strict 下 PENDING/SKIP 也算失败（$pending_count 项）—— 未完成，不算绿"
        exit 1
    fi
    log ""
    log "结论：无失败，但有 $pending_count 项 PENDING/SKIP —— 这不是绿，是「还没做完」或「这次跳过了」"
    log "      上线闸门请加 --strict；要跑全量请去掉 --fast。"
    exit 3
fi

log ""
log "结论：全绿（所有步骤都跑过并通过）"
exit 0
