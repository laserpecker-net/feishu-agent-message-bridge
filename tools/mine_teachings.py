#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""聊天记录 → 候选教材的 CLI 入口（I-06/M-01）。

**核心实现在 `bridge/knowledge_miner.py`**（挖掘/过滤/LLM/打分必须住在 bridge：
release 只发 `bridge/*.py`，定时挖掘跑在 service 进程里）。本文件只剩参数解析与打印，
不复制任何公式或过滤器。
"""

import argparse
import json
import os
import sys
import urllib.error  # noqa: F401  (测试通过本模块 patch urllib；与核心共用同一个模块对象)
import urllib.request  # noqa: F401
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge import host  # noqa: E402
from bridge.knowledge_miner import (  # noqa: E402,F401
    CONFIDENTIAL, DEFAULT_BASE_URL_ENV, DEFAULT_DAYS, DEFAULT_EXPOSE, DEFAULT_KEY_ENV,
    DEFAULT_MODEL_ENV, FILTERS, GREETINGS, HARD_SECRET, MAX_CANDIDATES_PER_CALL,
    MAX_PACK_CHARS, MIN_QUESTION_TOKENS, NAME_MAX, PII, SENSITIVE_BIZ,
    SYSTEM_PROMPT, TEXT_MAX, TEXT_MIN, build_pairs, build_request, call_llm,
    call_llm_messages, candidate_output_path, filter_hits, load_events,
    load_owner, mine, parse_candidates_json, resolve_answers, _write_candidates,
)



# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='tools/mine_teachings.py',
        description='读本机 state.sqlite3，把主人相关的问答提炼成候选教材（只写本机 var/candidates/，绝不写 KS）')
    parser.add_argument('--home', default=None, help='bridge home（默认 host.default_home()）')
    parser.add_argument('--db', default=None, help='state.sqlite3 路径（默认 <home>/state.sqlite3）')
    parser.add_argument('--days', type=int, default=DEFAULT_DAYS, help='回看天数（默认 %d）' % DEFAULT_DAYS)
    parser.add_argument('--max-questions', type=int, default=None,
                        help='最多打包多少条 Q&A（按 claim 时间倒序）')
    parser.add_argument('--include-group', action='store_true',
                        help='连"主人在群里问"的也算（他人的群消息永远不挖）')
    parser.add_argument('--dry-run', action='store_true',
                        help='只统计、不调模型、不写文件（用于估算可挖量）')
    parser.add_argument('--base-url', default=None,
                        help='OpenAI 兼容 base URL（默认取环境变量 %s）' % DEFAULT_BASE_URL_ENV)
    parser.add_argument('--api-key-env', default=DEFAULT_KEY_ENV,
                        help='从哪个环境变量读 key（默认 %s；key 不落盘、不打印）' % DEFAULT_KEY_ENV)
    parser.add_argument('--model', default=None,
                        help='模型名（默认取环境变量 %s）' % DEFAULT_MODEL_ENV)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    home = Path(args.home).expanduser() if args.home else host.default_home()
    db_path = Path(args.db).expanduser() if args.db else Path(home) / 'state.sqlite3'
    if not db_path.is_file():
        print(json.dumps({'error': '找不到事件库：%s' % db_path}, ensure_ascii=False))
        return 2
    # 机器级 miner.env（0600）：凭证不写 shell profile、不进配置；已有环境变量优先。
    from pathlib import Path as _Path
    from bridge import knowledge_miner as _miner
    # `args.home` 可能是 None（工具默认）、也可能是 `~/x`：两种都要解析成真实目录，
    # 否则 miner.env 永远"找不到"（2026-12-01 圆桌 P1）。
    home_dir = _Path(args.home).expanduser() if args.home else _Path(host.default_home())
    env_path = _miner.miner_env_path(home_dir)
    injected = _miner.load_env_file(env_path)
    if not injected and env_path.exists() is False:
        print('miner: 没有 %s，按环境变量 MINER_LLM_* 走（可新建 0600 文件放凭证）'
              % env_path, file=sys.stderr)
    if injected:
        print('miner: 已加载 %s（%s）' % (_miner.MINER_ENV_NAME, ','.join(injected)),
              file=sys.stderr)
    base_url = args.base_url or os.environ.get(DEFAULT_BASE_URL_ENV)
    model = args.model or os.environ.get(DEFAULT_MODEL_ENV) or ''
    api_key = os.environ.get(args.api_key_env)
    if not args.dry_run and not base_url:
        print(json.dumps({'error': '没有 LLM base URL：设置 %s 或 --base-url（只做统计请加 --dry-run）'
                          % DEFAULT_BASE_URL_ENV}, ensure_ascii=False))
        return 2
    stats, _candidates = mine(
        db_path, home, days=args.days, include_group=args.include_group,
        max_questions=args.max_questions, dry_run=args.dry_run,
        base_url=base_url, model=model or None, api_key=api_key)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0 if 'error' not in stats else 2


if __name__ == '__main__':
    raise SystemExit(main())
