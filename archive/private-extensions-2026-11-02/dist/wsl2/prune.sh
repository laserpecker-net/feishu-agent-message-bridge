#!/usr/bin/env bash
# 留存策略执行器：日志轮转、数据库保留期、报告清理、WAL checkpoint。
# 由 feishu-bridge-prune.timer 每天 04:30 调用；也可手动跑。
# 设计约束：
#   - 日志用"原地截断"（cat > file），因为写入方持有 O_APPEND fd，替换 inode 会让它继续写旧文件；
#   - 只删"已完成"状态的历史行，pending/needs_attention 永不自动删（那是待办，不是垃圾）；
#   - 不做 VACUUM（需要独占锁，可能打断 bridge），只做 wal_checkpoint(TRUNCATE)。
set -uo pipefail

MAX_LOG_BYTES=$((5 * 1024 * 1024))     # 超过 5 MB 才轮转
KEEP_LOG_BYTES=$((2 * 1024 * 1024))    # 轮转后保留最后 2 MB
RETENTION_DAYS=30
KEEP_REPORTS=30
REPORTS=/mnt/c/Users/<WinUser>/Downloads/feishu-personal-agent/dist/wsl2/reports
DRY=""
[ "${1:-}" = "--dry-run" ] && DRY=1

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }

rotate() {
  local f="$1" sz
  [ -f "$f" ] || return 0
  sz=$(stat -c %s "$f" 2>/dev/null || echo 0)
  [ "$sz" -gt "$MAX_LOG_BYTES" ] || return 0
  if [ -n "$DRY" ]; then
    log "DRY would rotate $(basename "$f"): $sz -> ~$KEEP_LOG_BYTES bytes"
    return 0
  fi
  local tmp="$f.rotate.$$"
  if tail -c "$KEEP_LOG_BYTES" "$f" > "$tmp" 2>/dev/null; then
    cat "$tmp" > "$f"      # 原地截断，保住 inode
    log "rotated $(basename "$f"): $sz -> $(stat -c %s "$f") bytes"
  fi
  rm -f "$tmp"
}

log '=== prune start ==='

for f in ~/.feishu-personal-agent/bridge.log \
         ~/.lark-cli/events/cli_example00000000/bus.log \
         ~/.feishu-personal-agent/systemd.stdout.log \
         ~/.feishu-personal-agent/systemd.stderr.log \
         ~/.feishu-bot-lane/bus-raw.ndjson; do
  rotate "$f"
done

# bus-raw 按行数再兜一层（代码里已封 200 行，这里防异常写入）
RAW=~/.feishu-bot-lane/bus-raw.ndjson
if [ -f "$RAW" ] && [ "$(wc -l < "$RAW")" -gt 200 ]; then
  tail -200 "$RAW" > "$RAW.keep.$$" && cat "$RAW.keep.$$" > "$RAW" && rm -f "$RAW.keep.$$"
  log "bus-raw trimmed to 200 lines"
fi

# 报告保留最近 N 份（时间戳文件；postboot-latest.txt 单独保留）
if [ -d "$REPORTS" ]; then
  n=$(ls -1t "$REPORTS"/postboot-2*.txt 2>/dev/null | wc -l)
  if [ "$n" -gt "$KEEP_REPORTS" ]; then
    ls -1t "$REPORTS"/postboot-2*.txt | tail -n +$((KEEP_REPORTS + 1)) | while read -r old; do
      if [ -n "$DRY" ]; then
        log "DRY would remove report $(basename "$old")"
      else
        rm -f "$old" && log "removed report $(basename "$old")"
      fi
    done
  fi
  # 启动器日志只留尾部，避免脚本异常刷屏
  for lf in "$REPORTS/postboot-launcher.log" "$REPORTS/postboot-console.log"; do
    [ -f "$lf" ] || continue
    if [ "$(stat -c %s "$lf" 2>/dev/null || echo 0)" -gt $((256 * 1024)) ]; then
      tail -c $((64 * 1024)) "$lf" > "$lf.tmp.$$" && cat "$lf.tmp.$$" > "$lf" && rm -f "$lf.tmp.$$"
      log "trimmed $(basename "$lf")"
    fi
  done
fi

# 数据库保留期：只清已完成/死信状态的历史行
# 日志轮转每小时跑一次（防崩溃风暴刷爆），数据库清理每天只跑一次（用标记文件门控）。
DB_MARKER=~/.feishu-bridge-last-db-prune
DB_DUE=1
if [ -f "$DB_MARKER" ]; then
  age=$(( $(date +%s) - $(stat -c %Y "$DB_MARKER") ))
  [ "$age" -lt $((20 * 3600)) ] && DB_DUE=0
fi
if [ "$DB_DUE" = "1" ]; then
python3 - "$RETENTION_DAYS" "${DRY:-0}" <<'PY'
import sqlite3, sys, time
days = int(sys.argv[1])
dry = len(sys.argv) > 2 and sys.argv[2] not in ('', '0')
cut = time.time() - days * 86400
dbs = ('~/.feishu-personal-agent/state.sqlite3',
       '~/.feishu-bot-lane/state.sqlite3')
PURGEABLE = {'done', 'dead', 'reply_verified', 'sent', 'acked', 'failed'}
for path in dbs:
    try:
        db = sqlite3.connect(path, timeout=30)
    except Exception as exc:
        print(f'  {path}: open failed {exc}')
        continue
    for table in ('events', 'outbox', 'inbox'):
        try:
            cols = [r[1] for r in db.execute(f'PRAGMA table_info({table})')]
            if 'created_at' not in cols:
                continue
            if 'state' in cols:
                q = (f"DELETE FROM {table} WHERE created_at < ? AND state IN "
                     f"({','.join('?' * len(PURGEABLE))})")
                args = (cut, *PURGEABLE)
            else:
                q = f'DELETE FROM {table} WHERE created_at < ?'
                args = (cut,)
            n = db.execute(q, args).rowcount
            if n:
                verb = 'DRY would purge' if dry else 'purged'
                print(f'  {path.split("/")[-2]}/{table}: {verb} {n} rows older than {days}d')
        except Exception as exc:
            print(f'  {path.split("/")[-2]}/{table}: skip ({exc})')
    # attention 事件按设计留给「人工或其他消费者」claim（CONTRACTS.md:92），本机没有这样的
    # 消费者，它们会永远停在 pending、把队列状态污染成"有积压"。同一条信息已经在
    # inbox.state='needs_attention' 和 doctor 里，这里超过 1 天就归档为 dead。
    try:
        cols = [r[1] for r in db.execute('PRAGMA table_info(events)')]
        if 'kind' in cols and 'state' in cols:
            cut_attention = time.time() - 86400
            if dry:
                n = db.execute("SELECT COUNT(*) FROM events WHERE kind='attention' "
                               "AND state IN ('pending','leased') AND created_at < ?",
                               (cut_attention,)).fetchone()[0]
                if n:
                    print(f'  {path.split("/")[-2]}/events: DRY would archive {n} attention rows older than 1d')
            else:
                n = db.execute("UPDATE events SET state='dead', "
                               "error='attention 事件无消费者，超 1 天自动归档（同一条仍在 inbox）' "
                               "WHERE kind='attention' AND state IN ('pending','leased') "
                               "AND created_at < ?", (cut_attention,)).rowcount
                if n:
                    print(f'  {path.split("/")[-2]}/events: archived {n} attention rows older than 1d')
    except Exception as exc:
        print(f'  {path.split("/")[-2]}/events: attention skip ({exc})')
    if dry:
        # 试运行时把删除回滚，绝不落地
        db.rollback()
        print(f'  {path.split("/")[-2]}: DRY rollback（未改动）')
        db.close()
        continue
    # 必须先提交：DELETE 会开隐式事务，同连接内再做 checkpoint 会报
    # "database table is locked"（SQLITE_LOCKED，不是 BUSY）。
    db.commit()
    try:
        res = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        print(f'  {path.split("/")[-2]}: wal_checkpoint(TRUNCATE) -> {res}')
    except Exception as exc:
        # 其他进程持有读快照时 TRUNCATE 拿不到排他锁；退到 PASSIVE（不阻塞、能回收多少算多少）
        try:
            res = db.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            print(f'  {path.split("/")[-2]}: TRUNCATE 被占用（{exc}），已退到 PASSIVE -> {res}')
        except Exception as exc2:
            print(f'  {path.split("/")[-2]}: checkpoint 失败 {exc2}')
    db.close()
PY
  [ -n "$DRY" ] || touch "$DB_MARKER"
else
  log 'db retention skipped (already ran within 20h)'
fi

# --- 消费者运行目录与 headless 会话（无上限增长，每次运行都新建一个）---
# 只碰这两个精确路径下的直接子目录，且必须比留存期更旧；不走通配递归，避免误删。
ARTIFACT_RETENTION_DAYS=14          # 与 config.json 的 artifact_retention_days 保持一致
prune_dirs() {                       # $1=根目录 $2=深度 $3=目录名模式 $4=说明
  local base="$1" depth="$2" name="$3" what="$4" n
  [ -d "$base" ] || return 0
  n=$(find "$base" -mindepth "$depth" -maxdepth "$depth" -type d -name "$name" \
        -mtime +"$ARTIFACT_RETENTION_DAYS" 2>/dev/null | wc -l)
  [ "$n" -gt 0 ] || return 0
  if [ -n "$DRY" ]; then
    log "DRY would remove $n 个 $what（超过 ${ARTIFACT_RETENTION_DAYS}d）"
    return 0
  fi
  find "$base" -mindepth "$depth" -maxdepth "$depth" -type d -name "$name" \
    -mtime +"$ARTIFACT_RETENTION_DAYS" -exec rm -rf {} + 2>/dev/null
  log "removed $n 个 $what（超过 ${ARTIFACT_RETENTION_DAYS}d）"
}
prune_dirs ~/.feishu-personal-agent/consumer-agent-runs 2 'run-*' '消费者运行目录'
prune_dirs ~/.dsh/sessions 1 '*' 'headless 会话目录'

log "sizes after: bridge.log=$(stat -c %s ~/.feishu-personal-agent/bridge.log 2>/dev/null || echo 0)B " \
    "bus.log=$(stat -c %s ~/.lark-cli/events/cli_example00000000/bus.log 2>/dev/null || echo 0)B " \
    "user-wal=$(stat -c %s ~/.feishu-personal-agent/state.sqlite3-wal 2>/dev/null || echo 0)B " \
    "bot-wal=$(stat -c %s ~/.feishu-bot-lane/state.sqlite3-wal 2>/dev/null || echo 0)B " \
    "agent-runs=$(du -sb ~/.feishu-personal-agent/consumer-agent-runs 2>/dev/null | cut -f1 || echo 0)B " \
    "dsh-sessions=$(du -sb ~/.dsh/sessions 2>/dev/null | cut -f1 || echo 0)B"
log '=== prune done ==='
