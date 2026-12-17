#!/usr/bin/env python3
"""清理历史任务与消息（默认只报告，``--apply`` 才写；写前自动备份）。

用法::

    python3 tools/clean-history.py --home <bridge home>                 # 只报告
    python3 tools/clean-history.py --home <bridge home> --apply         # 清理
    python3 tools/clean-history.py --db <state.sqlite3> --apply --json  # 给脚本用

口径（2026-12-17 主人要求"清理历史任务和消息"）：

- **任务**：所有终态（``done/failed/cancelled``）任务全部删掉；``open/running/blocked``
  这些仍在办的任务保留（它们的 task_messages/cards 一并保留）；
- **消息/事件**：早于 ``--older-than-days``（默认 1 天）的 inbox/outbox/events 删掉；
  在办任务关联的消息、卡片、work 事件不受年龄限制保留；
- **最近窗口内**的 inbox/outbox/events 保留：服务有最长 24h 的回填扫描，删掉最近消息
  会让飞书侧重新捞回来再回一遍（重复回复比留几行记录更糟）；
- 不删 ``groups/scans/meta/reminders/consumers``、不改 config；``work/`` 下的产物目录不动；
- inbox/outbox 的"只增不删"触发器是既有不变量。本脚本只在**单个 IMMEDIATE 事务内**临时
  摘掉两个 BEFORE DELETE 触发器、删完按原 SQL 重建；中途失败回滚，触发器不会消失；
- 备份：``--apply`` 先用 SQLite ``VACUUM INTO`` 写 ``<home>/backups/state-pre-clean-<ts>.sqlite3``
  （0600）；恢复时停桥、把备份拷回 ``state.sqlite3`` 再起。
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

DEFAULT_DAYS = 1.0
ACTIVE_STATES = ('open', 'running', 'blocked')
INBOX_TRIGGER = """CREATE TRIGGER inbox_keep_ids BEFORE DELETE ON inbox
                    BEGIN SELECT RAISE(ABORT, 'Inbox IDs cannot be deleted'); END"""
OUTBOX_TRIGGER = """CREATE TRIGGER outbox_keep_rows BEFORE DELETE ON outbox
                    BEGIN SELECT RAISE(ABORT, 'Outbox rows cannot be deleted'); END"""


def _payload(raw):
    try:
        value = json.loads(raw or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _load(con):
    """读当前任务/消息/事件，算出待删集合（不写库）。"""
    tasks = [dict(row) for row in con.execute(
        'SELECT id,state,title,created_at FROM tasks ORDER BY created_at')]
    active = [row for row in tasks if row['state'] in ACTIVE_STATES]
    active_ids = {row['id'] for row in active}
    terminal_ids = {row['id'] for row in tasks if row['state'] not in ACTIVE_STATES}
    active_messages = {row[0] for row in con.execute(
        'SELECT message_id FROM task_messages WHERE task_id IN (%s)'
        % ','.join('?' * len(active_ids)), tuple(active_ids))} if active_ids else set()
    return {'tasks': tasks, 'active_ids': active_ids, 'terminal_ids': terminal_ids,
            'active_messages': active_messages}


def plan(con, now, older_than_days):
    cutoff = now - max(0.0, float(older_than_days)) * 86400.0
    data = _load(con)
    active_ids, terminal_ids = data['active_ids'], data['terminal_ids']
    active_messages = data['active_messages']

    # 任务：终态全删；在办保留。子表按"task_id 不在在办集合"删（含历史孤儿）。
    delete_task_messages = [row['message_id'] for row in con.execute(
        'SELECT message_id, task_id FROM task_messages')
        if row['task_id'] not in active_ids]
    delete_cards = [row['card_no'] for row in con.execute(
        'SELECT card_no, task_id FROM cards') if row['task_id'] not in active_ids]

    # 消息：只删早于窗口的；在办任务的消息即使很旧也保留。
    inbox_rows = [dict(row) for row in con.execute(
        'SELECT id,received_at,state FROM inbox')]
    delete_inbox = [row['id'] for row in inbox_rows
                    if row['id'] not in active_messages and row['received_at'] < cutoff]
    deleted_inbox = set(delete_inbox)

    outbox_rows = [dict(row) for row in con.execute(
        'SELECT row_id,inbox_id,created_at,state FROM outbox')]
    delete_outbox = [row['row_id'] for row in outbox_rows
                     if row['inbox_id'] not in active_messages and row['created_at'] < cutoff]

    # 事件：删早于窗口的；终态任务的 work 事件与已删消息的事件即使不旧也删；
    # 在办任务的 work/message/attention 事件无条件保留。
    events = [dict(row) for row in con.execute(
        'SELECT id,kind,dedupe_key,payload,created_at,state FROM events')]
    active_keys = {'work:' + task_id for task_id in active_ids}
    delete_events = []
    for row in events:
        payload = _payload(row['payload'])
        task_id = payload.get('task_id')
        message_id = payload.get('message_id')
        if row['kind'] == 'work' and task_id in active_ids:
            continue
        if message_id and message_id in active_messages:
            continue
        dedupe = row['dedupe_key'] or ''
        if any(dedupe == key or dedupe.startswith(key + ':') for key in active_keys):
            continue
        old = row['created_at'] < cutoff
        terminal_work = row['kind'] == 'work' and task_id in terminal_ids
        deleted_message = bool(message_id and message_id in deleted_inbox)
        if old or terminal_work or deleted_message:
            delete_events.append(row['id'])

    return {
        'cutoff': cutoff, 'older_than_days': float(older_than_days),
        'active_tasks': sorted(active_ids), 'terminal_tasks': sorted(terminal_ids),
        'delete_tasks': sorted(terminal_ids),
        'delete_task_messages': delete_task_messages,
        'delete_cards': delete_cards,
        'delete_inbox': delete_inbox,
        'delete_outbox': delete_outbox,
        'delete_events': delete_events,
        'active_messages': sorted(active_messages),
    }


def backup(database, home=None):
    root = Path(home) if home else Path(database).parent
    folder = root / 'backups'
    folder.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time() * 1000)
    target = folder / ('state-pre-clean-%d.sqlite3' % stamp)
    while target.exists():
        stamp += 1
        target = folder / ('state-pre-clean-%d.sqlite3' % stamp)
    connection = sqlite3.connect('file:%s?mode=ro' % database, uri=True)
    try:
        connection.execute('VACUUM INTO ?', (str(target),))
    finally:
        connection.close()
    os.chmod(str(target), 0o600)
    return str(target)


def apply_plan(database, now, older_than_days, home=None):
    """在一个 IMMEDIATE 事务里重算并删；返回 report。"""
    con = sqlite3.connect(str(database), timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('PRAGMA busy_timeout=30000')
        con.execute('BEGIN IMMEDIATE')
        try:
            p = plan(con, now, older_than_days)
            # 触发器只拦 BEFORE DELETE；同事务内摘掉再原样建回。
            for trigger in ('inbox_keep_ids', 'outbox_keep_rows'):
                con.execute('DROP TRIGGER IF EXISTS %s' % trigger)
            for table, ids, key in (('cards', p['delete_cards'], 'card_no'),
                                    ('task_messages', p['delete_task_messages'], 'message_id'),
                                    ('tasks', p['delete_tasks'], 'id'),
                                    ('events', p['delete_events'], 'id'),
                                    ('outbox', p['delete_outbox'], 'row_id'),
                                    ('inbox', p['delete_inbox'], 'id')):
                for start in range(0, len(ids), 200):
                    chunk = ids[start:start + 200]
                    con.execute('DELETE FROM %s WHERE %s IN (%s)'
                                % (table, key, ','.join('?' * len(chunk))), tuple(chunk))
            con.execute(INBOX_TRIGGER)
            con.execute(OUTBOX_TRIGGER)
            con.execute('COMMIT')
        except BaseException:
            con.execute('ROLLBACK')
            raise
        return p
    finally:
        con.close()


def counts(con):
    out = {}
    for table in ('tasks', 'task_messages', 'cards', 'events', 'inbox', 'outbox'):
        out[table] = con.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description='清理历史任务与消息（默认只报告）')
    parser.add_argument('--home', default=None, help='bridge home')
    parser.add_argument('--db', default=None, help='直接指定状态库（优先于 --home）')
    parser.add_argument('--older-than-days', type=float, default=DEFAULT_DAYS,
                        help='消息/事件早于多少天算历史（默认 %s；在办任务的关联记录始终保留）'
                             % DEFAULT_DAYS)
    parser.add_argument('--apply', action='store_true', help='真的清理（默认只报告）')
    parser.add_argument('--json', action='store_true', help='输出 JSON')
    args = parser.parse_args(argv)

    if args.db:
        database = Path(args.db).expanduser()
    else:
        home = Path(args.home).expanduser() if args.home else None
        if home is None:
            from bridge import host
            home = host.default_home()
        database = Path(home) / 'state.sqlite3'
    if not database.exists():
        print('找不到状态库：%s' % database, file=sys.stderr)
        return 2
    home = database.parent

    now = time.time()
    con = sqlite3.connect('file:%s?mode=ro' % database, uri=True)
    con.row_factory = sqlite3.Row
    try:
        before = counts(con)
        p = plan(con, now, args.older_than_days)
    finally:
        con.close()

    summary = {
        'database': str(database),
        'older_than_days': args.older_than_days,
        'cutoff': p['cutoff'],
        'mode': 'apply' if args.apply else 'dry-run',
        'before': before,
        'active_tasks': p['active_tasks'],
        'delete': {k: len(p[k]) for k in (
            'delete_tasks', 'delete_task_messages', 'delete_cards',
            'delete_inbox', 'delete_outbox', 'delete_events')},
    }
    if not args.apply:
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        print('将清理（早于 %.1f 天 + 全部终态任务；在办任务保留）：' % args.older_than_days)
        print('  任务 %d / 任务消息 %d / 卡片 %d' % (
            summary['delete']['delete_tasks'], summary['delete']['delete_task_messages'],
            summary['delete']['delete_cards']))
        print('  inbox %d / outbox %d / events %d' % (
            summary['delete']['delete_inbox'], summary['delete']['delete_outbox'],
            summary['delete']['delete_events']))
        print('  保留在办任务：%s' % (', '.join(p['active_tasks']) or '无'))
        print('  清理前：%s' % json.dumps(before, ensure_ascii=False))
        print('确认无误后加 --apply（会先 VACUUM INTO 备份）')
        return 0

    backup_path = backup(str(database), home=home)
    p = apply_plan(database, now, args.older_than_days, home=home)
    con = sqlite3.connect('file:%s?mode=ro' % database, uri=True)
    try:
        after = counts(con)
    finally:
        con.close()
    summary.update({'backup': backup_path, 'after': after,
                    'active_tasks_kept': p['active_tasks']})
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    print('已清理；备份：%s' % backup_path)
    print('  删除：%s' % json.dumps(summary['delete'], ensure_ascii=False))
    print('  清理前：%s' % json.dumps(before, ensure_ascii=False))
    print('  清理后：%s' % json.dumps(after, ensure_ascii=False))
    print('  保留在办任务：%s' % (', '.join(p['active_tasks']) or '无'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
