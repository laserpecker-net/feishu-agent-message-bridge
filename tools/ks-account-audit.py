#!/usr/bin/env python3
"""一账号一 bridge 审计（P1-4）：**在 KS 云主机上**跑，看同一个飞书账号是否有多台机器在写。

为什么需要它：两台机同时以 as_user 身份登同一个飞书账号，会双采集、双回复、双写账本；
而"一机一种身份"只是人工纪律，没有判据。KS 侧有**唯一的事实**：每条教材都带
``owner_open_id`` 与 ``origin``（KS 用 ``sha256(open_id|label)`` 记来源），所以
"同一个 open_id 在最近 N 天里由**多个 label** 写过东西"就是多 bridge 的信号。

用法（KS 主机上，root）::

    python3 tools/ks-account-audit.py                  # 人类可读
    python3 tools/ks-account-audit.py --days 7 --json  # 机器可读

只读：不写库、不改白名单。真正的处置（停掉一台、或给 bot 机换应用）仍由管理员决定。
"""

import argparse
import json
import subprocess
import sys

DEFAULT_DAYS = 7


def group_rows(rows):
    """把 ``[(owner_open_id, origin, n)]`` 归并成 ``{owner: {origin: n}}``。"""
    owners = {}
    for owner, origin, count in rows:
        owner = (owner or '').strip()
        origin = (origin or '').strip() or '(unknown)'
        if not owner:
            continue
        bucket = owners.setdefault(owner, {})
        bucket[origin] = bucket.get(origin, 0) + int(count or 0)
    return owners


def verdict(owners):
    """多来源 = 多台机器在写同一账号；返回 ``(ok, problems)``。"""
    problems = []
    for owner, origins in sorted(owners.items()):
        if len(origins) > 1:
            problems.append({'owner_open_id': owner, 'origins': origins,
                             'note': '同一个账号由 %d 个来源在写：很可能是两台机都以 as_user '
                                     '身份跑 bridge（双采集/双回复）；确认后停掉一台' % len(origins)})
    return (not problems), problems


def query(db='ks', days=DEFAULT_DAYS, runner=None):
    """从 PG 取"最近 N 天每个 owner 的来源（origin）分布"。只读。

    origin **不在** ``teaching`` 表里——它在 ``teaching_audit``（KS 用
    ``sha256(open_id|label)`` 记每条教材是"哪台机/哪个 label"写的），所以按 target_id 关联。
    """
    sql = ("SELECT t.owner_open_id, a.origin, count(*) "
           "  FROM teaching t JOIN teaching_audit a ON a.target_id = t.id "
           " WHERE a.action = 'create' AND t.created_at_ms > (extract(epoch from now()) - %d)*1000 "
           " GROUP BY 1,2") % (max(1, int(days)) * 86400)
    command = ['sudo', '-u', 'postgres', 'psql', '-d', db, '-At', '-F', '|', '-c', sql]
    runner = runner or (lambda argv: subprocess.run(argv, capture_output=True, text=True))
    done = runner(command)
    if getattr(done, 'returncode', 1) != 0:
        raise RuntimeError('psql 失败：%s' % (getattr(done, 'stderr', '') or '')[:200])
    rows = []
    for line in (getattr(done, 'stdout', '') or '').splitlines():
        parts = line.split('|')
        if len(parts) == 3:
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description='审计同一账号是否多台机器在写（只读，在 KS 主机上跑）')
    parser.add_argument('--db', default='ks', help='PG 库名（默认 ks）')
    parser.add_argument('--days', type=int, default=DEFAULT_DAYS, help='回看天数（默认 7）')
    parser.add_argument('--json', action='store_true', help='机器可读')
    args = parser.parse_args(argv)
    try:
        rows = query(args.db, args.days)
    except RuntimeError as error:
        print('%s' % error, file=sys.stderr)
        return 2
    owners = group_rows(rows)
    ok, problems = verdict(owners)
    if args.json:
        print(json.dumps({'ok': ok, 'days': args.days, 'owners': owners,
                          'problems': problems}, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    print('最近 %d 天，写入过教材的账号 %d 个' % (args.days, len(owners)))
    for owner, origins in sorted(owners.items()):
        masked = owner[:8] + '…' if len(owner) > 8 else owner
        print('  %s  来源 %d 个：%s' % (masked, len(origins),
                                      ', '.join('%s×%d' % (origin[:10], n)
                                                for origin, n in sorted(origins.items()))))
    if problems:
        print('\n⚠️ 同一账号由多个来源在写（多 bridge 信号）：')
        for item in problems:
            print('  · %s…  %s' % (item['owner_open_id'][:8], item['note']))
        return 1
    print('\n没有发现"一账号多来源"的迹象。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
