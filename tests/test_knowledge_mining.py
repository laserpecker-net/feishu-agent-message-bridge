"""自动挖掘 → pending 上传队列（bridge/knowledge_mining.py）的单元测试。

不连真控制台、不调模型；用 tests/test_knowledge_sync.py 的假控制台验证：
候选映射/阈值、幂等队列、失败重试退避、pending 不写 teachings 缓存、tick 接线。
"""
import json

import pytest

from bridge import knowledge_miner, knowledge_mining, knowledge_sync

from tests.company_double import FakeCompany, installed
from tests.test_knowledge_sync import FakeConsole


@pytest.fixture(autouse=True)
def company():
    fake = FakeCompany(permitted=True)
    with installed(fake):
        yield fake


@pytest.fixture()
def console():
    fake = FakeConsole()
    yield fake
    fake.close()


def make_home(tmp_path, console, mining=None):
    config = {
        'target_open_id': 'ou_test',
        'knowledge': {
            'label': 'test-mac',
            'console': {'enabled': True, 'host': '127.0.0.1', 'port': console.port},
            'mining': mining if mining is not None else {
                'enabled': True, 'include_group': False, 'min_score': 0.0,
                'max_questions': 60,
            },
        },
    }
    (tmp_path / 'config.json').write_text(json.dumps(config), encoding='utf-8')
    return tmp_path


def candidate(cid='c-20261218-0001', name='短标题', text='一条可以独立成立的结论。', score=0.8):
    return {
        'id': cid, 'name': name, 'text': text, 'kind': 'fact', 'expose': 'say',
        'value_score': score, 'bucket': 'recommended', 'created_ms': 1797480000000,
        'status': 'pending',
    }


def test_candidate_maps_to_pending_item_and_min_score_filters(tmp_path, console):
    home = make_home(tmp_path, console)
    low = candidate('c-low', '低分', '低分候选不应该进待确认队列。', score=0.4)
    ok = candidate('c-ok', '高分', '高分候选应该进待确认队列。', score=0.8)
    outcome = knowledge_mining.enqueue(home, [low, ok], min_score=0.7)
    assert outcome['enqueued'] == 1 and outcome['skipped_score'] == 1
    rows = knowledge_mining.read_outbox(home)
    assert len(rows) == 1
    item = rows[0]
    assert item['state'] == 'pending'
    assert item['client_ref'].startswith('mine:c-ok:')
    assert item['client_ref'] == knowledge_mining.candidate_report_item(ok)['client_ref']
    assert item['source']['origin'] == 'miner'
    assert item['source']['value_score'] == 0.8
    assert 'allow_rejected' not in item
    # 默认阈值 0.7：配置没写 min_score 时低分也不进队列
    cfg = knowledge_mining.read_config(home)
    assert cfg['enabled'] is True and cfg['min_score'] == 0.0


def test_enqueue_is_idempotent_by_client_ref(tmp_path, console):
    home = make_home(tmp_path, console)
    first = knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    second = knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    assert first['enqueued'] == 1
    assert second['enqueued'] == 0
    assert len(knowledge_mining.read_outbox(home)) == 1


def test_flush_sends_pending_without_touching_teachings_cache(tmp_path, console):
    home = make_home(tmp_path, console)
    knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    report = knowledge_mining.flush(home)
    assert report['ok'] is True and report['sent'] == 1 and report['remaining'] == 0
    assert knowledge_mining.read_outbox(home) == []
    posts = [row for row in console.requests if row[0] == 'POST']
    assert len(posts) == 1 and posts[0][1] == '/v1/report'
    items = posts[0][2]['items']
    assert items and items[0]['state'] == 'pending'
    assert 'allow_rejected' not in items[0]
    # pending 是待确认：不能进 teachings.jsonl / prompt
    knowledge_sync.sync_once(home)
    cache = home / 'teachings.jsonl'
    assert not cache.exists() or cache.read_text(encoding='utf-8').strip() == ''


def test_flush_failure_keeps_queue_then_retries_after_backoff(tmp_path, console):
    home = make_home(tmp_path, console)
    knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    console.fail_report = True
    failed = knowledge_mining.flush(home)
    assert failed['ok'] is False and failed['remaining'] == 1
    assert len(knowledge_mining.read_outbox(home)) == 1
    # 60 秒退避内不重复打控制台
    console.fail_report = False
    console.requests.clear()
    skipped = knowledge_mining.flush(home)
    assert skipped['skipped'] == 'backoff'
    assert [row for row in console.requests if row[0] == 'POST'] == []
    # 退避后重试成功，队列清空
    retried = knowledge_mining.flush(home, force=True)
    assert retried['ok'] is True and retried['sent'] == 1
    assert knowledge_mining.read_outbox(home) == []


def test_tick_runs_miner_and_uploads_candidates(tmp_path, console, monkeypatch):
    home = make_home(tmp_path, console)
    calls = {}

    def fake_tick(home_arg, **kwargs):
        calls['home'] = home_arg
        calls['kwargs'] = kwargs
        stats = {'state': 'ok', 'candidates': 1}
        kwargs['before_advance']([candidate()], stats)
        kwargs['on_candidates']([candidate()], stats)

    monkeypatch.setattr(knowledge_mining.knowledge_miner, 'tick', fake_tick)
    notes = []
    result = knowledge_mining.tick(home, notify=notes.append, background=False)
    assert result['mining'] == 'scheduled'
    assert calls['kwargs']['include_group'] is False
    assert calls['kwargs']['max_questions'] == 60
    assert calls['kwargs']['on_candidates'] is not None
    assert len(knowledge_mining.read_outbox(home)) == 0
    posts = [row for row in console.requests if row[0] == 'POST']
    assert posts and posts[0][2]['items'][0]['state'] == 'pending'
    assert notes and '新增 1 条候选' in notes[0]
    status = knowledge_mining.status(home)
    assert status['enabled'] is True and status['pending_uploads'] == 0
    assert status['last_sent'] == 1 and status['last_error'] is None


def test_miner_tick_passes_scope_and_calls_on_candidates(tmp_path, monkeypatch):
    home = tmp_path
    seen = {}

    def fake_mine(home_arg, **kwargs):
        seen.update(kwargs)
        return {'state': 'ok', 'candidates': 1, 'notify': 'ignored-by-caller'}, [candidate()]

    monkeypatch.setattr(knowledge_miner, 'mine_incremental', fake_mine)
    got = []
    stats = knowledge_miner.tick(
        home, background=False, force=True, include_group=True, max_questions=7,
        on_candidates=lambda rows, s: got.append((rows, s)))
    assert stats['state'] == 'ok'
    assert seen['include_group'] is True and seen['max_questions'] == 7
    assert seen['force'] is True
    assert len(got) == 1 and got[0][1]['state'] == 'ok'


def test_tick_skips_when_mining_disabled(tmp_path, console, monkeypatch):
    home = make_home(tmp_path, console, mining={'enabled': False})
    called = []
    monkeypatch.setattr(knowledge_mining.knowledge_miner, 'tick', lambda *a, **k: called.append(1))
    result = knowledge_mining.tick(home, background=False)
    assert result['mining'] == 'disabled'
    assert called == []
    # 即便关闭挖掘，已排队的上传仍会尝试 flush
    knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    result = knowledge_mining.tick(home, background=False)
    assert result['flushed']['sent'] == 1
    assert called == []


def test_mine_incremental_forwards_include_group_and_max_questions(tmp_path, monkeypatch):
    from bridge.store import Store
    store = Store(str(tmp_path / 'state.sqlite3'))
    seen = {}

    def fake_mine(*args, **kwargs):
        seen.update(kwargs)
        return {'state': 'ok', 'max_event_ms': 0}, []

    monkeypatch.setattr(knowledge_miner, 'mine', fake_mine)
    try:
        stats, _ = knowledge_miner.mine_incremental(
            tmp_path, store=store, dry_run=True, include_group=True, max_questions=5)
    finally:
        store.close()
    assert stats['state'] == 'dry_run'
    assert seen['include_group'] is True and seen['max_questions'] == 5


def test_read_config_defaults_off_and_clamps(tmp_path):
    (tmp_path / 'config.json').write_text('{}', encoding='utf-8')
    cfg = knowledge_mining.read_config(tmp_path)
    assert cfg == {'enabled': False, 'include_group': False,
                   'min_score': 0.7, 'max_questions': 60}
    (tmp_path / 'config.json').write_text(json.dumps({'knowledge': {'mining': {
        'enabled': 'yes', 'include_group': 1, 'min_score': 9, 'max_questions': 999}}}),
        encoding='utf-8')
    cfg = knowledge_mining.read_config(tmp_path)
    assert cfg['enabled'] is True and cfg['include_group'] is True
    assert cfg['min_score'] == 1.0 and cfg['max_questions'] == 200


def test_unauthorized_tick_does_not_mine_or_flush(tmp_path, console, monkeypatch, company):
    home = make_home(tmp_path, console)
    knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    company.allowed = False
    called = []
    monkeypatch.setattr(knowledge_mining.knowledge_miner, 'tick', lambda *a, **k: called.append(1))
    console.requests.clear()
    result = knowledge_mining.tick(home, background=False)
    assert result['mining'] == 'disabled', '授权关闭是正常停用'
    assert result['authorized'] is False and result['error'] is None
    assert called == []
    assert len(knowledge_mining.read_outbox(home)) == 1, '未授权不许删已入队候选'
    assert [row for row in console.requests if row[0] == 'POST'] == []
    assert knowledge_mining.status(home)['authorized'] is False


def test_flush_rechecks_permission_before_sending_queued_items(tmp_path, console, company):
    home = make_home(tmp_path, console)
    knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    company.allowed = False
    console.requests.clear()
    report = knowledge_mining.flush(home, force=True)
    assert report['ok'] is True and report['skipped'] == 'disabled'
    assert report['authorized'] is False and report['remaining'] == 1
    assert [row for row in console.requests if row[0] == 'POST'] == []
    assert len(knowledge_mining.read_outbox(home)) == 1


def test_enqueue_refuses_automatic_candidates_when_unauthorized(tmp_path, console, company):
    home = make_home(tmp_path, console)
    company.allowed = False
    outcome = knowledge_mining.enqueue(home, [candidate()], min_score=0.0)
    assert outcome['enqueued'] == 0 and outcome['denied'] == 'mining'
    assert knowledge_mining.read_outbox(home) == []


def test_mine_incremental_unauthorized_keeps_watermark_and_throttle(tmp_path, monkeypatch, company):
    from bridge.store import Store
    store = Store(str(tmp_path / 'state.sqlite3'))
    store.set_meta(knowledge_miner.WATERMARK_KEY, 1234)
    store.set_meta(knowledge_miner.LAST_RUN_KEY, 5678)
    company.allowed = False
    called = []
    monkeypatch.setattr(knowledge_miner, 'mine', lambda *a, **k: called.append(1))
    try:
        stats, candidates = knowledge_miner.mine_incremental(tmp_path, store=store, dry_run=True)
        assert stats['state'] == 'unauthorized'
        assert stats['watermark_before'] is None and stats['watermark_after'] is None
        assert candidates == [] and called == []
        assert store.meta(knowledge_miner.WATERMARK_KEY) == 1234
        assert store.meta(knowledge_miner.LAST_RUN_KEY) == 5678
    finally:
        store.close()


def test_miner_tick_unauthorized_returns_diagnostic_without_thread(tmp_path, company):
    company.allowed = False
    stats = knowledge_miner.tick(tmp_path, background=True, force=True)
    assert stats['state'] == 'unauthorized'
    assert '未授权' in stats['error']


def test_disabled_switch_stays_disabled_when_permission_is_off(tmp_path, console, monkeypatch, company):
    """用户自己关掉的开关不因授权也关着而误报 unauthorized/error。"""
    home = make_home(tmp_path, console, mining={'enabled': False})
    company.allowed = False
    called = []
    monkeypatch.setattr(knowledge_mining.knowledge_miner, 'tick', lambda *a, **k: called.append(1))
    result = knowledge_mining.tick(home, background=False)
    assert result['mining'] == 'disabled' and result['error'] is None
    assert called == []
