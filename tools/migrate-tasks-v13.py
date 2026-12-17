#!/usr/bin/env python3
"""把状态库从 v12 迁到 v13（`tasks` 加 `needs`，`events` 加 `scope`）。

用法::

    python3 tools/migrate-tasks-v13.py --db <库文件> --dry-run
    python3 tools/migrate-tasks-v13.py --db <库文件>
    python3 tools/migrate-tasks-v13.py --db <库文件> --verify
    python3 tools/migrate-tasks-v13.py --db <库文件> --inject-fault   # 测试回滚用

为什么加这两列（2026-12-09 主人拍板"能力边界"）：
- `tasks.needs`：这活需要什么能力（local-files/tests/docs/report/code 边界内，其余边界外）；
- `events.scope`：这条活谁能领（worker=自动干活端，owner=留给人）。
  规则是"能力不明确 = 边界外"，所以没有 needs 的任务一律 owner。

安全边界与 v11 脚本一致：`--dry-run` 不写库；实迁先 `VACUUM INTO` 备份（0600），
再在 `BEGIN IMMEDIATE` 里 ALTER；只处理 v12；失败整体回滚。
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge.store import (EVENTS_V13_COLUMNS, TASKS_V13_COLUMNS,  # noqa: E402
                          migrate_tasks_to_v13)

TARGET_VERSION = 13
SOURCE_VERSION = 12
#: v12 的 tasks 是 19 列（v11 的 19 列里含 card）。
V12_TASK_COLUMN_COUNT = 19


class MigrationError(RuntimeError):
    pass


def _count(db, sql):
    return db.execute(sql).fetchone()[0]


def _table_count(db, table):
    exists = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)).fetchone()[0]
    return _count(db, 'SELECT COUNT(*) FROM %s' % table) if exists else None


def _has_table(db, table):
    return db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                      (table,)).fetchone()[0] == 1


def _columns(db, table='tasks'):
    if not _has_table(db, table):
        return []
    return [row[1] for row in db.execute('PRAGMA table_info(%s)' % table)]


def preflight(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == TARGET_VERSION:
        raise MigrationError('库已经是 v13，不需要迁移')
    if version != SOURCE_VERSION:
        raise MigrationError('库是 v%s，这个脚本只处理 v12（更早的先按 docs/HISTORY.md 的链条升级）'
                             % version)
    columns = _columns(db)
    expected = V12_TASK_COLUMN_COUNT
    already = [name for name, _ in TASKS_V13_COLUMNS if name in columns]
    if already:
        # 版本号还是 v12 但列已经在：允许（迁移幂等），只要列数对得上。
        expected = V12_TASK_COLUMN_COUNT + len(already)
    if len(columns) != expected:
        raise MigrationError('tasks 有 %s 列（v12 应为 %s），先跑 feishu-bridge doctor'
                             % (len(columns), expected))
    return {'rows': _count(db, 'SELECT COUNT(*) FROM tasks'),
            'events': _table_count(db, 'events'),
            'tasks': _table_count(db, 'tasks'),
            'consumers': _table_count(db, 'consumers'),
            'columns': columns}


def backup(db, db_path):
    stamp = time.strftime('%Y%m%d%H%M%S')
    target = '%s.v12-%s' % (db_path, stamp)
    suffix = 1
    while os.path.exists(target):
        target = '%s.v12-%s-%d' % (db_path, stamp, suffix)
        suffix += 1
    db.execute('VACUUM INTO ?', (target,))
    os.chmod(target, 0o600)
    return target


def migrate(db, inject_fault=False):
    before = preflight(db)
    db.execute('BEGIN IMMEDIATE')
    try:
        after = migrate_tasks_to_v13(db)
        columns = _columns(db)
        if len(columns) < V12_TASK_COLUMN_COUNT:
            raise MigrationError('迁移后 tasks 只有 %s 列（v12 就有 %s）：%s'
                                 % (len(columns), V12_TASK_COLUMN_COUNT, ','.join(columns)))
        missing_task_cols = [name for name, _ in TASKS_V13_COLUMNS if name not in columns]
        if missing_task_cols:
            raise MigrationError('迁移后 tasks 缺列：%s' % ','.join(missing_task_cols))
        event_columns = _columns(db, 'events')
        missing = ([name for name, _ in EVENTS_V13_COLUMNS if name not in event_columns]
                   if _has_table(db, 'events') else [])
        if missing:
            raise MigrationError('events 缺列：%s' % ','.join(missing))
        if inject_fault:
            raise MigrationError('--inject-fault：故意在提交前失败，用来验证回滚')
        if before['events'] is not None and _table_count(db, 'events') != before['events']:
            raise MigrationError('迁移前后 events 行数不一致（迁移不该碰事件）')
        if before['consumers'] is not None and _table_count(db, 'consumers') != before['consumers']:
            raise MigrationError('迁移前后 consumers 行数不一致')
        rows_after = _count(db, 'SELECT COUNT(*) FROM tasks')
        if rows_after != before['rows']:
            raise MigrationError('迁移前后 tasks 行数不一致：%s → %s' % (before['rows'], rows_after))
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise
    return before, {'rows': rows_after, 'added': after['added'], 'columns': columns}


def verify(db_path):
    db = sqlite3.connect(db_path)
    try:
        task_columns = _columns(db)
        return {
            'user_version': db.execute('PRAGMA user_version').fetchone()[0],
            'rows': _count(db, 'SELECT COUNT(*) FROM tasks'),
            'has_all_v13_columns': all(name in task_columns for name, _ in TASKS_V13_COLUMNS),
            'has_scope': (all(name in _columns(db, 'events') for name, _ in EVENTS_V13_COLUMNS)
                          if _has_table(db, 'events') else True),
            'foreign_key_check': db.execute('PRAGMA foreign_key_check').fetchall(),
            'integrity_check': db.execute('PRAGMA integrity_check').fetchone()[0],
        }
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='tasks+events v12 → v13 迁移（一次性，可回滚）')
    parser.add_argument('--db', required=True, help='状态库路径（state.sqlite3）')
    parser.add_argument('--dry-run', action='store_true', help='只跑前置检查，不写库')
    parser.add_argument('--verify', action='store_true', help='只做迁移后自检')
    parser.add_argument('--inject-fault', action='store_true', help='提交前故意失败，验证回滚')
    args = parser.parse_args(argv)

    db_path = str(Path(args.db).expanduser())
    if not os.path.exists(db_path):
        print('找不到库：%s' % db_path, file=sys.stderr)
        return 2
    if args.verify:
        print(json.dumps(verify(db_path), ensure_ascii=False, indent=2))
        return 0

    db = sqlite3.connect(db_path, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        if args.dry_run:
            print('dry-run 通过：%s' % (preflight(db),))
            return 0
        preflight(db)
        db.close()
        db = sqlite3.connect(db_path, isolation_level=None)
        db.execute('PRAGMA foreign_keys=ON')
        target = backup(db, db_path)
        print('备份：%s' % target)
        before, after = migrate(db, inject_fault=args.inject_fault)
        print('迁移完成：%s -> %s' % (before, after))
    except MigrationError as error:
        print('迁移中止：%s' % error, file=sys.stderr)
        return 1
    finally:
        if db is not None:
            db.close()

    checks = verify(db_path)
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    problems = []
    if checks['user_version'] != TARGET_VERSION:
        problems.append('user_version=%s（应为 %s）' % (checks['user_version'], TARGET_VERSION))
    if not checks['has_all_v13_columns']:
        problems.append('tasks 缺 v13 的列')
    if not checks['has_scope']:
        problems.append('events 缺 scope')
    if checks['foreign_key_check']:
        problems.append('foreign_key_check 非空')
    if checks['integrity_check'] != 'ok':
        problems.append('integrity_check=%s' % checks['integrity_check'])
    if problems:
        print('自检未通过：' + '；'.join(problems), file=sys.stderr)
        return 1
    print('自检通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())
