#!/usr/bin/env python3
"""to_message() 回归测试：三种事件形态都必须归一化，未知形态必须返回 None。

不需要网络和 lark-cli，直接 python3 test_to_message.py 即可。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot_bus  # noqa: E402

PEGGY = 'ou_example000000000000000000000002'
CHAT = 'oc_example000000000000000000000000'
MID = 'om_test_0001'

cases = []
failures = []


def check(name, got, want_mid):
    ok = bool(got) and got.get('message_id') == want_mid
    cases.append((name, ok))
    if not ok:
        failures.append(f'{name}: got={got!r}')


# 1) 扁平形态（lark-cli `event consume` 实际输出）
flat = {
    'type': 'im.message.receive_v1', 'event_id': 'e1', 'id': MID, 'message_id': MID,
    'create_time': '1793256061905', 'chat_id': CHAT, 'chat_type': 'group',
    'message_type': 'text', 'sender_id': 'ou_user', 'sender_type': 'user',
    'content': '@Peggy 你好', 'mentions': [{'key': '@_user_1', 'id': PEGGY, 'name': 'Peggy'}],
}
m = bot_bus.to_message(flat)
check('扁平形态', m, MID)
assert m['create_time'] == 1793256061905, m['create_time']
assert m['sender']['sender_type'] == 'user'
assert m['mentions'][0]['id'] == PEGGY
assert bot_bus.keep(m)[0] is True, '扁平形态应被 keep() 接受'

# 2) schema 2.0 包裹 {header, event:{sender, message}}
v2 = {'header': {'event_type': 'im.message.receive_v1'},
      'event': {'sender': {'sender_id': {'open_id': 'ou_user'}, 'sender_type': 'user'},
                'message': {'message_id': MID, 'chat_id': CHAT, 'create_time': '1793256061905',
                            'message_type': 'text', 'content': '@Peggy hi',
                            'mentions': [{'id': PEGGY, 'name': 'Peggy'}]}}}
check('schema2.0', bot_bus.to_message(v2), MID)

# 3) {"ok":true,"event":{...}} 包裹
wrapped = {'ok': True, 'event': {'sender': {'sender_id': 'ou_user', 'sender_type': 'user'},
                                 'message': {'message_id': MID, 'chat_id': CHAT,
                                             'content': '@Peggy hi'}}}
check('ok-event 包裹', bot_bus.to_message(wrapped), MID)

# 4) 未知形态必须 None（不能崩、不能误吞）
for junk in ({}, {'foo': 'bar'}, {'message_id': MID}, {'chat_id': CHAT}, None, 'not-a-dict'):
    got = bot_bus.to_message(junk)
    cases.append((f'拒绝 {junk!r}', got is None))
    if got is not None:
        failures.append(f'未知形态未被拒绝: {junk!r} -> {got!r}')

# 5) bot 自己的消息必须被 keep() 拒绝
self_msg = bot_bus.to_message({**flat, 'sender_type': 'app'})
ok, why = bot_bus.keep(self_msg)
cases.append(('bot 自身消息被拒', ok is False))
if ok:
    failures.append('bot 自身消息未被拒绝')

# 6) 未提及 Peggy 的普通消息必须被拒
plain = bot_bus.to_message({**flat, 'content': '今天吃什么', 'mentions': []})
ok, why = bot_bus.keep(plain)
cases.append(('无关消息被拒', ok is False))
if ok:
    failures.append('无关消息未被拒绝')

print('===== to_message / keep 回归测试 =====')
for name, ok in cases:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
print()
if failures:
    print('===== 失败 =====')
    for f in failures:
        print(' -', f)
    sys.exit(1)
print(f'===== 全部通过（{len(cases)} 项）=====')
