#!/usr/bin/env python3
"""as_bot 真机验收：一条命令把"能不能算一致"变成可复跑的判据。

用法（在**那台 bot 机器上**跑）::

    python3 tools/bot-acceptance.py --home <bridge home>
    python3 tools/bot-acceptance.py --home <bridge home> --json

为什么需要（2026-12-01）：`as_user` 与 `as_bot` 的一致性靠"同一份实现 + 契约测试"保证，
但**真机上 bot 模式**还多几件平台事实：长连接 sidecar 必须真的在跑、ingest 网关必须真的在听、
应用权限（不是用户 scope）必须真的授过、事件必须真的通过长连接进来。这些只有在那台机器上
才能验。以前这五条散在文档与 HISTORY 里，靠人记；现在是一条命令 + 退出码。

判据全部**只读**：不改配置、不写库、不发消息。
"""

import argparse
import json
import socket
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import sqlite3  # noqa: E402

from bridge import host  # noqa: E402

#: 必须 `verified` 才说明"两种身份在这台机器上真的等价"的能力。
KEY_CAPABILITIES = ('reply', 'send_dm', 'upload_file', 'inbound_attachment',
                    'read_message', 'list_chats')
#: bot 侧**平台做不到**、必须明确 `unavailable` 的能力（判"不知道/能做"都是错）。
#: as_bot 平台**确实**做不到的条目。`read_p2p` 不在里面了：真机核对过，bot 能读
#: "已知 chat_id 的自己参与的私聊"，只是不能枚举 p2p 会话（那是 `--types p2p` 的限制）。
BOT_UNSUPPORTED = ()


def mask(value, keep=6):
    text = str(value or '')
    return text[:keep] + '…' + text[-4:] if len(text) > keep + 6 else (text or '')


def check_identity(config):
    """① 配置确实是 bot 身份，且必要字段齐全（open_id 必须是**这个应用下**的）。"""
    identity = (config or {}).get('identity') or {}
    bot = identity.get('bot') or {}
    mode = identity.get('mode')
    problems = []
    if mode != 'bot':
        problems.append('identity.mode=%r（这台机器不是 bot 身份）' % (mode,))
    for key in ('app_id', 'bot_open_id'):
        if not bot.get(key):
            problems.append('identity.bot.%s 缺失' % key)
    if not bot.get('sidecar'):
        problems.append('identity.bot.sidecar 缺失（inproc/service 二选一）')
    owner = (config or {}).get('target_open_id')
    if not owner:
        problems.append('target_open_id 缺失（不知道谁是主人）')
    detail = 'mode=%s app_id=%s bot_open_id=%s sidecar=%s owner=%s' % (
        mode, mask(bot.get('app_id')), mask(bot.get('bot_open_id')),
        bot.get('sidecar'), mask(owner))
    return {'name': 'identity_config', 'ok': not problems, 'detail': detail,
            'problems': problems}


def check_snapshot(status):
    """② 能力快照是**实测**的（source=probe），关键能力 verified、平台不支持的是 unavailable。"""
    snapshot = (status or {}).get('capabilities') or {}
    problems = []
    # identity_mode 在快照里（`status.capabilities.identity_mode`），不是 status 顶层。
    mode = snapshot.get('identity_mode') or (status or {}).get('identity_mode')
    if mode != 'bot':
        problems.append('status.json 快照 identity_mode=%r（应为 bot）' % (mode,))
    if snapshot.get('source') != 'probe':
        problems.append('能力快照 source=%r（应为 probe：应用权限没探测到）' % snapshot.get('source'))
    states = {}
    for name in KEY_CAPABILITIES:
        state = ((snapshot.get('capabilities') or {}).get(name) or {}).get('state')
        states[name] = state
        if state != 'verified':
            problems.append('%s=%r（应为 verified）' % (name, state))
    for name in BOT_UNSUPPORTED:
        state = ((snapshot.get('capabilities') or {}).get(name) or {}).get('state')
        states[name] = state
        if state != 'unavailable':
            problems.append('%s=%r（bot 侧平台做不到，应为 unavailable）' % (name, state))
    return {'name': 'capabilities_probe', 'ok': not problems,
            'detail': 'source=%s summary=%s' % (snapshot.get('source'), snapshot.get('summary')),
            'states': states, 'problems': problems}


def check_sidecar():
    """③ 长连接 sidecar 单元**已加载**（`ws client ready` 不算，那条判据害过一次）。"""
    try:
        state = host.service_state(host.IDENTITY_SIDECAR_LABEL)
    except Exception as error:  # noqa: BLE001
        return {'name': 'sidecar_unit', 'ok': False,
                'detail': '查询失败：%s' % type(error).__name__, 'problems': [str(error)]}
    problems = [] if state.get('loaded') else ['sidecar 单元未加载（%s）' % host.IDENTITY_SIDECAR_LABEL]
    return {'name': 'sidecar_unit', 'ok': not problems,
            'detail': 'loaded=%s pid=%s' % (state.get('loaded'), state.get('pid')),
            'problems': problems}


def check_gateway(config, home):
    """④ 回环 ingest 网关：token 在（0600）且端口真的在听。"""
    problems = []
    token_path = Path(home) / 'gateway-token'
    if not token_path.exists():
        problems.append('缺 gateway-token（sidecar 启动第一件事就是读它）')
    else:
        mode = token_path.stat().st_mode & 0o777
        if mode != 0o600:
            problems.append('gateway-token 权限 %o（应为 600）' % mode)
    port = (((config or {}).get('identity') or {}).get('bot') or {}).get('gateway_port') or 8787
    try:
        with socket.create_connection(('127.0.0.1', int(port)), timeout=3):
            host_pid = True
    except OSError:
        host_pid = False
    if not host_pid:
        problems.append('127.0.0.1:%s 没人听（网关没在跑）' % port)
    return {'name': 'ingest_gateway', 'ok': not problems,
            'detail': 'token=%s port=%s listening=%s' % (
                'yes' if token_path.exists() else 'no', port, host_pid),
            'problems': problems}


def check_ingest_evidence(database, days=7):
    """⑤ 真凭据：最近 N 天确实有**通过长连接进来**的消息（不是搜索采到的）。

    `bot.select` 的 `collect()` 只会在 `ingest` 入队后按 id 取正文；这里用"inbox 里最近有
    消息、且 sidecar 日志出现过 forwarded"两件事交叉验证——日志找不到就明说找不到，不当作通过。
    """
    problems = []
    recent = 0
    try:
        # **只读**打开：`Store(...)` 会切 WAL、甚至就地迁移 v1..v6 老库，
        # 一个自称"只读"的验收工具不该改生产库（2026-12-01 圆桌 P2）。
        connection = sqlite3.connect('file:%s?mode=ro' % database, uri=True)
        try:
            row = connection.execute(
                'SELECT COUNT(*) FROM inbox WHERE received_at >= ?',
                (__import__('time').time() - days * 86400,)).fetchone()
            recent = int(row[0]) if row else 0
        finally:
            connection.close()
    except Exception as error:  # noqa: BLE001
        problems.append('读库失败：%s' % type(error).__name__)
    log = Path(database).parent / 'identity-sidecar.stdout.log'
    forwarded = False
    if log.exists():
        try:
            forwarded = 'forwarded om_' in log.read_text(encoding='utf-8', errors='ignore')[-200000:]
        except OSError:
            forwarded = False
    if not log.exists():
        problems.append('找不到 %s（sidecar 日志；换个单元名就是没在跑）' % log.name)
    elif not forwarded:
        problems.append('sidecar 日志里没有 "forwarded om_"（长连接可能被别人抢走了）')
    if recent == 0:
        problems.append('最近 %d 天 inbox 没有新消息（没有人 @ 过机器人？）' % days)
    return {'name': 'ingest_evidence', 'ok': not problems,
            'detail': 'inbox_%dd=%d forwarded=%s' % (days, recent, forwarded),
            'problems': problems}


def run(home, days=7):
    home = Path(home)
    config_path = home / 'config.json'
    status_path = home / 'status.json'
    checks = []
    try:
        config = json.loads(config_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        config = {}
        checks.append({'name': 'config_readable', 'ok': False,
                       'detail': str(error)[:120], 'problems': ['读不到 config.json']})
    checks.append(check_identity(config))
    try:
        status = json.loads(status_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        status = {}
        checks.append({'name': 'status_readable', 'ok': False,
                       'detail': str(error)[:120], 'problems': ['读不到 status.json']})
    checks.append(check_snapshot(status))
    checks.append(check_sidecar())
    checks.append(check_gateway(config, home))
    checks.append(check_ingest_evidence(home / 'state.sqlite3', days=days))
    return {'home': str(home), 'verdict': 'ok' if all(item['ok'] for item in checks) else 'fail',
            'checks': checks}


def main(argv=None):
    parser = argparse.ArgumentParser(description='as_bot 真机验收（只读；五条判据）')
    parser.add_argument('--home', default=None, help='bridge home（默认按平台推导）')
    parser.add_argument('--days', type=int, default=7, help='最近多少天内要有长连接进来的消息')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    home = Path(args.home).expanduser() if args.home else Path(host.default_home())
    result = run(home, days=args.days)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print('as_bot 真机验收：%s（%s）' % (result['verdict'].upper(), home))
        for item in result['checks']:
            print('  %-4s %-18s %s' % ('PASS' if item['ok'] else 'FAIL',
                                       item['name'], item['detail']))
            for problem in item.get('problems') or []:
                print('       - %s' % problem)
        print('\n用法提示：五条全 PASS 才叫"两种身份在这台机器上真的一致"；'
              '任何一条 FAIL 都先按提示处理，别把"契约测试过了"当成"真机过了"。')
    return 0 if result['verdict'] == 'ok' else 1


if __name__ == '__main__':
    sys.exit(main())
