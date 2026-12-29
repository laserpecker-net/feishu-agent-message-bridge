#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""聊天记录 → 候选教材的 CLI 入口（I-06/M-01）。

**核心实现在 `bridge/knowledge_miner.py`**（挖掘/过滤/模型调用/打分必须住在 bridge：
release 只发 `bridge/*.py`，定时挖掘跑在 service 进程里）。本文件只剩参数解析与打印，
不复制任何公式或过滤器。

模型只走 `company.complete(home, 'mining', messages)`：本 CLI **没有** base URL /
api key / model 参数，也不读独立凭据文件；权限由 `company.permitted(home, 'mining')`
判定，未授权直接返回可诊断的 `state=unauthorized`。
"""

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge import host  # noqa: E402
from bridge.knowledge_miner import (  # noqa: E402,F401
    CONFIDENTIAL, DEFAULT_DAYS, DEFAULT_EXPOSE, FILTERS, GREETINGS, HARD_SECRET,
    MAX_CANDIDATES_PER_CALL, MAX_PACK_CHARS, MIN_QUESTION_TOKENS, NAME_MAX, PII,
    SENSITIVE_BIZ, SYSTEM_PROMPT, TEXT_MAX, TEXT_MIN, build_pairs, build_request,
    call_llm, candidate_output_path, filter_hits, load_events, load_owner, mine,
    parse_candidates_json, resolve_answers, _write_candidates,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='tools/mine_teachings.py',
        description='读本机 state.sqlite3，把主人相关的问答提炼成候选教材'
                    '（只写本机 var/candidates/，绝不写 KS）')
    parser.add_argument('--home', default=None, help='bridge home（默认 host.default_home()）')
    parser.add_argument('--db', default=None, help='state.sqlite3 路径（默认 <home>/state.sqlite3）')
    parser.add_argument('--days', type=int, default=DEFAULT_DAYS,
                        help='回看天数（默认 %d）' % DEFAULT_DAYS)
    parser.add_argument('--max-questions', type=int, default=None,
                        help='最多打包多少条 Q&A（按 claim 时间倒序）')
    parser.add_argument('--include-group', action='store_true',
                        help='连"主人在群里问"的也算（他人的群消息永远不挖）')
    parser.add_argument('--dry-run', action='store_true',
                        help='只统计、不调模型、不写文件（同样需要 mining 授权）')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    home = Path(args.home).expanduser() if args.home else host.default_home()
    db_path = Path(args.db).expanduser() if args.db else Path(home) / 'state.sqlite3'
    if not db_path.is_file():
        print(json.dumps({'error': '找不到事件库：%s' % db_path}, ensure_ascii=False))
        return 2
    stats, _candidates = mine(
        db_path, home, days=args.days, include_group=args.include_group,
        max_questions=args.max_questions, dry_run=args.dry_run)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0 if 'error' not in stats else 2


if __name__ == '__main__':
    raise SystemExit(main())
