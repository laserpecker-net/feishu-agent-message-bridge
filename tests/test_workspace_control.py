"""Local-only four-card acceptance. No Feishu or knowledge service is contacted."""
import datetime
import json
import time
from unittest.mock import patch

import pytest

from bridge import desk, desk_api, desk_flow, desk_origin, knowledge_sync as ks, personal
from tests.test_onboarding import change, post, service, OWNER

GROUP = "oc_control"


def seed(s):
    db = s.store.connection
    db.execute("INSERT INTO groups(chat_id,name,last_seen,access_ok) VALUES(?,?,?,1)",
               (GROUP, "协作测试群", time.time()))
    records = []
    for no, state in enumerate(("running", "running", "done", "cancelled"), 1):
        stamp = int(time.time()) - 480 * no
        mid, task = "om_source%d" % no, "synthetic%d" % no
        db.execute("INSERT INTO inbox(id,chat_id,create_ms,received_at) VALUES(?,?,?,?)",
                   (mid, GROUP, stamp * 1000, stamp))
        db.execute("""INSERT INTO tasks(id,chat_id,origin_mid,state,title,card,attempts,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                   (task, GROUP, mid, state, "内部复验%d" % no, "核对路径%d" % no, 4, stamp, stamp+480))
        db.execute("INSERT INTO cards VALUES(?,?)", (task, no))
        db.execute("INSERT INTO task_messages VALUES(?,?)", (mid, task))
        if state == "running":
            db.execute("INSERT INTO task_takeovers VALUES(?,4,'sim',?)", (task, stamp))
        records.append(dict(message_id=mid, chat_id=GROUP, content="不要扩散原聊天", deleted=False,
                            create_time=desk_flow.stamp(stamp), message_position=no,
                            message_app_link="https://applink.feishu.cn/client/chat/open?openChatId=%s&position=%d" % (GROUP, no)))
    s.transport.identity = lambda: {"openId": OWNER}

    def fetch(args, **kw):
        assert args[:2] == ["im", "+messages-mget"] and args[args.index("--as")+1] == "user"
        return dict(ok=True, identity="user", data=dict(messages=records))
    s.transport.run = fetch
    return records


def item(s, key):
    return next(r for r in desk_api.snapshot(s)["entries"] if r["key"] == key)


def act(s, key, action="talk", text="", **args):
    return post(s, action, text=text, key=key, version=item(s, key)["version"], **args)


def test_sources_require_precise_order_independent_match(service):
    s = service
    records = seed(s)
    rows = desk_api.snapshot(s)["entries"]
    assert [t["group"] for t in rows] == [0,1,1,3]
    assert rows[0]["label"] == "待核实交付" and "重发" in rows[0]["summary"]
    assert len({t["title"] for t in rows}) == 4
    assert "内部复验" not in json.dumps(rows, ensure_ascii=False)
    records.reverse()
    views = desk_origin.read(s, [t["key"] for t in rows])
    assert len(views) == 4
    for row in rows:
        data = views[row["key"]]
        assert data["title"].endswith(row["key"][1:]) and data["binding"] == row["binding"]
        assert data["link"].endswith(row["key"][1:]) and data["group"] == "协作测试群"
        assert "不要扩散" not in str(data)
    for field, wrong in [("deleted", True), ("chat_id", "outside"), ("create_time", "invalid"),
                         ("message_position", "223"), ("message_app_link", "https://example.org"),
                         ("message_id","om_moved"), ("content","")]:
        with patch.dict(records[-1], {field:wrong}):
            assert not desk_origin.read(s, ["T1"])
    with patch.object(s.transport, "identity", side_effect=[{"openId": OWNER},{"openId":"changed"}]):
        assert not desk_origin.read(s, ["T1"])
    with patch.object(s.transport, "run", side_effect=TimeoutError):
        assert not desk_origin.read(s, ["T1"])
    db = s.store.connection
    fetch = s.transport.run
    def revoke(*a, **kw):
        db.execute("UPDATE groups SET access_ok=0")
        return fetch(*a, **kw)
    s.transport.run = revoke
    assert not desk_origin.read(s, ["T1"])
    assert not item(s,"T1")["binding"]
    with pytest.raises(ValueError, match="原消息"):
        act(s,"T1",text="帮我起草回复")
    db.execute("UPDATE groups SET access_ok=1")
    change(s, "receive", "off")
    with patch.object(s.transport, "run") as cli:
        assert not desk_origin.read(s, ["T1"])
        cli.assert_not_called()


def test_private_follow_cannot_be_posted_or_confused(service):
    s = service
    seed(s)
    db = s.store.connection
    old = item(s, "T1")
    for key in ("T1", "T2"):
        result = act(s, key, text="明天下午三点只提醒我核对附件，先别联系群里")
        assert result["proposal"] == "watch" and result["when"].endswith(" 15:00")
        assert result["text"] == "核对附件"
        act(s,key,"watch",result["text"],when=result["when"])
        assert "已安排" in act(s,key,"watch","重复",when=result["when"])["message"]
    assert item(s,"F1")["linked"] == "T1" and item(s,"F2")["linked"] == "T2"
    assert db.execute("SELECT count(*) FROM desk_follow").fetchone()[0] == 2
    proposal = act(s,"T1",text="明天下午四点提醒我核对附件")
    assert proposal["proposal"] == "postpone" and proposal["key"] == "F1"
    act(s, "F1","postpone",when=proposal["when"])
    assert item(s,"T1")["watch"]["time"].endswith("16:00")
    act(s,"T1","alias","私人名称")
    act(s,"T1","note","私人记录")
    assert item(s,"T1")["note"] == "私人记录"
    act(s,"F1","更新跟进","等附件")
    _, chat, scope = desk_flow.identity(s)
    summary = desk.brief(s.store, db, scope, chat, datetime.date.today(), time.time(), 1)
    assert all(word not in summary for word in ("核对附件","等附件","私人","内部复验"))
    with pytest.raises(ValueError):
        post(s,"note",key="T1",version=old["version"])
    for op in ("revise","验收","退回","沉淀","采用","确认经验","km","talk"):
        with pytest.raises(ValueError):
            act(s, "T1", op, "帮我发到原群")
    act(s,"F1","完成跟进")
    assert "watch" not in item(s,"T1")
    desk_flow.wake(s, time.time()+3*86400)
    assert db.execute("SELECT fired FROM desk_due WHERE follow=2").fetchone()[0]
    assert not db.execute("SELECT 1 FROM outbox").fetchone()
    assert not db.execute("SELECT 1 FROM desk_method").fetchone()


def test_proposals_are_not_authority(service):
    s = service
    seed(s)
    db = s.store.connection
    for op, text in (("alias","改名为原路径复验"),("note","备注：暂时绕行"),("draft","把缺的两项整理成给原群的回复，先给我看")):
        answer = act(s,"T3",text=text)
        assert answer["proposal"] == op
        if op == "draft":
            assert "摘要" in answer["text"] and "附件" in answer["text"]
    with pytest.raises(ValueError, match="上午或下午"):
        act(s,"T1",text="明天三点提醒我核对")
    assert "人工接手" in act(s,"T1",text="这件事进展如何？")["message"]
    assert not db.execute("SELECT 1 FROM desk_request").fetchone()
    before = item(s,"T1")
    db.execute("UPDATE tasks SET attempts=5")
    with pytest.raises(ValueError, match="记录已变化"):
        post(s,"watch",key="T1",version=before["version"],when="明天")
    assert not db.execute("SELECT 1 FROM desk_personal").fetchone()
    assert not db.execute("SELECT 1 FROM outbox").fetchone()


def test_policy_origin_and_stale_uploads(service):
    s = service
    info = personal.settings(s)
    change(s,"role","analysis")
    after = personal.settings(s)
    assert after["origins"] == info["origins"] and info["permissions"] == after["permissions"]
    change(s,"execute","on")
    change(s,"send","off")
    fresh = personal.settings(s)
    assert fresh["origins"]["execute"] == "本人已确认"
    assert fresh["blocked"]["attachments"] == "飞书发送已关闭"
    cfg = personal.current(s)
    cfg["knowledge"] = dict(label="test",console=dict(enabled=True,host="https://example.org"))
    (s.home/"config.json").write_text(json.dumps(cfg))
    with patch.object(ks,"read_state",return_value={"last_ok_ms":int(time.time()-86400*30)*1000}):
        assert personal.settings(s)["km"] == "stale"
    prior = ks.read_config(s.home)
    change(s,"upload","off")
    paused = ks.read_config(s.home)
    assert paused["personal_pull"] and paused["enabled"]
    with patch.object(ks.urllib.request,"urlopen") as net:
        for device in (prior, paused, dict(paused)):
            assert not ks._request(device,"POST","/v1/report",{"items":[]})["ok"]
            assert not ks._request(device,"GET","/v1/sync?tasks=1")["ok"]
        net.assert_not_called()
        net.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
        assert ks._request(paused,"GET","/v1/sync?tasks=0&limit=5")["ok"]
        change(s,"sync","off")
        assert not ks._request(paused,"GET","/v1/sync?tasks=0")["ok"]
        assert net.call_count == 1
    change(s,"sync","on")
    assert ks.read_config(s.home)["upload_paused"]
    change(s,"upload","on")
    assert ks.read_config(s.home) == prior



def test_private_analysis_never_copies_group_brief(service):
    s = service
    seed(s)
    act(s, "T1", "note", "个人草稿不要传出")
    prompt = "帮我整理原路径复验清单"
    preview = act(s, "T1", text=prompt)
    assert preview == {"proposal":"assist","text":prompt}
    assert len(s.store.tasks()) == 4
    child = act(s, "T1", "assist", prompt)["key"]
    assert item(s, child)["related"] and item(s, child)["parent"] == "T1"
    task = s.store.task_by_card_no(int(child[1:]))
    assert task["card"] == prompt
    assert len(item(s,"T1")["children"]) == 1
    assert not s.store.connection.execute("SELECT 1 FROM outbox").fetchone()
    s.store.connection.execute("UPDATE groups SET present=0")
    with pytest.raises(ValueError, match="原消息"):
        act(s,"T1","assist",prompt)
    assert len(s.store.tasks()) == 5


def test_existing_task_reminder_migrates_once(service):
    from bridge.store import Store
    s = service
    seed(s)
    _, _, scope = desk_flow.identity(s)
    desk_flow.follow(s.store.connection, scope, "desk:earlier", time.time(), "旧版提醒",
                     "明天", task="synthetic1")
    for _ in range(2):
        migrated = Store(s.home / "state.sqlite3")
        migrated.close()
    assert item(s, "F1")["private"]
    assert "已安排" in act(s,"T1","watch","重复提醒",when="后天")["message"]
    assert not s.store.connection.execute("SELECT 1 FROM desk_follow WHERE scope=?", (scope,)).fetchone()



def test_connection_failure_distinguishes_authorization_from_unavailability(service):
    from bridge.identity.base import TransportError
    s = service
    seed(s)
    with patch.object(s.transport, "identity", side_effect=TransportError("sensitive", "authorization")):
        assert personal.check(s) == {"stage":"login"}
    with patch.object(s.transport, "identity", side_effect=TimeoutError("sensitive")):
        assert personal.check(s) == {"stage":"unavailable"}
    with patch.object(s.transport, "identity", return_value={"openId":"other"}):
        assert personal.check(s) == {"stage":"login"}



def test_lost_assist_reply_does_not_dispatch_twice_after_revocation(service):
    s = service
    seed(s)
    args = dict(key="T2",version=item(s,"T2")["version"],text="生成检查表", request="c"*32)
    answer = post(s,"assist", **args)
    s.store.connection.execute("UPDATE groups SET present=0")
    with patch.object(s.transport, "run") as net:
        assert post(s,"assist", **args) == answer
        net.assert_not_called()
    assert "内部复验" not in str(answer) and len(s.store.tasks()) == 5


def test_due_review_stays_actionable_and_can_be_rescheduled(service):
    s = service
    seed(s)
    act(s,"T1","watch","对账",when="明天下午三点")
    db = s.store.connection
    db.execute("UPDATE desk_due SET fire=?", (time.time()-5,))
    desk_flow.wake(s, time.time())
    assert item(s,"T1")["watch"]["due"]
    answer = act(s,"T1",text="明天下午四点提醒我对账")
    assert answer["proposal"] == "postpone"
    act(s,answer["key"],"postpone",when=answer["when"])
    assert not item(s,"T1")["watch"]["due"]
    assert db.execute("SELECT fired FROM desk_due").fetchall()[0][0] is None
    assert not db.execute("SELECT 1 FROM outbox").fetchone()

