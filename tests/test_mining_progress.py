# -*- coding: utf-8 -*-
"""增量挖掘的消费边界：不重放、不漏迟到的 ack、不跳过 max_questions overflow。

这里只碰临时目录里的合成事件库，不连真库、不调模型（``call_llm`` 用替身），
并用真实的 ``bridge.store.Store`` 验证 ``miner_ack_cursor`` / ``miner_summary``
确实落在 SQLite meta 里。
"""
import json

import pytest

from bridge import knowledge_miner
from bridge.store import Store

from tests.company_double import FakeCompany, installed

OWNER = 'ou_testowner0000000000000000'
CHAT = 'oc_testp2p000000000000000000'
BASE = 1800000000.0
NOW_MS = int(BASE * 1000)

QUESTIONS = (
    '公司报销审批走哪个系统提交材料',
    '差旅发票最晚什么时候交给财务',
    '客户合同盖章需要走哪些审批步骤',
)


@pytest.fixture(autouse=True)
def company():
    fake = FakeCompany(permitted=True)
    with installed(fake):
        yield fake


@pytest.fixture()
def home(tmp_path):
    (tmp_path / 'config.json').write_text(
        json.dumps({'target_open_id': OWNER}), encoding='utf-8')
    from bridge import teach
    teach.write_config(tmp_path, teach.default_channel(CHAT, 1))
    return tmp_path


@pytest.fixture()
def store(home):
    value = Store(str(home / 'state.sqlite3'))
    yield value
    value.close()


def add_event(store, mid, *, question, answer='报销审批走财务系统，先在 OA 提申请。',
              sender=OWNER, created_at, acked_at, chat_type='p2p'):
    reply = None
    if answer is not None:
        uuid = 'uuid-%s' % mid
        with store._transaction() as db:
            db.execute("""INSERT INTO outbox(uuid, chat_id, kind, body, created_at)
                          VALUES(?,?,?,?,?)""", (uuid, CHAT, 'reply', answer, BASE))
        reply = {'via': 'dsh', 'uuid': uuid}
    payload = {'message_id': mid, 'chat_id': CHAT, 'sender_id': sender,
               'sender_type': 'user', 'text': question, 'chat_type': chat_type}
    if reply is not None:
        payload['reply'] = reply
    with store._transaction() as db:
        cursor = db.execute(
            """INSERT INTO events(kind, dedupe_key, payload, created_at, state, acked_at)
               VALUES('message', ?, ?, ?, 'done', ?)""",
            ('message:' + mid, json.dumps(payload, ensure_ascii=False),
             created_at, acked_at))
        return cursor.lastrowid


def record_pairs(monkeypatch, seen):
    def fake_call(home, pairs, timeout=None):
        seen.append([pair['event_id'] for pair in pairs])
        return []
    monkeypatch.setattr(knowledge_miner, 'call_llm', fake_call)


def test_fractional_created_at_is_not_replayed(home, store, monkeypatch):
    """旧 bug：水位=int(created_at*1000) 截断，下一轮 float 比较仍然命中。"""
    event_id = add_event(store, 'om_fraction', question=QUESTIONS[0],
                         created_at=BASE + 0.1234, acked_at=BASE + 0.5)
    seen = []
    record_pairs(monkeypatch, seen)

    first, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, max_questions=10)
    assert first['state'] == 'ok'
    assert first['scanned'] == 1 and first['eligible_pairs'] == 1
    assert seen == [[event_id]]
    assert store.meta(knowledge_miner.CURSOR_KEY) is not None

    second, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS + 1000, max_questions=10)
    assert second['state'] == 'ok'
    assert second['scanned'] == 0 and second['eligible_pairs'] == 0
    assert seen == [[event_id]], '最后一条事件被重复挖了'


def test_legacy_watermark_migration_does_not_replay_and_catches_late_ack(
        home, store, monkeypatch):
    old_id = add_event(store, 'om_old', question=QUESTIONS[0],
                       created_at=BASE - 1000 + 0.4321, acked_at=BASE - 900)
    watermark = int((BASE - 1000 + 0.4321) * 1000)
    store.set_meta(knowledge_miner.WATERMARK_KEY, watermark)
    new_id = add_event(store, 'om_new', question=QUESTIONS[1],
                       created_at=BASE + 1, acked_at=BASE + 2)
    seen = []
    record_pairs(monkeypatch, seen)

    first, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, max_questions=10)
    assert first['state'] == 'ok'
    assert first['scanned'] == 1, '旧水位之前的 created_at 不得重放'
    assert seen == [[new_id]]
    assert old_id not in seen[0]

    # created_at 比旧水位还旧，但 ack 发生在游标之后：按 ack 顺序必须补上。
    late_id = add_event(store, 'om_late', question=QUESTIONS[2],
                        created_at=BASE - 2000.7654, acked_at=BASE + 10)
    second, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS + 20000, max_questions=10)
    assert second['state'] == 'ok'
    assert second['scanned'] == 1
    assert seen[-1] == [late_id]
    assert old_id not in seen[-1] and new_id not in seen[-1]


def test_max_questions_overflow_is_consumed_on_later_runs(home, store, monkeypatch):
    ids = [
        add_event(store, 'om_one', question=QUESTIONS[0],
                  created_at=BASE + 1, acked_at=BASE + 1.1),
        add_event(store, 'om_two', question=QUESTIONS[1],
                  created_at=BASE + 2, acked_at=BASE + 2.1),
        add_event(store, 'om_three', question=QUESTIONS[2],
                  created_at=BASE + 3, acked_at=BASE + 3.1),
    ]
    seen = []
    record_pairs(monkeypatch, seen)

    scans = []
    for tick in range(4):
        stats, _ = knowledge_miner.mine_incremental(
            home, store=store, now_ms=NOW_MS + tick * 1000, max_questions=1)
        assert stats['state'] == 'ok'
        scans.append(stats['scanned'])

    assert scans == [3, 2, 1, 0], 'overflow 必须逐轮消费，不能一次被水位跳过'
    assert seen == [[ids[0]], [ids[1]], [ids[2]]]
    # 水位只跟到已消费事件，回滚到旧实现也不会把 overflow 当成已处理。
    assert store.meta(knowledge_miner.WATERMARK_KEY) == int((BASE + 3) * 1000)


def candidate_for(pairs):
    return [{
        'name': '报销路径', 'text': '报销审批走财务系统，先在 OA 提申请，再把发票交到财务窗口。',
        'kind': 'pointer', 'expose': 'know', 'confidence': 0.8,
        'evidence_event_ids': [pairs[0]['event_id']], 'reason': '可复用流程',
    }]


def test_summary_has_exact_safe_shape_and_failure_preserves_progress(
        home, store, monkeypatch):
    add_event(store, 'om_summary', question=QUESTIONS[0],
              created_at=BASE + 1, acked_at=BASE + 1.5)
    monkeypatch.setattr(knowledge_miner, 'call_llm',
                        lambda home, pairs, timeout=None: candidate_for(pairs))
    first, candidates = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, max_questions=10)
    assert first['state'] == 'ok' and first['candidates'] == 1

    summary = store.meta(knowledge_miner.SUMMARY_KEY)
    assert set(summary) == {'at_ms', 'state', 'scanned', 'eligible_pairs',
                            'candidates', 'skipped'}
    assert summary['at_ms'] == NOW_MS and summary['state'] == 'ok'
    assert summary['scanned'] == 1 and summary['eligible_pairs'] == 1
    assert summary['candidates'] == 1
    assert isinstance(summary['skipped'], dict)
    assert all(isinstance(value, int) and not isinstance(value, bool)
               for value in summary['skipped'].values())
    dumped = json.dumps(summary, ensure_ascii=False)
    assert 'om_summary' not in dumped and str(home) not in dumped
    assert '模型' not in dumped and 'error' not in summary

    watermark_before = store.meta(knowledge_miner.WATERMARK_KEY)
    cursor_before = store.meta(knowledge_miner.CURSOR_KEY)

    add_event(store, 'om_broken', question=QUESTIONS[1],
              created_at=BASE + 2, acked_at=BASE + 2.5)
    monkeypatch.setattr(
        knowledge_miner, 'call_llm',
        lambda home, pairs, timeout=None: (_ for _ in ()).throw(
            ValueError('模型不可用 /tmp/secret.json event 999')))
    failed, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS + 1000, max_questions=10)
    assert failed['state'] == 'error'
    assert store.meta(knowledge_miner.WATERMARK_KEY) == watermark_before
    assert store.meta(knowledge_miner.CURSOR_KEY) == cursor_before

    summary = store.meta(knowledge_miner.SUMMARY_KEY)
    assert set(summary) == {'at_ms', 'state', 'scanned', 'eligible_pairs',
                            'candidates', 'skipped'}
    assert summary['state'] == 'error' and summary['scanned'] == 1
    dumped = json.dumps(summary, ensure_ascii=False)
    assert '模型不可用' not in dumped and '/tmp/secret.json' not in dumped
    assert 'om_broken' not in dumped

    # 失败没有把事件吃掉：恢复后下一轮仍能处理它。
    monkeypatch.setattr(knowledge_miner, 'call_llm', lambda home, pairs, timeout=None: [])
    retried, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS + 2000, max_questions=10)
    assert retried['state'] == 'ok' and retried['scanned'] == 1


def test_unexpected_failure_writes_safe_summary_and_preserves_progress(
        home, store, monkeypatch):
    store.set_meta(knowledge_miner.WATERMARK_KEY, 4242)
    store.set_meta(knowledge_miner.CURSOR_KEY, [BASE - 10.0, 77])
    summary = {'sentinel': True}
    store.set_meta(knowledge_miner.SUMMARY_KEY, summary)

    def boom(*args, **kwargs):
        raise RuntimeError('boom /tmp/secret.json 999')

    monkeypatch.setattr(knowledge_miner, 'mine', boom)
    stats, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, max_questions=10)
    assert stats['state'] == 'error'
    assert store.meta(knowledge_miner.WATERMARK_KEY) == 4242
    assert store.meta(knowledge_miner.CURSOR_KEY) == [BASE - 10.0, 77]
    summary = store.meta(knowledge_miner.SUMMARY_KEY)
    assert set(summary) == {'at_ms', 'state', 'scanned', 'eligible_pairs',
                            'candidates', 'skipped'}
    assert summary['state'] == 'error' and summary['at_ms'] == NOW_MS
    assert 'boom' not in json.dumps(summary) and '/tmp/secret.json' not in json.dumps(summary)
    assert store.meta(knowledge_miner.LAST_RUN_KEY) == NOW_MS


def test_dry_run_and_unauthorized_leave_progress_and_summary_untouched(
        home, store, monkeypatch, company):
    add_event(store, 'om_dry', question=QUESTIONS[0],
              created_at=BASE + 1, acked_at=BASE + 1.5)
    store.set_meta(knowledge_miner.WATERMARK_KEY, 4242)
    store.set_meta(knowledge_miner.CURSOR_KEY, [BASE - 10.0, 77])
    sentinel = {'sentinel': True}
    store.set_meta(knowledge_miner.SUMMARY_KEY, sentinel)

    company.allowed = False
    denied, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, max_questions=10)
    assert denied['state'] == 'unauthorized'
    assert store.meta(knowledge_miner.SUMMARY_KEY) == sentinel
    assert store.meta(knowledge_miner.WATERMARK_KEY) == 4242
    assert store.meta(knowledge_miner.CURSOR_KEY) == [BASE - 10.0, 77]
    assert store.meta(knowledge_miner.LAST_RUN_KEY) is None

    company.allowed = True
    seen = []
    record_pairs(monkeypatch, seen)
    dry, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, dry_run=True, max_questions=10)
    assert dry['state'] == 'dry_run'
    assert dry['scanned'] == 1, 'dry-run 也要按游标只算新事件'
    assert store.meta(knowledge_miner.SUMMARY_KEY) == sentinel
    assert store.meta(knowledge_miner.WATERMARK_KEY) == 4242
    assert store.meta(knowledge_miner.CURSOR_KEY) == [BASE - 10.0, 77]
    assert store.meta(knowledge_miner.LAST_RUN_KEY) is None


def test_migration_with_no_new_events_still_catches_later_ack(home, store, monkeypatch):
    """迁移首轮没有新事件时也要钉住 ack 边界，否则此后 ack 的旧事件永远被旧水位挡住。"""
    old_id = add_event(store, 'om_migrated', question=QUESTIONS[0],
                       created_at=BASE - 1000 + 0.25, acked_at=BASE - 900)
    store.set_meta(knowledge_miner.WATERMARK_KEY,
                   int((BASE - 1000 + 0.25) * 1000))
    seen = []
    record_pairs(monkeypatch, seen)

    first, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, max_questions=10)
    assert first['state'] == 'ok' and first['scanned'] == 0
    assert seen == []
    boundary = store.meta(knowledge_miner.CURSOR_KEY)
    assert boundary is not None, '应把游标钉在库内最新 ack 上'

    second, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS + 1000, max_questions=10)
    assert second['scanned'] == 0 and seen == []

    late_id = add_event(store, 'om_late_after_migration', question=QUESTIONS[2],
                        created_at=BASE - 2000.5, acked_at=BASE + 5)
    third, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS + 10000, max_questions=10)
    assert third['state'] == 'ok' and third['scanned'] == 1
    assert seen == [[late_id]]
    assert old_id not in seen[0]


def test_migration_without_ack_history_uses_run_time_boundary(home, store, monkeypatch):
    """迁移时还没有任何 ack：分界取运行时间，之后 ack 的旧 created_at 事件仍能进来。"""
    event_id = add_event(store, 'om_unacked', question=QUESTIONS[0],
                         created_at=BASE - 1000, acked_at=None)
    store.set_meta(knowledge_miner.WATERMARK_KEY, int((BASE - 1000) * 1000))
    seen = []
    record_pairs(monkeypatch, seen)

    first, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS, max_questions=10)
    assert first['state'] == 'ok' and first['scanned'] == 0
    assert store.meta(knowledge_miner.CURSOR_KEY) == [BASE, 0]

    with store._transaction() as db:
        db.execute('UPDATE events SET acked_at=? WHERE id=?', (BASE + 5, event_id))
    second, _ = knowledge_miner.mine_incremental(
        home, store=store, now_ms=NOW_MS + 10000, max_questions=10)
    assert second['state'] == 'ok' and second['scanned'] == 1
    assert seen == [[event_id]]


def test_mine_reads_event_table_once(home, store, monkeypatch):
    add_event(store, 'om_once', question=QUESTIONS[0],
              created_at=BASE + 1, acked_at=BASE + 1.5)
    original = knowledge_miner.load_events
    calls = []

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(knowledge_miner, 'load_events', counting)
    stats, _ = knowledge_miner.mine(
        home / 'state.sqlite3', home, dry_run=True, now=NOW_MS / 1000.0)
    assert stats['state'] == 'dry_run' and stats['scanned'] == 1
    assert calls == [1], '事件表只允许读一次'


def test_invalid_model_answer_does_not_advance(home, store, monkeypatch):
    add_event(store, 'demo', question=QUESTIONS[0], created_at=BASE, acked_at=BASE)
    monkeypatch.setattr(knowledge_miner, 'complete', lambda *args, **kwargs: 'busy')
    stats, _ = knowledge_miner.mine_incremental(home, store=store, now_ms=NOW_MS)
    assert stats['state'] == 'error' and store.meta('miner_ack_cursor') is None
    monkeypatch.setattr(knowledge_miner, 'complete', lambda *args, **kwargs: '[]')
    stats, _ = knowledge_miner.mine_incremental(home, store=store, now_ms=NOW_MS+1, force=True)
    assert stats['state'] == 'ok' and store.meta('miner_ack_cursor')
