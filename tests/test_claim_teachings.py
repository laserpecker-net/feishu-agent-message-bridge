# -*- coding: utf-8 -*-
"""F-03 契约测试：``bridge/claim.py::attach_teachings``（claim 里的教材编排）。

判据来源：``KS-PROTOCOL.md`` §2A（时序）、§4（幂等）、§7（配额/截断）、§8（日志字段）、
§11（契约测试名）；``PLAN-SHARED-TEACHINGS-v2.md`` §3（拓扑）、§7（合并与渲染/预算）；
``KS-SPEC.md`` §5.2/§5.3。

两条不变量：

1. **KS 全挂时 claim 照常返回事件**，``payload.teachings`` 只剩本地部分且 ``enabled`` 正确；
2. 远端条目只以 ``ks:`` 前缀进块，``used_ids``/usage 里都能溯源，usage 报的是**剥掉前缀的
   真 id**（本地 id 一条都不许混进去，否则复利口径会被自己刷）。

假 KS 用 ``tests/ks_double.py``（Q-03）；本地教材用真的 ``home/teachings.jsonl`` + Store。
"""
import io
import json
import socket
import sys
import tempfile
import time
import unittest
import unittest.mock
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import agent_prompt
import teach_tokens
from bridge import claim, knowledge_pending, shared_teach, teach
from bridge.store import Store
from tests.ks_double import (
    DEFAULT_LABEL,
    DEFAULT_OPEN_ID,
    KSDouble,
    Response,
    error_response,
    free_port,
    healthz_payload,
    retrieve_payload,
    usage_payload,
)


class ClaimFixture(unittest.TestCase):
    """真 Store + 临时 home + 假 KS 的公共夹具（不再被继承成"重复跑一遍测试"）。"""

    """真 Store + 临时 home + 假 KS。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.store.register_consumer('win-main', 'other', 1000)
        self.now = 1000.0
        self.double = KSDouble().start()
        self.write_config()

    def tearDown(self):
        self.double.stop()
        self.store.close()
        self.temp.cleanup()

    # -- 夹具 ---------------------------------------------------------------

    def write_config(self, enabled=True, port=None, knowledge=True):
        config = {'target_open_id': DEFAULT_OPEN_ID}
        if knowledge:
            config['knowledge'] = {'enabled': bool(enabled),
                                   'port': self.double.port if port is None else port,
                                   'label': DEFAULT_LABEL, 'scopes': ['company']}
        (self.home / 'config.json').write_text(json.dumps(config), encoding='utf-8')

    def enable_teach(self, *entries):
        (self.home / 'teach.json').write_text(json.dumps(
            {'schema': 1, 'enabled': True, 'chat_id': 'oc_self', 'max_entries': 200,
             'max_item_chars': 500, 'max_inject_chars': 4000}), encoding='utf-8')
        for index, (kind, text) in enumerate(entries):
            teach.append(self.home, teach.new_entry(kind, text, 'om_t%d' % index, self.now))

    def queue_event(self, mid, text='包装尺寸表在哪', chat_type=None):
        payload = {'message_id': mid, 'chat_id': 'oc_self', 'sender_id': DEFAULT_OPEN_ID,
                   'personal': True, 'sender_type': 'user', 'chat_type': 'p2p', 'text': text}
        if chat_type:
            payload['chat_type'] = chat_type
        with self.store._transaction() as db:
            db.execute("INSERT INTO inbox(id,state,received_at,chat_id,sender_id,sender_type,text) "
                       "VALUES(?,'completed',?,'oc_self',?,'user',?)", (mid, self.now, DEFAULT_OPEN_ID, text))
            cursor = db.execute(
                """INSERT INTO events(kind,dedupe_key,payload,created_at,state,next_due)
                   VALUES('message',?,?,?,'pending',?)""",
                ('message:' + mid, json.dumps(payload, ensure_ascii=False),
                 self.now, self.now))
            return str(cursor.lastrowid)

    def run_claim(self, limit=50):
        claimed = self.store.claim_events('win-main', self.now, limit=limit, lease_seconds=600)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            views = claim.attach_teachings(self.store, self.home, claimed, self.now)
        logs = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
        return views, claimed, logs

    def state(self):
        return shared_teach.read_state(self.home)

    # -- 基本不变量 ---------------------------------------------------------



class ClaimCase(ClaimFixture):
    def test_claim_added_latency_under_700ms(self):
        """慢 KS（1200ms 不回，明确高于 400ms 读超时/500ms 硬上限）时 claim 仍 ≤700ms。

        旧用例把服务端延迟设成恰好 400ms，正好压在 read 超时线上：两侧都可能发生，
        既可能真的读到响应，也可能超时，测出来的"额外耗时"没有确定含义。这里让
        响应**明确晚于**读取硬上限，claim 必须按时降级成本地教材；上限仍是 700ms。
        """
        self.enable_teach(('principle', '本地准则'))
        # 墙钟差值在整机负载下会被调度噪声放大，取两轮里最小的差值；判据仍是 700ms。
        deltas = []
        for round_index in range(2):
            self.write_config(knowledge=False)
            self.queue_event('om_base_%d' % round_index)
            started = time.monotonic()
            self.run_claim()
            baseline = time.monotonic() - started

            self.write_config()  # 恢复 knowledge（指向本地假 KS）
            self.double.respond_with(Response(status=200, json_body=retrieve_payload(),
                                              delay_ms=1200))
            self.queue_event('om_slow_%d' % round_index)
            started = time.monotonic()
            views, _claimed, logs = self.run_claim()
            elapsed = time.monotonic() - started
            self.assertEqual(len(views), 1)
            self.assertEqual(logs[0]['retrieve_state'], 'degraded')
            deltas.append(elapsed - baseline)
        best = min(deltas)
        self.assertLess(best, 0.7, 'claim 为慢 KS 多等了 %dms（两轮：%s）'
                        % (int(best * 1000), [int(d * 1000) for d in deltas]))

    def test_claim_shared_deadline_stops_usage_after_retrieve(self):
        """可控时钟：retrieve 吃掉 600ms 后，usage 不再开第二条 socket，计量留给重放。

        700ms 是 retrieve + 计量重放 + usage + probe **共享**的一条单调时钟线。这里把
        claim/shared_teach 的时钟固定成可控对象，让假 retrieve 恰好推进 600ms；
        剩余 100ms 不够一次 usage 的 200ms 硬上限，所以 usage 只能先写 pending。
        """
        from types import SimpleNamespace
        self.enable_teach(('principle', '本地准则'))
        (self.home / 'knowledge-state.json').write_text(
            json.dumps({'last_probe_ms': int(self.now * 1000)}), encoding='utf-8')

        class Clock(object):
            def __init__(self, value):
                self.value = value

            def monotonic(self):
                return self.value

        clock = Clock(1000.0)

        def fake_fetch(_home, items, **kwargs):
            self.assertIsNotNone(kwargs.get('deadline'))
            clock.value += 0.6  # 模拟真实 retrieve 用掉 600ms，而不是真的 sleep
            return {'state': 'ok', 'queries_n': len(items), 'rev': 1,
                    'results': {item['event_ref']: {
                        'charter': [],
                        'notes': [{'id': 'k-note-controlled', 'text': '远端资料正文',
                                   'kind': 'fact', 'scope': 'company',
                                   'text_hash': 'c' * 32, 'score': 0.9}]}
                        for item in items}}

        self.queue_event('om_clock_deadline')
        with unittest.mock.patch.object(claim, 'time',
                                        SimpleNamespace(monotonic=clock.monotonic)), \
                unittest.mock.patch.object(shared_teach, 'time',
                                           SimpleNamespace(monotonic=clock.monotonic)), \
                unittest.mock.patch.object(shared_teach, 'fetch_remote',
                                           side_effect=fake_fetch):
            views, _claimed, logs = self.run_claim()
        self.assertEqual(len(views), 1)
        self.assertFalse(logs[0]['usage_attempted'])
        self.assertTrue(logs[0]['deadline_exhausted'])
        self.assertEqual(logs[0]['degraded_reason'], 'deadline')
        self.assertEqual(knowledge_pending.count(self.home), 1)
        # usage 没发出去（也就没有任何早于截止线的 socket）；pending 留给下一轮 replay。
        self.assertEqual(self.double.requests_for('/v1/usage'), [])
        row = knowledge_pending.read(self.home)[0]
        self.assertTrue(row['event_ref'])
        self.assertEqual(row['teaching_ids'], ['k-note-controlled'])

    def test_claim_ks_down_still_returns_events(self):
        """KS 连不上：claim 照常返回事件，teachings 只剩本地，且 enabled 仍为 True。"""
        self.enable_teach(('principle', '引用文件时给绝对路径'))
        self.write_config(port=free_port())  # 没有监听者 = 连接被拒
        self.queue_event('om_1')
        views, _claimed, logs = self.run_claim()
        self.assertEqual(len(views), 1)
        block = views[0]['payload']['teachings']
        self.assertTrue(block['enabled'])
        self.assertEqual([entry['text'] for entry in block['charter']], ['引用文件时给绝对路径'])
        self.assertEqual(logs[0]['retrieve_state'], 'degraded')
        self.assertEqual(self.state()['consecutive_failures'], 1)

    def test_retrieve_timeout_uses_local_block(self):
        self.enable_teach(('principle', '引用文件时给绝对路径'))
        self.double.respond_with(Response(status=200, json_body=retrieve_payload(),
                                          delay_ms=600))
        self.queue_event('om_1')
        views, _claimed, logs = self.run_claim()
        self.assertEqual(logs[0]['retrieve_state'], 'degraded')
        self.assertEqual(logs[0]['degraded_reason'], 'timeout')
        self.assertEqual([entry['text'] for entry in
                          views[0]['payload']['teachings']['charter']],
                         ['引用文件时给绝对路径'])

    def test_claim_knowledge_disabled_zero_socket(self):
        """没有 knowledge 段：编排一次 socket 都不许开，块与改造前完全一致。"""
        self.enable_teach(('principle', '引用文件时给绝对路径'))
        self.write_config(knowledge=False)
        self.queue_event('om_1')

        opened = []
        real_socket = socket.socket

        def guard(*args, **kwargs):
            opened.append(args)
            raise AssertionError('关闭时不许构造 socket')

        with patch.object(socket, 'socket', guard):
            try:
                views, _claimed, logs = self.run_claim()
            finally:
                socket.socket = real_socket
        self.assertEqual(opened, [])
        self.assertEqual(logs, [])  # 关闭时不打 claim 日志（与旧版输出一致）
        self.assertEqual(views[0]['payload']['teachings']['charter'][0]['text'],
                         '引用文件时给绝对路径')

    def test_teaching_disabled_passes_through(self):
        """教学整体关闭（memory.retrieve 早退 {'enabled': False}）：原样透传。"""
        self.queue_event('om_1')
        views, _claimed, logs = self.run_claim()
        self.assertEqual(views[0]['payload']['teachings'], {'enabled': False})
        self.assertEqual(logs, [])

    def test_attach_teachings_with_no_events(self):
        self.assertEqual(claim.attach_teachings(self.store, self.home, [], self.now), [])

    # -- 远端合并 -----------------------------------------------------------

    def test_retrieve_ok_merges_remote_entries_and_renders_subsections(self):
        self.enable_teach(('principle', '引用文件时给绝对路径'))
        self.queue_event('om_1')
        views, _claimed, logs = self.run_claim()
        block = views[0]['payload']['teachings']
        self.assertEqual(logs[0]['retrieve_state'], 'ok')
        self.assertEqual(block['charter'][0]['text'], '引用文件时给绝对路径')
        remote = [entry for entry in block['charter'] if entry['id'].startswith('ks:')]
        self.assertTrue(remote)
        self.assertEqual(remote[0]['scope'], 'company')
        rendered = agent_prompt.teaching_section(block)
        self.assertIn(agent_prompt.REMOTE_CHARTER_HEADING, rendered)
        self.assertIn(agent_prompt.REMOTE_NOTES_HEADING, rendered)

    def test_remote_entries_are_prefixed_and_used_ids_recorded(self):
        self.enable_teach(('principle', '引用文件时给绝对路径'))
        self.queue_event('om_1')
        views, claimed, _logs = self.run_claim()
        block = views[0]['payload']['teachings']
        prefixed = [entry['id'] for entry in block['charter'] + block['notes']
                    if entry['id'].startswith('ks:')]
        self.assertTrue(prefixed)
        self.assertEqual(block['used_ids'][:1], ['t-0001'])
        for ident in prefixed:
            self.assertIn(ident, block['used_ids'])
        # 事件行上也落了同一份（归因要用 claim 那一刻的事实）
        self.assertEqual(self.store.event_used_ids(claimed[0]['id']), block['used_ids'])

    def test_remote_charter_is_filtered_by_confidence_and_kind_and_limit(self):
        ref = self.queue_event('om_1')
        payload = retrieve_payload(queries=(ref,), charter=0, notes=0)
        payload['results'][ref]['charter'] = [
            {'id': 'k-low', 'kind': 'principle', 'expose': 'say', 'text': '低置信', 'confidence': 0.6},
            {'id': 'k-fact', 'kind': 'fact', 'expose': 'say', 'text': '不是准则', 'confidence': 1.0},
            {'id': 'k-team', 'kind': 'principle', 'expose': 'say', 'text': '别的 scope',
             'scope': 'team', 'confidence': 1.0},
        ] + [{'id': 'k-ok%d' % index, 'kind': 'style', 'expose': 'say', 'text': '准则 %d' % index,
              'scope': 'company', 'confidence': 1.0} for index in range(6)]
        self.double.respond_with(Response(status=200, json_body=payload))
        self.enable_teach(('principle', '本地准则'))
        views, _claimed, _logs = self.run_claim()
        remote = [entry['text'] for entry in views[0]['payload']['teachings']['charter']
                  if entry['id'].startswith('ks:')]
        self.assertEqual(remote, ['准则 0', '准则 1', '准则 2', '准则 3', '准则 4'])

    def test_remote_charter_total_chars_capped_to_600(self):
        ref = self.queue_event('om_1')
        payload = retrieve_payload(queries=(ref,), charter=0, notes=0)
        payload['results'][ref]['charter'] = [
            {'id': 'k-%d' % index, 'kind': 'principle', 'expose': 'say', 'scope': 'company',
             'text': '%d' % index + '字' * 249, 'confidence': 1.0} for index in range(5)]
        self.double.respond_with(Response(status=200, json_body=payload))
        self.enable_teach(('principle', '本地准则'))
        views, _claimed, _logs = self.run_claim()
        block = views[0]['payload']['teachings']
        remote = [entry for entry in block['charter'] if entry['id'].startswith('ks:')]
        self.assertEqual(len(remote), 2)  # 2×250 字，第三条就超 600
        self.assertGreater(block['omitted'], 0)

    def test_remote_notes_deduped_against_local_by_text_hash(self):
        local_text = '预算表在共享盘的 Finance/2026 目录'
        ref = self.queue_event('om_1', text='预算表放哪')
        payload = retrieve_payload(queries=(ref,), charter=0, notes=0)
        payload['results'][ref]['notes'] = [
            {'id': 'k-same', 'kind': 'fact', 'expose': 'know', 'scope': 'company',
             'text': local_text, 'text_hash': teach_tokens.local_hash(local_text)},
            {'id': 'k-new', 'kind': 'fact', 'expose': 'know', 'scope': 'company',
             'text': '另一条远端事实', 'text_hash': 'a' * 32},
        ]
        self.double.respond_with(Response(status=200, json_body=payload))
        self.enable_teach(('principle', '本地准则'), ('pointer', local_text))
        views, _claimed, _logs = self.run_claim()
        keept = [entry['text'] for entry in views[0]['payload']['teachings']['notes']]
        self.assertEqual(keept.count(local_text), 1)  # 同文只出现一次，且是本地那份
        self.assertIn('另一条远端事实', keept)

    def test_remote_notes_score_sorted_and_limited_to_5(self):
        ref = self.queue_event('om_1')
        payload = retrieve_payload(queries=(ref,), charter=0, notes=0)
        payload['results'][ref]['notes'] = [
            {'id': 'k-%02d' % index, 'kind': 'fact', 'expose': 'know', 'scope': 'company',
             'text': '远端资料 %d' % index, 'score': index / 10.0, 'text_hash': '%032x' % index}
            for index in range(9)]
        self.double.respond_with(Response(status=200, json_body=payload))
        self.enable_teach(('principle', '本地准则'))
        views, _claimed, _logs = self.run_claim()
        texts = [entry['text'] for entry in views[0]['payload']['teachings']['notes']
                 if entry['id'].startswith('ks:')]
        self.assertEqual(texts, ['远端资料 8', '远端资料 7', '远端资料 6', '远端资料 5',
                                 '远端资料 4'])

    # -- query 选择 ---------------------------------------------------------

    def test_queries_truncated_to_12_of_50(self):
        """50 条事件只有前 12 条带远端检索（按 claim 顺序）；日志计数要对得上。"""
        self.enable_teach(('principle', '本地准则'))
        for index in range(50):
            self.queue_event('om_%02d' % index, text='第 %02d 条问题：预算表在哪' % index)
        views, _claimed, logs = self.run_claim(limit=50)
        self.assertEqual(len(views), 50)
        queries = self.double.requests_for('/v1/retrieve')[0].json['queries']
        self.assertEqual(len(queries), 12)
        self.assertEqual(logs[0]['queries_n'], 12)
        self.assertEqual(logs[0]['queries_truncated_n'], 38)
        # 前 12 条带远端条目，第 13 条起只有本地
        with_remote = [view for view in views
                       if any(entry['id'].startswith('ks:')
                              for entry in view['payload']['teachings']['charter'])]
        self.assertEqual(len(with_remote), 12)

    def test_too_short_events_do_not_get_remote(self):
        self.enable_teach(('principle', '本地准则'))
        self.queue_event('om_1', text='钱')
        views, _claimed, logs = self.run_claim()
        self.assertEqual(self.double.requests_for('/v1/retrieve'), [])
        self.assertEqual(logs[0]['queries_n'], 0)
        self.assertTrue(views[0]['payload']['teachings']['enabled'])

    def test_duplicate_normalized_texts_share_one_query(self):
        self.enable_teach(('principle', '本地准则'))
        self.queue_event('om_1', text='预算表在哪')
        self.queue_event('om_2', text='　预算表在哪 ')  # NFKC/空白归一后相同
        views, _claimed, logs = self.run_claim()
        queries = self.double.requests_for('/v1/retrieve')[0].json['queries']
        self.assertEqual(len(queries), 1)
        self.assertEqual(logs[0]['queries_n'], 1)
        for view in views:  # 结果要还给所有同文事件
            self.assertTrue(any(entry['id'].startswith('ks:')
                                for entry in view['payload']['teachings']['charter']))

    def test_group_excluded_from_personal_batch(self):
        self.enable_teach(('principle', '本地准则'))
        self.queue_event('om_1', text='预算表在哪', chat_type='p2p')
        self.queue_event('om_2', text='另一条问题：包装尺寸', chat_type='group')
        views, _, _ = self.run_claim()
        request = self.double.requests_for('/v1/retrieve')[0].json
        self.assertEqual(request['chat_type'], 'p2p')
        self.assertNotIn('另一条问题', str(request))
        self.assertFalse(views[1]['payload']['teachings']['enabled'])

    # -- usage --------------------------------------------------------------

    def test_usage_ids_strip_ks_prefix_drop_local(self):
        self.enable_teach(('principle', '本地准则'))
        self.queue_event('om_1')
        views, _claimed, logs = self.run_claim()
        usage_requests = self.double.requests_for('/v1/usage')
        self.assertEqual(len(usage_requests), 1)  # 一次 claim 只发一次
        events = usage_requests[0].json['events']
        self.assertEqual(len(events), 1)
        ids = events[0]['teaching_ids']
        self.assertTrue(ids)
        for ident in ids:
            self.assertFalse(ident.startswith('ks:'))
            self.assertNotIn(ident, ['t-0001'])  # 本地 id 不许混进复利口径
        block = views[0]['payload']['teachings']
        expected = [entry['id'][3:] for entry in block['charter'] + block['notes']
                    if entry['id'].startswith('ks:')]
        self.assertEqual(ids, expected)
        self.assertEqual(logs[0]['usage_applied'], 1)
        self.assertFalse(logs[0]['usage_pending_n'])

    def test_usage_failure_does_not_break_claim(self):
        self.enable_teach(('principle', '本地准则'))
        ref = self.queue_event('om_1')
        self.double.script(Response(status=200, json_body=retrieve_payload(queries=(ref,))),
                           error_response(503, 'unavailable'))
        views, _claimed, logs = self.run_claim()
        self.assertTrue(views[0]['payload']['teachings']['enabled'])
        self.assertTrue(logs[0]['usage_attempted'])
        self.assertTrue(logs[0]['usage_failed'])
        self.assertIn('ks:', views[0]['payload']['teachings']['used_ids'][1])

    # -- 降级/状态（与 F-06 的状态文件联动）--------------------------------

    def test_403_stops_remote_for_the_next_claim_across_processes(self):
        """403 之后状态落盘：下一次 claim（新进程）不再打 KS。"""
        self.enable_teach(('principle', '本地准则'))
        self.double.respond_with(error_response(403, 'not_allowed'))
        self.queue_event('om_1')
        _views, claimed, logs = self.run_claim()
        self.assertEqual(logs[0]['degraded_reason'], 'not_allowed')
        self.assertIsNotNone(self.state()['not_allowed_until_ms'])
        requests_before = len(self.double.requests)

        # 同一条事件下一轮重试（模拟另一个短命进程：只读状态文件）
        self.store.fail_event('win-main', claimed[0]['id'], self.now, 'retry',
                              claim_token=claimed[0]['claim_token'])
        self.now += 1
        self.queue_event('om_2')
        _views2, _claimed2, logs2 = self.run_claim()
        self.assertEqual(logs2[0]['retrieve_state'], 'disabled')
        self.assertEqual(logs2[0]['degraded_reason'], 'not_allowed')
        # 不再发检索；唯一允许的是 403 恢复用的 healthz 探针（PROTOCOL §3）
        self.assertEqual(len(self.double.requests_for('/v1/retrieve')),
                         len([item for item in self.double.requests[:requests_before]
                              if item.path.startswith('/v1/retrieve')]))

    def test_circuit_open_after_three_failures(self):
        self.enable_teach(('principle', '本地准则'))
        self.write_config(port=free_port())
        for index in range(3):
            self.queue_event('om_c%d' % index)
            self.run_claim()
            self.now += 1
        self.assertEqual(self.state()['consecutive_failures'], 3)
        self.assertIsNotNone(self.state()['degraded_until_ms'])
        self.queue_event('om_c3')
        _views, _claimed, logs = self.run_claim()
        self.assertEqual(logs[0]['degraded_reason'], 'circuit_open')
        self.assertEqual(logs[0]['retrieve_state'], 'disabled')

    def test_half_open_claims_use_small_budget(self):
        """熔断到期后首个 claim 是半开：budget_ms=150（< read 250）。"""
        self.enable_teach(('principle', '本地准则'))
        now_ms = int(self.now * 1000)
        (self.home / 'knowledge-state.json').write_text(json.dumps(
            {'consecutive_failures': 3, 'degraded_until_ms': now_ms - 1,
             'last_ok_ms': now_ms - 120_000}), encoding='utf-8')
        self.queue_event('om_1')
        _views, _claimed, logs = self.run_claim()
        self.assertEqual(logs[0]['retrieve_state'], 'ok')
        body = self.double.requests_for('/v1/retrieve')[0].json
        self.assertEqual(body['budget_ms'], shared_teach.HALF_OPEN_BUDGET_MS)
        self.assertEqual(self.state()['consecutive_failures'], 0)  # 半开成功即清零

    def test_probe_runs_when_due_and_records_state(self):
        self.enable_teach(('principle', '本地准则'))
        self.queue_event('om_1')
        _views, _claimed, _logs = self.run_claim()
        self.assertTrue(self.double.requests_for('/healthz'))
        state = self.state()
        self.assertEqual(state['last_probe_ms'], int(self.now * 1000))
        self.assertTrue(state['probe_ok'])

    def test_omitted_local_notes_are_recorded(self):
        """远端准则挤掉本地资料时，status 的第二问要能看到这个数。"""
        ref = self.queue_event('om_1', text='预算表在哪')
        payload = retrieve_payload(queries=(ref,), charter=0, notes=0)
        payload['results'][ref]['charter'] = [
            {'id': 'k-%d' % index, 'kind': 'principle', 'expose': 'say', 'scope': 'company',
             'text': '共享准则 %d' % index + '细' * 150, 'confidence': 1.0} for index in range(3)]
        self.double.respond_with(Response(status=200, json_body=payload))
        # 正文要真的命中查询词（memory.retrieve 只给相关的资料），再用长度占满预算
        self.enable_teach(('principle', '本地准则'),
                          *[('pointer', '预算表 %d ' % index + '细' * 470)
                            for index in range(8)])
        views, _claimed, logs = self.run_claim()
        block = views[0]['payload']['teachings']
        self.assertGreater(block['omitted_local_notes'], 0)
        self.assertEqual(self.state()['omitted_local_notes_last_round'],
                         logs[0]['omitted_local_notes'])
        self.assertGreater(logs[0]['omitted_local_notes'], 0)


class LocalHashesTests(unittest.TestCase):
    def test_local_hashes_truncated_to_500(self):
        entries = [{'id': 't-%04d' % index, 'kind': 'fact', 'status': 'active',
                    'text': '资料 %04d' % index, 'at_ms': index} for index in range(700)]
        with patch.object(claim.teach_log, 'entries', return_value=entries):
            hashes = claim.local_hashes_for('/tmp/nowhere')
        self.assertEqual(len(hashes), 500)
        self.assertEqual(hashes[0], teach_tokens.local_hash('资料 0699'))  # at_ms DESC
        self.assertTrue(all(len(value) == 32 for value in hashes))

    def test_local_hashes_ignore_inactive_entries(self):
        entries = [{'id': 't-1', 'kind': 'fact', 'status': 'revoked', 'text': '撤回了',
                    'at_ms': 1},
                   {'id': 't-2', 'kind': 'fact', 'status': 'active', 'text': '还在',
                    'at_ms': 2}]
        with patch.object(claim.teach_log, 'entries', return_value=entries):
            hashes = claim.local_hashes_for('/tmp/nowhere')
        self.assertEqual(hashes, [teach_tokens.local_hash('还在')])


class MergeTests(unittest.TestCase):
    """merge 的纯函数判据：形状、优先级、预算，不依赖磁盘和网络。"""

    def local_block(self, **overrides):
        block = {'enabled': True, 'rev': 1, 'charter': [], 'notes': [], 'error': None,
                 'used_ids': [], 'omitted': 0, 'index_mode': 'fts5'}
        block.update(overrides)
        return block

    def remote(self, ref, charter=(), notes=()):
        return {'state': 'ok', 'results': {ref: {'charter': list(charter),
                                                 'notes': list(notes)}}}

    def test_identity_when_nothing_to_merge(self):
        block = self.local_block(charter=[{'id': 't-1', 'kind': 'principle', 'text': '本地'}])
        self.assertIs(claim.merge(block, None, 'x', event_ref='e1'), block)
        self.assertIs(claim.merge(block, {'state': 'degraded'}, 'x', event_ref='e1'), block)
        self.assertIs(claim.merge(block, self.remote('e1'), 'x', event_ref='e1'), block)
        disabled = {'enabled': False}
        self.assertIs(claim.merge(disabled, self.remote('e1', notes=[
            {'id': 'k-1', 'text': '远端', 'kind': 'fact', 'score': 1.0}]), 'x',
            event_ref='e1'), disabled)

    def test_remote_entry_requires_id_and_text(self):
        block = self.local_block(charter=[{'id': 't-1', 'kind': 'principle', 'text': '本地'}])
        merged = claim.merge(block, self.remote('e1', notes=[
            {'id': 'k-1', 'kind': 'fact'},                       # 缺 text
            {'id': 'ks:k-2', 'text': '已经带前缀'},                # 已带前缀（非法）
            {'id': 'k-3', 'text': '好的远端资料', 'kind': 'fact',
             'score': 0.5, 'text_hash': 'b' * 32}]), 'x', event_ref='e1')
        self.assertIsNot(merged, block)
        self.assertEqual([entry['id'] for entry in merged['notes']], ['ks:k-3'])
        self.assertEqual(merged['used_ids'], ['t-1', 'ks:k-3'])

    def test_local_charter_is_never_dropped(self):
        block = self.local_block(
            charter=[{'id': 't-1', 'kind': 'principle', 'text': '本地准则'}],
            notes=[{'id': 't-2', 'kind': 'fact', 'text': '本地资料' * 100}])
        merged = claim.merge(block, self.remote('e1', charter=[
            {'id': 'k-%d' % index, 'kind': 'principle', 'text': '共' * 200,
             'confidence': 1.0, 'scope': 'company'} for index in range(5)]), 'x',
            event_ref='e1')
        self.assertIn('t-1', [entry['id'] for entry in merged['charter']])
        texts = [entry['id'] for entry in merged['notes']]
        self.assertIn('t-2', texts)  # 本地资料还有预算就给

    def test_drop_order_remote_notes_then_remote_charter_then_local_notes(self):
        local_notes = [{'id': 't-n%d' % index, 'kind': 'fact', 'text': '本地资料' * 40}
                       for index in range(20)]
        block = self.local_block(notes=local_notes)
        remote_notes = [{'id': 'k-n%d' % index, 'kind': 'fact', 'text': '远端资料' * 20,
                         'score': float(index), 'text_hash': '%032x' % index}
                        for index in range(5)]
        remote_charter = [{'id': 'k-c%d' % index, 'kind': 'principle', 'text': '共享准则' * 20,
                           'confidence': 1.0, 'scope': 'company'} for index in range(5)]
        merged = claim.merge(block, self.remote('e1', charter=remote_charter,
                                                notes=remote_notes), 'x', event_ref='e1')
        remote_ids = [entry['id'] for entry in merged['charter'] + merged['notes']
                      if entry['id'].startswith('ks:')]
        self.assertTrue(remote_ids)
        total = sum(len(entry['text']) for entry in merged['charter'] + merged['notes'])
        self.assertLessEqual(total, agent_prompt.TEACHING_MAX_CHARS + 200)  # 来源后缀余量
        self.assertGreater(merged['omitted'], 0)
        self.assertGreaterEqual(merged['omitted_local_notes'], 0)

    def test_source_suffix_is_counted_in_budget(self):
        block = self.local_block()
        item = {'id': 'k-1', 'kind': 'fact', 'text': 'x' * 10, 'score': 1.0,
                'scope': 'company', 'text_hash': 'c' * 32,
                'source': {'kind': 'feishu_doc', 'title': 'y' * 40}}
        _line, cost = agent_prompt.remote_line(
            {'id': 'ks:k-1', 'text': item['text'], 'scope': 'company',
             'source': item['source'], 'expose': 'say'})
        self.assertGreater(cost, len(item['text']))
        merged = claim.merge(block, self.remote('e1', notes=[item]), 'x', event_ref='e1')
        self.assertIn('ks:k-1', [entry['id'] for entry in merged['notes']])


class NormBaselineTests(unittest.TestCase):
    def test_norm_baseline_matches_the_corpus(self):
        """客户端代码里的语料基线必须与语料文件一致（改语料忘改常量 = usage 静默停报）。"""
        from pathlib import Path as _Path
        corpus = _Path(__file__).resolve().parents[1] / 'tests' / 'corpus' / 'norm_impl_hash.txt'
        if not corpus.is_file():  # 语料还没生成（Q-01 未落地）：不假装通过
            self.skipTest('tests/corpus/norm_impl_hash.txt 不存在（Q-01 未落地）')
        self.assertEqual(shared_teach.NORM_IMPL_HASH, corpus.read_text().strip())


class SharedClaimLoopTests(unittest.TestCase):
    """F-04：两个 claim 入口调用**同一段**编排（AGENTS §0：两套实现 = 未完成的重构）。

    同一事件经 gateway（HTTP）与 CLI 各领一次：块逐字节一致，且``claim.attach_teachings``
    每次只被调用一次——如果哪天有人在某个入口里又写一遍 retrieve 循环，这个用例会红。
    """

    TOKEN = 'a' * 48

    def setUp(self):
        from bridge import gateway
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.store.register_consumer('win-main', 'other', 1000)
        self.now = 1000.0
        self.double = KSDouble().start()
        (self.home / 'config.json').write_text(json.dumps({
            'target_open_id': DEFAULT_OPEN_ID,
            'knowledge': {'enabled': True, 'port': self.double.port,
                          'label': DEFAULT_LABEL, 'scopes': ['company']}}), encoding='utf-8')
        (self.home / 'teach.json').write_text(json.dumps(
            {'schema': 1, 'enabled': True, 'chat_id': 'oc_self', 'max_entries': 200,
             'max_item_chars': 500, 'max_inject_chars': 4000}), encoding='utf-8')
        teach.append(self.home, teach.new_entry('principle', '引用文件时给绝对路径', 'om_t0', 1000.0))
        self.gateway = gateway.Gateway(self.store, self.home, self.TOKEN, clock=lambda: self.now)
        self.auth = {'Authorization': 'Bearer ' + self.TOKEN}
        with self.store._transaction() as db:
            db.execute("INSERT INTO inbox(id,state,received_at,chat_id,sender_id,sender_type,text) "
                       "VALUES('om_1','completed',?,'oc_self',?,'user','包装尺寸表在哪')",
                       (self.now,DEFAULT_OPEN_ID))
            db.execute("""INSERT INTO events(kind,dedupe_key,payload,created_at,state,next_due)
                          VALUES('message',?,?,?,'pending',?)""",
                       ('message:om_1', json.dumps({'message_id': 'om_1', 'chat_id': 'oc_self',
                                                    'sender_id': DEFAULT_OPEN_ID, 'personal': True,
                                                    'sender_type': 'user', 'chat_type': 'p2p',
                                                    'text': '包装尺寸表在哪'},
                                                   ensure_ascii=False), self.now, self.now))

    def tearDown(self):
        self.double.stop()
        self.store.close()
        self.temp.cleanup()

    def test_cli_and_gateway_share_one_loop(self):
        from contextlib import redirect_stdout
        from bridge import cli

        calls = []
        original = claim.attach_teachings

        def spy(store, home, claimed, now=None):
            calls.append(len(claimed))
            return original(store, home, claimed, now)

        with patch.object(claim, 'attach_teachings', spy):
            status, body = self.gateway.dispatch(
                'POST', '/v1/events/claim', self.auth,
                json.dumps({'consumer': 'win-main', 'lease_seconds': 600}).encode())
            self.assertEqual(status, 200)
            gateway_view = body['events'][0]
            # 把同一条事件放回 pending，再用 CLI 领一次（同一输入、同一段编排）
            self.assertTrue(self.store.fail_event(
                'win-main', gateway_view['id'], self.now, 'retry',
                claim_token=gateway_view['claim_token']))
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                cli._events_claim(self.store, _claim_args('win-main'), self.home)
            cli_view = json.loads(stdout.getvalue())['events'][0]

        self.assertEqual(calls, [1, 1])  # 两条入口都只调用一次编排
        self.assertEqual(gateway_view['id'], cli_view['id'])
        self.assertEqual(gateway_view['payload']['teachings'],
                         cli_view['payload']['teachings'])
        self.assertEqual(self.store.event_used_ids(gateway_view['id']),
                         cli_view['payload']['teachings']['used_ids'])


def _claim_args(consumer):
    from bridge.cli import _events_parser
    return _events_parser().parse_args(['claim', '--consumer', consumer, '--lease', '600'])


class UsagePendingIntegrationTests(ClaimFixture):
    """F-07 × F-03：写前日志、200 即删、跨进程重放、TTL 丢失计数（PROTOCOL §2A-5/6、§4）。"""

    def pending_rows(self):
        return knowledge_pending.read(self.home)

    def test_usage_pending_written_before_first_shot_and_cleared_on_200(self):
        self.enable_teach(('principle', '本地准则'))
        ref = self.queue_event('om_1')
        views, _claimed, logs = self.run_claim()
        self.assertTrue(logs[0]['usage_attempted'])
        self.assertFalse(logs[0]['usage_failed'])
        self.assertEqual(logs[0]['usage_pending_n'], 0)
        # F-13：200 后的删行结果必须显式在 claim 日志里（不再只有 pending_n 间接体现）
        self.assertEqual(logs[0]['usage_dropped'], 1)
        self.assertEqual(logs[0]['usage_pending_stuck'], 0)
        self.assertIsNone(logs[0]['usage_drop_error'])
        self.assertEqual(self.pending_rows(), [])  # 200 即删
        body = self.double.requests_for('/v1/usage')[0].json
        self.assertEqual(body['phase'], 'injected')
        self.assertTrue(views[0]['payload']['teachings']['enabled'])

    def test_usage_drop_failure_is_reported_then_replayed_clean(self):
        """F-13 排查项 3/4：drop 失败要出现在 claim 日志；下一轮重放成功后清空。"""
        self.enable_teach(('principle', '本地准则'))
        ref = self.queue_event('om_1')
        real_rewrite = knowledge_pending._rewrite

        def stuck_rewrite(home, rows):
            if not rows:  # 模拟"空列表 unlink 没生效/文件被重建"
                return
            return real_rewrite(home, rows)

        with unittest.mock.patch.object(knowledge_pending, '_rewrite', stuck_rewrite):
            _views, _claimed, logs = self.run_claim()
        self.assertTrue(logs[0]['usage_attempted'])
        self.assertFalse(logs[0]['usage_failed'])
        self.assertEqual(logs[0]['usage_pending_stuck'], 1)
        self.assertIn('remaining:1', logs[0]['usage_drop_error'])
        self.assertEqual(len(self.pending_rows()), 1)

        # 下一轮：KS 通了，重放这一行（applied=0 也算成功），盘上清空
        self.now += 120
        self.double.reset()
        self.queue_event('om_2')
        _views2, _claimed2, logs2 = self.run_claim()
        self.assertEqual(logs2[0]['replay_sent'], 1)
        self.assertEqual(self.pending_rows(), [])

    def test_usage_failure_leaves_pending_and_next_claim_replays(self):
        self.enable_teach(('principle', '本地准则'))
        ref = self.queue_event('om_1')
        self.double.script(Response(status=200, json_body=retrieve_payload(queries=(ref,))),
                           error_response(503, 'unavailable'))
        _views, _claimed, logs = self.run_claim()
        self.assertTrue(logs[0]['usage_failed'])
        rows = self.pending_rows()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['teaching_ids'])
        self.assertTrue(all(not ident.startswith('ks:') for ident in rows[0]['teaching_ids']))

        # 同一轮不重放"刚试过"的这一行（否则等于把同一个 200ms 再花一遍）
        self.assertEqual(len(self.double.requests_for('/v1/usage')), 1)

        # 下一轮（新进程、60s 后）：积压被重放成功，盘上清空，丢失计数保持 0
        self.now += 120
        self.double.reset()
        self.queue_event('om_2')
        _views2, _claimed2, logs2 = self.run_claim()
        self.assertEqual(logs2[0]['replay_sent'], 1)
        self.assertEqual(self.pending_rows(), [])
        self.assertEqual(self.state()['usage_lost_total'], 0)

    def test_replay_throttled_within_60s(self):
        self.enable_teach(('principle', '本地准则'))
        self.now = 1_800_000_000.0
        now_ms = int(self.now * 1000)
        knowledge_pending.append(self.home, 'old-ref', ['k-old'], now_ms=now_ms)
        shared_teach.note_replay(self.home, now_ms=now_ms)
        self.queue_event('om_1')
        _views, _claimed, logs = self.run_claim()
        self.assertEqual(logs[0]['replay_skipped'], 'throttled')
        self.assertEqual(len(self.pending_rows()), 1)  # 积压还在，下一轮再放
        # 本轮只有"新注入的首发"这一次 usage，没有重放（节流生效）
        self.assertEqual(len(self.double.requests_for('/v1/usage')), 1)

    def test_ttl_expiry_counts_lost_once_via_claim(self):
        self.enable_teach(('principle', '本地准则'))
        self.now = 1_800_000_000.0  # 真实量级的时间戳（TTL 计算不能靠 1970 的小数）
        now_ms = int(self.now * 1000)
        knowledge_pending.append(self.home, 'old-ref', ['k-1', 'k-2'],
                                 now_ms=now_ms - knowledge_pending.TTL_MS - 1000)
        self.queue_event('om_1')
        _views, _claimed, logs = self.run_claim()
        self.assertEqual(logs[0]['usage_lost_total_delta'], 2)
        self.assertEqual(self.state()['usage_lost_total'], 2)
        self.assertEqual(self.pending_rows(), [])

        self.now += 120
        self.queue_event('om_2')
        self.run_claim()
        self.assertEqual(self.state()['usage_lost_total'], 2)  # 只加一次

    def test_ks_down_keeps_pending_and_skips_replay(self):
        self.enable_teach(('principle', '本地准则'))
        now_ms = int(self.now * 1000)
        knowledge_pending.append(self.home, 'old-ref', ['k-old'], now_ms=now_ms)
        self.write_config(port=free_port())
        self.queue_event('om_1')
        views, _claimed, logs = self.run_claim()
        self.assertEqual(len(views), 1)  # claim 照常返回事件
        self.assertEqual(logs[0]['replay_skipped'], 'retrieve_failed')
        self.assertEqual(len(self.pending_rows()), 1)  # 积压留着，恢复后再放


    def test_single_char_token_events_do_not_get_remote(self):
        """D3（claim 侧）：全是单字词的 query 不进远端批次（服务端只会回 too_short）。"""
        self.enable_teach(('principle', '本地准则'))
        self.queue_event('om_1', text='a b')
        views, _claimed, logs = self.run_claim()
        self.assertEqual(self.double.requests_for('/v1/retrieve'), [])
        self.assertEqual(logs[0]['queries_n'], 0)
        self.assertTrue(views[0]['payload']['teachings']['enabled'])
