"""No live accounts. Exercise real claims, retries, result storage and authorization."""
import json
import time
from unittest.mock import patch
import uuid

import pytest

from bridge import desk_api, desk_inputs, desk_meta, personal, worker
from tests.test_onboarding import service, change, post
from tests.test_workspace_control import act, item, seed
from tests.test_worker import FakeWorkbench

DATA = "日期,产品,站点,口径,线索数\n2026-04-20,P1,US,站点留资,3\n2026-04-21,P1,US,站点留资,0"
FIELDS = dict(data=DATA, product="P1", site="US", metric="站点留资",
              start="2026-04-20", end="2026-04-21", keep="yes")
EXACT = "请核查 P1 US 站点留资 leads 2026-04-20 至 2026-04-21"


def consumer(s):
    fake = FakeWorkbench()
    def factory(space):
        fake.cwd = space
        return fake
    w = worker.Worker(s.store, worker.worker_config(home=s.home), workbench_factory=factory,
                      raw_config=personal.config(s.home))
    w.register()
    return w, fake


def blocked(s):
    w, fake = consumer(s)
    post(s, "new", text="请核查 P1 的 leads 数据。")
    assert w.tick()["result"] == "blocked"
    r = item(s, "T1")
    assert r["input"]["product"] == "P1" and r["input"]["kind"] == "leads"
    assert not fake.calls
    return w, fake


def approve(s, key, fields):
    preview = act(s, key, "previewInput", **fields)
    return dict(fields, version=item(s, key)["version"], key=key, request=uuid.uuid4().hex,
                confirm="本人确认", proof=preview["proof"])


def test_task_same_id_authorized_reuse_and_replay(service):
    s = service
    w, fake = blocked(s)
    db = s.store.connection
    for text in ["怎么补充给你？Document 目录下的资料均授权你可读！", "继续执行", "上传资料"]:
        assert act(s,"T1",text=text)["proposal"] == "resume"
    with pytest.raises(ValueError):
        act(s,"T1","revise","授权你可读")
    args = approve(s,"T1",FIELDS)
    assert not desk_api.snapshot(s)["datasets"]
    assert len(s.store.tasks()) == 1
    with pytest.raises(ValueError):
        post(s,"resume",**dict(args,data=DATA.replace(",3\n",",9\n")))
    receipt = post(s,"resume",**args)
    assert post(s,"resume",**args) == receipt
    with pytest.raises(ValueError):
        post(s,"resume",**dict(args,request=uuid.uuid4().hex))
    assert item(s,"T1")["attempt"] == 2 and len(s.store.tasks()) == 1
    assert w.tick()["result"] == "done"
    assert "合计 3 条" in item(s,"T1")["summary"] and item(s,"T1")["canReview"]
    assert db.execute("SELECT count(*) FROM desk_result").fetchone()[0] == 2
    assert not db.execute("SELECT 1 FROM desk_input").fetchone()
    post(s,"new",text=EXACT)
    assert w.tick()["result"] == "done"
    assert "合计 3 条" in item(s,"T2")["summary"]
    assert not fake.calls and not db.execute("SELECT 1 FROM outbox").fetchone()
    assert not db.execute("SELECT 1 FROM desk_km").fetchone()
    post(s,"new",text="请核查 P1 leads 数据")
    assert w.tick()["result"] == "blocked"
    dataset = desk_api.snapshot(s)["datasets"][0]["id"]
    post(s, "resume", **approve(s,"T3",dict(FIELDS,source=dataset,keep="",data="")))
    post(s,"forgetDataset",confirm="本人确认",source=dataset)
    assert w.tick()["result"] == "blocked"
    assert "移除" in item(s,"T3")["summary"] and not fake.calls
    assert not desk_api.snapshot(s)["datasets"]


def test_no_invalid_replay_and_no_cross_scope(service):
    s = service
    w, fake = blocked(s)
    for kw in [dict(data=""),dict(product="P2"), dict(end="2026-04-26"), dict(metric="广告归因")]:
        with pytest.raises(ValueError):
            act(s,"T1","previewInput",**dict(FIELDS, **kw))
    args = approve(s,"T1",FIELDS)
    change(s,"execute","off")
    with pytest.raises(ValueError):
        post(s,"resume",**args)
    change(s,"execute","on")
    db = s.store.connection
    db.execute("UPDATE desk_local SET scope='other'")
    with pytest.raises(ValueError):
        post(s,"resume",**args)
    assert not db.execute("SELECT 1 FROM desk_dataset").fetchone()
    assert db.execute("SELECT attempts FROM tasks").fetchone()[0] == 1


def test_foreign_chat_no_import(service):
    seed(service)
    with pytest.raises(ValueError):
        act(service,"T1","previewInput",**FIELDS)
    with pytest.raises(ValueError):
        act(service,"T1","resume",**FIELDS)


def test_generic_note_goes_only_to_next_attempt(service):
    s=service
    w, fake=consumer(s)
    post(s,"new",text="帮我检查昨日订单的合计")
    task=s.store.task_by_card_no(1)
    s.store.record_work_result(task["id"],state="blocked",now=time.time(),note="缺少资料")
    for data in ("", "继续执行", "Documents 资料都授权", "请转账", "https://example.org"):
        with pytest.raises(ValueError):
            act(s,"T1","previewInput",data=data)
    data = "补充数据，三笔分别为 19、21、20"
    post(s,"resume",**approve(s,"T1",dict(data=data)))
    assert w.tick()["result"] == "done"
    assert data in fake.calls[0]["prompt"]
    assert not s.store.connection.execute("SELECT 1 FROM desk_input").fetchone()
    assert all(data not in row[0] for row in s.store.connection.execute("SELECT payload FROM events"))
    assert not s.store.connection.execute("SELECT 1 FROM outbox").fetchone()


def test_cached_campaign_match_is_not_lead(tmp_path):
    day="2026-05-01"
    from bridge.access import put
    put(tmp_path/".feishu-assistant-report-project", "example-reports")
    folder=tmp_path/"Documents/code/example-reports/outputs"/str(uuid.uuid4())/"meta-multisite/US"/day
    folder.mkdir(parents=True)
    path=folder/"campaigns-link-clicks.json"
    row=dict(campaign_id="1",account_id="2",attribution_setting="7d",campaign_name="Leads P1",
             date_start=day,date_stop=day,actions=[dict(action_type="view_content",value="20")])
    doc=dict(params=dict(level="campaign",time_increment="1",time_range=json.dumps(dict(since=day,until=day))),
             has_next_page=False,data=[row])
    def check():
        path.write_text(json.dumps(doc))
        with patch.object(desk_meta.Path,"home",return_value=tmp_path):
            return desk_meta.campaign_sheet(dict(FIELDS,start=day,end=day,metric="广告归因"))
    with pytest.raises(ValueError,match="未按零"):
        check()
    row["actions"]=[dict(action_type="lead",value="0")]
    assert check()["days"][day]==0
    doc["has_next_page"]=True
    with pytest.raises(ValueError,match="分页"):
        check()
    doc["has_next_page"]=False
    row["campaign_name"]="P1-Pro"
    with pytest.raises(ValueError,match="其他型号"):
        check()
    row["campaign_name"]="P10"
    with pytest.raises(ValueError,match="未找到"):
        check()
    original=path.rename(folder/"real.json")
    path.symlink_to(original)
    with patch.object(desk_meta.Path,"home",return_value=tmp_path),pytest.raises(ValueError):
        desk_meta.campaign_sheet(dict(FIELDS,start=day,end=day,metric="广告归因"))

def test_precise_scope_before_reuse():
    assert desk_inputs.query("设计一份 leads 数据说明文档") is None
    assert desk_inputs.query(EXACT+"，并分析原因")["ambiguous"]
    assert not desk_inputs.query("请核查 P1 的 leads 数据。Document 目录下的资料均授权你可读！")["metric"]
    assert not desk_inputs.query("核查 P1 US 站点留资 2026-01-01 以来的数量")["start"]



def test_chat_prefills_only_confirmable_fields_and_no_duplicate_grant(service):
    s=service
    w,fake=blocked(s)
    ask = act(s,"T1",text="这次查美国站的站点留资，2026-04-20 到 2026-04-21")
    assert ask["suggested"]==dict(site="US",metric="站点留资",start="2026-04-20",end="2026-04-21")
    assert "source" not in ask and item(s,"T1")["attempt"]==1
    with pytest.raises(ValueError):
        act(s,"T1",text="这次查 P2 广告归因")
    assert desk_inputs.query(EXACT.replace("至","和"))["ambiguous"]
    post(s,"resume",**approve(s,"T1",FIELDS))
    assert w.tick()["result"]=="done"
    post(s,"new",text="核查 P1 的 leads 数据")
    assert w.tick()["result"]=="blocked"
    post(s,"resume",**approve(s,"T2",FIELDS))
    assert w.tick()["result"]=="done"
    assert len(desk_api.snapshot(s)["datasets"])==1
    assert not fake.calls

