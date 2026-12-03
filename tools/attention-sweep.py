#!/usr/bin/env python3
"""一次性清账：把"挂了很久的待人工项"按同一条出口关掉（默认只报告，``--apply`` 才写）。

用法::

    python3 tools/attention-sweep.py --home <bridge home>                     # 只报告
    python3 tools/attention-sweep.py --home <bridge home> --apply             # 关掉所有超过阈值的
    python3 tools/attention-sweep.py --home <bridge home> --apply --older-than-days 7 --cap 200

为什么需要它：``needs_attention`` 的消息、``needs_attention``/``outcome_unknown`` 的出站行、``dead``
的待办事件，过去只能**一条条**``feishu-bridge attention close``。一台跑了几个月、中途换过代码的
机器会攒出几十条（真机：67 条消息 / 57 条出站 / 30 个 dead 事件，最老 340 小时），``doctor``
的 ``attention_clear`` 永远 warn，真正**新的**故障就淹没了。

三条纪律（与 ``bridge/attention.py`` 一致）：

1. **只走既有出口**：逐条调 ``attention.close``，不手写 UPDATE——否则就多出一份"怎么关门"的实现；
2. **只关"够老"的**：``--older-than-days`` 默认 3 天，刚失败的留给人和下一拍重试；
3. **可复跑**：``--dry-run`` 是默认行为；``--apply`` 先 ``VACUUM INTO`` 备份再动手，关完打印明细。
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

from bridge import attention as attention_tool  # noqa: E402
from bridge.store import Store  # noqa: E402

DEFAULT_DAYS = 3.0


def collect(store, now, older_than_days, kinds=None):
    """把够老的待人工项挑出来：``[{ref, kind, when, age_days, reason, preview}]``。"""
    cutoff = now - max(0.0, float(older_than_days)) * 86400.0
    picked = []
    for row in attention_tool.items(store):
        if row['when'] is None or float(row['when']) > cutoff:
            continue
        if kinds and row['kind'] not in kinds:
            continue
        picked.append({'ref': row['ref'], 'kind': row['kind'],
                       'age_days': round((now - float(row['when'])) / 86400.0, 1),
                       'reason': (row.get('reason') or '')[:120],
                       'preview': row.get('preview') or ''})
    picked.sort(key=lambda item: (-item['age_days'], item['ref']))
    return picked


def reason_summary(picked):
    """按原因归并：先看"这些到底是什么故障"，再决定要不要关。"""
    buckets = {}
    for item in picked:
        key = (item['reason'] or '（没有原因）').split(':')[0].strip()[:60]
        buckets[key] = buckets.get(key, 0) + 1
    return sorted(buckets.items(), key=lambda pair: (-pair[1], pair[0]))


def backup(database):
    target = str(database) + '.sweep-%d' % int(time.time())
    connection = sqlite3.connect('file:%s?mode=ro' % database, uri=True)
    try:
        connection.execute('VACUUM INTO ?', (target,))
    finally:
        connection.close()
    os.chmod(target, 0o600)
    return target


def sweep(store, picked, note, now, cap=None):
    """逐条走 ``attention.close``；返回 ``{'closed': [...], 'failed': [...]}``。"""
    closed, failed = [], []
    for item in picked[:cap] if cap else picked:
        try:
            result = attention_tool.close(store, item['ref'], note, now)
        except Exception as error:  # noqa: BLE001 - 单条失败不能中断整批
            failed.append(dict(item, error='%s: %s' % (type(error).__name__, error)))
            continue
        if result.get('ok'):
            closed.append(dict(item, before=result.get('before'), after=result.get('after')))
        else:
            failed.append(dict(item, error=result.get('reason') or result.get('error') or '关单被拒'))
    return {'closed': closed, 'failed': failed}


def main(argv=None):
    parser = argparse.ArgumentParser(description='按年龄清掉陈旧的待人工项（默认只报告）')
    parser.add_argument('--home', default=None, help='bridge home（默认按平台推导）')
    parser.add_argument('--db', default=None, help='直接指定状态库（优先于 --home）')
    parser.add_argument('--older-than-days', type=float, default=DEFAULT_DAYS,
                        help='只处理"挂了多少天以上"的（默认 %s）' % DEFAULT_DAYS)
    parser.add_argument('--kind', action='append', default=None,
                        help='限定类别：消息/出站/待办（可重复，默认全部）')
    parser.add_argument('--cap', type=int, default=None, help='最多关多少条（默认不限）')
    parser.add_argument('--note', default=None,
                        help='关单理由（默认带日期，便于事后分辨是自动清账）')
    parser.add_argument('--apply', action='store_true', help='真的关（不加只报告）')
    parser.add_argument('--json', action='store_true', help='输出 JSON（给脚本用）')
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

    now = time.time()
    store = Store(str(database))
    try:
        picked = collect(store, now, args.older_than_days, kinds=args.kind)
        summary = {'database': str(database), 'older_than_days': args.older_than_days,
                   'now': int(now), 'candidates': len(picked),
                   'by_kind': {}, 'by_reason': reason_summary(picked)}
        for item in picked:
            summary['by_kind'][item['kind']] = summary['by_kind'].get(item['kind'], 0) + 1
        if not picked:
            print('没有超过 %.1f 天的待人工项（不需要清账）' % args.older_than_days)
            return 0
        note = args.note or ('stale auto-close %s：超过 %.0f 天没人处理'
                             % (time.strftime('%Y-%m-%d'), args.older_than_days))
        if not args.apply:
            summary['mode'] = 'dry-run'
            summary['note'] = note
            if args.json:
                print(json.dumps(dict(summary, items=picked), ensure_ascii=False, indent=2))
                return 0
            print('将关闭 %d 条（超过 %.1f 天）：' % (len(picked), args.older_than_days))
            for item in picked:
                print('  %-16s %-4s %6.1f 天  %s' % (item['ref'], item['kind'],
                                                     item['age_days'], item['reason'][:60]))
            print('\n按原因：')
            for reason, count in summary['by_reason']:
                print('  %3d × %s' % (count, reason))
            print('\n理由将是：%s' % note)
            print('确认无误后加 --apply（会先 VACUUM INTO 备份）')
            return 0

        backup_path = backup(str(database))
        outcome = sweep(store, picked, note, now, cap=args.cap)
        summary.update({'mode': 'apply', 'note': note, 'backup': backup_path,
                        'closed': outcome['closed'], 'failed': outcome['failed']})
        left = len(store.attention_items()['inbox']) + len(store.attention_items()['outbox']) \
            + len(store.attention_items()['events'])
        summary['attention_left'] = left
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        print('已关 %d 条，失败 %d 条；备份：%s' % (len(outcome['closed']),
                                                   len(outcome['failed']), backup_path))
        for item in outcome['failed']:
            print('  失败：%-16s %s' % (item['ref'], item.get('error')))
        print('剩余待人工项：%d 条' % left)
        return 0 if not outcome['failed'] else 1
    finally:
        store.close()


if __name__ == '__main__':
    sys.exit(main())
