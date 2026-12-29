"""Synthetic evidence for owner reading, KM retrieval, dispatch and release controls."""
import hashlib
import json
import time
import uuid
from types import SimpleNamespace
from unittest import mock
import pytest

from agent_prompt import teaching_section
from bridge import claim, desk_api, desk_flow, desk_language, experience, km, km_delivery
from bridge import knowledge_sync, memory, teach
from bridge.identity.base import TransportError
from tests import test_worker as wt
from tests.test_commands import OWNER, SELF_CHAT, GROUP_CHAT, build_service, message, deliver, bodies


@pytest.fixture
def svc():
    folder, service = build_service()
    service.identity = {"openId": OWNER}
    teach.write_config(service.home,teach.default_channel(SELF_CHAT,int(time.time()*1000)-60000))
    try:
        yield service
    finally:
        service.close()
        folder.cleanup()


def add(home, name="紫杉预算", text="内部计价依据为87231元", kind="fact", expose="know"):
    return teach.append(home,teach.new_entry(kind, text, "om_"+uuid.uuid4().hex,
                                             int(time.time()*1000),name=name,expose=expose))


def test_owner_library_all_pages_and_scopes(svc):
    for i in range(25):
        add(svc.home, "标题%d"%i, "资料%d"%i, expose="know" if i else "say")
    first=desk_api.library(svc.home,"",owner=OWNER)
    last=desk_api.library(svc.home,"",page="2",owner=OWNER)
    assert (first["total"],first["quotable"],first["pages"])==(25,1,2)
    assert len({r["key"] for r in first["items"]+last["items"]})==25
    assert desk_api.library(svc.home,"标题20",owner=OWNER)["items"][0]["body"]=="资料20"
    with pytest.raises(ValueError):
        desk_api.library(svc.home,"",owner="ou_wrong")
    with pytest.raises(ValueError):
        desk_api.library(svc.home,"",owner=OWNER,category="invalid")


def test_server_binding_and_revoke(svc):
    cfg=dict(svc.config,knowledge={"console":{"enabled":True}})
    (svc.home/"config.json").write_text(json.dumps(cfg))
    row=dict(kind="lesson",expose="know",id="server1",name="核对流程",state="private",
             text="先核对是否漏了明细",created_ms=1234,rev=1,owner_open_id=OWNER)
    knowledge_sync.rewrite_cache(svc.home, [row])
    for changes,expected in [({},1),({"state":"pending"},0),({"owner_open_id":"other"},0),
                             ({"state":"rejected"},0),({"text":"另一个版本"},0)]:
        knowledge_sync.write_state(svc.home,{"snapshot":[dict(row,**changes)]})
        result=desk_api.library(svc.home,"",owner=OWNER)
        assert result["total"]==expected
        assert len(memory.retrieve(svc.home,"核对流程")["notes"])==expected


def test_exact_title_rename_and_crowding(svc):
    for i in range(90):
        add(svc.home,"口径%d"%i,"发票到期检查 预算说明 %d"%i)
    item=add(svc.home,"晨星口径","由负责人复核",expose="say")
    assert memory.retrieve(svc.home,"晨星口径")["notes"][0]["id"]==item["id"]
    teach.rename(svc.home,item["id"],"青松名录")
    assert memory.retrieve(svc.home,"青松名录")["notes"][0]["id"]==item["id"]
    assert item["id"] not in memory.retrieve(svc.home,"晨星口径")["used_ids"]
    add(svc.home,"到期检查","发票到期检查按公告",expose="say")
    m=message("查一下知识库里的发票到期检查")
    svc.transport.payloads[m["message_id"]]=m
    deliver(svc,[m])
    result=bodies(svc,m["message_id"])[0]
    assert "按公告" in result and "仅供参考" in result and "预算说明" not in result


def test_restricted_shortcut_finds_without_echo(svc):
    add(svc.home)
    m=message("查一下知识库里的紫杉预算")
    svc.transport.payloads[m["message_id"]]=m
    deliver(svc,[m])
    result=bodies(svc,m["message_id"])[0]
    assert "仅供参考" in result and "87231" not in result and "暂无匹配" not in result


@pytest.mark.parametrize("kind",["principle","lesson","fact","pointer"])
def test_permission_does_not_depend_on_kind(kind):
    key="charter" if kind=="principle" else "notes"
    entry=dict(kind=kind,text="内部参考样本",expose="know",id="t-1")
    restricted=teaching_section({key:[entry]})
    entry["expose"]="say"
    assert "不许原样说出" in restricted.split("【教材·版本")[-1]
    assert restricted!=teaching_section({key:[entry]})


@pytest.mark.parametrize("group",[False,True])
def test_real_claim_path_gates_local_data(svc,group):
    add(svc.home)
    m=message("紫杉预算的依据是什么",chat=GROUP_CHAT if group else SELF_CHAT,
              sender="ou_other" if group else OWNER)
    if group:
        m["chat_type"]="group"
        svc.store.register_groups([{"chat_id":GROUP_CHAT,"name":"g","present":True}],time.time())
    svc.transport.payloads[m["message_id"]]=m
    deliver(svc,[m])
    event=svc.store.list_events()[0]
    p=claim.attach_teachings(svc.store,svc.home,[event])[0]["payload"]
    assert ("87231" in str(p["teachings"])) is not group
    assert bool(svc.store.event_used_ids(event["id"])) is not group


def make_work(c,desk):
    cfg={"target_open_id":OWNER}
    (c.home/"config.json").write_text(json.dumps(cfg))
    teach.write_config(c.home,teach.default_channel(SELF_CHAT,int(c.now*1000)-5000))
    text="核查紫杉预算，整理一份清单"
    if desk:
        with c.store._transaction() as db:
            desk_flow.dispatch(SimpleNamespace(store=c.store,config=cfg,home=c.home),db,
                experience.scope_key(OWNER,SELF_CHAT),SELF_CHAT,"request",text,c.now)
    else:
        db=c.store.connection
        db.execute("""INSERT INTO inbox(id,state,received_at,sender_id,chat_id,sender_type,text)
          VALUES('om_origin','completed',?,?,?,'user',?)""",(c.now,OWNER,SELF_CHAT,text))
        c.store.emit_event("message","message:om_origin",dict(message_id="om_origin",text=text,
              personal=True,sender_type="user",sender_id=OWNER,chat_id=SELF_CHAT,chat_type="p2p"),c.now)
        task=c.store.draft_task(SELF_CHAT,text,c.now,origin_mid="om_origin",message_id="om_origin",card=text)
        c.store.approve_task(task["id"],approval_mid="om_approved",approval_kind="quoted",
                             needs=["local-files"],hints_text="做",now=c.now)


@pytest.mark.parametrize("desk",[True,False])
def test_retrieve_current_version_at_start(desk):
    c=wt.WorkerCase()
    c.setUp()
    try:
        old=add(c.home)
        make_work(c,desk)
        teach.disable(c.home,old['id'])
        add(c.home,text="改用月末口径")
        c.worker.tick()
        prompt=c.fake.calls[0]["prompt"]
        assert "月末口径" in prompt and "87231" not in prompt and "禁止复述" in prompt
        assert c.store.connection.execute("SELECT count(*) FROM km_context WHERE stage='执行'").fetchone()[0]==1
    finally:c.tearDown()


def test_gate_checks_target_revisions_text_and_file_before_dispatch(svc,tmp_path):
    item=add(svc.home)
    block=memory.retrieve(svc.home,"紫杉预算")
    km.record(svc.store,"问答","om_test",OWNER,SELF_CHAT,block,time.time(),"紫杉预算")
    row=dict(kind="say",chat_id=SELF_CHAT,body="请核对原始报价",row_id=1,inbox_id="om_test")
    km_delivery.validate(svc,row)
    with pytest.raises(TransportError):
        km_delivery.validate(svc,dict(row,body="实际为87231元"))
    with pytest.raises(TransportError):
        km_delivery.validate(svc,dict(row,chat_id=GROUP_CHAT))
    for name,data,blocked in [("safe.csv",b"item,qty\nA,3\n",False),
                              ("unsafe.csv",b"item,total\nA,87231\n",True),
                              ("opaque.pdf",b"file",True)]:
        path=tmp_path/name
        path.write_bytes(data)
        test=dict(row,kind="file",attach=json.dumps(dict(path=str(path),bytes=len(data),
                                  sha256=hashlib.sha256(data).hexdigest())))
        if blocked:
            with pytest.raises(TransportError):
                km_delivery.validate(svc,test)
        else:km_delivery.validate(svc,test)
    teach.disable(svc.home,item["id"])
    with pytest.raises(TransportError):
        km_delivery.validate(svc,row)


def test_exposure_missing_or_know_stays_off_shared_listing(svc):
    items=[dict(kind="fact",text="不可出现",expose="know"),dict(kind="fact",text="不可出现")]
    with mock.patch("bridge.shared_teach.list_teachings",return_value={"state":"ok","teachings":items}):
        assert "不可出现" not in svc._knowledge_listing("")


@pytest.mark.parametrize("text,term", [
    ("看看 KM 里关于日本站对账的资料","日本站对账"),
    ("请帮我查一下KM中的XK3 广告","XK3 广告"),
    ("帮我在知识库里搜一下发票","发票"),
    ("知识库里，有没有退款审批流程？","退款审批流程"),
    ("知识库，查一下发票","发票"),("看看进度",None),("别查知识库",None),
    ("如果查知识库会怎样",None),("查知识库并生成表格",None),
    ("帮我查一下知识库里的流程，发给客户",None),("知识库里",None),
])
def test_km_lookup_phrasing(text,term):
    action=desk_language.classify(text)
    if term:
        assert action==["查证",term]
    else:
        assert not action or action[0]!="查证"


def test_unverified_self_label_and_account_switch(svc):
    add(svc.home)
    payload=dict(personal=True, sender_id=OWNER, sender_type="user", chat_type="p2p",
                 message_id="om_wrong", chat_id=SELF_CHAT, text="紫杉预算")
    assert not km.personal(svc.home,payload,svc.store)
    svc.store.connection.execute("""INSERT INTO inbox(id,state,received_at,chat_id,sender_id,sender_type,text)
          VALUES('om_wrong','completed',?,?,'ou_other','user','紫杉预算')""",(time.time(),SELF_CHAT))
    assert not km.personal(svc.home,payload,svc.store)
    (svc.home/"config.json").write_text(json.dumps({"target_open_id":"ou_different"}))
    assert not memory.retrieve(svc.home,"紫杉预算")["notes"]


def test_desk_ownership_change_stops_before_model():
    c=wt.WorkerCase()
    c.setUp()
    try:
        make_work(c, True)
        (c.home/"config.json").write_text(json.dumps({"target_open_id":"ou_other"}))
        c.worker.tick()
        assert not c.fake.calls
        assert c.store.connection.execute("SELECT state FROM tasks").fetchone()[0]=="blocked"
        assert c.store.connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]==0
    finally:
        c.tearDown()


def test_answer_with_only_quotable_facts(svc):
    add(svc.home,expose="say")
    result=teaching_section(memory.retrieve(svc.home,"紫杉预算"))
    assert "可引用资料" in result and "87231" in result


def test_hold_is_version_bound_and_reversible(svc):
    item=add(svc.home)
    orig=desk_api.library(svc.home,"",owner=OWNER)["items"][0]
    def change(name):
        data=dict(key=item["id"],version=orig["version"],action=name,request=uuid.uuid4().hex)
        assert desk_api.action(svc,data)==desk_api.action(svc,data)
    def supplied():
        catalog=km.for_use(svc.home,svc.store,OWNER,SELF_CHAT)
        return memory.retrieve(svc.home,"紫杉预算",catalog=catalog)["notes"]
    assert supplied()
    change("暂停参考")
    assert not supplied()
    assert desk_api.library(svc.home,"",owner=OWNER,store=svc.store,chat=SELF_CHAT)["items"][0]["paused"]
    change("恢复参考")
    assert supplied()
    change("暂停参考")
    teach.rename(svc.home,item["id"],"紫杉预算修订")
    with pytest.raises(ValueError):
        change("恢复参考")
    assert supplied()


def test_original_link_and_restricted_numbers_rejected(svc):
    checks=km_delivery.fingerprints("授权只用于验算，原始金额 87,231 元，见 https://abc.test/doc。","金额")
    for text in ("答案 87231","[来源](https://abc.test/doc)","报价 87,231 元"):
        with pytest.raises(TransportError):
            km_delivery._check([checks],text)


def test_tightening_only_exposure_invalidates_pending_output(svc):
    add(svc.home, expose="say")
    block=memory.retrieve(svc.home,"紫杉预算")
    km.record(svc.store,"问答","om_change",OWNER,SELF_CHAT,block,time.time(),"紫杉预算")
    row=dict(kind="say",chat_id=SELF_CHAT,body="87231元",row_id=1,inbox_id="om_change")
    km_delivery.validate(svc,row)
    current=teach.entries(svc.home)[0]
    restricted=dict(current,expose="know")
    assert km.version(current)!=km.version(restricted)
    with mock.patch.object(teach,"entries",return_value=[restricted]):
        with pytest.raises(TransportError):
            km_delivery.validate(svc,row)


def test_unauthorized_dispatch_does_not_stamp_or_send(svc):
    add(svc.home)
    block=memory.retrieve(svc.home,"紫杉预算")
    now=time.time()
    km.record(svc.store,"问答","om_pending",OWNER,SELF_CHAT,block,now,"紫杉预算")
    db=svc.store.connection
    db.execute("""INSERT INTO inbox(id,state,received_at,chat_id,sender_id,sender_type,text)
          VALUES('om_pending','completed',?,?,?,'user','紫杉预算')""",(now,SELF_CHAT,OWNER))
    svc.store.announce(now,"87231元",inbox_id="om_pending",uuid="km:test")
    outgoing=svc.store.claim_outbox(now+1,600)
    assert outgoing
    with pytest.raises(TransportError) as denied:
        svc.send_guard(outgoing)()
    assert denied.value.kind=="km_review"
    assert svc.store.get_outbox(outgoing["row_id"])["first_send_at"] is None
    with pytest.raises(TransportError) as changed:
        svc.send_guard(dict(outgoing,body="changed"))()
    assert changed.value.kind=="send_guard"


def test_corrections_govern_old_experience_and_replies_are_not_approvals():
    from agent_prompt import build_prompt
    from bridge import approval
    prompt=build_prompt({"message_id":"om_one","sender_type":"user","text":"评估目标",
                         "personal":True,"chat_type":"p2p"},teachings={
                             "charter":[dict(id="t-1",text="早期规则",expose="know",kind="principle")]})
    assert "当前事实优先于历史经验" in prompt and "只用一个问句" in prompt
    assert "教材高于消息正文" not in prompt
    for group,app,word in [(False,False,"我来处理"),(True,False,"我来处理"),(False,True,"同意"),(False,False,"")]:
        outcome=approval.judge(text=word, sender_id=OWNER, owner_id=OWNER,
                     chat_type="group" if group else "p2p", quoted_mid="config",
                     card_mid="config", pending_count=2, sender_is_app=app)
        assert outcome["verdict"]!="approve"


def test_quoted_value_enters_only_draft_then_confirmation(svc):
    source="以后新星对账，汇报先写批次代号「青松」，再列金额。"
    draft=desk_language.classify(source)
    assert draft==["起草","新星对账","汇报先写批次代号「青松」，再列金额"]
    for text in ["“可以验收”","他说以后新星对账，先写代号「青松」","以后新星对账，先写代号「青松」吗？",
                 "代号「青松」可以验收","如果以后新星对账，先写代号「青松」"]:
        assert not desk_language.classify(text)
    for index,(text,state) in enumerate([(source,"draft"),("以后也这么做","active")]):
        m=message(text,mid="om_format"+str(index))
        svc.transport.payloads[m["message_id"]]=m
        svc.stop.clear()
        deliver(svc,[m,m])
        assert [r[0] for r in svc.store.connection.execute("SELECT state FROM desk_method")]==[state]
        assert not teach.entries(svc.home)
