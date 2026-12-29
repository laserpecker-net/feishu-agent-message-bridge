"""Reproducible source/permission/receipt scenarios with no platform or model IO."""
import json
import time
import uuid

import pytest

from bridge import desk_api, discovery, lead_sources, signup
from tests.test_resume_input import consumer
from tests.test_onboarding import OWNER, change, post, service
from tests.test_workspace_control import act, item, seed
from tests.test_signup_aggregate import ACCOUNT, DATE, EVENT, WINDOW, report, row

TARGET = "核查 X9 CA 广告归因 leads "+DATE


def simulation(s, monkeypatch):
    records = seed(s)
    records[0]["content"] = "X9 leads tracking 需要复验"
    records[1]["content"] = "X9 我来处理其他事情。"
    original = s.transport.run
    doc = dict(document_id="design", revision_id=2, content=EVENT+" conversions")
    log = []

    def fetch(args, **kw):
        log.append(args[:2])
        if args[1] == "+messages-mget":
            result = original(args,**kw)
            if "--as" in args[-2:]:
                result["data"]["messages"] = records[:1]
            return result
        if args[1] == "+messages-search":
            assert args[args.index("--chat-id")+1] == records[0]["chat_id"]
            data = dict(messages=records,has_more=False)
        elif args[1] == "+search":
            def meta(name, kind, label):
                return dict(title_highlighted="X9 "+label, result_meta=dict(
                    doc_types=kind, token=name, url="https://example.larksuite.com/"+("docx" if kind=="DOCX" else "wiki")+"/"+name))
            data = dict(results=[meta("design","DOCX","看板"),meta("map","SHEET","Tracking")],has_more=False)
        elif args[1] == "+node-get":
            data = dict(node_token="map", obj_type="sheet", obj_token="actual")
        elif args[1] == "+fetch":
            data = {"document":doc}
        elif args[1] == "+workbook-info":
            data = dict(token="actual",revision=3,title="X9 Tracking", sheets=[
                dict(sheet_id="tab",resource_type="sheet",is_hidden=False)])
        else:
            assert args[1]=="+cells-get"
            cells = [[{"value":x},{"value":y}] for x,y in [("市场","Meta 账户ID"),("CA",ACCOUNT)]]
            data = dict(revision=3,has_more=False,ranges=[dict(cells=cells,truncated=False,
                        row_indices=[1,2],col_indices=["A","B"])])
        return dict(ok=True,identity="user",data=data)
    s.transport.run=fetch
    monkeypatch.setattr(discovery,"build_identity",lambda *a:s.transport)
    monkeypatch.setattr(signup,"diagnose",lambda *a:"示例缓存，缺 conversions")
    w, fake = consumer(s)
    key = act(s,"T1","assist","核查 X9 的 leads")["key"]
    assert w.tick()["result"]=="blocked" and not fake.calls
    assert len(log)==1
    return w,fake,key,doc,log


def exported(revision,date=DATE):
    return dict(report(row(date=date)),revision=revision,product="X9",market="CA",account=ACCOUNT,day=date,
                event=EVENT,timezone="Asia/Shanghai",window=WINDOW,grain="campaign_day",
                complete=True,has_next_page=False,settled=True,updated=int(time.time()),campaigns=["9100"])


def response(a, **args):
    return dict(args, confirm="本人确认", ready="yes" if a["ready"] else "no",
                **{k:a[k] for k in ("revision","export","proof","until")})


def action(s,key,op,text=""):
    snap=desk_api.snapshot(s)
    entry=next(t for t in snap["methods"]+snap["tips"] if t["key"]==key)
    return post(s,op,text=text,key=key,version=entry["version"])


def test_active_grant_auto_discovery_stop_resume_and_learn(service,monkeypatch):
    s=service
    w,fake,key,doc,log = simulation(s,monkeypatch)
    db=s.store.connection
    assert act(s,key,text="找数据源") == {"proposal":"discover"}
    before=db.total_changes
    first=act(s,key,"discover")
    assert db.total_changes==before and not first["ready"]
    assert "设计 v2" in first["summary"] and "仅作线索" in first["summary"]
    assert not any(t in json.dumps(first,ensure_ascii=False) for t in (ACCOUNT,"我来处理","https://"))
    assert item(s,key)["attempt"]==1
    with pytest.raises(ValueError):
        act(s,key,"resumeDiscovery",**response(first))
    act(s,key,"grantDiscovery",**response(first))
    grant=desk_api.snapshot(s)["discovery"][0]
    assert grant["card"]=="T1"
    data=exported(first["revision"])
    def read(home,rev,site,date):
        assert site=="CA"
        return data
    monkeypatch.setattr(signup,"read_export",read)
    args=dict(site="CA",day=DATE)
    a=act(s,key,"discover",**args)
    assert a["ready"] and "合计 2 条" in a["summary"]
    fields=response(a,**args)
    with pytest.raises(ValueError):
        act(s,key,"resumeDiscovery",**dict(fields,day="2026-01-02"))
    cmd=dict(action="resumeDiscovery",request=uuid.uuid4().hex,key=key,version=item(s,key)["version"],**fields)
    assert desk_api.action(s,cmd)==desk_api.action(s,cmd)
    assert w.tick()["result"]=="done"
    assert item(s,key)["attempt"]==2 and item(s,key)["canReview"]
    assert not desk_api.snapshot(s)["tips"]
    act(s,key,"验收")
    candidate=desk_api.snapshot(s)["tips"][0]
    assert "SignUp" in candidate["body"] and ACCOUNT not in candidate["body"]
    assert not desk_api.snapshot(s)["methods"]
    action(s,candidate["key"],"save",candidate["topic"]+"｜"+candidate["body"])
    method=desk_api.snapshot(s)["methods"][0]["key"]
    action(s,method,"确认经验")
    next_day="2026-01-04"
    data=exported(first["revision"],next_day)
    data["data"][0]["conversions"][0]["value"]="0"
    another=post(s,"new",text=TARGET.replace(DATE,next_day))["key"]
    assert w.tick()["result"]=="done"
    after=item(s,another)
    assert after["refs"] and "合计 0 条" in after["summary"] and next_day in after["summary"]
    action(s,method,"经验反馈","无用 核实口径")
    blocked=post(s,"new",text=TARGET)["key"]
    assert w.tick()["result"]=="blocked" and "负反馈" in item(s,blocked)["summary"]
    doc["revision_id"]=3
    changed=post(s,"new",text=TARGET)["key"]
    assert w.tick()["result"]=="blocked" and "版本已变化" in item(s,changed)["summary"]
    post(s,"forgetDiscovery",source=grant["key"],confirm="本人确认")
    calls=len(log)
    post(s,"new",text=TARGET)
    assert w.tick()["result"]=="blocked" and len(log)==calls
    for table in ("outbox","desk_input","desk_km"):
        assert not db.execute("SELECT 1 FROM "+table).fetchone()
    assert not fake.calls


def test_lost_grant_wrong_owner_and_incomplete_evidence(service,monkeypatch):
    s=service
    w,fake,key,doc,log=simulation(s,monkeypatch)
    s.transport.identity=lambda:{"openId":"other"}
    assert not act(s,key,"discover")["revision"] and len(log)==1
    s.transport.identity=lambda:{"openId":OWNER}
    doc["content"]+=" offsite_conversion.fb_pixel_custom.Other"
    assert not act(s,key,"discover")["revision"]
    doc["content"]=EVENT+" conversions"
    a=act(s,key,"discover")
    act(s,key,"grantDiscovery",**response(a))
    grant=desk_api.snapshot(s)["discovery"][0]
    def revoke(*args):
        post(s,"forgetDiscovery",source=grant["key"],confirm="本人确认")
        return exported(a["revision"])
    monkeypatch.setattr(signup,"read_export",revoke)
    with pytest.raises(ValueError):
        act(s,key,"discover",day=DATE,site="CA")
    with pytest.raises(ValueError,match="已使用"):
        act(s,key,"grantDiscovery",**response(a))
    change(s,"execute","off")
    count=len(log)
    with pytest.raises(ValueError):
        act(s,key,"discover")
    assert len(log)==count and not fake.calls


@pytest.mark.parametrize("override",[{"complete":False},{"updated":0},{"settled":False},{"has_next_page":True},
    {"account":"other"},{"day":"2026-01-02"},{"timezone":"UTC"},{"event":"lead"},{"market":"UK"},{"revision":"old"}])
def test_unusable_export(override):
    with pytest.raises(ValueError):
        signup.verify_export(dict(exported("r"),**override),"r","X9","CA",ACCOUNT,DATE,time.time())


def test_private_source_files(tmp_path):
    rev="a"*64
    folder=tmp_path/"sources"
    folder.mkdir()
    source=folder/(rev+"-CA-"+DATE+".json")
    source.write_text(json.dumps(exported(rev)))
    source.chmod(0o600)
    assert signup.read_export(tmp_path,rev,"CA",DATE)["revision"]==rev
    source.chmod(0o644)
    with pytest.raises(ValueError):
        signup.read_export(tmp_path,rev,"CA",DATE)
    copy=source.rename(folder/"alias")
    source.symlink_to(copy)
    with pytest.raises(OSError):
        signup.read_export(tmp_path,rev,"CA",DATE)



def test_owner_im_only_and_duplicate_receipt(service,monkeypatch):
    from tests.test_commands import message,deliver,bodies,GROUP_CHAT
    s=service
    w,fake,key,doc,log=simulation(s,monkeypatch)
    act(s,key,"grantDiscovery",**response(act(s,key,"discover")))
    incoming=[message("核查 X9 的 leads",mid="om_lead"+str(i),**kw)
              for i,kw in enumerate([{},{"chat":GROUP_CHAT},{"sender":"other"}])]
    s.transport.payloads={m["message_id"]:m for m in incoming}
    db=s.store.connection
    before=db.execute("SELECT count(*) FROM desk_local").fetchone()[0]
    db.execute("UPDATE inbox SET state='ignored' WHERE chat_id=?", ("oc_control",))
    deliver(s,incoming+[incoming[0]])
    assert db.execute("SELECT count(*) FROM desk_local").fetchone()[0]==before+1
    assert len(bodies(s,incoming[0]["message_id"]))==1
    assert "工作台排队" in bodies(s,incoming[0]["message_id"])[0]
    assert not fake.calls


def test_reread_after_confirmation_blocks_changed_export(service,monkeypatch):
    s=service
    w,fake,key,doc,log=simulation(s,monkeypatch)
    args=dict(site="CA",day=DATE)
    data=exported(act(s,key,"discover")["revision"])
    monkeypatch.setattr(signup,"read_export",lambda *a:data)
    a=act(s,key,"discover",**args)
    act(s,key,"resumeDiscovery",**response(a,**args))
    data["data"][0]["conversions"][0]["value"]="33"
    assert w.tick()["result"]=="blocked" and not fake.calls
    assert "已变化" in item(s,key)["summary"] and "33 条" not in item(s,key)["summary"]


def test_wiki_mapping_and_page_conflict():
    with pytest.raises(ValueError):
        lead_sources.mapping({"revision":2,"has_more":True},{"revision":2})
    assert not discovery.requested("别去查 X9 leads")
    assert not discovery.requested("核查 X9 X10 两款 leads")



def test_dedicated_event_does_not_consume_manual_table_or_model(service):
    from bridge import desk_flow, desk_inputs
    s=service
    owner,chat,scope = desk_flow.identity(s)
    db=s.store.connection
    db.execute("INSERT INTO desk_dataset VALUES(?,?,?,?)",("private",scope,json.dumps(
        dict(product="X9",site="CA",metric="广告归因",days={DATE:5})),time.time()))
    words="核查 X9 CA SignUp "+DATE
    info=dict(sender_id=owner,chat_id=chat)
    for message in (words,TARGET):
        assert "只读查证" in discovery.from_private(s,db,message,"id",info,time.time())
        with pytest.raises(ValueError,match="事件定义"):
            desk_inputs.automatic(db,scope,desk_inputs.query(message))
    assert not db.execute("SELECT 1 FROM tasks").fetchone()
    with pytest.raises(ValueError,match="专用事件"):
        desk_inputs.prepare(db,scope,dict(input=dict(kind="text",tracking=True)),dict(data="口头说明"))


def test_private_mac_deny_profile(tmp_path):
    import sys
    if sys.platform!="darwin":
        return
    from bridge.workbench import Workbench
    space=tmp_path/"space"
    run=tmp_path/"run"
    space.mkdir()
    run.mkdir()
    wb=Workbench({},workspace=space,cwd=space,work_root=tmp_path/"state",space_root=space.parent)
    wb.private_desk=True
    profile=wb._sandbox_profile(run).read_text()
    for name in (".lark-cli",".codex","FeishuPersonalAgent-Backups","Documents"):
        assert any("deny file-read*" in line and "/"+name+'"' in line for line in profile.splitlines())



def test_only_confirmed_user_identity_is_eligible():
    from bridge.identity.factory import can_read_owner_sources
    assert can_read_owner_sources(dict(target_open_id="synthetic"))
    for mode in ("bot","unknown"):
        assert not can_read_owner_sources(dict(target_open_id="synthetic",identity={"mode":mode}))



def test_generic_ad_rollup_needs_explicit_choice(service):
    from bridge import desk_flow
    s=service
    w,fake=consumer(s)
    _,_,scope=desk_flow.identity(s)
    db=s.store.connection
    db.execute("INSERT INTO desk_dataset VALUES(?,?,?,?)",("manual",scope,json.dumps(
        dict(product="X9",site="CA",metric="广告归因",days={DATE:5})),time.time()))
    key=post(s,"new",text=TARGET)["key"]
    assert w.tick()["result"]=="blocked"
    assert "事件定义" in item(s,key)["summary"] and not fake.calls
    manual=dict(source="manual",start=DATE,end=DATE,product="X9",site="CA",metric="广告归因")
    assert "合计 5 条" in act(s,key,"previewInput",**manual)["preview"]

