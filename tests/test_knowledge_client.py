# -*- coding: utf-8 -*-
"""F-02 契约测试：``bridge/shared_teach.py``（客户端 KS 访问层）。

判据来源：``KS-PROTOCOL.md`` §1（超时）、§2A（调用序列）、§3（错误矩阵）、§5（版本协商）、
§9（状态派生）、§11（契约测试名）；``KS-SPEC.md`` §5.1/§5.2/§5.3；``KS-IMPLEMENTATION.md`` §11.2。

故障注入用 ``tests/ks_double.py``（Q-03）：慢响应、坏 JSON、缺字段、单条坏、401/403/413/429/500/503。
每个用例都断言**两件事**："客户端发了什么"（头/body）与"客户端拿到什么"（state/字段）——
KS 不好好回话时客户端的行为才是这一层的价值，只测 happy path 等于没测。

**契约名清单（``KS-PROTOCOL.md`` §11 逐行对照，改名前先改这张表）**

PROTOCOL 是拿"测试名"当判据写的，所以名字本身也是契约的一部分。下面 23 条一行不缺，
``→`` 后面是它现在真实跑在哪个文件的哪个类/用例里（迁移时只许改右边，不许悄悄删左边）::

    test_claim_ks_down_still_returns_events           → test_claim_teachings.py::ClaimCase
    test_retrieve_timeout_uses_local_block            → test_claim_teachings.py::ClaimCase
    test_knowledge_disabled_zero_socket               → test_knowledge_config.py
    test_claim_added_latency_under_700ms              → test_claim_teachings.py::ClaimCase
    test_circuit_opens_after_3_and_half_open_250      → 本文件
    test_backoff_60_120_300_600_capped                → 本文件
    test_401_stops_remote_24h_across_processes        → 本文件
    test_403_probe_you_allowed_recovers_15min         → 本文件
    test_usage_pending_survives_kill9_and_replays     → test_knowledge_pending.py
    test_usage_pending_deleted_on_200_even_applied0   → test_knowledge_pending.py
    test_usage_lost_counts_only_after_ttl             → test_knowledge_pending.py
    test_usage_ids_strip_ks_prefix_drop_local         → test_claim_teachings.py
    test_queries_truncated_to_12_of_50                → test_claim_teachings.py
    test_local_hashes_truncated_to_500                → test_claim_teachings.py::LocalHashesTests
    test_budget_ms_lt_read_timeout                    → 本文件
    test_bad_json_single_item_dropped                 → 本文件（同名用例；坏 JSON 单测见
                                                        test_bad_json_is_bad_response）
    test_api_mismatch_fail_closed_no_usage            → 本文件
    test_norm_mismatch_suppresses_usage_keeps_retrieve→ 本文件
    test_clock_backwards_clears_until                 → 本文件
    test_share_pending_and_replay_idempotent          → test_teach_share.py
    test_status_answers_three_questions               → 本文件
    test_unknown_response_field_ignored               → 本文件
    test_client_req_id_echoed_and_logged              → 本文件（同名用例）

文件分工：**本文件**＝访问层（``shared_teach``：超时/错误矩阵/版本协商/状态派生）；
``test_claim_teachings.py``＝claim 编排（query 选择/合并/预算/used_ids/usage）；
``test_knowledge_pending.py``＝usage 写前日志与重放；``test_knowledge_config.py``＝配置与身份；
``test_teach_share.py``＝CLI 交互与退出码；``test_knowledge_e2e.py``＝KS 挂/401/403/503 时
claim 仍可用的客户端侧端到端（真 KS 版是 I-01）。

三条硬约束的判据在这里：

- 关闭时零 socket（``test_knowledge_disabled_zero_socket``）；
- 任何失败都不抛异常（所有用例都不写 ``pytest.raises``，除了 socket 守卫自己）；
- 单条坏只丢该条、坏整批才算 ``bad_response``。
"""
import json
import socket
import time
from pathlib import Path

import pytest

from bridge import shared_teach

# ``ks`` 是 Q-03 提供的已启动假 KS fixture（用它的记录能力断言"客户端发了什么"）。
from tests.ks_double import (  # noqa: F401  (ks 是 pytest fixture，必须按这个名字导入)
    DEFAULT_LABEL,
    DEFAULT_OPEN_ID,
    Response,
    error_response,
    free_port,
    healthz_payload,
    ks,
    retrieve_payload,
    usage_payload,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def write_config(home, *, knowledge=None, target_open_id=DEFAULT_OPEN_ID, extra=None):
    """写一个最小 ``config.json``；``knowledge=None`` 表示没有这个段（关闭）。"""
    data = {}
    if target_open_id is not None:
        data['target_open_id'] = target_open_id
    if knowledge is not None:
        data['knowledge'] = knowledge
    data.update(extra or {})
    path = Path(home) / 'config.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Path(home)


def knowledge_block(double, **overrides):
    block = {'enabled': True, 'port': double.port, 'scopes': ['company'],
             'label': DEFAULT_LABEL, 'send_query_text': True}
    block.update(overrides)
    return block


def items(*refs, text='包装尺寸表在哪'):
    return [{'event_ref': ref, 'text': text} for ref in refs]


def write_state(home, **fields):
    path = Path(home) / 'knowledge-state.json'
    path.write_text(json.dumps(fields), encoding='utf-8')
    return path


@pytest.fixture()
def home(tmp_path, ks):
    return write_config(tmp_path, knowledge=knowledge_block(ks))


# ---------------------------------------------------------------------------
# /v1/retrieve：正常路径 + 请求形状
# ---------------------------------------------------------------------------


def test_retrieve_ok_sends_identity_in_headers_only(ks, home):
    result = shared_teach.fetch_remote(
        home, items('evt-0001'), local_hashes=['a' * 32], client_req_id='req-1')

    assert result['state'] == 'ok', result
    assert result['sent'] is True and result['queries_n'] == 1
    assert result['rev'] == 7
    entry = result['results']['evt-0001']
    assert entry['charter'][0]['text'] and entry['notes'][0]['text']
    assert entry['notes'][0]['source']['title'] == '示例文档'

    request = ks.last_request
    assert request.path == '/v1/retrieve'
    assert request.header('X-KS-Open-Id') == DEFAULT_OPEN_ID
    assert request.header('X-KS-Label') == DEFAULT_LABEL
    assert request.header('X-KS-Client-Req-Id') == 'req-1'
    body = request.json
    assert body['hash_algo'] == 'nfkc-v1'
    assert body['chat_type'] == 'p2p'
    assert body['queries'] == [{'event_ref': 'evt-0001', 'text': '包装尺寸表在哪'}]
    assert body['local_hashes'] == ['a' * 32]
    # 身份只在请求头里：body 出现 open_id/label/origin 会被 KS 判 400 identity_in_body。
    for forbidden in ('open_id', 'label', 'origin', 'actor_open_id'):
        assert forbidden not in body


def test_client_req_id_echoed_and_logged(ks, home):
    """可选关联头只进日志、不影响响应；响应头 ``X-KS-Req-Id`` 回传供两端日志对齐。"""
    result = shared_teach.fetch_remote(home, items('evt-0001'), client_req_id='claim-1')
    assert ks.last_request.header('X-KS-Client-Req-Id') == 'claim-1'
    assert result['req_id'] == ks.req_id  # 响应头 X-KS-Req-Id 被记下来
    assert result['state'] == 'ok'


def test_retrieve_sends_normalized_query_text(ks, home):
    shared_teach.fetch_remote(home, [{'event_ref': 'evt-0001',
                                      'text': '  价格\u3000口径\r\n以报价单为准 '}])
    body = ks.last_request.json
    assert body['queries'][0]['text'] == '价格 口径 以报价单为准'


def test_retrieve_skips_too_short_queries_without_socket(ks, tmp_path):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    result = shared_teach.fetch_remote(home, [{'event_ref': 'e1', 'text': '钱'},
                                              {'event_ref': 'e2', 'text': '!!!'},
                                              {'event_ref': 'e3', 'text': ''}])
    assert result['state'] == 'ok' and result['sent'] is False
    assert result['queries_n'] == 0 and result['queries_short_n'] == 3
    assert ks.requests == []  # 一个可查的都没有 → 不付那 500ms


def test_queries_truncated_to_12(ks, home):
    result = shared_teach.fetch_remote(home, items(*['evt-%04d' % i for i in range(20)]))
    assert result['queries_n'] == shared_teach.MAX_QUERIES == 12
    assert result['queries_truncated_n'] == 8
    assert len(ks.last_request.json['queries']) == 12


# ---------------------------------------------------------------------------
# 预算与本地哈希上限
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('count,budget', [(1, 300), (8, 300), (9, 320), (12, 320)])
def test_budget_ms_lt_read_timeout(ks, home, count, budget):
    """``budget_ms`` 必须 < read 超时 400ms，否则服务端用满预算时客户端先超时。"""
    result = shared_teach.fetch_remote(home, items(*['evt-%04d' % i for i in range(count)]))
    assert result['budget_ms'] == budget
    assert ks.last_request.json['budget_ms'] == budget
    assert budget < int(shared_teach.TIMEOUT_RETRIEVE[1] * 1000)


def test_budget_ms_never_exceeds_protocol_cap(ks, home):
    result = shared_teach.fetch_remote(home, items('evt-0001'), budget_ms=5000)
    assert result['budget_ms'] == shared_teach.MAX_BUDGET_MS == 320


def test_local_hashes_bounded_and_validated(ks, home):
    hashes = ['%032x' % index for index in range(600)] + ['NOT-A-HASH', 'A' * 32, None]
    result = shared_teach.fetch_remote(home, items('evt-0001'), local_hashes=hashes)
    sent = ks.last_request.json['local_hashes']
    assert len(sent) == shared_teach.MAX_LOCAL_HASHES == 500
    assert all(len(value) == 32 and value == value.lower() for value in sent)


def test_body_over_limit_is_not_sent(ks, home):
    """发送前自检 60KiB（PROTOCOL §6.5）：超了不发，纯本地。"""
    result = shared_teach.fetch_remote(home, items('evt-0001'), chat_type='x' * 70000)
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'too_large'
    assert result['counts_failure'] is False
    assert result['sent'] is False
    assert ks.requests == []


def test_response_over_limit_degrades_without_reading_it_all(ks, home):
    """响应体上限 4 MiB：超了按坏响应降级，不能把整段读进内存。"""
    oversized = b'x' * (shared_teach.MAX_RESPONSE_BYTES + 1)
    ks.respond_with(Response(status=200, raw_body=oversized))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'too_large'
    assert result['counts_failure'] is True
    assert result['results'] == {}


# ---------------------------------------------------------------------------
# 故障矩阵（PROTOCOL §3）
# ---------------------------------------------------------------------------


def test_read_timeout_degrades_without_raising(ks, home):
    ks.respond_with(Response(status=200, json_body=retrieve_payload(), delay_ms=600))
    started = time.monotonic()
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    elapsed = time.monotonic() - started
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'timeout'
    assert result['counts_failure'] is True
    assert result['results'] == {}
    assert 0.3 <= elapsed < 1.2  # 硬上限 500ms，不许被慢 KS 拖住


def test_connection_refused_degrades(tmp_path):
    home = write_config(tmp_path, knowledge={'enabled': True, 'port': free_port(),
                                             'label': DEFAULT_LABEL})
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'connect'
    assert result['counts_failure'] is True


def test_bad_json_is_bad_response(ks, home):
    ks.apply_scenario('bad_json')
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == 'bad_response'
    assert result['error_code'] == 'bad_json'
    assert result['counts_failure'] is True


def test_missing_fields_do_not_drop_the_batch(ks, home):
    """整批结构缺字段：不抛、不整批判死，记契约违约继续。"""
    ks.respond_with(Response(status=200, json_body={'ok': True}))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == 'ok'
    assert result['results'] == {}
    assert result['contract_violations'] >= 2  # api 必填 + results 必填
    assert result['counts_failure'] is False


def test_bad_json_single_item_dropped(ks, home):
    """单条坏只丢该条（PROTOCOL §3/§6.2），同批其余照用。"""
    payload = retrieve_payload(queries=('evt-0001',), charter=1, notes=2)
    payload['results']['evt-0001']['notes'][1] = {'id': 'k-broken'}  # 缺 text
    ks.respond_with(Response(status=200, json_body=payload))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    entry = result['results']['evt-0001']
    assert result['state'] == 'ok'
    assert len(entry['notes']) == 1
    assert entry['notes'][0]['id'] == 'k-note0'
    assert result['contract_violations'] == 1


def test_unknown_response_field_ignored(ks, home):
    payload = retrieve_payload(queries=('evt-0001',))
    payload['future_top_level'] = {'whatever': True}
    payload['results']['evt-0001']['notes'][0]['future_item_field'] = 'x'
    ks.respond_with(Response(status=200, json_body=payload))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    item = result['results']['evt-0001']['notes'][0]
    assert result['state'] == 'ok'
    assert 'future_item_field' not in item
    assert 'future_top_level' not in result


def test_budget_exhausted_partial_results_are_kept(ks, home):
    ks.apply_scenario('partial_results')
    result = shared_teach.fetch_remote(home, items('evt-0001', 'evt-0002'))
    assert result['state'] == 'ok'
    assert result['budget_exhausted'] == ['evt-0002']
    assert 'evt-0001' in result['results'] and 'evt-0002' not in result['results']


@pytest.mark.parametrize('status,code,state,counts_failure,retry_after', [
    (400, 'bad_request', 'degraded', False, None),
    (401, 'unauthorized', 'unauthorized', False, 24 * 3600 * 1000),
    (403, 'not_allowed', 'not_allowed', False, 15 * 60 * 1000),
    (413, 'too_large', 'degraded', False, None),
    (429, 'rate_limited', 'degraded', False, 1000),
    (500, 'internal', 'degraded', True, None),
    (503, 'unavailable', 'degraded', True, None),
])
def test_http_error_matrix(ks, home, status, code, state, counts_failure, retry_after):
    """PROTOCOL §3 的错误矩阵：状态 → state / 是否计熔断 / 停用建议时长。"""
    ks.respond_with(error_response(status, code))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == state
    assert result['error_code'] == code
    assert result['counts_failure'] is counts_failure
    assert result['retry_after_ms'] == retry_after
    assert result['http_status'] == status
    assert result['results'] == {}


def test_hash_algo_mismatch_fails_closed(ks, home):
    ks.respond_with(error_response(400, 'hash_algo_mismatch', 'hash_algo 不一致'))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == 'hash_mismatch'
    assert result['counts_failure'] is False


def test_api_mismatch_fail_closed_no_usage(ks, home):
    payload = retrieve_payload(queries=('evt-0001',))
    payload['api'] = '2'
    ks.respond_with(Response(status=200, json_body=payload))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == 'api_mismatch'
    assert result['results'] == {}  # 不认识的协议版本：宁可不给
    assert result['counts_failure'] is False


def test_norm_mismatch_suppresses_usage_keeps_retrieve(ks, home):
    """``norm_impl_hash`` 不符：继续检索，只停报 usage（PROTOCOL §5）。"""
    payload = retrieve_payload(queries=('evt-0001',), norm_impl_hash='f' * 64)
    ks.respond_with(Response(status=200, json_body=payload))
    mismatch = shared_teach.fetch_remote(home, items('evt-0001'), norm_baseline='0' * 64)
    assert mismatch['state'] == 'ok'
    assert mismatch['results']['evt-0001']['notes']
    assert mismatch['usage_suppressed'] is True
    assert mismatch['norm_impl_hash'] == 'f' * 64

    ks.respond_with(Response(status=200, json_body=payload))
    matched = shared_teach.fetch_remote(home, items('evt-0001'), norm_baseline='f' * 64)
    assert matched['usage_suppressed'] is False


def test_missing_norm_impl_hash_does_not_suppress(ks, home):
    """可选字段缺失时不据此停计（SPEC §5.2-6.1 / PROTOCOL §13-1）。"""
    payload = retrieve_payload(queries=('evt-0001',), norm_impl_hash=None)
    ks.respond_with(Response(status=200, json_body=payload))
    result = shared_teach.fetch_remote(home, items('evt-0001'), norm_baseline='0' * 64)
    assert result['state'] == 'ok'
    assert result['usage_suppressed'] is False


# ---------------------------------------------------------------------------
# /v1/usage
# ---------------------------------------------------------------------------


def test_usage_ok_even_when_applied_zero(ks, home):
    ks.respond_with(Response(status=200, json_body=usage_payload(applied=0, rejected=2)))
    result = shared_teach.report_usage(home, {'evt-0001': ['k-note0', 'k-gone']})
    assert result['state'] == 'ok'
    assert result['applied'] == 0 and result['rejected'] == 2
    request = ks.last_request
    assert request.path == '/v1/usage'
    assert request.json['phase'] == 'injected'
    assert request.json['events'] == [{'event_ref': 'evt-0001',
                                       'teaching_ids': ['k-note0', 'k-gone']}]
    assert request.header('X-KS-Open-Id') == DEFAULT_OPEN_ID


def test_usage_accepts_list_form_and_dedupes_ids(ks, home):
    result = shared_teach.report_usage(home, [
        {'event_ref': 'evt-0001', 'teaching_ids': ['k-1', 'k-1', '', None]},
        {'event_ref': '', 'teaching_ids': ['k-2']},
    ])
    assert result['state'] == 'ok'
    assert ks.last_request.json['events'] == [{'event_ref': 'evt-0001',
                                               'teaching_ids': ['k-1']}]


def test_usage_empty_batch_does_not_call(ks, home):
    result = shared_teach.report_usage(home, {})
    assert result['state'] == 'ok' and result['sent'] is False
    assert ks.requests == []


def test_usage_timeout_degrades(ks, home):
    ks.respond_with(Response(status=200, json_body=usage_payload(), delay_ms=400))
    started = time.monotonic()
    result = shared_teach.report_usage(home, {'evt-0001': ['k-1']})
    elapsed = time.monotonic() - started
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'timeout'
    assert result['counts_failure'] is True
    assert elapsed < 0.9


# ---------------------------------------------------------------------------
# /healthz（探针）
# ---------------------------------------------------------------------------


def test_probe_reads_you_allowed_with_open_id(ks, home):
    result = shared_teach.probe(home, client_req_id='probe-1')
    assert result['state'] == 'ok' and result['probe_ok'] is True
    assert result['you_allowed'] is True
    assert result['health']['api'] == '1'
    assert result['health']['company_entries'] == 12
    request = ks.last_request
    assert request.path == '/healthz'
    assert request.header('X-KS-Open-Id') == DEFAULT_OPEN_ID
    assert request.header('X-KS-Client-Req-Id') == 'probe-1'


def test_probe_without_open_id_has_no_you_allowed(ks, home):
    result = shared_teach.probe(home, send_open_id=False)
    assert result['state'] == 'ok'
    assert result['you_allowed'] is None
    assert ks.last_request.header('X-KS-Open-Id') is None


def test_probe_you_allowed_false_after_removed_from_whitelist(ks, home):
    ks.apply_scenario('you_allowed_false')
    result = shared_teach.probe(home)
    assert result['state'] == 'ok'
    assert result['you_allowed'] is False


def test_probe_failure_is_not_an_exception(ks, home):
    ks.respond_with(error_response(503, 'unavailable'))
    result = shared_teach.probe(home)
    assert result['state'] == 'degraded'
    assert result['probe_ok'] is False
    assert result['error_code'] == 'unavailable'


# ---------------------------------------------------------------------------
# knowledge status 的三问（PROTOCOL §8/§9）
# ---------------------------------------------------------------------------


def test_status_answers_three_questions(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    now = int(time.time() * 1000)
    write_state(home, consecutive_failures=0, last_ok_ms=now - 5000, probe_ok=True,
                usage_lost_total=3, usage_suppressed=False,
                omitted_local_notes_last_round=2, api_seen='1', rev_seen='17')

    report = shared_teach.status(home, now_ms=now, pending_n=5)
    # 1) 远端能不能用
    assert report['state'] == 'ok' and report['until_ms'] is None
    assert report['probe_ok'] is True and report['last_ok_age_ms'] >= 5000
    assert report['endpoint'] == 'http://127.0.0.1:%d' % ks.port
    # 2) 注入了什么、丢了多少计量
    assert report['usage_lost_total'] == 3
    assert report['usage_suppressed'] is False
    assert report['omitted_local_notes_last_round'] == 2
    assert report['pending_n'] == 5
    # 3) 下一步做什么
    assert isinstance(report['next_action'], str) and report['next_action']
    assert report['state'] in shared_teach.STATES
    # 离机数据清单可查（PLAN §11）
    assert len(report['what_leaves']) == 5
    assert report['open_id'] == DEFAULT_OPEN_ID and report['label'] == DEFAULT_LABEL


@pytest.mark.parametrize('fields,expected_state,until_key', [
    ({'unauthorized_until_ms': ('now', 60 * 60 * 1000)}, 'unauthorized', 'unauthorized_until_ms'),
    ({'not_allowed_until_ms': ('now', 5 * 60 * 1000)}, 'not_allowed', 'not_allowed_until_ms'),
    ({'consecutive_failures': 3, 'degraded_until_ms': ('now', 60 * 1000)},
     'circuit_open', 'degraded_until_ms'),
])
def test_status_derives_stop_state_from_until(tmp_path, ks, fields, expected_state, until_key):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    now = int(time.time() * 1000)
    written = {}
    for key, value in fields.items():
        if isinstance(value, tuple) and value[0] == 'now':
            written[key] = now + value[1]
        else:
            written[key] = value
    write_state(home, **written)
    report = shared_teach.status(home, now_ms=now)
    assert report['state'] == expected_state
    assert report['until_ms'] == written[until_key]
    assert report['next_action'] and report['next_action'] != '正常（远端可用）'


def test_status_degraded_after_failures(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    now = int(time.time() * 1000)
    write_state(home, consecutive_failures=1, last_error_code='timeout', probe_ok=False)
    report = shared_teach.status(home, now_ms=now)
    assert report['state'] == 'degraded'
    assert report['last_error_code'] == 'timeout'


def test_status_unavailable_says_wait_for_database(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    now = int(time.time() * 1000)
    write_state(home, consecutive_failures=1, last_error_code='unavailable')
    report = shared_teach.status(home, now_ms=now)
    assert '数据库' in report['next_action']


def test_status_api_mismatch_and_norm_mismatch(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    now = int(time.time() * 1000)
    write_state(home, api_seen='2')
    assert shared_teach.status(home, now_ms=now)['state'] == 'api_mismatch'
    write_state(home, usage_suppressed=True)
    assert shared_teach.status(home, now_ms=now)['state'] == 'norm_mismatch'


def test_status_clock_backwards_clears_until(tmp_path, ks):
    """墙钟回拨：直到时间不可信，state 不能永远停在停用（PROTOCOL §9）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    now = int(time.time() * 1000)
    write_state(home, last_ok_ms=now + 3600 * 1000,
                unauthorized_until_ms=now + 3600 * 1000)
    report = shared_teach.status(home, now_ms=now)
    assert report['clock_skew_detected'] is True
    assert report['state'] == 'degraded'
    assert report['until_ms'] is None


def test_status_broken_state_file_falls_back_to_defaults(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    (Path(home) / 'knowledge-state.json').write_text('{not json', encoding='utf-8')
    report = shared_teach.status(home)
    assert report['state'] == 'ok'  # 读不出来 = 按默认计数，不是"停用"
    assert report['consecutive_failures'] == 0


def test_status_does_not_touch_socket(tmp_path, ks, monkeypatch):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    write_state(home, probe_ok=True, last_ok_ms=int(time.time() * 1000))

    def guard(*args, **kwargs):
        raise AssertionError('knowledge status 不该开 socket')

    monkeypatch.setattr(socket, 'socket', guard)
    report = shared_teach.status(home)
    assert report['state'] == 'ok'


# ---------------------------------------------------------------------------
# 绝不抛异常（API 形状兜底）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('bad_items', [
    None, 'not-a-list', [None, 42, {}, {'event_ref': None}],
    [{'event_ref': 'evt-0001', 'text': 12345}],
])
def test_fetch_remote_never_raises_on_junk_input(bad_items, tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    result = shared_teach.fetch_remote(home, bad_items)
    assert result['state'] in shared_teach.STATES


@pytest.mark.parametrize('bad_events', [None, 'x', [{'event_ref': 1}], [('only-one',)]])
def test_report_usage_never_raises_on_junk_input(bad_events, tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    result = shared_teach.report_usage(home, bad_events)
    assert result['state'] in shared_teach.STATES


# ---------------------------------------------------------------------------
# F-06 降级：状态文件 / 熔断 / 半开 / 探针 / 回拨（PROTOCOL §2C/§3/§5/§9）
# ---------------------------------------------------------------------------

#: 固定的"现在"：状态机全部按 now_ms 参数驱动，测试不依赖墙钟。
T0 = 1_800_000_000_000


def failing(state='degraded', code='timeout', counts=True, retry_after=None, **extra):
    """一次失败调用的结果（形状与 fetch_remote/report_usage 的返回一致）。"""
    result = {'state': state, 'error_code': code, 'counts_failure': bool(counts),
              'retry_after_ms': retry_after}
    result.update(extra)
    return result


def succeeded(**extra):
    result = {'state': 'ok', 'error_code': None, 'counts_failure': False,
              'retry_after_ms': None, 'api': '1', 'rev': 17,
              'norm_impl_hash': 'f' * 64, 'usage_suppressed': False}
    result.update(extra)
    return result


def state_file(home):
    return Path(home) / 'knowledge-state.json'


def recorded(home):
    return json.loads(state_file(home).read_text(encoding='utf-8'))


def test_state_file_holds_only_counters_and_timestamps(tmp_path, ks):
    """PROTOCOL §9 的硬约束：盘上只存计数/时间戳，state 由计数派生（不落盘）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(home, succeeded(), 'retrieve', now_ms=T0)
    shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0 + 1000)

    data = recorded(home)
    allowed = set(shared_teach._STATE_COUNTER_FIELDS) | \
        set(shared_teach._STATE_STAMP_FIELDS) | \
        set(shared_teach._STATE_FLAG_FIELDS) | set(shared_teach._STATE_TEXT_FIELDS)
    assert 'state' not in data
    assert set(data) <= allowed
    assert oct(state_file(home).stat().st_mode & 0o777) == '0o600'
    # 派生出来的 state 与盘上计数一致
    assert shared_teach.derive_state(shared_teach.read_state(home), T0 + 1000)[0] == 'degraded'


def test_gate_retries_after_one_or_two_failures(tmp_path, ks):
    """1、2 次失败只是"本轮纯本地"，下一轮照样试（还没到熔断门槛）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    for index in range(1, 3):
        shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0 + index)
        decision = shared_teach.gate(home, now_ms=T0 + index)
        assert decision['allow_remote'] is True
        assert decision['reason'] == 'retry'
        assert decision['half_open'] is False
        assert decision['consecutive_failures'] == index


def test_circuit_opens_after_3_and_half_open_250(tmp_path, ks):
    """3 次失败 → 熔断 60s；到期后首个 claim 半开：read 250ms、budget 150、要单飞锁。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    for index in range(3):
        shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0)

    blocked = shared_teach.gate(home, now_ms=T0 + 1)
    assert blocked['allow_remote'] is False
    assert blocked['state'] == 'circuit_open' and blocked['reason'] == 'circuit_open'
    assert blocked['until_ms'] == T0 + 60_000
    assert blocked['half_open'] is False

    half = shared_teach.gate(home, now_ms=T0 + 60_001)
    assert half['allow_remote'] is True
    assert half['half_open'] is True and half['needs_lock'] is True
    assert half['read_timeout'] == shared_teach.HALF_OPEN_READ_TIMEOUT == 0.25
    assert half['budget_ms'] == shared_teach.HALF_OPEN_BUDGET_MS == 150
    assert half['read_timeout'] < shared_teach.TIMEOUT_RETRIEVE[1]


def test_backoff_60_120_300_600_capped(tmp_path, ks):
    """退避序列 60→120→300→600 封顶；1、2 次失败不设 until。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    steps = shared_teach.BACKOFF_STEPS_MS
    assert steps == (60_000, 120_000, 300_000, 600_000)
    for count in range(1, 8):
        shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0)
        data = recorded(home)
        assert data['consecutive_failures'] == count
        if count < 3:
            assert data['degraded_until_ms'] is None
        else:
            expected = steps[min(count - 3, len(steps) - 1)]
            assert data['degraded_until_ms'] == T0 + expected


def test_half_open_single_flight_uses_flock(tmp_path, ks):
    """半开单飞：一个 claim 在试的时候，另一个拿不到锁就不发（不排队、不白等）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    for _ in range(3):
        shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0)
    assert shared_teach.gate(home, now_ms=T0 + 60_001)['needs_lock'] is True

    with shared_teach.claim_lock(home) as first:
        assert first is True
        with shared_teach.claim_lock(home, timeout_ms=0) as second:
            assert second is False
    with shared_teach.claim_lock(home) as again:
        assert again is True


def test_half_open_success_clears_circuit(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    for _ in range(3):
        shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0)
    shared_teach.record_outcome(home, succeeded(), 'retrieve', now_ms=T0 + 60_001)
    state = shared_teach.read_state(home)
    assert state['consecutive_failures'] == 0
    assert state['degraded_until_ms'] is None
    assert state['last_ok_ms'] == T0 + 60_001
    assert shared_teach.gate(home, now_ms=T0 + 60_002)['reason'] == 'ok'


def test_half_open_failure_takes_next_backoff_step(tmp_path, ks):
    """半开失败 → 计数继续涨 → 下一档退避（120s）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    for _ in range(3):
        shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0)
    later = T0 + 60_001
    shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=later)
    assert recorded(home)['degraded_until_ms'] == later + 120_000
    assert shared_teach.gate(home, now_ms=later + 1)['reason'] == 'circuit_open'


def test_401_stops_remote_24h_across_processes(tmp_path, ks):
    """401 = 配置问题：停 24h，且判定只依赖状态文件（换进程同一答案）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(
        home, failing(state='unauthorized', code='unauthorized', counts=False,
                      retry_after=24 * 3600 * 1000), 'retrieve', now_ms=T0)

    blocked = shared_teach.gate(home, now_ms=T0 + 23 * 3600 * 1000)
    assert blocked['allow_remote'] is False and blocked['reason'] == 'unauthorized'
    assert blocked['until_ms'] == T0 + 24 * 3600 * 1000
    # "跨进程"：状态只在文件里，重新读同一个 home 得到同一答案（模块没有内存状态）
    assert shared_teach.read_state(home)['unauthorized_until_ms'] == T0 + 24 * 3600 * 1000
    assert shared_teach.derive_state(shared_teach.read_state(home), T0 + 1000)[0] == 'unauthorized'
    # 401 不计熔断：到期后不是半开，而是正常重试
    allowed = shared_teach.gate(home, now_ms=T0 + 24 * 3600 * 1000 + 1)
    assert allowed['allow_remote'] is True and allowed['half_open'] is False
    assert shared_teach.read_state(home)['consecutive_failures'] == 0


def test_403_probe_you_allowed_recovers_15min(tmp_path, ks):
    """403 = 等白名单：停 15 分钟，中间用 healthz + 身份头判是否已回白名单。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(home, {'state': 'ok', 'probe_ok': True, 'you_allowed': True,
                                       'counts_failure': False, 'api': '1'},
                                'probe', now_ms=T0)
    shared_teach.record_outcome(
        home, failing(state='not_allowed', code='not_allowed', counts=False,
                      retry_after=15 * 60 * 1000), 'retrieve', now_ms=T0 + 1000)

    blocked = shared_teach.gate(home, now_ms=T0 + 60_000)
    assert blocked['allow_remote'] is False and blocked['reason'] == 'not_allowed'
    assert blocked['until_ms'] == T0 + 1000 + 15 * 60 * 1000
    # 403 期间探针节奏是 15 分钟（不是 60s）：停用还没到期时按 15min 判
    assert shared_teach.probe_due(home, now_ms=T0 + 60_000) is False
    assert shared_teach.probe_due(home, now_ms=T0 + 15 * 60 * 1000) is True

    shared_teach.record_outcome(home, {'state': 'ok', 'probe_ok': True, 'you_allowed': True,
                                       'counts_failure': False, 'api': '1'},
                                'probe', now_ms=T0 + 1000 + 15 * 60 * 1000)
    recovered = shared_teach.gate(home, now_ms=T0 + 1000 + 15 * 60 * 1000)
    assert recovered['allow_remote'] is True
    assert shared_teach.read_state(home)['not_allowed_until_ms'] is None


def test_probe_due_intervals(tmp_path, ks):
    """稳态 1/h；非 ok 60s；403 期间 15 分钟（PROTOCOL §2C/§3）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    happy = {'state': 'ok', 'probe_ok': True, 'counts_failure': False, 'api': '1'}
    shared_teach.record_outcome(home, happy, 'probe', now_ms=T0)
    assert shared_teach.probe_due(home, now_ms=T0 + 3599 * 1000) is False
    assert shared_teach.probe_due(home, now_ms=T0 + 3600 * 1000) is True

    shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0 + 3600 * 1000)
    unhealthy = T0 + 3600 * 1000
    shared_teach.record_outcome(home, {'state': 'degraded', 'probe_ok': False,
                                       'counts_failure': True, 'error_code': 'timeout'},
                                'probe', now_ms=unhealthy)
    assert shared_teach.probe_due(home, now_ms=unhealthy + 59_000) is False
    assert shared_teach.probe_due(home, now_ms=unhealthy + 60_000) is True


def test_probe_failure_marks_probe_ok_false(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(home, {'state': 'degraded', 'probe_ok': False,
                                       'counts_failure': True, 'error_code': 'timeout'},
                                'probe', now_ms=T0)
    state = shared_teach.read_state(home)
    assert state['probe_ok'] is False
    assert state['last_probe_ms'] == T0
    assert state['consecutive_failures'] == 1


def test_rate_limited_blocks_for_1s(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(
        home, failing(state='degraded', code='rate_limited', counts=False,
                      retry_after=1000), 'retrieve', now_ms=T0)
    assert shared_teach.gate(home, now_ms=T0 + 500)['reason'] == 'rate_limited'
    assert shared_teach.gate(home, now_ms=T0 + 1001)['allow_remote'] is True


def test_api_mismatch_fail_closed_until_probe_sees_matching_api(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(home, {'state': 'api_mismatch', 'api': '2',
                                       'error_code': 'api_mismatch',
                                       'counts_failure': False},
                                'retrieve', now_ms=T0)
    blocked = shared_teach.gate(home, now_ms=T0 + 1)
    assert blocked['allow_remote'] is False and blocked['reason'] == 'api_mismatch'

    shared_teach.record_outcome(home, {'state': 'ok', 'probe_ok': True, 'counts_failure': False,
                                       'api': '1'}, 'probe', now_ms=T0 + 61_000)
    assert shared_teach.gate(home, now_ms=T0 + 61_001)['allow_remote'] is True


def test_hash_mismatch_fail_closed_until_server_accepts_ours(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(
        home, failing(state='hash_mismatch', code='hash_algo_mismatch', counts=False),
        'retrieve', now_ms=T0)
    blocked = shared_teach.gate(home, now_ms=T0 + 1)
    assert blocked['allow_remote'] is False and blocked['reason'] == 'hash_mismatch'

    shared_teach.record_outcome(home, succeeded(), 'retrieve', now_ms=T0 + 2)
    assert shared_teach.read_state(home)['hash_mismatch'] is False
    assert shared_teach.gate(home, now_ms=T0 + 3)['allow_remote'] is True


def test_norm_mismatch_keeps_retrieve_suppresses_usage(tmp_path, ks):
    """norm_impl_hash 不符：照常检索，但这一轮别报计量（PROTOCOL §5）。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.record_outcome(home, succeeded(usage_suppressed=True), 'retrieve',
                                now_ms=T0)
    decision = shared_teach.gate(home, now_ms=T0 + 1)
    assert decision['allow_remote'] is True
    assert decision['usage_suppressed'] is True and decision['needs_usage'] is False
    assert decision['reason'] == 'norm_mismatch'

    shared_teach.record_outcome(home, succeeded(usage_suppressed=False), 'retrieve',
                                now_ms=T0 + 2)
    recovered = shared_teach.gate(home, now_ms=T0 + 3)
    assert recovered['usage_suppressed'] is False and recovered['needs_usage'] is True


def test_clock_backwards_clears_until(tmp_path, ks):
    """墙钟回拨：until 全清零 + 打标记，不能因为"截止时间在未来"永久降级。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    write_state(home, last_ok_ms=T0 + 600_000, unauthorized_until_ms=T0 + 86400_000,
                degraded_until_ms=T0 + 60_000, not_allowed_until_ms=T0 + 900_000,
                consecutive_failures=3)
    state = shared_teach.record_outcome(home, succeeded(), 'retrieve', now_ms=T0)
    assert state['clock_skew_detected'] is True
    for key in ('unauthorized_until_ms', 'degraded_until_ms', 'not_allowed_until_ms',
                'rate_limited_until_ms'):
        assert state[key] is None
    assert shared_teach.gate(home, now_ms=T0)['allow_remote'] is True
    assert shared_teach.probe_due(home, now_ms=T0) is True


def test_usage_lost_and_omitted_counters(tmp_path, ks):
    """第二问的两个计数：丢计量只在 TTL 到期时累加（由 F-07 调用），本轮被挤掉的本地条数。"""
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    shared_teach.add_usage_lost(home, 3)
    shared_teach.add_usage_lost(home, 0)   # 0 不加
    shared_teach.add_usage_lost(home, -2)  # 负数不加
    shared_teach.set_omitted_local_notes(home, 2)
    report = shared_teach.status(home, now_ms=T0, pending_n=5)
    assert report['usage_lost_total'] == 3
    assert report['omitted_local_notes_last_round'] == 2
    assert report['pending_n'] == 5


def test_gate_on_disabled_home_writes_nothing(tmp_path):
    home = write_config(tmp_path, knowledge=None)
    decision = shared_teach.gate(home)
    assert decision['allow_remote'] is False and decision['reason'] == 'disabled'
    assert decision['state'] == 'disabled'
    assert not state_file(home).exists()
    # record_outcome 在关闭时也不写盘
    shared_teach.record_outcome(home, failing(), 'retrieve', now_ms=T0)
    assert not state_file(home).exists()


def test_status_after_three_failures_is_circuit_open(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    for _ in range(3):
        shared_teach.record_outcome(home, failing(code='unavailable'), 'retrieve', now_ms=T0)
    report = shared_teach.status(home, now_ms=T0 + 1)
    assert report['state'] == 'circuit_open'
    assert report['until_ms'] == T0 + 60_000
    assert report['last_error_code'] == 'unavailable'
    assert '数据库' in report['next_action']  # 503 的下一步是"等数据库恢复"


def test_record_outcome_never_raises_on_junk(tmp_path, ks):
    home = write_config(tmp_path, knowledge=knowledge_block(ks))
    for junk in (None, 'x', [], {'state': object()}, {'retry_after_ms': 'soon'},
                 {'counts_failure': 'yes'}):
        result = shared_teach.record_outcome(home, junk, 'retrieve', now_ms=T0)
        assert isinstance(result, dict) and 'path' in result
    for kind in ('retrieve', 'usage', 'probe', 'unknown'):
        assert isinstance(shared_teach.record_outcome(home, failing(), kind, now_ms=T0), dict)


# ---------------------------------------------------------------------------
# F-12（C-01 审计 D1/D3/D4）：契约违约只算 retrieve、too_short 同服务端口径、分享本地校验
# ---------------------------------------------------------------------------


def test_usage_missing_api_is_not_a_contract_violation(ks, home):
    """D1：``/v1/usage`` 响应没有 ``api`` 字段（SPEC §5.3），不算契约违约。"""
    ks.respond_with(Response(status=200, json_body={'ok': True, 'applied': 2, 'rejected': 0}))
    result = shared_teach.report_usage(home, {'evt-0001': ['k-1']})
    self_ok = result['state'] == 'ok'
    assert self_ok
    assert result['applied'] == 2 and result['rejected'] == 0
    assert result['contract_violations'] == 0


def test_probe_missing_api_is_not_a_contract_violation(ks, home):
    """D1：``/healthz`` 即使不带 ``api`` 也只影响展示，不记违约。"""
    payload = healthz_payload()
    payload.pop('api')
    ks.respond_with(Response(status=200, json_body=payload))
    result = shared_teach.probe(home)
    assert result['state'] == 'ok'
    assert result['contract_violations'] == 0
    assert 'api' not in result['health']


def test_retrieve_missing_api_is_still_a_contract_violation(ks, home):
    """``contract_violations`` 只对 retrieve 计数：api 是它的必填字段（SPEC §5.2）。"""
    ks.respond_with(Response(status=200, json_body={'ok': True, 'results': {}}))
    result = shared_teach.fetch_remote(home, items('evt-0001'))
    assert result['state'] == 'ok'
    assert result['contract_violations'] == 1


def test_too_short_prefilter_uses_index_tokens_rule(ks, home):
    """D3：预筛用 ``IndexTokens`` 口径（服务端 ``tokenTooShort`` 同一规则）。

    - "a b" / "钱 价" / "!!!" 这些发出去服务端只会回 too_short，白占 12 条配额 → 本地就筛掉；
    - "a-b" 因为 ASCII 连写 "ab"（rune=2）是可检索的，**不能误杀**。
    """
    result = shared_teach.fetch_remote(home, [
        {'event_ref': 'e1', 'text': 'a b'},
        {'event_ref': 'e2', 'text': '钱 价'},
        {'event_ref': 'e3', 'text': '!!!'},
        {'event_ref': 'e4', 'text': 'a-b'},
        {'event_ref': 'e5', 'text': 'ab'},
    ])
    assert result['queries_n'] == 2
    assert result['queries_short_n'] == 3
    sent = [query['text'] for query in ks.last_request.json['queries']]
    assert sent == ['a-b', 'ab']


def test_validate_share_request_accepts_valid_payload():
    assert shared_teach.validate_share_request(
        text='包装尺寸表在共享盘第三层目录', name='包装尺寸表', kind='fact', expose='say',
        source={'kind': 'feishu_doc', 'ref': 'd1', 'title': '新品上架 SOP',
                'url': 'https://example.test/docx/x'}) == []


import pytest as _pytest_for_f12  # noqa: E402  (本段追加在文件末尾，保持上方结构不动)


@_pytest_for_f12.mark.parametrize('kwargs,needle', [
    ({'text': ''}, '正文为空'),
    ({'text': '字' * 501}, '正文超过'),
    ({'text': '正文', 'name': '名' * 17}, '名称超过'),
    ({'text': '正文', 'kind': 'unknown'}, 'kind 非法'),
    ({'text': '正文', 'expose': 'public'}, 'expose 非法'),
    ({'text': '正文', 'scope': 'team'}, 'scope 非法'),
    ({'text': '正文', 'source': 'not-a-dict'}, 'source 必须是对象'),
    ({'text': '正文', 'source': {'title': '标' * 41}}, 'source.title'),
    ({'text': '正文', 'source': {'url': 'ftp://x'}}, 'source.url'),
    ({'text': '正文', 'source': {'url': 'https://a.test/' + 'x' * 500}}, 'source.url'),
])
def test_validate_share_request_rejects_bad_fields(kwargs, needle):
    problems = shared_teach.validate_share_request(**kwargs)
    assert problems and any(needle in problem for problem in problems), problems


def test_share_teaching_rejects_locally_without_http(ks, home):
    """D4 的兜底层：访问层自己也拒绝（调用方绕过 CLI 也不会发出坏请求）。"""
    result = shared_teach.share_teaching(
        home, kind='fact', text='包装尺寸表在哪', name='包装尺寸表',
        source={'kind': 'feishu_doc', 'ref': 'd1', 'title': '标' * 41})
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'invalid_field_request'
    assert result['local_reject'] is True
    assert result['sent'] is False
    assert 'source.title' in result['detail']
    assert ks.requests == []


import unittest as _unittest_for_timeouts  # noqa: E402  (追加段自带依赖，不动上方结构)


class TimeoutScalingTests(_unittest_for_timeouts.TestCase):
    """KS 走 tailnet 直连后，回环时代的 200ms 连接预算必须放大（否则每次都必然超时）。"""

    def test_loopback_keeps_the_tight_budget(self):
        from bridge import shared_teach
        for host in ('127.0.0.1', 'localhost', '::1'):
            with self.subTest(host=host):
                self.assertEqual(shared_teach.timeouts_for(host, shared_teach.TIMEOUT_QUERY),
                                 shared_teach.TIMEOUT_QUERY)

    def test_remote_hosts_get_room_for_a_real_round_trip(self):
        from bridge import shared_teach
        connect, read, hard = shared_teach.timeouts_for('100.64.0.10', shared_teach.TIMEOUT_QUERY)
        self.assertGreaterEqual(connect, shared_teach.REMOTE_MIN_CONNECT)
        self.assertGreaterEqual(hard, shared_teach.REMOTE_MIN_HARD)
        self.assertGreater(read, 0)

    def test_hostname_is_treated_as_remote(self):
        from bridge import shared_teach
        connect, _read, hard = shared_teach.timeouts_for('feishu-ks.tailnet.ts.net',
                                                         shared_teach.TIMEOUT_PROBE)
        self.assertGreaterEqual(connect, shared_teach.REMOTE_MIN_CONNECT)
        self.assertGreaterEqual(hard, shared_teach.REMOTE_MIN_HARD)


import tempfile as _tempfile_for_paging  # noqa: E402


def mk_home_for(double):
    """给一个"指向假 KS"的临时 home（复用本文件的 write_config/knowledge_block）。

    `mkdtemp` 而不是 `TemporaryDirectory()`：后者一旦离开作用域就把目录删了，
    而调用方还要继续用这个 home（踩过一次，表现为 knowledge=disabled）。
    """
    return write_config(Path(_tempfile_for_paging.mkdtemp()),
                        knowledge=knowledge_block(double))


class PagingTests(_unittest_for_timeouts.TestCase):
    """列表翻页：服务端回 next_after/has_more，客户端能翻全（不再视野封顶 200 条）。"""

    def test_client_reads_next_after_and_has_more(self):
        from tests.ks_double import KSDouble, Response
        ks = KSDouble().start()
        self.addCleanup(ks.stop)
        home = mk_home_for(ks)
        ks.script(Response(json_body={'ok': True, 'teachings': [{'id': 'k-1', 'text': 'a'}],
                                      'next_after': '100:k-1', 'has_more': True}))
        result = shared_teach.list_teachings(home, limit=1)
        self.assertEqual(result['next_after'], '100:k-1')
        self.assertTrue(result['has_more'])

    def test_list_all_teachings_pages_until_no_next(self):
        from tests.ks_double import KSDouble, Response
        ks = KSDouble().start()
        self.addCleanup(ks.stop)
        home = mk_home_for(ks)
        ks.script(
            Response(json_body={'ok': True, 'teachings': [{'id': 'k-1', 'text': 'a'}],
                                'next_after': '100:k-1', 'has_more': True}),
            Response(json_body={'ok': True, 'teachings': [{'id': 'k-2', 'text': 'b'}],
                                'has_more': False}),
        )
        items, pages, truncated = shared_teach.list_all_teachings(home, page_limit=1)
        self.assertEqual([item['id'] for item in items], ['k-1', 'k-2'])
        self.assertEqual(pages, 2)
        self.assertFalse(truncated)


class PagingFailureTests(_unittest_for_timeouts.TestCase):
    """第一页失败必须抛，不许伪装成"库是空的"（否则去重漏判 → 重复写入）。"""

    def test_first_page_failure_raises(self):
        from bridge import shared_teach
        from tests.ks_double import KSDouble, Response
        ks = KSDouble().start()
        self.addCleanup(ks.stop)
        home = mk_home_for(ks)
        ks.script(Response(status=503, json_body={'ok': False, 'error': {'code': 'unavailable'}}))
        with self.assertRaises(RuntimeError):
            shared_teach.list_all_teachings(home, page_limit=10)

    def test_a_failure_after_page_one_is_reported_as_truncated(self):
        from bridge import shared_teach
        from tests.ks_double import KSDouble, Response
        ks = KSDouble().start()
        self.addCleanup(ks.stop)
        home = mk_home_for(ks)
        ks.script(
            Response(json_body={'ok': True, 'teachings': [{'id': 'k-1', 'text': 'a'}],
                                'next_after': '100:k-1', 'has_more': True}),
            Response(status=503, json_body={'ok': False, 'error': {'code': 'unavailable'}}),
        )
        items, pages, truncated = shared_teach.list_all_teachings(home, page_limit=1)
        self.assertEqual([item['id'] for item in items], ['k-1'])
        self.assertTrue(truncated)


class BulkListTimeoutTests(_unittest_for_timeouts.TestCase):
    """列表是大响应（200 条带正文）：非回环必须走 Bulk 预算，否则 WSL2/tailnet 上随机超时。"""

    def test_non_loopback_list_uses_bulk_timeouts(self):
        from bridge import shared_teach
        self.assertGreaterEqual(shared_teach.TIMEOUT_QUERY_BULK[2], 25.0)
        self.assertLessEqual(shared_teach.REMOTE_PAGE_LIMIT, 100)
        self.assertEqual(shared_teach.timeouts_for('127.0.0.1', shared_teach.TIMEOUT_QUERY),
                         shared_teach.TIMEOUT_QUERY)

    def test_the_bulk_budget_survives_the_remote_scaling(self):
        from bridge import shared_teach
        connect, read, hard = shared_teach.timeouts_for('100.64.0.10',
                                                        shared_teach.TIMEOUT_QUERY_BULK)
        self.assertGreaterEqual(connect, 3.0)
        self.assertGreaterEqual(read, 20.0)
        self.assertGreaterEqual(hard, 24.0)
