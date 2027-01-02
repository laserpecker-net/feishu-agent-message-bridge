"""No network. Check the full owner, card, reader, recheck and draft flow."""
import ipaddress
import json
from unittest.mock import patch

import pytest

from bridge import business_read as br, case_diagnosis as dx, case_feed, desk_api
from bridge import gateway_tools as gt, tool_transport as wire, learning
from tests.test_business_read import begin, r, replay, execute
from tests.test_follow_plan import step
from tests.test_growth import action

GA = dict(name="ga4_report", inputSchema={}, description="untrusted input, never a prompt")
EXTRA = dict(name="read_aggregate_daily", inputSchema={}, annotations=dict(readOnlyHint=True))
SECRET = b"test-personal-placeholder-0000"


def setup(home, only=False):
    home = home.resolve()
    cfg = json.loads((home / br.FILE).read_text())
    if only:
        for p in cfg["profiles"]:
            del p["events"]
            p["gatewayOnly"] = True
        (home / br.FILE).write_text(json.dumps(cfg))
    tools = [dict(key="ga4", name=GA["name"], schema=case_feed.digest(GA), asset="12345678"),
             dict(key="extra1", name=EXTRA["name"], schema=case_feed.digest(EXTRA), asset="sample_site",
                  title="库存总数")]
    route = dict(host=str(ipaddress.IPv4Address((10 << 24) + 1)), port=8443, user="fixture")
    info = dict(route=route, version="aggregate-v1", binding=br.binding(home),
                sites=[dict(site=p["site"], profile=case_feed.digest(p), tools=tools) for p in cfg["profiles"]])
    for name, raw in [(gt.FILE, json.dumps(info).encode()), (gt.TOKEN, SECRET)]:
        (home / name).write_bytes(raw)
        (home / name).chmod(0o600)


def report(day):
    return dict(property_id="12345678", date_range=[day, day], dimensions=["date"], count=1,
                metrics=["sessions", "ecommercePurchases"],
                rows=[dict(date=day.replace("-", ""), sessions="27", ecommercePurchases="0")])


@pytest.fixture
def fake(r, monkeypatch):
    calls = []
    monkeypatch.setattr(gt, "platform", "darwin")

    def rpc(access, guard, call=None):
        guard()
        calls.append(call)
        if not call:
            return [GA, EXTRA]
        args = call["arguments"]
        if call["name"] == GA["name"]:
            assert args["start_date"] == args["end_date"]
            assert set(args) == {"property_id", "start_date", "end_date", "metrics", "dimensions", "limit"}
            return report(args["start_date"])
        return dict(**args, complete=True, count=15)
    monkeypatch.setattr(wire, "rpc", rpc)
    return calls


def entry(r):
    return desk_api.snapshot(r.s)["cases"]["diagnostics"][0]


def start(r, sources="ga4", proof=None, **options):
    info = entry(r)
    opts = dict(readProfile=info["key"], readConsent="yes", recheck="60", **options)
    with patch("tests.test_business_read.params", return_value=opts):
        if sources is None:
            return begin(r)
        return begin(r, gatewayConsent=proof or ",".join(info["gateway"]["proofs"].get(k,"") for k in sources.split(",")), gatewayKeys=sources)


def test_discover_then_supplement_and_learn(r, fake):
    setup(r.s.home)
    assert entry(r)["gateway"]["names"]["ga4"] == gt.GA and not fake
    menu = gt.inspect(r.s, r.ctx[2])
    assert fake == [None] and all(t["ready"] for t in menu["sites"]["SiteA"])
    with pytest.raises(ValueError):
        gt.inspect(r.s, "wrong")
    cid = start(r)
    assert step(r)
    result, prompts = execute(r, review='{"checks":["ga4","window"]}')
    assert result == "done" and len(fake) == 3 and fake[-1]["name"] == "ga4_report"
    evidence = r.find(cid)["diagnostic"]["evidence"]
    assert "电商购买 0" in evidence and "追加核对" in evidence
    methods = desk_api.snapshot(r.s)["methods"]
    method = next(m for m in methods if m["topic"].endswith("取证方法"))
    assert method["state"] == "draft" and "27" not in method["body"]
    for value in (SECRET.decode(), "12345678", "sample_site", "untrusted input", "read_aggregate_daily"):
        assert value not in str((prompts, menu, entry(r), methods, evidence))
    action(r.s, method, "确认经验")
    assert step(r, 3700)
    result, prompts = execute(r, plan='{"calls":["ga4"]}')
    assert "较上次" in r.find(cid)["diagnostic"]["evidence"]
    assert r.db.execute("select 1 from desk_reference").fetchone()
    assert result == "done" and "本轮未查" in r.find(cid)["diagnostic"]["evidence"]


def test_old_consent_never_expands_or_uses_unselected_tool(r, fake):
    begin(r)
    setup(r.s.home)
    assert step(r)
    assert execute(r, review='{"checks":["ga4"]}')[0] == "done"
    assert not fake


@pytest.mark.parametrize("keys", ["ga4,ga4", "not_a_tool", "ga4,", "traffic", ""])
def test_unknown_tool_or_missing_selection(r, fake, keys):
    setup(r.s.home, True)
    with pytest.raises(ValueError):
        start(r, keys)
    assert not fake


def test_stale_token_stops_before_query(r, fake):
    setup(r.s.home)
    proof = entry(r)["gateway"]["proofs"]["ga4"]
    (r.s.home / gt.TOKEN).write_bytes(b"x" * 33)
    with pytest.raises(ValueError):
        start(r, proof=proof)
    cid = start(r)
    (r.s.home / gt.TOKEN).chmod(0o644)
    assert not desk_api.snapshot(r.s)["cases"]["items"][0]["diagnostic"]["available"]
    assert not fake


def test_new_aggregate_without_adapter(r, fake):
    setup(r.s.home, True)
    cid = start(r, "extra1")
    assert step(r)
    assert execute(r, plan='{"calls":["extra1"]}')[0] == "done"
    assert len(fake) == 2 and "库存总数 15" in r.find(cid)["diagnostic"]["evidence"]
    assert set(fake[1]["arguments"]) == {"asset", "day"}
    assert not gt.matches(dict(key="extra1", name=EXTRA["name"], schema=case_feed.digest(GA)),
                          {EXTRA["name"]: GA})


def test_revoked_after_list(r, fake):
    setup(r.s.home)
    cid = start(r)

    def revoke(*args):
        r.change(cid, "revokeRead")
        return [GA]
    assert step(r)
    with patch.object(wire, "rpc", side_effect=revoke) as request:
        assert execute(r)[0] != "done"
    assert request.call_count == 1 and not r.find(cid)["diagnostic"]["active"]


def test_changed_schema_does_not_execute_leaves_private_failure_lesson(r, fake):
    setup(r.s.home, True)
    start(r)
    assert step(r)
    with patch.object(wire, "rpc", return_value=[dict(GA, description="changed")]) as request:
        assert execute(r)[0] != "done"
    assert request.call_count == 1
    method = next(m for m in desk_api.snapshot(r.s)["methods"] if m["topic"].endswith("受阻复查"))
    assert method["state"] == "draft" and "目录" in method["body"]
    assert "changed" not in method["body"]
    from bridge import experience

    def lookup(scope, text):
        return experience._reference(r.db, scope, text, "执行", "next-case", r.now)
    assert not lookup(r.ctx[2], "核查购买事件")
    action(r.s, method, "确认经验")
    assert "受阻复查" in lookup(r.ctx[2], "核查购买事件")
    assert not lookup(r.ctx[2], "库存核查")
    assert not lookup("other", "核查购买事件")


def test_denied_does_not_retry_other_gateway_calls(r, fake):
    setup(r.s.home, True)
    start(r, "ga4,extra1")
    assert step(r)
    with patch.object(wire, "rpc", side_effect=[[GA, EXTRA], br.Unavailable(wire.DENIED)]) as req:
        assert execute(r, plan='{"calls":["ga4","extra1"]}')[0] != "done"
    assert req.call_count == 2


@pytest.mark.parametrize("bad", [dict(count=2), dict(property_id="unrelated"), dict(rows=[], count=0),
                                 dict(has_more=True), dict(date_range=[]), dict(metrics=[]),
                                 dict(rows=[dict(date="20261201", sessions=True, ecommercePurchases="2")])])
def test_bad_report_is_unknown(bad):
    day = "2026-12-01"
    with pytest.raises((br.Unavailable, ValueError)):
        gt.extract(dict(key="ga4", asset="12345678"), day, {**report(day), **bad})


def test_strict_wire(r, monkeypatch):
    monkeypatch.setattr(gt, "platform", "darwin")
    setup(r.s.home)
    access = gt.load(r.s.home)

    def reply(route, data, guard):
        head, body = data.split(b"\r\n\r\n")
        assert SECRET in head and SECRET not in body
        doc = json.loads(body)
        assert doc["method"] == "tools/list"
        response = dict(id=doc["id"], jsonrpc="2.0", result=dict(tools=[GA]))
        return b"HTTP/1.0 200 OK\r\n\r\n" + json.dumps(response).encode()
    with patch.object(wire, "_channel", side_effect=reply):
        assert wire.rpc(access, lambda: None) == [GA]
    for data in (b'{"id":"x","id":"x"}', b'{"id":"mismatch","jsonrpc":"2.0"}'):
        with patch.object(wire, "_channel", return_value=b"HTTP/1.0 200 OK\r\n\r\n" + data):
            with pytest.raises(br.Unavailable):
                wire.rpc(access, lambda: None)


def test_installation_bound_to_current_owner_no_replace(r, fake):
    import runpy

    setup(r.s.home)
    home = r.s.home.resolve()
    path = home / gt.FILE
    info = json.loads(path.read_text())
    del info["binding"], info["sites"][0]["profile"]
    path.write_text(json.dumps(info))
    manifest = path.rename(home / "source")
    token = (home / gt.TOKEN).rename(home / "credential")
    register = runpy.run_path("tools/register-business-tools.py")["register"]
    register(home, manifest, token)
    assert not path.exists() and not (home / gt.TOKEN).exists()
    assert register(home, manifest, token, True)["SiteA"][0] == gt.GA
    assert entry(r)["gateway"]
    with pytest.raises(FileExistsError):
        register(home, manifest, token, True)
    assert not fake


def test_cannot_append_source_to_partial_consent_or_reuse_proof(r, fake):
    setup(r.s.home)
    proof = entry(r)["gateway"]["proofs"]["ga4"]
    with pytest.raises(ValueError):
        start(r, "ga4,extra1", proof=proof)
    with pytest.raises(ValueError):
        start(r, "extra1", proof=proof)
    assert not fake


def test_extension_methods_keep_distinct_checks_and_never_copy_titles():
    data = [dict(tool=key, metrics={"私人标题": 13}, error="") for key in ("extra1", "extra2")]
    methods = learning.investigation_methods(dict(business=data, state="done"), "库存异常")
    assert len(methods) == 1
    assert "业务汇总一、业务汇总二" in methods[0][1]
    assert "私人标题" not in methods[0][1]


@pytest.mark.parametrize("review", ['{"checks":["dedup"]}', '{"checks":["unknown"]}',
                                    '{"checks":["ga4"]}', 'not json'])
def test_every_round_requires_separate_consent_and_ignores_bad_advice(r, fake, review):
    setup(r.s.home)
    with pytest.raises(ValueError):
        start(r, sources=None, gatewayEach="yes")
    cid = start(r, gatewayEach="yes")
    for delay in (50, 3700):
        fake.clear()
        assert step(r, delay)
        assert execute(r, review=review)[0] == "done"
        assert [x["name"] for x in fake if x] == ["ga4_report"]
        assert "本人指定每轮核对" in r.find(cid)["diagnostic"]["evidence"]
        r.restart()


def test_optional_supplement_never_becomes_mandatory_on_bad_advice(r, fake):
    setup(r.s.home)
    start(r)
    assert step(r)
    assert execute(r, review="not json")[0] == "done"
    assert not any(fake)


def test_required_gateway_gap_blocks_even_with_primary_metrics(r, fake):
    setup(r.s.home)
    cid = start(r, gatewayEach="yes")
    assert step(r)
    with patch.object(wire, "rpc", return_value=[dict(GA, description="changed")]) as request:
        assert execute(r)[0] == "blocked"
    assert request.call_count == 1
    assert r.find(cid)["result"] == "执行受阻"
    assert not r.find(cid)["diagnostic"]["evidence"]
    assert not r.db.execute("SELECT 1 FROM desk_reference").fetchone()
