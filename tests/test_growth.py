"""No live traffic. The fixture uses only event order, types and synthetic wording."""

import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bridge import (
    desk_api,
    desk_flow,
    dsh_lessons,
    experience,
    knowledge_mining,
    knowledge_sync,
    learning,
)
from tests.test_casework import replay
from tests.test_onboarding import post, change
from tests.test_knowledge_mining import candidate, make_home, console
from tests.company_double import FakeCompany, installed


@pytest.fixture
def company():
    with installed(FakeCompany()) as fake:
        yield fake


SID = "session-aaaaaaaa-0000-4000-8000-000000000000"


def transcript():
    # Four screenshots, two store branches and the next-day follow-up are in Replay.
    turns = [
        "Pixel 购买事件异常，先核对站点。",
        "等待权限",
        "Pixel 与 CAPI 分查",
        "广告归因暂缺",
        "服务端订单事件",
        "CAPI 事件出现",
        "归因窗口复查",
        "CAPI 订单验证",
        "web 渠道",
        "订单来源 web",
        "核对 CAPI",
        "Pixel、CAPI 和去重，广告归因尚不确定。",
        "去重待核实",
        "ROAS 缺值",
        "广告归因与去重",
        "Pixel 事件隔夜复验",
        "仍需复验 CAPI 事件与去重",
    ]
    rows = [dict(type="session", version=4, id=SID)]
    for i, body in enumerate(turns + ["新客引流广告复盘", "退款币种对账"]):
        rows.append(dict(type="turn/start", data=dict(turn=i)))
        for sentence in ("结账故障", body):
            blocks = [
                dict(type="reasoning", text="投放计划新客引流"),
                dict(type="text", text=sentence + " 私密标志 不可转述 87654321"),
            ]
            rows.append(
                dict(
                    type="assistant/message",
                    data=dict(turn=i, message=dict(role="assistant", content=blocks)),
                )
            )
        rows.append(dict(type="tool/result", data=dict(text="退款对账")))
        if i != 18:
            rows.append(
                dict(
                    type="turn/end",
                    data=dict(
                        turn=i, reason=dict(kind="completed" if i != 17 else "error")
                    ),
                )
            )
    return b"".join(json.dumps(r).encode() + b"\n" for r in rows)


def action(s, item, op, text=""):
    return post(s, op, key=item["key"], version=item["version"], text=text)


def connect(s):
    config = json.loads((s.home / "config.json").read_text())
    config["knowledge"] = dict(
        label="demo",
        console=dict(enabled=True, host="127.0.0.1"),
        mining=dict(enabled=True),
    )
    (s.home / "config.json").write_text(json.dumps(config))


def test_pixel_round_trip(replay, tmp_path, monkeypatch):
    r = replay
    connect(r.s)
    a = r.create(mode="external", title="复查 Pixel 购买事件")
    r.add("later", "站甲有事件，广告归因仍为空", 6, parent="a")
    r.advance(60)
    assert r.find(a)["count"] == 1
    r.restart()
    r.add("again", "请再核对去重", 16 * 3600, parent="later")
    r.advance(17 * 3600)
    s = r.s
    connect(s)
    root = tmp_path / ".dsh" / "sessions" / "example" / SID
    root.mkdir(parents=True)
    data = root / "session.v4.jsonl.zstd"
    data.write_bytes(transcript())
    # Cleartext stream stands in for the codec on Python versions before 3.14.
    codec = SimpleNamespace(
        open=lambda buf, mode: io.BytesIO(buf.read()), ZstdError=EOFError
    )
    monkeypatch.setitem(sys.modules, "compression", SimpleNamespace(zstd=codec))
    auth = dict(op="dsh", session=SID, confirm="本人确认")
    with patch.object(Path, "home", return_value=tmp_path):
        with pytest.raises(ValueError):
            learning.handle(s, dict(auth, confirm="no"))
        assert "新增 2" in learning.handle(s, auth)["message"]
        assert "新增 0" in learning.handle(s, auth)["message"]
        with pytest.raises(ValueError):
            learning.handle(s, dict(auth, session="../" + SID))
        data.unlink()
        data.symlink_to(tmp_path / "private")
        with pytest.raises(ValueError):
            learning.handle(s, auth)
    r.change(a, "close", text="事件分端核实，广告归因未验证")
    snap = desk_api.snapshot(s)
    assert snap["growth"]["drafts"] == 2 and snap["growth"]["active"] == 0
    assert "私密标志" not in str(snap) and SID not in str(snap)
    m = next(t for t in snap["methods"] if t["topic"] == "Pixel 事件核查")
    assert "原购买路径" in m["body"] and "核对 17 轮" in m["origin"]
    assert not r.db.execute("SELECT 1 FROM desk_km").fetchone()

    def refer(msg="请帮我复验 CAPI 购买事件"):
        return experience._reference(
            r.db, r.ctx[2], experience.normalize(msg), "执行", "trial", r.now
        )

    assert not refer()
    action(s, m, "confirmKM")
    assert m["body"] in refer()
    assert not refer("别参考过去的经验，复验 Pixel 事件") and not refer("查机票")
    assert not experience._reference(r.db, "other", "pixel 事件", "问答", "x", r.now)
    with patch.object(knowledge_sync, "_request") as report:
        report.return_value = {
            "ok": True,
            "body": {"accepted": [dict(client_ref="foreign")]},
        }
        desk_flow.sync_one(s, r.now)
        assert r.db.execute("SELECT state FROM desk_km").fetchone()[0] == "retry"
        item = report.call_args.args[-1]["items"][0]
        assert item["state"] == "pending" and item["expose"] == "know"
        assert not any(x in str(item) for x in ("私密标志", "87654321", "站甲", SID))
        report.return_value = {
            "ok": True,
            "body": {
                "accepted": [dict(client_ref=item["client_ref"], id="server-example")]
            },
        }
        desk_flow.sync_one(s, r.now + 61)
        assert report.call_args.args[-1]["items"][0]["client_ref"] == item["client_ref"]

    def current():
        return next(t for t in desk_api.snapshot(s)["methods"] if t["key"] == m["key"])

    assert current()["km"] == "submitted" and current()["refs"] == 1
    action(s, current(), "经验反馈", "无用 需要核对时区")
    assert not refer() and desk_api.snapshot(s)["growth"]["revisit"] == 1
    action(s, current(), "纠正经验", "先核对时区，再按两端逐笔核实。")
    assert not refer()
    newer = desk_api.snapshot(s)["methods"][0]
    assert newer["previous"] and newer["state"] == "draft"
    action(s, newer, "确认经验")
    assert "先核对时区" in refer()
    assert not r.db.execute("SELECT 1 FROM desk_km WHERE state!='submitted'").fetchone()
    with pytest.raises(ValueError):
        action(s, m, "confirmKM")


def test_no_cross_owner_or_ambient_dsh_access(replay):
    s = replay.s
    with patch.object(dsh_lessons, "read") as read:
        desk_api.snapshot(s)
        with patch.object(s, "held", return_value=True), pytest.raises(ValueError):
            learning.handle(s, dict(op="dsh", confirm="本人确认", session=SID))
        change(s, "receive", "off")
        with pytest.raises(ValueError):
            learning.handle(s, dict(op="dsh", confirm="本人确认", session=SID))
        read.assert_not_called()


def test_closed_case_learning_and_queue_cancellation(replay):
    r = replay
    a = r.create(mode="watch", title="核对直接购买入口结账故障")
    r.change(a, "close", text="购物车临时可用，原路径还未复验。")
    connect(r.s)

    def current():
        return desk_api.snapshot(r.s)["methods"][0]

    draft = current()
    assert draft["origin"] == "协助办结" and "复验原路径" in draft["body"]
    change(r.s, "submit", "off")
    with pytest.raises(ValueError):
        action(r.s, current(), "confirmKM")
    assert current()["state"] == "draft"
    change(r.s, "submit", "on")
    action(r.s, current(), "confirmKM")
    action(r.s, current(), "经验反馈", "无用 不适用")
    assert current()["km"] == "cancelled"
    with patch.object(knowledge_sync, "_request") as report:
        desk_flow.sync_one(r.s, r.now)
        report.assert_not_called()
    with pytest.raises(ValueError):
        action(r.s, current(), "km")
    action(r.s, current(), "经验反馈", "有用")
    assert not current()["revisit"] and current()["km"] == "cancelled"


def test_inspection_no_model_no_write_and_unauthorized(replay, company):
    s = replay.s
    connect(s)
    with patch("bridge.knowledge_miner.call_llm") as llm:
        before = s.store.connection.total_changes
        assert learning.handle(s, dict(op="inspect"))["eligible"] == 0
        assert s.store.connection.total_changes == before
        llm.assert_not_called()
        with pytest.raises(ValueError):
            learning.handle(s, dict(op="mine"))
        company.allowed = False
        with pytest.raises(ValueError):
            learning.handle(s, dict(op="inspect"))


def test_mining_no_foreign_or_rejected_receipt_counts_as_success(
    tmp_path, console, company, monkeypatch
):
    home = make_home(tmp_path, console)
    knowledge_mining.enqueue(home, [candidate()])
    ref = knowledge_mining.read_outbox(home)[0]["client_ref"]
    with patch.object(knowledge_sync, "_request") as post:
        post.return_value = dict(
            ok=True, body={"accepted": [{"client_ref": "unknown"}]}
        )
        result = knowledge_mining.flush(home)
        assert not result["ok"] and result["remaining"] == 1 and post.call_count == 1
        post.return_value = dict(
            ok=True, body={"rejected": [{"client_ref": ref, "retryable": False}]}
        )
        result = knowledge_mining.flush(home, force=True)
        assert (
            result["sent"] == 0 and result["rejected"] == 1 and not result["remaining"]
        )


def test_scope_late_ack_and_durable_upload(tmp_path, company, console, monkeypatch):
    from bridge import knowledge_miner as miner, teach
    from bridge.store import Store
    from tests.test_mining_progress import (
        add_event,
        candidate_for,
        QUESTIONS,
        BASE,
        CHAT,
    )

    home = make_home(tmp_path, console)
    store = Store(home / "state.sqlite3")
    try:
        teach.write_config(home, teach.default_channel("oc_unrelated", 1))
        add_event(
            store,
            "om_foreign",
            question=QUESTIONS[0],
            sender="ou_test",
            created_at=BASE - 10,
            acked_at=BASE - 5,
        )
        assert (
            miner.mine(home / "state.sqlite3", home, days=14, now=BASE, dry_run=True)[
                0
            ]["skipped"]["outside_scope"]
            == 1
        )
        teach.write_config(home, teach.default_channel(CHAT, 1))
        monkeypatch.setattr(miner, "call_llm", lambda h, ps: candidate_for(ps))
        with patch.object(
            knowledge_mining, "write_outbox", side_effect=OSError("full")
        ):
            knowledge_mining.tick(home, now=BASE, force=True, background=False)
        assert (
            store.meta("miner_ack_cursor") is None
            and store.meta("miner_summary")["state"] == "error"
        )
        with patch.object(
            knowledge_sync, "_request", return_value={"ok": False, "error": "timeout"}
        ):
            knowledge_mining.tick(home, now=BASE + 20, force=True, background=False)
        assert store.meta("miner_summary")["state"] == "ok" and store.meta(
            "miner_ack_cursor"
        )
        assert len(knowledge_mining.read_outbox(home)) == 1
        cfg = json.loads((home / "config.json").read_text())
        cfg["target_open_id"] = "ou_different"
        (home / "config.json").write_text(json.dumps(cfg))
        with patch.object(knowledge_sync, "_request") as request:
            assert (
                knowledge_mining.flush(home, force=True)["error"] == "binding_changed"
            )
            request.assert_not_called()
            assert knowledge_mining.status(home)["pending_uploads"] == 0
    finally:
        store.close()


def test_private_work_result_is_a_draft_only(replay):
    r = replay
    a = r.create(title="检查 Pixel 事件与 CAPI 购买回传")
    key = r.change(a, "work", text="复核 Pixel 购买事件")["key"]
    task = r.s.store.task_by_card_no(int(key[1:]))
    record = dict(
        state="done",
        answer="已收到 Pixel 购买事件，去重未知。另有退款对账。",
        attempt=1,
    )
    learning.work_result(r.db, task, record, r.now)
    learning.work_result(r.db, task, record, r.now)
    rows = desk_api.snapshot(r.s)["methods"]
    assert (
        len(rows) == 1
        and rows[0]["state"] == "draft"
        and rows[0]["topic"] == "Pixel 事件核查"
    )
    assert rows[0]["card"] == int(key[1:]) and "退款" not in rows[0]["body"]
    assert not experience.for_work(r.s.store, task, 2, r.now)
    action(r.s, rows[0], "确认经验")
    assert "原购买路径" in experience.for_work(r.s.store, task, 2, r.now)


def test_only_ordered_safe_hints_cross_turns():
    from bridge import knowledge_miner as miner

    _, results = dsh_lessons.extract(io.BytesIO(transcript()), SID)
    hints = dict(results)["Pixel 事件核查"].split("同类案例依次提到")[-1]
    assert hints == "浏览器事件、服务端回传、去重依据、延迟观察、原路径复验。"
    assert "Pixel 事件核查" not in dict(learning.methods("广告归因和购买事件尚未确认"))
    for value in (
        "ou_" + "c" * 32,
        SID,
        "API_Key=example",
        "密钥：示例",
        "Bearer example",
    ):
        assert miner.filter_hits(value)
    assert not knowledge_mining.candidate_report_item(candidate(score=None))
    assert not knowledge_mining.candidate_report_item(
        dict(candidate(), status="rejected")
    )
    assert not knowledge_mining.candidate_report_item(
        dict(candidate(), bucket="blocked")
    )


def test_do_not_overwrite_prior_batches_or_broken_queue(tmp_path, console):
    from bridge import knowledge_miner as miner

    out = tmp_path / "local.jsonl"
    for text, state in [("甲", "accepted"), ("乙", "pending"), ("甲", "pending")]:
        miner._write_candidates(
            out, [dict(text=text, status=state)], mining_day="20261201"
        )
    first, second = [json.loads(row) for row in out.read_text().splitlines()]
    assert first["status"] == "accepted" and second["status"] == "pending"
    assert first["id"] != second["id"]
    home = make_home(tmp_path, console)
    path = knowledge_mining.outbox_path(home)
    path.write_text("{")
    assert knowledge_mining.flush(home)["error"] == "queue_unreadable"
    assert knowledge_mining.status(home)["pending_uploads"] is None
    with pytest.raises(ValueError):
        knowledge_mining.enqueue(home, [candidate()])
    assert path.read_text() == "{"


def test_method_device_change_cancels_before_upload(replay):
    s = replay.s
    connect(s)
    learning.propose(
        replay.db, replay.ctx[2], "work", learning.methods("Pixel 购买事件"), replay.now
    )
    row = desk_api.snapshot(s)["methods"][0]
    action(s, row, "confirmKM")
    cfg = json.loads((s.home / "config.json").read_text())
    cfg["knowledge"]["label"] = "changed"
    (s.home / "config.json").write_text(json.dumps(cfg))
    with patch.object(knowledge_sync, "_request") as report:
        desk_flow.sync_one(s, replay.now)
        report.assert_not_called()
    assert desk_api.snapshot(s)["methods"][0]["km"] == "cancelled"
    both = [dict(client_ref="test")]
    assert knowledge_mining.receipts(dict(accepted=both, rejected=both), {"test"}) == (
        set(),
        set(),
    )


def test_opt_out_on_close_review_and_feedback(replay):
    r = replay
    case = r.create(mode="watch", title="核对直接购买入口结账故障")
    r.change(case, "close", text="仅本次，不要记录")
    assert not desk_api.snapshot(r.s)["methods"]
    for verdict in ("accepted", "changes"):
        desk_flow.suggest(
            r.db,
            r.ctx[2],
            dict(title="检查 Pixel 回传事件", artifacts=[{}]),
            1,
            verdict,
            "这次例外",
            r.now,
        )
    assert not r.db.execute("select 1 from desk_tip").fetchone()
    assert not r.db.execute("select 1 from desk_method").fetchone()
    assert not learning.capture_allowed("核对支付", "别自动保存")
    assert not experience.related("pixel 事件核查", "广告归因窗口怎么设置")


def test_pause_during_model_call_and_again_before_upload(
    tmp_path, company, console, monkeypatch
):
    from bridge import knowledge_miner as miner, teach
    from bridge.store import Store
    from tests.test_mining_progress import (
        add_event,
        candidate_for,
        QUESTIONS,
        BASE,
        CHAT,
    )

    home = make_home(tmp_path, console)
    store = Store(home / "state.sqlite3")
    try:
        teach.write_config(home, teach.default_channel(CHAT, 1))
        add_event(
            store,
            "m",
            question=QUESTIONS[0],
            sender="ou_test",
            created_at=BASE - 2,
            acked_at=BASE - 1,
        )
        paused = False
        service = SimpleNamespace(
            home=home,
            config=json.loads((home / "config.json").read_text()),
            store=store,
            held=lambda: paused,
            stop=SimpleNamespace(is_set=lambda: False),
            authenticated=SimpleNamespace(is_set=lambda: True),
        )

        def pause(home, pairs):
            nonlocal paused
            paused = True
            return candidate_for(pairs)

        monkeypatch.setattr(miner, "call_llm", pause)
        with patch.object(knowledge_sync, "_request") as report:
            knowledge_mining.service_tick(
                service, now=BASE, force=True, background=False
            )
            assert paused and store.meta("miner_ack_cursor") is None
            assert not miner.candidate_files(home) and not knowledge_mining.read_outbox(
                home
            )
            paused = False
            monkeypatch.setattr(
                miner, "call_llm", lambda h, pairs: candidate_for(pairs)
            )
            original = knowledge_mining.flush

            def suspend(*args, **kwargs):
                nonlocal paused
                paused = True
                return original(*args, **kwargs)

            monkeypatch.setattr(knowledge_mining, "flush", suspend)
            knowledge_mining.service_tick(
                service, now=BASE + 1, force=True, background=False
            )
            assert (
                paused
                and store.meta("miner_ack_cursor")
                and len(knowledge_mining.read_outbox(home)) == 1
            )
            report.assert_not_called()
    finally:
        store.close()


def test_partial_km_receipt_preserves_retryable_and_incomplete_items(
    tmp_path, company, console
):
    home = make_home(tmp_path, console)
    knowledge_mining.enqueue(
        home,
        [
            candidate("c-%d" % i, text="用于回查的一条独立结论。%d" % i)
            for i in range(4)
        ],
    )
    sent, later, incomplete, declined = [
        row["client_ref"] for row in knowledge_mining.read_outbox(home)
    ]
    with patch.object(knowledge_sync, "_request") as request:
        request.return_value = dict(
            ok=True,
            body=dict(
                accepted=[
                    dict(client_ref=sent, id="entry"),
                    dict(client_ref=incomplete),
                ],
                rejected=[
                    dict(client_ref=later, retryable=True),
                    dict(client_ref=declined, retryable=False),
                ],
            ),
        )
        first = knowledge_mining.flush(home)
        assert (
            not first["ok"]
            and first["sent"] == first["rejected"] == 1
            and request.call_count == 1
        )
        assert {row["client_ref"] for row in knowledge_mining.read_outbox(home)} == {
            incomplete,
            later,
        }
        request.return_value = dict(
            ok=True,
            body=dict(
                accepted=[
                    dict(client_ref=later, id="entry2"),
                    dict(client_ref=incomplete, id="entry3"),
                ]
            ),
        )
        retry = knowledge_mining.flush(home, force=True)
        assert retry["sent"] == 2 and not knowledge_mining.read_outbox(home)


def test_settings_and_growth_share_bound_queue_status_with_corrupt_data(replay):
    from bridge import personal

    s = replay.s
    connect(s)
    path = knowledge_mining.outbox_path(s.home)
    current = dict(
        client_ref="one",
        _binding=knowledge_mining.binding(knowledge_sync.read_config(s.home)),
    )
    other = dict(client_ref="foreign", _binding="foreign")
    knowledge_mining.write_outbox(s.home, [current, other])
    assert personal.settings(s)["pendingMining"] == 1
    snap = desk_api.snapshot(s)
    assert snap["settings"]["pendingMining"] == snap["growth"]["waiting"] == 1
    assert snap["growth"]["checkDevice"]
    path.write_text("{")
    snap = desk_api.snapshot(s)
    assert (
        snap["settings"]["pendingMining"] is None and snap["growth"]["waiting"] is None
    )
    assert snap["growth"]["uploadError"] and path.read_text() == "{"
    assert learning.capture_allowed("识别记录，分别记录，特别记录")
