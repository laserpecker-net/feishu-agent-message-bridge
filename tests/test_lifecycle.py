"""Private lifecycle acceptance. No real sender, remote credential or user data."""
import pytest

from bridge import desk_language, desk_origin, learning, routing
from tests.test_business_read import begin, execute, r, step
from tests.test_casework import OWNER, SELF_CHAT, replay
from tests.test_resume_input import blocked
from tests.test_workspace_control import act, item, post, seed, service


def test_archive_is_not_completion(service):
    s = service
    records = seed(s)
    db = s.store.connection
    act(s, "T1", "handled")
    old = item(s, "T1")
    assert old["handled"] and old["decision"] == "finish"
    assert act(s, "T1", text="我已线下办完")["proposal"] == "routeFinish"
    records[0]["deleted"] = True
    with pytest.raises(ValueError):
        act(s, "T1", "routeFinish", "核实 Pixel 购买事件")
    assert s.store.task_by_card_no(1)["state"] == "running"
    records[0]["deleted"] = False
    act(s, "T1", "routeFinish", "核实 Pixel 购买事件，私人备注不要传播")
    new = item(s, "T1")
    assert new["label"] == "本人已办结" and not new["handled"] and not new["canReview"]
    with pytest.raises(ValueError):
        post(s, "routeFinish", key="T1", version=old["version"], text="重复记录这一轮")
    method = db.execute("SELECT * FROM desk_method").fetchone()
    assert method["state"] == "draft" and method["card_no"] == 1
    assert "私人备注" not in method["body"]
    assert not db.execute("SELECT 1 FROM outbox").fetchone()


def test_delivery_note_is_private_and_versioned(service):
    s = service
    seed(s)
    db = s.store.connection
    act(s, "T3", "handled")
    assert item(s, "T3")["decision"] == "check"
    act(s, "T3", "recordDelivery", "本人核对过附件和摘要")
    new = item(s, "T3")
    assert new["label"] == "本人已核对交付" and new["missing"] and new["group"] == 2
    assert not new["decision"] and "本人核对过" not in str(new)
    assert "本人核对过" in str(desk_origin.read(s, ["T3"]))
    assert not db.execute("SELECT 1 FROM outbox").fetchone()
    assert not db.execute("SELECT 1 FROM task_evidence").fetchone()
    db.execute("UPDATE tasks SET attempts=attempts+1 WHERE id='synthetic3'")
    assert item(s, "T3")["decision"] == "check"
    assert "本人核对过" not in str(desk_origin.read(s, ["T3"]))


def test_blocked_local_owner_can_finish_and_decline_capture(service):
    s = service
    blocked(s)
    db = s.store.connection
    assert item(s, "T1")["decision"] == "finish"
    draft = db.execute("SELECT * FROM desk_method WHERE source LIKE 'gap:%'").fetchone()
    assert draft and draft["state"] == "draft" and "P1" not in draft["body"]
    assert learning.theme_related(draft["topic"], "核查另一个产品的 leads")
    assert not learning.theme_related(draft["topic"], "核查库存")
    assert "T1" not in str(routing.panel(s, {}))
    act(s, "T1", "handled")
    act(s, "T1", "routeFinish", "仅本次，已核实 Pixel 购买事件")
    assert item(s, "T1")["label"] == "本人已办结"
    assert db.execute("SELECT count(*) FROM desk_method").fetchone()[0] == 1
    assert not db.execute("SELECT 1 FROM outbox").fetchone()


def say(r, text):
    plan = desk_language.owner_plan(text, None)
    return desk_language.execute(r.s.store, r.db, r.s.home, OWNER, SELF_CHAT, plan, "om_test", r.now)


def test_directions_only_offer_scoped_choices(replay):
    r = replay
    a = r.create(title="购买异常核实")
    b = r.create(which="b", title="购买异常追踪")
    reads = list(r.reads)
    assert "2 件" in say(r, "帮我看一下购买异常跟进的进展")
    assert not r.panel()["intent"]
    assert "2 件" in say(r, "先暂停这个跟进")
    assert {x["id"] for x in r.panel()["guidance"]["choices"]} == {a, b}
    assert not r.call("interpret", text="库存问题再核查一次")["choices"]
    assert not desk_language.case_guide(r.db, "other", "先暂停这个跟进", r.now)["choices"]
    assert not desk_language.case_guide(r.db, r.ctx[2], "这个先停一下", r.now + 8*86400)["choices"]
    assert r.reads == reads
    assert r.find(a)["state"] == r.find(b)["state"] == "active"
    old = r.find(a)["revision"]
    with pytest.raises(ValueError):
        r.call("pause", id=a, revision=old)
    r.change(a, "pause", intentStamp=r.panel()["intentStamp"])
    assert not r.panel()["intent"] and r.find(b)["state"] == "active"
    with pytest.raises(ValueError):
        r.call("pause", id=a, revision=old, confirm="yes")


def test_recheck_is_explicit_and_acknowledgement_does_not_consume_round(r):
    cid = begin(r)
    assert step(r) and execute(r)[0] == "done"
    assert r.find(cid)["result"] == "结果待验收" and r.find(cid)["attention"]
    version = r.find(cid)["revision"]
    r.add("thanks", "收到，谢谢！", 60, parent="a")
    assert not step(r, 60)
    assert r.find(cid)["revision"] == version
    assert r.find(cid)["count"] and r.find(cid)["rounds"] == 1
    guide = r.call("interpret", text="请帮我把 Pixel 再核查一次")
    assert guide["op"] == "recheck" and guide["choices"][0]["id"] == cid
    assert not step(r)
    r.change(cid, "recheckRead")
    assert step(r) and execute(r)[0] == "done"
    r.add("fresh", "谢谢，购买事件还是异常", 215, parent="a")
    assert step(r, 100)
    assert r.find(cid)["rounds"] == 3


@pytest.mark.parametrize("text", ["同事说你全程跟进", "如果能解决就持续跟进", "请全程跟进并发送给同事"])
def test_no_reported_or_conditional_grant(text):
    plan = desk_language.owner_plan(text, None)
    assert not plan or plan[0] not in ("飞书跟进", "已有协助")


@pytest.mark.parametrize("key,action", [("T1", "routeFinish"), ("T3", "recordDelivery")])
def test_edited_requires_explicit_ack_and_same_source_version(service, key, action):
    s = service
    records = seed(s)
    msg = records[int(key[1:])-1]
    msg["updated"] = True
    act(s, key, "handled")
    def source():
        return desk_origin.read(s, [key])[key]
    def save(**fields):
        act(s, key, action, "本人已核对最新原文", **fields)

    version = source()["sourceVersion"]
    with pytest.raises(ValueError):
        save(sourceVersion=version)
    with pytest.raises(ValueError):
        save(checkedEdit="yes")
    msg["content"] = "编辑后的同事要求"
    with pytest.raises(ValueError):
        save(checkedEdit="yes", sourceVersion=version)
    save(checkedEdit="yes", sourceVersion=source()["sourceVersion"])
    assert "本人已核对最新原文" in str(source())
    assert "编辑后的同事要求" not in str(source())
    assert not s.store.connection.execute("SELECT 1 FROM outbox").fetchone()


def test_first_assignment_with_progress_and_obsolete_intent(replay):
    r = replay
    assert desk_language.owner_plan("请持续跟进供应商对账进展", None)[0] == "飞书跟进"
    text = "帮我跟进供应商对账进展"
    assert desk_language.owner_plan(text, None)[0] == "飞书跟进"
    assert not r.call("interpret", text=text)["op"]
    assert "选中" in say(r, text)
    stamp = r.panel()["intentStamp"]
    r.call("dismiss", intentStamp=stamp)
    r.now += 1
    say(r, text)
    with pytest.raises(ValueError):
        r.call("dismiss", intentStamp=stamp)
    assert r.panel()["intent"] == text
    assert not r.reads


@pytest.mark.parametrize("text", ["一直跟进的那件事进展", "持续跟进购买异常核实的进展"])
def test_existing_case_progress_is_not_a_new_assignment(replay, text):
    replay.create(title="购买异常核实")
    assert "1 件" in say(replay, text)
    assert not replay.panel()["intent"]
