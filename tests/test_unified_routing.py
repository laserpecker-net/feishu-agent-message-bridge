"""One ledger across self chat, the authenticated dashboard and lite plugin."""
import json
import time

import pytest

from bridge import desk_origin, routing
from bridge.worker import Worker
from tests.test_onboarding import service, change
from tests.test_workspace_control import seed, item, act, GROUP


def pending(s):
    originals = seed(s)
    db = s.store.connection
    db.execute("DELETE FROM task_takeovers")
    db.execute("""UPDATE tasks SET state='open',attempts=0,created_at=?,updated_at=?
                  WHERE id='synthetic1'""", (time.time(),time.time()))
    db.execute("INSERT INTO task_notice VALUES('synthetic1','limited',?)", (time.time(),))
    return originals


def choose(s, row, action):
    return routing.panel(s, dict(taskId=row['taskId'],revision=row['revision'],decision=action))


def test_three_surfaces_one_attempt(service):
    s = service
    pending(s)
    db = s.store.connection
    assert "限额" in item(s,"T1")["notice"]
    assert "审批截止" in item(s,"T1")["stage"]
    panel = routing.panel(s,{})
    assert not any(k in json.dumps(panel,ensure_ascii=False) for k in
                   ("内部复验","核对路径","om_source","synthetic",GROUP))
    a, = panel["approvals"]
    assert choose(s,a,"approve")["ok"]
    with pytest.raises(ValueError):
        choose(s,a,"reject")
    assert not s.store.approve_task("synthetic1",approval_mid="other",approval_kind="quoted",
                                     hints_text="同意",now=time.time())["applied"]
    assert db.execute("SELECT COUNT(*) FROM events WHERE kind='work'").fetchone()[0] == 1
    s.store.record_task_step("om_source1",time.time(),{"state":"done"})
    assert s.store.get_task("synthetic1")["state"] == "running"
    b, = routing.panel(s,{})["tasks"]
    assert b["phase"] == "pending"
    act(s,"T1","routeTake")
    assert routing.panel(s,{})["tasks"][0]["phase"] == "taken"
    with pytest.raises(ValueError):
        choose(s,b,"take")
    with pytest.raises(ValueError):
        act(s,"T1","routeFinish","")
    act(s,"T1","routeFinish","复查两份数据，计算结果相符")
    assert item(s,"T1")["label"] == "本人已办结"
    progress = s._render_progress([s.store.get_task("synthetic1")],time.time())
    assert "本人已办结" in progress and "复查两份数据" not in progress
    assert not routing.panel(s,{})["tasks"]
    assert not db.execute("SELECT 1 FROM outbox").fetchone()


def test_approval_requires_live_unchanged_origin(service):
    s = service
    originals = pending(s)
    a, = routing.panel(s,{})["approvals"]
    for key in ("updated","deleted"):
        originals[0][key] = True
        with pytest.raises(ValueError):
            choose(s,a,"approve")
        originals[0][key] = False
    choose(s,a,"reject")
    assert item(s,"T1")["group"] == 3
    assert not s.store.connection.execute("SELECT 1 FROM outbox").fetchone()


def test_local_result_is_never_a_send_receipt(service):
    s = service
    pending(s)
    db = s.store.connection
    act(s,"T1","routeApprove")
    t = s.store.get_task("synthetic1")
    w = Worker.__new__(Worker)
    w.store, w.now = s.store,time.time
    result = w._report(t["id"],dict(attempt=t["attempts"],answer="私有核对结果"),
                       group_uuid="x",dm_uuid="y",dm_chat="local")
    assert result["local"] and not result["dm_sent"]
    s.store.finish_task(t,"done",time.time())
    assert item(s,"T1")["decision"] == "accept"
    progress = s._render_progress([s.store.get_task("synthetic1")],time.time())
    assert "待本人核对" in progress and "私有核对结果" not in progress
    assert "私有核对结果" in json.dumps(desk_origin.read(s,["T1"]),ensure_ascii=False)
    assert "私有核对结果" not in json.dumps(routing.panel(s,{}),ensure_ascii=False)
    act(s,"T1","routeAccept")
    assert item(s,"T1")["label"] == "本人已验收"
    assert not db.execute("SELECT 1 FROM outbox").fetchone()

def test_execution_revoked_can_reject_not_dispatch(service):
    s = service
    pending(s)
    change(s,"execute","off")
    with pytest.raises(ValueError):
        act(s,"T1","routeApprove")
    assert s.store.get_task("synthetic1")["state"] == "open"
    act(s,"T1","routeReject")
    assert not s.store.connection.execute("SELECT 1 FROM events WHERE kind='work'").fetchone()

@pytest.mark.parametrize("notice,status", [({"decision":"capped"},"limited"),({"ok":False},"unconfirmed")])
def test_notice_failure_keeps_one_actionable_card(service,notice,status):
    from bridge import cli
    from types import SimpleNamespace
    from unittest.mock import patch
    s = service
    seed(s)
    data = dict(summary="汇总销售明细",why_me="核对口径",steps=["核算汇总"],
                touches=["只读"],done_when="提交总数")
    args = SimpleNamespace(chat=GROUP,origin_mid="om_fresh",body_file=None,title=None)
    with patch.object(cli,"_read_reply_body",return_value=json.dumps(data)), patch.object(
            cli,"_send_owner_notice",return_value=notice) as send:
        assert cli._task_draft(s.home,s.store,args,time.time()) == 0
        assert cli._task_draft(s.home,s.store,args,time.time()) == 0
    send.assert_called_once()
    task, = s.store.tasks("open")
    assert task["notice"] == status and task["private_delivery"]


def test_route_explanation_has_no_message_text(service):
    s = service
    seed(s)
    db = s.store.connection
    db.execute("INSERT INTO inbox(id,chat_id,state,received_at,text) VALUES(?,?,'completed',?,?)",
               ("om_route",GROUP,time.time(),"私聊内容"))
    db.execute("INSERT INTO events(kind,dedupe_key,payload,created_at) VALUES('message','message:om_route','{}',?)",
               (time.time(),))
    db.execute("INSERT INTO message_route VALUES(last_insert_rowid(),'om_route','asked')")
    result = routing.diagnostics(db)
    assert result["recent"][0]["reason"] == "已向本人补问"
    assert "私聊内容" not in json.dumps(result,ensure_ascii=False)

@pytest.mark.parametrize("missing_table",[True,False])
def test_upgrade_marks_prior_approvals_private_but_keeps_explicit_orders(tmp_path,missing_table):
    from bridge.store import Store
    path = tmp_path / "state.sqlite3"
    store = Store(path)
    pending_task, approved, direct = [store.draft_task(GROUP,"核对",time.time()) for _ in range(3)]
    for t,kind in [(approved,"quoted"), (direct,"owner_direct")]:
        store.approve_task(t["id"],approval_mid=kind, approval_kind=kind,
                           hints_text="内部核对",now=time.time())
    closed = store.draft_task(GROUP,"历史已结束",time.time())
    store.set_task_state(closed["id"],"done",time.time())
    if missing_table:
        store.connection.execute("DROP TABLE task_notice")
    store.close()
    store = Store(path)
    try:
        assert store.set_task_state(closed["id"],"open",time.time())["private_delivery"]
        for t in (pending_task,approved):
            assert store.get_task(t["id"])["private_delivery"]
        assert not store.get_task(direct["id"]).get("private_delivery")
    finally:
        store.close()


def test_private_success_requires_verifiable_result(service):
    from bridge import desk_flow
    task = dict(id="synthetic1",private_delivery=True,card="",title="")
    for files in ([],[dict(path="missing.csv")]):
        record = dict(state="done",artifacts=files,answer="")
        desk_flow.check_record(service.home,task,record,service.store.connection)
        assert record["state"]=="blocked"
