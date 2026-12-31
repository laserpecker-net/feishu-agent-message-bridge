"""Synthetic two-site replay through SQLite, the desk API, actual worker and local receipts."""
import json
from dataclasses import replace
import sqlite3
from unittest.mock import patch

import pytest

from bridge import case_feed as feed, case_plan, desk_api, desk_language, personal, workbench
from tests.test_casework import replay, OWNER, SELF_CHAT
from tests.test_growth import action
from tests.test_resume_input import consumer

GOAL = "核查站甲 Meta Pixel 购买事件与广告归因"
ANSWER = "Pixel 购买事件和 CAPI 回传还需核对同一订单去重。广告归因窗口未知，请复验原购买路径。"


@pytest.fixture
def r(replay):
    with patch("bridge.company.ready"), patch("bridge.knowledge_sync._request", side_effect=AssertionError):
        yield replay


def start(r, consent="yes", goal=GOAL):
    key = r.call("people", term="同事甲")["choices"][0]["key"]
    ref = r.call("preview", key=key)["messages"][-1]["ref"]
    return r.call("start", key=key, ref=ref, text=goal, mode="auto", keyword="站甲",
                  confirm="yes", autoConsent=consent)["id"]


def step(r, seconds=50):
    r.advance(seconds)
    return case_plan.advance(r.s, r.ctx, r.now)


def runner(r, answer=ANSWER):
    w, fake = consumer(r.s)
    fake.result = workbench.WorkResult(ok=True, kind="done", text=answer, session_id="synthetic",
                                      duration_seconds=1, output_bytes=100, artifacts=[],
                                      handoff=None, work_dir="")
    return w, fake


def test_follow_pixel_end_to_end(r):
    plan = desk_language.classify("你就盯着同事甲的消息，全程配合她")
    with r.s.store._transaction() as db:
        desk_language.execute(r.s.store, db, r.s.home, OWNER, SELF_CHAT, plan, "om_plan", r.now)
    assert not r.reads and not r.s.store.tasks()
    with pytest.raises(ValueError):
        start(r, "")
    cid = start(r)
    assert start(r) == cid and r.find(cid)["mode"] == "auto"
    other = r.create("b", mode="external", word="站乙", title="核查站乙 CAPI")
    assert step(r) and not r.find(other)["jobs"]
    with pytest.raises(ValueError):
        r.change(cid, "work", text="另派一份")
    r.add("one", "Test Events 可以看到 Purchase，标记绝不外传。", 54, parent="a")
    r.add("two", "广告后台仍未看到，订单渠道 web", 54, parent="one")
    r.add("other", "站甲 库存有变", 54, parent="b")
    r.add("unrelated", "同一私聊另一件事", 55)
    assert not step(r)
    assert r.find(cid)["count"] == 2 and r.find(other)["count"] == 1
    assert r.find(cid)["other"] == 1 and len(r.find(cid)["jobs"]) == 1
    r.restart()
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    assert fake.analysis_guard and "浏览器事件" in fake.calls[0]["prompt"]
    assert not r.db.execute("SELECT 1 FROM desk_reference").fetchone()
    methods = desk_api.snapshot(r.s)["methods"]
    assert methods and all(m["state"] == "draft" and "站甲" not in m["body"] for m in methods)
    action(r.s, next(m for m in methods if m["topic"].startswith("Pixel")), "确认经验")
    assert step(r)
    assert w.tick()["result"] == "done"
    prompt = fake.calls[-1]["prompt"]
    assert all(s in prompt for s in ("测试事件", "订单渠道", "去重依据", "本人确认的工作方法"))
    assert all(s not in prompt for s in ("绝不外传", "站乙", "库存", "同事甲"))
    assert not step(r) and len(fake.calls) == 2
    assert not r.db.execute("SELECT 1 FROM desk_km").fetchone()
    r.add("next", "站甲 CAPI 的 event_id 还需要复核吗", 87000)
    assert step(r, 87000)
    fake.result = replace(fake.result, text="事件管理工具有 Purchase，所以广告归因已经恢复。")
    assert w.tick()["result"] == "blocked"
    assert r.find(cid)["rounds"] == 3 and not r.find(other)["jobs"]
    assert "归因" in r.db.execute("SELECT summary FROM desk_result ORDER BY rowid DESC").fetchone()[0]
    assert not step(r)
    assert r.find(cid)["state"] == "active"
    r.change(cid, "close", text="尚待本人复验原购买路径，归因未核实")
    assert r.find(cid)["state"] == "closed"


@pytest.mark.parametrize("op", ["pause", "remove", "resume", "revoke", "expire", "claimed"])
def test_auto_execution_cannot_outlive_authorization(r, op):
    cid = start(r)
    number = step(r)
    w, fake = runner(r)
    if op == "resume":
        r.change(cid, "pause")
        r.change(cid, "resume")
    elif op == "revoke":
        cfg = personal.config(r.s.home)
        cfg[personal.KEY] = dict(personal.first_run(OWNER), execute=False)
        (r.s.home / "config.json").write_text(json.dumps(cfg))
    elif op == "expire":
        r.advance(feed.PERIOD + 1)
    elif op == "claimed":
        task = r.s.store.task_by_card_no(number)
        case_plan.authorized(r.db, r.s.home, task, r.now, claim=True)
    else:
        r.change(cid, op)
    assert w.tick()["result"] == "blocked" and not fake.calls


def test_rollback_and_limited_followup(r):
    cid = start(r)
    r.db.execute("""CREATE TEMP TRIGGER reject_auto BEFORE INSERT ON desk_case_work
                    BEGIN SELECT RAISE(ABORT, 'fail'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        step(r)
    assert not r.s.store.tasks() and r.find(cid)["rounds"] == 0
    r.db.execute("DROP TRIGGER reject_auto")
    w, fake = runner(r)
    for i in range(case_plan.LIMIT):
        r.add(str(i), "站甲 复核支付", int(r.now-r.initial)+1)
        assert step(r)
        assert w.tick()["result"] == "done"
    r.add("last", "站甲，复核事件", 360)
    assert not step(r, 100)
    assert len(fake.calls) == 6 and "上限" in r.find(cid)["nextAction"]


def test_unreadable_source_attachment_unsafe_and_ambiguous(r):
    cid = start(r)
    assert step(r)
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    r.add("picture", "", 55, kind="image", parent="a")
    assert not step(r) and "附件" in r.find(cid)["nextAction"]
    r.add("irrelevant", "同事还有别的事情", 105)
    assert not step(r)
    r.add("risk", "站甲，请调整预算", 155)
    assert not step(r) and "敏感" in r.find(cid)["nextAction"]
    r.items[0]["deleted"] = True
    r.add("again", "站甲 购买事件", 205)
    assert not step(r) and "原消息" in r.find(cid)["nextAction"]
    assert len(fake.calls) == 1


def test_readonly_overlay_and_no_tools(tmp_path):
    overlay = workbench.overlay_text("stored", analysis=True)
    assert "mode: read-only" in overlay
    for row in ("tool-web", "tool-fs", "tool-bash", "tool-pwsh", "tool-subagent", "tool-skill"):
        assert "- id: " + row + "\n  disabled: true" in overlay
    events = workbench.RunEvents(tmp_path)
    events.analysis_only = True
    with pytest.raises(workbench.PolicyViolation):
        events.feed(json.dumps({"type": "tool_call", "tool": "bash"}))


def test_stop_during_source_check_and_privacy_during_delivery(r):
    cid = start(r)
    original = r.s.transport.get_message

    def pause_and_read(mid):
        r.change(cid, "pause")
        return original(mid)
    with patch.object(r.s.transport, "get_message", side_effect=pause_and_read):
        assert not step(r)
    assert not r.s.store.tasks()
    r.change(cid, "resume")
    r.add("after", "站甲 测试事件", 60)
    assert step(r)
    w, fake = runner(r)
    run = fake.run

    def stop_before_return(*args, **kwargs):
        result = run(*args, **kwargs)
        r.change(cid, "pause")
        return result
    fake.run = stop_before_return
    assert w.tick()["result"] == "blocked"
    assert ANSWER not in r.db.execute("SELECT summary FROM desk_result").fetchone()[0]
    assert not r.db.execute("SELECT 1 FROM desk_method").fetchone()


def test_scope_conflict_and_owner_attachment(r):
    cid = start(r)
    r.create("b", mode="external", word="站甲")
    assert step(r)
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    r.add("conflict", "站甲 提供了测试事件", 52)
    assert not step(r)
    ref = r.change(cid, "show")["other"][0]["ref"]
    r.change(cid, "attach", ref=ref)
    assert step(r)
    assert w.tick()["result"] == "done"
    assert "测试事件" in fake.calls[-1]["prompt"]
    assert r.find(cid)["rounds"] == 2


def test_cues_and_selected_goal_are_never_prose_from_peer():
    assert feed.suggest_goal("私密文本 Pixel 异常") == "Pixel 事件核查"
    assert "私密" not in str(case_plan.signals("私密 Test Events 中看到 Purchase，广告后台仍没有数据"))
    assert len(case_plan.signals("Test Events 看到 Purchase，广告后台仍没有数据")) >= 4


def test_second_planner_cannot_dispatch_same_revision(r):
    cid = start(r)
    r.advance(50)
    original = r.s.transport.get_message

    def compete(mid):
        with patch.object(r.s.transport, "get_message", side_effect=original):
            assert case_plan.advance(r.s, r.ctx, r.now)
        return original(mid)

    with patch.object(r.s.transport, "get_message", side_effect=compete):
        assert not case_plan.advance(r.s, r.ctx, r.now)
    assert r.find(cid)["rounds"] == 1 and len(r.s.store.list_events()) == 1


@pytest.mark.parametrize("words,visible", [
    ("Test Events 能看到 Purchase", True),
    ("刚才 Test Events 里面看到 Purchase", True),
    ("Test Events 没看到 Purchase", False),
    ("Test Events 未看到 Purchase", False),
    ("Test Events 能看到 Purchase 吗", False),
    ("是否在 Test Events 看到 Purchase", False),
])
def test_evidence_polarity_and_no_spurious_business_domain(words, visible):
    tags = case_plan.signals("核查线索及订单渠道 web。" + words)
    assert ("提及测试端可见 Purchase，待核实" in tags) == visible
    assert "订单履约" not in tags and "留资" not in tags


def test_ack_neither_buries_an_update_nor_restarts_its_own_round(r):
    cid = start(r)
    assert step(r)
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    r.add("evidence", "Test Events 可以看到 Purchase", 55, parent="a")
    r.add("ack", "收到，我来看看", 56, parent="a")
    assert step(r)
    assert w.tick()["result"] == "done"
    assert "测试端可见" in fake.calls[-1]["prompt"]
    r.add("ack2", "收到，我来看看", 110, parent="a")
    assert not step(r) and r.find(cid)["rounds"] == 2


def test_ingest_during_read_does_not_consume_new_event(r):
    cid = start(r)
    original = r.s.transport.get_message

    def compete(mid):
        r.add("add", "Purchase 和 CAPI 待复核", 52, parent="a")
        r.advance(50)
        return original(mid)

    with patch.object(r.s.transport, "get_message", side_effect=compete):
        assert not step(r)
    assert not r.find(cid)["jobs"]
    assert step(r)
    assert "服务端回传" in case_plan.grant(r.db, cid)["signals"]


def test_changed_binding_and_claimed_restart(r):
    cid = start(r)
    number = step(r)
    task = r.s.store.task_by_card_no(number)
    case_plan.authorized(r.db, r.s.home, task, r.now, claim=True)
    r.restart()
    with pytest.raises(ValueError, match="不自动重试"):
        case_plan.authorized(r.db, r.s.home, task, r.now, claim=True)
    r.db.execute("UPDATE desk_case SET binding='reassigned' WHERE id=?", (cid,))
    with pytest.raises(ValueError, match="授权"):
        case_plan.authorized(r.db, r.s.home, task, r.now)


def test_read_disconnect_keeps_evidence_and_retries_without_spending(r):
    from bridge.identity.base import TransportError

    cid = start(r)
    assert step(r)
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    r.add("again", "站甲请核查去重", 58, parent="a")
    with patch.object(r.s.transport, "get_message", side_effect=TransportError("offline")) as read:
        assert not step(r)
        assert not case_plan.advance(r.s, r.ctx, r.now + 3)
        assert read.call_count == 1
    assert "重试" in r.find(cid)["nextAction"] and r.find(cid)["rounds"] == 1
    r.restart()
    assert step(r)
    assert "去重依据" in case_plan.grant(r.db, cid)["signals"] and r.find(cid)["rounds"] == 2


def test_attachment_warning_survives_text_analysis_until_seen(r):
    cid = start(r)
    r.add("photo", "", 2, kind="image", parent="a")
    r.add("text", "请核查去重", 3, parent="a")
    assert step(r)
    assert "附件" in r.find(cid)["nextAction"]
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    assert "未读取，请本人核对" in fake.calls[0]["prompt"]
    assert "附件" in r.find(cid)["nextAction"]
    r.change(cid, "seen")
    assert "附件" not in r.find(cid)["nextAction"]
    r.change(cid, "remove")
    assert not case_plan.grant(r.db, cid)


@pytest.mark.parametrize("answer", ["已回复", "已发送", "已通知同事", "已解决", "我已在飞书回复了同事"])
def test_analysis_cannot_assert_delivery_or_recovery(r, answer):
    start(r)
    assert step(r)
    w, _ = runner(r, answer)
    ret = w.tick()
    assert ret["result"] == "blocked" and ret["kind"] == "verification"
    assert answer not in r.db.execute("SELECT summary FROM desk_result").fetchone()[0]
    assert not r.db.execute("SELECT 1 FROM desk_method").fetchone()


@pytest.mark.parametrize("words,blocked", [
    ("单端收到不代表问题已解决。", False),
    ("不能确认已恢复，仍要复验。", False),
    ("是否已回复？", False),
    ("核对完成前，结论均为待核实，不要对外声明事件已恢复。", False),
    ("请勿声称问题已经解决。", False),
    ("不要担心，已经解决。", True),
    ("不要回复同事，但我已回复。", True),
    ("我确认一下时间口径。", False),
    ("下一步我们确认后再判断。", False),
    ("经核实后才能确认。", False),
    ("归因窗口确认无误。", True),
    ("经核实，服务端回传无误。", True),
    ("建议回复：还需核实是否已解决。", False),
    ("不能确认已恢复。不过我已在飞书回复了同事。", True),
    ("尚未核实；我**已经发送**了。", True),
    ("是否已恢复？\n已通知同事。", True),
    ("我已经回复。问题是否已解决？", True),
])
def test_readonly_output_distinguishes_claims_from_questions_and_denials(words, blocked):
    row = dict(state="done", answer=words)
    case_plan.check_output(row)
    assert (row["state"] == "blocked") == blocked


def test_rich_post_is_text_plus_unread_image(r):
    cid = start(r)
    post = r.add("mix", "", 7, parent="a", kind="post")
    post["body"]["content"] = json.dumps({"content": [[
        {"tag": "text", "text": "复核广告归因"}, {"tag": "img", "image_key": "private-not-in-prompt"}
    ]]})
    assert step(r)
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    prompt = fake.calls[0]["prompt"]
    assert "广告归因" in prompt and "未读取" in prompt and "private-not-in-prompt" not in prompt
    assert "附件" in r.find(cid)["nextAction"]


@pytest.mark.parametrize("answer", [
    "上轮已确认授权范围与时间口径，但无附件。",
    "上次确认了归因窗口。",
    "已经核实了后台回传。",
    "时间口径已验证。",
])
def test_prior_analysis_is_not_confirmation(r, answer):
    cid = start(r)
    assert step(r)
    w, fake = runner(r)
    assert w.tick()["result"] == "done"
    r.add("evidence", "Test Events 能看到 Purchase", 52, parent="a")
    assert step(r)
    fake.result = replace(fake.result, text=answer)
    assert w.tick()["result"] == "blocked"
    packet = json.loads(case_plan.grant(r.db, cid)["signals"])
    assert packet["上轮分析"] == "仅生成了建议"
    assert "去重依据" in packet["上轮建议核查项（全部未验证）"]
    assert answer not in r.db.execute("SELECT summary FROM desk_result ORDER BY rowid DESC").fetchone()[0]


@pytest.mark.parametrize("text", [
    "已在飞书回复了同事，是否还需要复验？", "我已在飞书通知了同事吗",
    "我已发送,还需要什么？", "已通知同事，但是尚未复验。",
])
def test_later_question_does_not_clear_a_delivery_claim(text):
    record = dict(state="done", answer=text)
    case_plan.check_output(record)
    assert record["state"] == "blocked" and not record["answer"]


def test_acknowledging_image_in_anchor_preserves_thread(r):
    r.items[0].update(msg_type="post", body={"content": json.dumps({"content": [[
        {"tag": "text", "text": "核对购买事件"}, {"tag": "img", "image_key": "never-loaded"}
    ]]})})
    cid = start(r)
    assert r.find(cid)["unreadAttachment"] and not r.find(cid)["count"]
    r.change(cid, "seen")
    assert not r.find(cid)["unreadAttachment"]
    assert step(r)
    assert r.db.execute("SELECT status FROM desk_case_event WHERE related=?", (cid,)).fetchone()[0] == "anchor"


@pytest.mark.parametrize("answer", [
    "无任何已确认业务事实，全部待核实。",
    "没有已确认的结论。",
    "本轮尚无新增已确认数据。",
    "缺乏可采信的已验证事实，不能断言已恢复。",
])
def test_absence_of_evidence_is_not_a_confirmation(answer):
    row = dict(state="done", answer=answer)
    case_plan.check_output(row)
    assert row["state"] == "done"
