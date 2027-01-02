"""No real logins, network, browser or billing in these tests."""

import datetime as dt
import json
from unittest.mock import patch

import pytest

from bridge import business_read as br, case_diagnosis as dx, desk_api, event_manager as em
from tests.test_business_read import r, begin, execute, replay
from tests.test_follow_plan import step


def setup_sites(r):
    path = r.s.home / br.FILE
    cfg = json.loads(path.read_text())
    secret = (r.s.home / "business" / "fixture").resolve()
    secret.write_text("demo")
    secret.chmod(0o600)
    cfg["profiles"] = [dict(site="SiteA", zone="UTC", day="recent", account="act_12345",
                            additional=[dict(account="act_54321", zone="Asia/Shanghai")],
                            pixel="111111", metaFile=str(secret), business="222222", managerZone="Asia/Shanghai")]
    path.write_text(json.dumps(cfg))
    return path


def replies(profile, path, params, guard):
    guard()
    if path.endswith("/stats"):
        raise br.Unavailable("缺统计权限")
    if path == "111111":
        return {"id": path}
    if path.endswith("/insights"):
        if path.startswith("act_54321"):
            return dict(data=[])
        win = json.loads(params["time_range"])
        fields = [{"action_type": "purchase", "value": "3"}, {"action_type": "omni_purchase", "value": "5"}]
        if win["since"] != win["until"]:
            fields.append({"action_type": "offsite_conversion.fb_pixel_purchase", "value": "7"})
        return dict(data=[dict(account_id="12345", impressions="0", actions=fields,
                               date_start=win["since"], date_stop=win["until"])])
    return dict(id=path, timezone_name="UTC" if path == "act_12345" else "Asia/Shanghai")


def past(n):
    return (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=n)).isoformat()


def permissions():
    return dict(managerConsent="yes", compareConsent="yes", fromDay=past(18), toDay=past(4))


PLAN = '{"calls":["ads","pixel"]}'


def test_permissions_are_separate_and_stable_after_restart(r):
    setup_sites(r)
    with patch.object(br, "graph", side_effect=replies) as graph, patch.object(
        em, "perform", side_effect=AssertionError
    ):
        cid = begin(r)
        assert step(r) and execute(r, plan=PLAN)[0] == "done"
        assert graph.call_count == 6
        s = r.find(cid)["diagnostic"]["evidence"]
        assert "普通购买参考 3" in s and "全渠道购买参考 5" in s and "网站购买归因 3" not in s
        assert "无报表行" in s and "广告对照期" not in s


def test_approved_gap_drives_next_read_and_original_scope_recheck(r):
    setup_sites(r)
    assert len(desk_api.snapshot(r.s)["cases"]["diagnostics"]) == 28
    chart = {"浏览器 Purchase": 2, "服务端 Purchase": 3}
    with patch.object(em, "marker", return_value=[1]), patch.object(
        em, "perform", return_value=chart
    ) as opened, patch.object(br, "graph", side_effect=replies) as graph:
        cid = begin(r, **permissions())
        r.restart()
        assert step(r) and execute(r, plan=PLAN)[0] == "done"
        proof = r.find(cid)["diagnostic"]["evidence"]
        assert opened.call_count == 1 and graph.call_count == 10
        assert "不能相加" in proof and "主账户对照期能读到网站购买" in proof
        assert "网站购买归因 7" in proof and "网站购买归因" not in json.loads(dx.active(r.db, cid)["last"])
        r.change(cid, "recheckRead")
        with pytest.raises(ValueError):
            r.change(cid, "recheckRead")
        assert step(r) and execute(r, plan=PLAN)[0] == "done"
        assert "网站购买归因 7（较上次" not in r.find(cid)["diagnostic"]["evidence"]
        r.change(cid, "revokeRead")
        with pytest.raises(ValueError):
            r.change(cid, "recheckRead")
        assert not step(r, 4100)
        assert opened.call_count == 2


@pytest.mark.parametrize("override", [
    dict(compareConsent=""), dict(toDay=past(0)), dict(fromDay=past(80)),
    dict(fromDay=past(49)), dict(fromDay=past(1)), dict(managerConsent="auto"),
])
def test_bad_options_are_atomic(r, override):
    setup_sites(r)
    with patch.object(em, "marker", return_value=[1]), pytest.raises(ValueError):
        begin(r, **{**permissions(), **override})
    assert not r.panel()["items"]


def test_unregistered_manager_or_extra_tool_request_fails(r):
    with pytest.raises(ValueError):
        begin(r, managerConsent="yes")
    setup_sites(r)
    begin(r)
    assert step(r)
    with patch.object(br, "perform", side_effect=AssertionError):
        assert execute(r, plan='{"calls":["ads","pixel","manager"]}')[0] == "blocked"


def test_no_further_read_when_primary_evidence_sufficient():
    rows = [dict(tool="ads", metrics={"购买字段缺失账户": 0}), dict(tool="pixel", metrics={"Purchase 接收": 0})]
    with patch.object(br, "perform", side_effect=AssertionError):
        dx.investigate({"options": {"compare": ["a", "b"], "manager": [1]}}, rows, lambda: None)


def test_chart_window_only_selected_hours_and_no_duplicate_or_missing_values():
    p = dict(day="2025-01-03", config=dict(zone="EST", managerZone="Asia/Shanghai"))
    s, e, _, _ = em.window(p)
    hour = int(s.timestamp())
    rows = [[hour-3600, 99, 99], [hour, 1, 2], [hour+3600, 1, 0], [int(e.timestamp()), 90, 88]]
    m = em.chart(dict(rows=rows), p)
    assert m["浏览器 Purchase"] == m["服务端 Purchase"] == m["有记录的小时数"] == 2
    for bad in (rows[:1], rows * 2, [[hour+5, 1, 0]], [[hour, False, 1]], [[hour, 1, -1]]):
        with pytest.raises(br.Unavailable):
            em.chart(dict(rows=bad), p)


def test_invalid_account_map_or_zone_no_authorization(r):
    f = setup_sites(r)
    config = json.loads(f.read_text())
    config["profiles"][0]["additional"][0]["account"] = "act_12345"
    f.write_text(json.dumps(config))
    assert not dx.menu(r.s.home, r.now)


def test_manager_binary_change_blocks_before_launch():
    p = {"config": {}, "options": {"manager": [1]}}
    with patch.object(em, "marker", return_value=[2]), patch.object(em.subprocess, "Popen", side_effect=AssertionError):
        with pytest.raises(br.Unavailable):
            em.perform(p, lambda: None)


def test_same_named_source_fields_keep_independent_comparisons():
    def row(tool, total):
        return dict(tool=tool, metrics={"浏览器 Purchase": total, "服务端 Purchase": total}, error="")
    old = dx.evidence([row("events", 8), row("manager", 2)])
    current = [row("events", 7), row("manager", 4)]
    report = dx.render({"label": "fixture"}, current, old, [])
    assert "浏览器 Purchase 7（较上次 -1）" in report
    assert "浏览器 Purchase 4（较上次 +2）" in report
    assert "未列时段未知" in report


def test_single_ad_account_also_supports_contrast(r):
    path = setup_sites(r)
    data = json.loads(path.read_text())
    p = data["profiles"][0]
    for key in ("additional", "business", "managerZone"):
        del p[key]
    p["day"] = "today"
    path.write_text(json.dumps(data))
    opts = desk_api.snapshot(r.s)["cases"]["diagnostics"]
    assert opts[0]["ads"] and "pageZone" not in opts[0]
    cid = begin(r, compareConsent="yes", fromDay=past(4), toDay=past(1))
    assert "广告对照" in r.find(cid)["diagnostic"]["label"]


def test_evidence_sentences_do_not_turn_independent_counts_into_missing_means_zero():
    from bridge.case_evidence import review
    readings = [
        dict(tool="ads", metrics={"购买字段缺失账户": 1}, error="缺少网站购买归因字段"),
        dict(tool="manager", metrics={"覆盖": "图表所列小时，非整日证明", "浏览器 Purchase": 2,
                                      "服务端 Purchase": 2}, error=""),
        dict(tool="compare", metrics={"网站购买归因": 7, "购买字段缺失账户": 0}, error=""),
    ]
    report = dx.render({"label": "SiteA"}, readings, {}, ["access", "window"])
    assert not review("核查归因", report)["issues"]
    assert review("核查归因", report + "\n广告字段缺失证明成交为零。")["issues"]


@pytest.mark.parametrize("reason,expected", [
    ("identity", em.NOT_READY), ("loading", em.LOADING), ("date", "日期范围"), ("chart", "分端小时数据"), ("format", em.UNKNOWN), ("missing", "购物行"),
])
def test_manager_failure_cause_is_preserved(reason, expected):
    with pytest.raises(br.Unavailable, match=expected):
        em.report({"reason": reason}, {})
    report = dx.render({"label": "fixture"}, [dict(tool="manager", metrics={}, error=expected)], {}, ["access"])
    assert "接口权限" not in report and expected in report


def test_no_report_row_still_allows_opted_in_field_check():
    for options, calls in [({}, 0), ({"compare": ["a", "b"]}, 1)]:
        rows = [dict(tool="ads", metrics={}, error="账户1 UTC 无报表行")]
        with patch.object(br, "perform") as read:
            dx.investigate({"options": options}, rows, lambda: None)
            assert read.call_count == calls


def test_control_period_alone_cannot_complete_or_arm_recheck(r):
    path = setup_sites(r)
    data = json.loads(path.read_text())
    p = data["profiles"][0]
    for key in ("additional", "pixel", "business", "managerZone"):
        del p[key]
    path.write_text(json.dumps(data))
    cid = begin(r, compareConsent="yes", fromDay=past(5), toDay=past(3))
    def one_window(profile, path, params, guard):
        if path.endswith("/insights"):
            win = json.loads(params["time_range"])
            if win["since"] == win["until"]:
                return dict(data=[])
        return replies(profile, path, params, guard)
    assert step(r)
    with patch.object(br, "graph", side_effect=one_window) as graph:
        state, prompts = execute(r, plan='{"calls":["ads"]}')
    assert state == "blocked" and len(prompts) == 1 and graph.call_count == 4
    row = dx.active(r.db, cid)
    assert not row["due"] and not row["last"]
    assert not step(r, 3700)
    with pytest.raises(ValueError, match="原范围"):
        dx.finish(r.db, {}, dict(business=[dict(tool="compare", metrics={"展示": 8})]), r.now)
