# -*- coding: utf-8 -*-
"""F18：claim 的 700ms 是**一条**单调时钟截止线，不是每个调用各有一条。

这里只测截止线本身：所有主机同一档、到点不再开新 socket、DNS 不绕过预算、
响应头/正文慢速滴流被绝对截止线切断、重放拿不到足够预算就留到下一轮。业务合并/熔断仍由
``test_claim_teachings.py`` / ``test_knowledge_client.py`` 覆盖。
"""
import json
import threading
import time
import unittest.mock
from pathlib import Path

from bridge import knowledge_pending, shared_teach
from tests.ks_double import (  # noqa: F401  (ks 是 pytest fixture)
    DEFAULT_LABEL, DEFAULT_OPEN_ID, Response, ks, retrieve_payload,
)


def write_config(tmp_path, ks, host='127.0.0.1'):
    (Path(tmp_path) / 'config.json').write_text(json.dumps({
        'target_open_id': DEFAULT_OPEN_ID,
        'knowledge': {'enabled': True, 'host': host, 'port': ks.port,
                      'label': DEFAULT_LABEL, 'scopes': ['company']}}), encoding='utf-8')
    return Path(tmp_path)


def items(ref='evt-0001'):
    return [{'event_ref': ref, 'text': '包装尺寸表在哪'}]


def test_claim_has_one_absolute_700ms_deadline_for_all_hosts():
    """预算不再按地址分档：700ms 是唯一事实，也不留按 host 取值的兼容函数。"""
    assert shared_teach.CLAIM_DEADLINE_MS == 700
    assert shared_teach.claim_deadline(1000.0) == 1000.7


def test_complete_body_does_not_touch_closed_connection():
    response = unittest.mock.Mock(length=0)
    response.isclosed.side_effect = [False, True]
    response.read1.side_effect = [b'{}']
    sock = unittest.mock.Mock()
    body = shared_teach._read_response_body(response, sock, 0.4, time.monotonic() + 1)
    assert body == b'{}'
    sock.settimeout.assert_called_once()


def test_incomplete_usage_response_keeps_pending_even_with_valid_json(ks, tmp_path):
    from tests.ks_double import usage_payload
    home = write_config(tmp_path, ks)
    knowledge_pending.append(home, 'evt-0001', ['k-1'])
    # 最后一字节是空格。只检查 JSON 完整性会误认为 HTTP 响应也已收齐。
    ks.respond_with(Response(raw_body=json.dumps(usage_payload(applied=1)) + ' ',
                             body_omit_bytes=1))
    result = knowledge_pending.replay(home, deadline=time.monotonic() + 1)
    assert result['error'] == 'transport'
    assert knowledge_pending.count(home) == 1


def test_expired_deadline_sends_no_socket(ks, tmp_path):
    home = write_config(tmp_path, ks)
    deadline = time.monotonic() - 0.001
    results = [
        shared_teach.fetch_remote(home, items(), deadline=deadline),
        shared_teach.report_usage(home, {'evt-0001': ['k-1']}, deadline=deadline),
        shared_teach.probe(home, deadline=deadline),
    ]
    for result in results:
        assert result['state'] == 'degraded'
        assert result['error_code'] == 'timeout'
        assert result['sent'] is False
        assert result['deadline_exhausted'] is True
    assert ks.requests == []


def test_slow_read_is_capped_by_remaining_budget(ks, tmp_path):
    home = write_config(tmp_path, ks)
    ks.respond_with(Response(status=200, json_body=retrieve_payload(), delay_ms=400))
    started = time.monotonic()
    result = shared_teach.fetch_remote(home, items(), deadline=started + 0.12)
    elapsed = time.monotonic() - started
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'timeout'
    assert result['deadline_exhausted'] is True
    assert elapsed < 0.7  # 绝不允许慢 KS 把 claim 拖过 700ms


def test_drip_fed_headers_are_cut_at_the_absolute_deadline(ks, tmp_path):
    """响应头每次只到 4 字节：settimeout 永远有进展，必须由绝对截止线 shutdown。"""
    home = write_config(tmp_path, ks)
    ks.respond_with(Response(status=200, json_body=retrieve_payload(),
                             drip_ms=10, chunk_bytes=4,
                             drip_headers=True, drip_body=False))
    started = time.monotonic()
    result = shared_teach.fetch_remote(home, items(), deadline=started + 0.2)
    elapsed = time.monotonic() - started
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'timeout'
    assert result['deadline_exhausted'] is True
    assert result['sent'] is True  # 请求已发出；到点被切断不能算成功
    assert result['results'] == {}
    assert elapsed < 0.6


def test_drip_fed_body_is_cut_at_the_absolute_deadline(ks, tmp_path):
    """响应头正常、正文每次只到 4 字节：read 循环同样不能突破 claim 截止线。"""
    home = write_config(tmp_path, ks)
    ks.respond_with(Response(status=200, json_body=retrieve_payload(),
                             drip_ms=10, chunk_bytes=4,
                             drip_headers=False, drip_body=True))
    started = time.monotonic()
    result = shared_teach.fetch_remote(home, items(), deadline=started + 0.2)
    elapsed = time.monotonic() - started
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'timeout'
    assert result['deadline_exhausted'] is True
    assert result['sent'] is True
    # 没读完的正文不能当成响应：http_status/results 都不能落成成功。
    assert result['http_status'] is None
    assert result['results'] == {}
    assert elapsed < 0.6


def test_protocol_hard_timeout_is_absolute_without_claim_deadline(ks, tmp_path):
    """没有 claim 截止线时，协议硬上限（retrieve 500ms）也必须是绝对值。"""
    home = write_config(tmp_path, ks)
    ks.respond_with(Response(status=200, json_body=retrieve_payload(),
                             drip_ms=10, chunk_bytes=4,
                             drip_headers=False, drip_body=True))
    started = time.monotonic()
    result = shared_teach.fetch_remote(home, items())
    elapsed = time.monotonic() - started
    assert result['state'] == 'degraded'
    assert result['error_code'] == 'timeout'
    assert result['deadline_exhausted'] is False  # 这是协议硬上限，不是 claim 预算
    assert elapsed < 1.2


def test_dns_lookup_uses_remaining_budget_and_never_explodes_threads(ks, tmp_path):
    home = write_config(tmp_path, ks, host='ks-deadline.example.test')
    started_threads = []
    release = threading.Event()

    def slow_getaddrinfo(*_args, **_kwargs):
        started_threads.append(threading.current_thread().name)
        release.wait(1.0)  # 可控制的慢 DNS：由用例决定何时放行，不靠墙钟
        return []

    try:
        with unittest.mock.patch.object(shared_teach.socket, 'getaddrinfo',
                                        side_effect=slow_getaddrinfo):
            started = time.monotonic()
            first = shared_teach.fetch_remote(home, items('e1'),
                                              deadline=time.monotonic() + 0.05)
            first_elapsed = time.monotonic() - started
            # 第一次解析还卡在槽位里：第二次必须立刻按超时返回，不能再起一个线程。
            started = time.monotonic()
            second = shared_teach.fetch_remote(home, items('e2'),
                                               deadline=time.monotonic() + 0.2)
            second_elapsed = time.monotonic() - started
    finally:
        release.set()

    assert first['state'] == 'degraded' and first['deadline_exhausted'] is True
    assert second['state'] == 'degraded' and second['sent'] is False
    assert second['counts_failure'] is False
    assert second['error_code'] == 'timeout'  # 解析槽位被占：立即降级，不排队
    assert first_elapsed < 0.2 and second_elapsed < 0.1
    assert len(started_threads) == 1
    assert ks.requests == []


def test_replay_skips_without_enough_remaining_budget_then_recovers(ks, tmp_path):
    home = write_config(tmp_path, ks)
    now = 1_800_000_000_000
    knowledge_pending.append(home, 'evt-0001', ['k-1'], now_ms=now)

    skipped = knowledge_pending.replay(home, now_ms=now,
                                       deadline=time.monotonic() + 0.05)
    assert skipped['skipped'] == 'budget'
    assert skipped['attempted'] is False
    assert ks.requests == []
    assert knowledge_pending.count(home) == 1

    # 预算恢复后同一行还能补发；失败/跳过不消耗 60s 节流窗口。
    sent = knowledge_pending.replay(home, now_ms=now + 1000,
                                    deadline=time.monotonic() + 1.0)
    assert sent['attempted'] is True and sent['sent'] == 1
    assert knowledge_pending.count(home) == 0


def test_unsent_replay_does_not_spend_throttle_or_retry(ks, tmp_path):
    home = write_config(tmp_path, ks)
    now = 1_800_000_000_000
    knowledge_pending.append(home, 'evt-unsent', ['k-1'], now_ms=now)
    with unittest.mock.patch.object(shared_teach, 'report_usage',
                                    return_value={'sent': False, 'deadline_exhausted': True}):
        result = knowledge_pending.replay(home, now_ms=now, deadline=time.monotonic() + 1.0)
    assert not result['attempted'] and not result['sent']
    assert not shared_teach.read_state(home).get('last_replay_ms')
    assert knowledge_pending.read(home)[0]['attempts'] == 0
    assert knowledge_pending.replay(home, now_ms=now + 1)['sent'] == 1
