#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""候选闸门 / 排序分 / 分桶的 CLI 入口（I-07 + D1 v2，2026-11-30）。

**核心实现在 `bridge/knowledge_miner.py`**（闸门、公式、配额只能有一份；release 只发
`bridge/*.py`，定时挖掘将来也跑在 service 进程里）。本文件只做参数解析、跨文件去重
（全局 text_hash）与打印。

D1 v2 要点：
- Risk 硬闸门：命中密钥/PII/成本毛利薪酬/客户名单/佣金/返点/分成比例/结佣 → `status=blocked`，
  **不打分、不进推荐、accept 永不写入**；
- 配额：每批推荐 = Top-N（N=min(20, max(5, ceil(0.1·pending)))），其余 backlog；
- 去重：同文→duplicate；自由文本近似且同 topic_key→near_duplicate；结构化行只判同文；
- 排序分：`S′ = 0.45·可执行性 + 0.35·具体性 + 0.20·新近度`，写 `formula_ver`。
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.knowledge_quality import apply_scores as apply_knowledge_scores  # noqa: E402
from bridge.knowledge_miner import (  # noqa: E402,F401
    BLOCK_PATTERNS, DUP_OVERLAP, FORMULA_VER, RECOMMEND_MAX, RECOMMEND_MIN,
    RECOMMEND_RATIO, TIER_BACKUP, TIER_RECOMMEND, WEIGHTS, assign_buckets, block_reason,
    bucket_of, candidate_glob, evidence_info, executability, file_paths, is_structured,
    load_rows, overlap, recency, save_rows, score_file, score_rows, specificity,
    strip_non_body, text_hash, tier_of, token_set, topic_key,
)


def _collect(repo, explicit=None):
    """读所有目标文件，返回 [(path, rows)]；跨文件共享"已知同文"集合。"""
    targets = []
    for path in file_paths(repo, explicit):
        targets.append((path, load_rows(path)))
    return targets


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='tools/candidate_score.py',
        description='按 D1 v2 给候选过闸门、算排序分、分桶写回（不写 KS）')
    parser.add_argument('--file', default=None, help='只处理这一个候选文件（默认全部 ks-*.jsonl）')
    parser.add_argument('--report', action='store_true', help='只打印统计（不写回）')
    parser.add_argument('--recompute', action='store_true',
                        help='显式重算并写回（accept 发现 formula_ver 不一致时用它）')
    parser.add_argument('--all', dest='all_files', action='store_true',
                        help='对全部候选文件重算（默认即全部；兼容规范写法 --recompute --all）')
    parser.add_argument('--check-ks', action='store_true',
                        help='额外只读拉一次云端共享教材，用于同文去重')
    parser.add_argument('--deny-candidate-regex', action='append', default=None, metavar='PATTERN',
                        help='候选级否定正则（命中视同硬闸门 deny）')
    parser.add_argument('--now-ms', type=int, default=None, help='固定"现在"（复跑用）')
    parser.add_argument('--home', default=None, help='bridge home（--check-ks 时用）')
    parser.add_argument('--repo', default=None, help='候选目录所在仓库根（测试用）')
    return parser.parse_args(argv)


def _ks_texts(home, limit=200):
    """读云端全部条目做同文去重（**翻页读全**，不是只看第一页 200 条）。

    只读第一页会让 >200 条的库里旧条目"不存在"→ 重复推荐；2026-12-01 圆桌 A5。
    """
    from bridge import host, shared_teach
    home = Path(home).expanduser() if home else host.default_home()
    result = shared_teach.list_teachings(home, limit=limit)
    if result.get('state') != 'ok':
        return [], result.get('state') or result.get('error_code')
    try:
        items, pages, truncated = shared_teach.list_all_teachings(home, page_limit=limit)
    except RuntimeError as error:
        return [], str(error)[:160]
    if truncated:
        print('warning: 云端条目没读全（%d 页后仍有更多）：同文去重可能漏判' % pages,
              file=sys.stderr)
    return [str(item.get('text') or '') for item in items], None


def main(argv=None):
    args = _parse_args(argv)
    repo = Path(args.repo).expanduser() if args.repo else REPO
    targets = _collect(repo, args.file)
    if not targets:
        print('找不到候选文件（var/candidates/ks-*.jsonl）', file=sys.stderr)
        return 2
    deny = []
    for pattern in args.deny_candidate_regex or ():
        try:
            deny.append(re.compile(pattern))
        except re.error as error:
            print('正则不合法：%s' % error, file=sys.stderr)
            return 2
    ks_texts, ks_state = ([], None)
    if args.check_ks:
        ks_texts, ks_state = _ks_texts(args.home)
    # 跨文件同文集合：**先出现的文件赢**，后面的文件里同文的判 duplicate。
    # 不能把"所有文件的 hash（含自己）"整体传进去——那会让每一行都和自己重复，
    # 全部被判 duplicate（2026-11-30 圆桌修好双哈希后暴露出来的第二个 bug）。
    # 文件内重复由 assign_buckets 自己的 seen 集合处理（第一条留下、后面的 drop）。
    previous_hashes = []
    total = {'files': 0, 'rows': 0, 'recommended': 0, 'backlog': 0, 'blocked': 0,
             'duplicate': 0, 'near_duplicate': 0, 'quota_n': 0}
    for path, rows in targets:
        stats = assign_buckets(rows, now_ms=args.now_ms, deny_patterns=deny,
                               known_hashes=previous_hashes, ks_texts=ks_texts)
        previous_hashes.extend(text_hash(str(row.get('text') or '')) for row in rows)
        apply_knowledge_scores(rows)  # §4.7 K 与 S′ 一起写回（唯一实现）
        if not args.report:
            save_rows(path, rows)
        total['files'] += 1
        total['rows'] += len(rows)
        for key in ('recommended', 'backlog', 'blocked', 'duplicate', 'near_duplicate'):
            total[key] += stats[key]
        total['quota_n'] += stats['quota_n']
        print('%s：%d 条 → 推荐 %d / backlog %d / blocked %d / duplicate %d / near %d（配额 N=%d）'
              % (Path(path).name, len(rows), stats['recommended'], stats['backlog'],
                 stats['blocked'], stats['duplicate'], stats['near_duplicate'], stats['quota_n']))
        for row in sorted([item for item in rows if item.get('bucket') == 'recommended'],
                          key=lambda item: -(item.get('value_score') or 0)):
            print('  推荐 %s  %s' % ('%.3f' % row['value_score'], row.get('name')))
    print('合计：%d 个文件 / %d 条 → 推荐 %d、backlog %d、blocked %d、duplicate %d、near %d（formula_ver=%s，%s）'
          % (total['files'], total['rows'], total['recommended'], total['backlog'],
             total['blocked'], total['duplicate'], total['near_duplicate'], FORMULA_VER,
             '只报告未写回' if args.report else '已写回候选行'))
    if args.check_ks:
        print('云端比对：%s（%d 条）' % ('失败（%s）' % ks_state if ks_state else 'ok',
                                     len(ks_texts)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
