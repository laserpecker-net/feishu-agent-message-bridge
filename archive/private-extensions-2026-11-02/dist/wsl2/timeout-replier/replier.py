#!/usr/bin/env python3
"""超时自动回复器（timeout auto-replier）。

机制：某条消息进来后，桥接在 agent_timeout（默认 240s）内没等到任何消费者回复，
> 桥接会把它标成 needs_attention 并生成一条 attention 事件。本服务发现这类消息后，
> **自动以同事A身份回一条确认消息**，问清"是否已解决 / 还需要跟进什么"。

硬规则（改模板时必须保持）：**自动回复只问不答**。
系统不知道任何业务事实，所以正文里不允许出现"已经处理好了""已对接""今天内解决"这类陈述句——
那等于替人编话。只能写"我这边还没确认""麻烦你告诉我"。

设计取舍：
  - 只发一次（本地台账按 message_id 去重），绝不重复轰炸
  - 每小时最多发 MAX_PER_HOUR 条，防异常放大
  - inbox 仍保持 needs_attention：自动回复只是"接住了"，真正的答复可能还需要人；
    所以待办清单里它不会消失（避免掩盖未解决的事）
  - 发送失败（如外部群 230027）记录后不再重试，避免风暴
  - 只读+只发消息，不删除任何数据

用法：
  python3 replier.py --dry-run      # 只看会发什么，不发
  python3 replier.py --once         # 跑一轮就退出（供测试）
  python3 replier.py                # 常驻（systemd 服务用）
  python3 replier.py --test <chat_id>  # 向指定会话发一条（验证发送链路）
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

USER_DB = os.environ.get('REPLIER_DB', '~/.feishu-personal-agent/state.sqlite3')
LEDGER = os.environ.get('REPLIER_LEDGER', '~/.feishu-personal-agent/auto-replied.json')
INTERVAL = 60
MAX_PER_HOUR = 5

# 只问不答：不要在这里写任何"已处理/已解决/已对接"之类的陈述句。
# 底部署名不可删除：对方有权知道这条不是本人打的字。
TEMPLATE = """收到，这条消息我这边没能及时回复，抱歉。

情况我这边还没确认，先跟你对一下：
1、这个问题现在是否已经解决了？
2、还需要我这边做什么（比如重发、改权限、找人对接）？

你回我一句就行，我跟进。

来自同事A的AI助手"""


def validate_template(text):
    """硬规则守卫：自动回复只问不答，出现断言式措辞就拒绝启动。"""
    banned = ('处理好了', '搞定了', '已完成', '已对接', '已经生效',
              '没问题了', '已解决好了', '已经处理好')
    hit = [w for w in banned if w in text]
    if hit:
        log(f'模板违规：出现断言式措辞 {hit}。自动回复只问不答，请修改 TEMPLATE。')
        sys.exit(2)
    if '来自同事A的AI助手' not in text:
        log('模板违规：底部缺少署名"来自同事A的AI助手"，拒绝启动。')
        sys.exit(2)


def log(msg):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f'[{ts}] {msg}', flush=True)


def load_ledger():
    try:
        with open(LEDGER, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_ledger(data):
    tmp = LEDGER + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, LEDGER)


def send_text(chat_id, text):
    """以 user 身份往会话发一条纯文本，返回 (ok, message_id_or_error)。"""
    content = json.dumps({'text': text}, ensure_ascii=False)
    data = json.dumps({'receive_id': chat_id, 'msg_type': 'text',
                       'content': content}, ensure_ascii=False)
    params = json.dumps({'receive_id_type': 'chat_id'})
    try:
        r = subprocess.run(
            ['lark-cli', 'api', 'POST', '/open-apis/im/v1/messages',
             '--params', params, '--data', data, '--as', 'user', '--format', 'json'],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as exc:
        return False, f'spawn failed: {exc}'
    try:
        d = json.loads(r.stdout)
    except Exception:
        return False, f'non-json: {r.stdout[:200]} {r.stderr[:200]}'
    if not d.get('ok', True):
        err = d.get('error') or {}
        return False, f"{err.get('type')}/{err.get('subtype')}: {err.get('message')}"
    return True, (d.get('data') or {}).get('message_id')


def pending_rows():
    import sqlite3
    conn = sqlite3.connect(f'file:{USER_DB}?mode=ro', uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("""SELECT id, chat_id, text, received_at
                               FROM inbox
                               WHERE state='needs_attention'
                               ORDER BY received_at""").fetchall()
    finally:
        conn.close()


def recent_count(ledger, window=3600):
    now = time.time()
    return sum(1 for v in ledger.values()
               if v.get('status') == 'sent' and now - v.get('ts', 0) < window)


def run_once(dry=False):
    ledger = load_ledger()
    rows = pending_rows()
    if not rows:
        log('无待处理消息')
        return 0

    sent = 0
    for row in rows:
        mid = row['id']
        if mid in ledger:
            continue
        if recent_count(ledger) >= MAX_PER_HOUR:
            log(f'达到每小时上限 {MAX_PER_HOUR}，暂停')
            break
        preview = (row['text'] or '').replace('\n', ' ')[:50]
        if dry:
            log(f'[DRY] 将回复 chat={row["chat_id"]} mid={mid} 内容预览={preview}')
            continue
        ok, info = send_text(row['chat_id'], TEMPLATE)
        if ok:
            ledger[mid] = {'ts': time.time(), 'status': 'sent',
                           'chat_id': row['chat_id'], 'reply_id': info}
            log(f'已回复 mid={mid} chat={row["chat_id"]} reply={info}')
            sent += 1
        else:
            ledger[mid] = {'ts': time.time(), 'status': 'failed',
                           'chat_id': row['chat_id'], 'error': info}
            log(f'回复失败 mid={mid} chat={row["chat_id"]}: {info}')
        save_ledger(ledger)
    return sent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--test', metavar='CHAT_ID')
    ap.add_argument('--interval', type=int, default=INTERVAL)
    args = ap.parse_args()

    if args.test:
        ok, info = send_text(args.test, TEMPLATE)
        print(('已发送: ' + str(info)) if ok else ('发送失败: ' + str(info)))
        return 0 if ok else 1

    if args.once or args.dry_run:
        run_once(dry=args.dry_run)
        return 0

    log(f'超时自动回复器启动（间隔 {args.interval}s，每小时上限 {MAX_PER_HOUR}）')
    while True:
        try:
            run_once()
        except Exception as exc:
            log(f'本轮异常: {exc}')
        time.sleep(args.interval)


if __name__ == '__main__':
    validate_template(TEMPLATE)
    sys.exit(main())
