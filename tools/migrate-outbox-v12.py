#!/usr/bin/env python3
"""把状态库的 outbox 从 v11 迁到 v12：允许 ``kind='file'``（产物回传）并加 ``attach`` 列。

用法::

    python3 tools/migrate-outbox-v12.py --db <bridge home>/state.sqlite3 --dry-run
    python3 tools/migrate-outbox-v12.py --db <bridge home>/state.sqlite3 --park-inflight
    python3 tools/migrate-outbox-v12.py --db <bridge home>/state.sqlite3 --verify

安全边界：``--dry-run`` **不备份、不写库**；实迁先 ``VACUUM INTO`` 备份并 chmod 0600
（里面有消息正文），再在一个 ``BEGIN IMMEDIATE`` 里重建。

**这条迁移不可逆**：旧 release 读到 ``user_version=12`` 会拒绝启动（下界门禁）。所以：

1. **先停服务**（``feishu-bridge stop``）——迁移期间没人能认领 outbox；
2. 备份文件留在库旁边（``*.v11-<时间戳>``），要回滚就把备份拷回去并装回旧 release；
3. 迁移完必须**重启服务**才生效（release 在 import 时定死）。

三个坑照抄 v8 那份（都实测过）：``ALTER TABLE RENAME`` 会把索引/触发器一起搬走（先按名字 DROP）、
禁用 ``executescript``（它执行前自动 COMMIT，中途失败留半个库）、备份用 ``VACUUM INTO``
（WAL 下 ``cp`` 拿不到一致快照）。
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge.store import OUTBOX_V12_DDL, migrate_outbox_to_v12  # noqa: E402

IN_FLIGHT = ('send_started', 'verifying')

#: 当前迁移的库路径（``main`` 里设置）：preflight 用它去找同目录的 status.json。
DB_PATH = None


class MigrationError(RuntimeError):
    pass


def _count(db, sql, params=()):
    return db.execute(sql, params).fetchone()[0]


def service_running(home):
    """服务还在跑吗（看 status.json 心跳）。

    脚本一直自称"先停服"，但那只是注释：没有判据，忘了停就迁，VACUUM INTO 与重建表之间仍有
    发送窗口，可能把一条**已经发出去**的消息重新认领重发（2026-11-30 圆桌 P1-7）。
    """
    import json
    import time
    path = Path(home) / 'status.json'
    try:
        status = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    # **先看 pid 是否还活着**：只按心跳年龄判会把"刚停服几秒"误判成"服务在跑"
    # （2026-11-30 真机：停服后立刻迁移，被自己的闸门拦住）。
    pid = status.get('pid')
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, 0)
        except OSError:
            return False          # 进程没了：status.json 只是残留
        return True               # 进程还在：无论心跳多旧都算在跑
    heartbeat = status.get('heartbeat_at')
    if not isinstance(heartbeat, (int, float)):
        return False
    return (time.time() - heartbeat) < 120


def preflight(db, allow_in_flight=False):
    """迁移前必须成立的前提；任何一条不满足就中止并说清下一步。"""
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == 12:
        raise MigrationError('库已经是 v12，不需要迁移')
    if version != 11:
        raise MigrationError('库是 v%s，这个脚本只处理 v11（先跑 feishu-bridge doctor 看该跑哪一步）'
                             % version)
    home = Path(DB_PATH).parent if DB_PATH else None
    if home is not None and service_running(home):
        raise MigrationError(
            '服务还在跑（status.json 心跳 <120 秒）：先 `feishu-bridge stop`，'
            '再确认消费者也停了，然后重跑本脚本。迁移期间有写者会造成"已发消息被重新认领"。')
    if _count(db, 'SELECT COUNT(*) FROM sqlite_master WHERE type="table" AND name="outbox"') != 1:
        # 极端情况：库是手工造/测试夹具，连 outbox 都没有。这时"迁移"= 直接建成 v12，
        # 没有账本可丢（与 v8 那个脚本对"连表都没有"的处理一致）。
        return {'rows': 0, 'states': {}, 'inflight': [], 'created': True}
    columns = [row[1] for row in db.execute('PRAGMA table_info(outbox)')]
    if 'attach' in columns:
        raise MigrationError('outbox 已经有 attach 列但 user_version 还是 v11：库被手工改过，'
                             '先查明原因，不要直接跑这个脚本')
    # 位置下标：迁移脚本用的是原生 sqlite3 连接（没有 row_factory），列名取值会 TypeError。
    in_flight = [{'row_id': row[0], 'kind': row[1], 'state': row[2]} for row in db.execute(
        'SELECT row_id,kind,state FROM outbox WHERE state IN (%s)'
        % ','.join('?' * len(IN_FLIGHT)), IN_FLIGHT).fetchall()]
    if in_flight and not allow_in_flight:
        raise MigrationError(
            '还有 %d 条正在发送（send_started/verifying）：%s。\n'
            '两种处理方式，选一种：\n'
            '  1) 让旧服务把它自己收尾（等租约过期后再迁移）；\n'
            '  2) 停服后确认这些行需要人工核对，加 --park-inflight：迁移后把它们改成 '
            'needs_attention（**不会**改成 queued——那可能重复发一条已经发出去的消息）。'
            % (len(in_flight), ','.join(str(row['row_id']) for row in in_flight[:5])))
    return {'rows': _count(db, 'SELECT COUNT(*) FROM outbox'),
            'states': dict(db.execute('SELECT state,COUNT(*) FROM outbox GROUP BY state').fetchall()),
            'inflight': in_flight}


def backup(db, db_path):
    stamp = time.strftime('%Y%m%d%H%M%S')
    target = '%s.v11-%s' % (db_path, stamp)
    suffix = 1
    while os.path.exists(target):
        target = '%s.v11-%s-%d' % (db_path, stamp, suffix)
        suffix += 1
    db.execute('VACUUM INTO ?', (target,))
    # 备份里是消息正文，权限必须跟生产库一致（0600）；VACUUM INTO 默认按 umask（常见 0644）。
    os.chmod(target, 0o600)
    return target


def park_inflight(db, rows):
    """迁移后把残留的在途行停成 ``needs_attention``，**绝不回退成 queued**。"""
    error = '迁移时仍在发送中；未确认是否已发出，需人工核对'
    for row in rows:
        db.execute('UPDATE outbox SET state=?,error=?,attempt_id=NULL,lease_until=NULL '
                   'WHERE row_id=?', ('needs_attention', error, row['row_id']))
        print('park-inflight: row=%s kind=%s → needs_attention（人工核对是否已发出）'
              % (row['row_id'], row['kind']), file=sys.stderr)
    return len(rows)


def migrate(db, dry_run=False, inject_fault=False, park=False):
    """返回 ``(before, after)``；``dry_run`` 只做前置检查，不写库。"""
    before = preflight(db, allow_in_flight=park)
    inflight = before.pop('inflight', [])
    if dry_run:
        for row in inflight:
            print('dry-run: 在途行 row=%s kind=%s（实迁需要 --park-inflight，'
                  '或先让旧服务收尾）' % (row['row_id'], row['kind']), file=sys.stderr)
        return before, dict(before, dry_run=True, parked=0)
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('BEGIN IMMEDIATE')
    try:
        after = migrate_outbox_to_v12(db)
        parked = park_inflight(db, inflight) if inflight else 0
        if inject_fault:
            raise MigrationError('--inject-fault：故意在提交前失败，用来验证回滚')
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise
    return before, dict(after, parked=parked)


def verify(db_path):
    """迁移后自检：版本、列、约束、完整性、行数不变性由 migrate 内部断言。"""
    db = sqlite3.connect(db_path)
    try:
        columns = [row[1] for row in db.execute('PRAGMA table_info(outbox)')]
        kind_check = ''
        for row in db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='outbox'"):
            kind_check = row[0] or ''
        return {
            'user_version': db.execute('PRAGMA user_version').fetchone()[0],
            'rows': _count(db, 'SELECT COUNT(*) FROM outbox'),
            'attach_column': 'attach' in columns,
            'kind_allows_file': "'file'" in kind_check,
            'foreign_key_check': db.execute('PRAGMA foreign_key_check').fetchall(),
            'integrity_check': db.execute('PRAGMA integrity_check').fetchone()[0],
            'triggers': [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='outbox'")],
            'indexes': [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='outbox' "
                "AND name NOT LIKE 'sqlite_%'")],
        }
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='outbox v11 → v12 迁移（一次性，不可回滚）')
    parser.add_argument('--db', required=True, help='状态库路径（state.sqlite3）')
    parser.add_argument('--dry-run', action='store_true', help='只跑前置检查，不写库')
    parser.add_argument('--verify', action='store_true', help='只做迁移后自检')
    parser.add_argument('--inject-fault', action='store_true',
                        help='故意在提交前抛错，用来验证回滚（测试用）')
    parser.add_argument('--park-inflight', action='store_true',
                        help='停服后残留的 send_started/verifying：迁移后停成 needs_attention')
    args = parser.parse_args(argv)

    db_path = str(Path(args.db).expanduser())
    global DB_PATH
    DB_PATH = db_path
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
            before, _ = migrate(db, dry_run=True, park=True)
            print('dry-run 通过：%s' % (before,))
            return 0
        preflight(db, allow_in_flight=args.park_inflight)
        db.close()
        db = sqlite3.connect(db_path, isolation_level=None)
        target = backup(db, db_path)
        print('备份：%s' % target)
        before, after = migrate(db, inject_fault=args.inject_fault, park=args.park_inflight)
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
    if checks['user_version'] != 12:
        problems.append('user_version=%s（应为 12）' % checks['user_version'])
    if not checks['attach_column']:
        problems.append('缺少 attach 列')
    if not checks['kind_allows_file']:
        problems.append('kind 的 CHECK 里没有 file')
    if checks['foreign_key_check']:
        problems.append('foreign_key_check 有残留：%s' % checks['foreign_key_check'][:5])
    if checks['integrity_check'] != 'ok':
        problems.append('integrity_check=%s' % checks['integrity_check'])
    if sorted(checks['triggers']) != ['outbox_immutable', 'outbox_keep_rows']:
        problems.append('outbox 触发器不完整：%s' % checks['triggers'])
    if problems:
        print('自检失败：\n- ' + '\n- '.join(problems), file=sys.stderr)
        return 1
    print('自检通过：v12、attach 列在、kind 允许 file、外键与完整性都干净')
    return 0


if __name__ == '__main__':
    sys.exit(main())
