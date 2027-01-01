"""Bounded backend reads with synthetic fixture credentials. No network or business data."""

import datetime as dt
import json
import time
from dataclasses import replace
from unittest.mock import patch

import pytest

from bridge import business_read as br, case_diagnosis as dx, desk_api
from tests.test_casework import replay as replay
from tests.test_follow_plan import start, step, runner, GOAL


def provision(r):
    home = r.s.home.resolve()
    directory = home / "business"
    directory.mkdir()
    events = directory / "snapshot"
    day = dt.datetime.now(dt.timezone.utc).date().isoformat()
    events.write_text(
        json.dumps(
            dict(
                site="SiteA",
                zone="UTC",
                day=day,
                at=int(time.time()),
                complete=True,
                browser=2,
                server=3,
                ignored="never-include",
            )
        )
    )
    events.chmod(0o600)
    p = dict(site="SiteA", zone="UTC", day=day, events=str(events))
    profile = home / br.FILE
    profile.write_text(json.dumps(dict(binding=br.binding(home), version=br.VERSION, profiles=[p])))
    profile.chmod(0o600)
    return profile, events


@pytest.fixture
def r(replay):
    with (
        patch("bridge.company.ready"),
        patch("bridge.knowledge_sync._request", side_effect=AssertionError),
        patch("http.client.HTTPSConnection", side_effect=AssertionError),
    ):
        provision(replay)
        yield replay
        assert not replay.db.execute("SELECT 1 FROM desk_km").fetchone()


def params(r):
    entry = desk_api.snapshot(r.s)["cases"]["diagnostics"][0]
    assert {"key", "tools", "label"} <= set(entry) <= {"key", "tools", "label", "site", "date", "ads", "pageZone"}
    return dict(readProfile=entry["key"], readConsent="yes", recheck="60")


def begin(r, **override):
    key = r.call("people", term="同事甲")["choices"][0]["key"]
    ref = r.call("preview", key=key)["messages"][-1]["ref"]
    return r.call(
        "start",
        key=key,
        ref=ref,
        text=GOAL,
        mode="auto",
        autoConsent="yes",
        keyword="站甲",
        confirm="yes",
        **{**params(r), **override},
    )["id"]


def execute(r, *, before_review=None, plan='{"calls":["events"]}', review='{"checks":["dedup","window"]}'):
    w, fake = runner(r)
    w.now = lambda: r.now
    prompts = []

    def model(prompt, **kw):
        prompts.append(prompt)
        if len(prompts) == 2 and before_review:
            before_review()
        return replace(fake.result, text=plan if len(prompts) == 1 else review)

    fake.run = model
    answer = w.tick()
    return answer["result"], prompts


def test_dual_phase_and_scheduled_check(r):
    cid = begin(r)
    assert step(r)
    result, prompts = execute(r)
    assert result == "done" and len(prompts) == 2
    assert "浏览器 Purchase" in prompts[1] and "never-include" not in prompts[1]
    assert str(r.s.home) not in prompts[1]
    card = r.find(cid)
    assert "浏览器 Purchase 2" in card["diagnostic"]["evidence"]
    assert "计划复验" in card["diagnostic"]["next"]
    assert not step(r, 200)
    r.restart()
    assert step(r, 3600)
    assert not step(r)
    result, _ = execute(r)
    assert result == "done"
    assert "较上次 +0" in r.find(cid)["diagnostic"]["evidence"]
    assert not step(r, 4000)
    assert r.find(cid)["rounds"] == 2
    assert not r.db.execute("SELECT 1 FROM desk_method WHERE body LIKE '%SiteA%'").fetchone()


def test_simultaneous_timer_and_message(r):
    cid = begin(r)
    assert step(r) and execute(r)[0] == "done"
    r.add("extra", "站甲 请求复核", 3601, parent="a")
    assert step(r, 3600)
    assert not step(r)
    assert execute(r)[0] == "done"
    assert not step(r, 120)
    assert r.find(cid)["rounds"] == 2


def test_added_consent_and_revocation(r):
    cid = start(r)
    assert r.find(cid)["diagnostic"] is None
    r.change(cid, "diagnose", **params(r))
    assert step(r)
    with pytest.raises(ValueError):
        r.change(cid, "diagnose", **params(r))
    assert execute(r, before_review=lambda: r.change(cid, "revokeRead"))[0] == "blocked"
    d = r.find(cid)["diagnostic"]
    assert not d["active"] and not d["evidence"]
    assert not step(r, 4000)


def test_revoke_or_pause_stops_queued_calls(r):
    cid = begin(r)
    assert step(r)
    r.change(cid, "pause")
    r.change(cid, "resume")
    assert not r.find(cid)["diagnostic"]["active"]
    assert execute(r) == ("blocked", [])


@pytest.mark.parametrize("bad", [dict(readProfile="different"), dict(readConsent=""), dict(recheck="-2")])
def test_bad_consent_rolls_back_everything(r, bad):
    with pytest.raises(ValueError):
        begin(r, **bad)
    assert not r.panel()["items"]


@pytest.mark.parametrize("recheck", ["0", "60"])
def test_read_configuration_change_blocks_inflight(r, recheck):
    begin(r, recheck=recheck)
    assert step(r)
    path = r.s.home / br.FILE
    p = json.loads(path.read_text())
    p["profiles"][0]["site"] = "SiteB"
    path.write_text(json.dumps(p))
    assert execute(r) == ("blocked", [])
    diag = desk_api.snapshot(r.s)["cases"]["items"][0]["diagnostic"]
    assert "撤销" in diag["next"] and diag["active"] and not diag["available"]


@pytest.mark.parametrize(
    "plan",
    [
        '{"calls":["events","bash"]}',
        '{"calls":["events","events"]}',
        '{"calls":["events"],"url":"invalid"}',
        "not a plan",
    ],
)
def test_cli_has_no_authority_to_change_query(r, plan):
    cid = begin(r)
    assert step(r)
    with patch.object(br, "perform", side_effect=AssertionError):
        state, requests = execute(r, plan=plan)
    assert state == "blocked" and len(requests) == 1
    assert not r.find(cid)["diagnostic"]["evidence"]


def test_untrusted_file_or_scope_is_rejected(r):
    profile = r.s.home / br.FILE
    path = r.s.home / "business" / "snapshot"
    path.write_text(path.read_text().replace("SiteA", "SiteB"))
    p = br.profiles(r.s.home, r.now, with_secrets=True)[0]
    row = br.perform(p, "events", lambda: None)
    assert row["error"] and not row["metrics"]
    path.unlink()
    path.symlink_to(profile)
    assert not br.perform(p, "events", lambda: None)["metrics"]
    profile.chmod(0o644)
    assert not dx.menu(r.s.home, r.now)


@patch.object(br, "credential", return_value="Client-Id=fixture\nClient-Secret=fixture")
def test_fixed_graphql_aggregates_no_customer_detail(_credential):
    p = dict(
        config=dict(shop="fixture.myshopify.com", zone="UTC"),
        files={"shopFile": b"Client-Id=fixture\nClient-Secret=fixture"},
        day="2025-01-14",
        allowed=["orders"],
    )
    for precision in ("EXACT", "AT_LEAST"):
        with patch.object(
            br,
            "request",
            side_effect=[
                dict(access_token="temporary"),
                {"data": {"ordersCount": {"count": 0, "precision": precision}}},
            ],
        ) as send:
            row = br.perform(p, "orders", lambda: None)
        assert bool(row["metrics"]) == (precision == "EXACT")
        body = json.loads(send.call_args[0][-1])
        assert "ordersCount" in body["query"] and "customer" not in body["query"]
        assert "2025-01-15" in body["variables"]["q"] and "2025-01-14" in body["variables"]["q"]


def test_pixel_activity_and_permission_are_separate():
    p = dict(config=dict(pixel="12345", zone="UTC"), day="2025-01-14", allowed=["pixel"])
    with patch.object(
        br,
        "graph",
        side_effect=[dict(id="12345", last_fired_time="2025-01-14T10:00:00Z"), br.Unavailable("权限不足")],
    ):
        row = br.perform(p, "pixel", lambda: None)
    assert set(row["metrics"]) == {"最近任意事件"} and "权限" in row["error"]


def test_ads_empty_wrong_zone_and_missing_purchase_are_not_zero():
    p = dict(config=dict(account="act_12345", zone="UTC"), day="2025-01-14", allowed=["ads"])
    item = dict(account_id="12345", date_start=p["day"], date_stop=p["day"], impressions="0")
    for zone, entries in [("UTC", []), ("UTC", [item]), ("EST", [item])]:
        with patch.object(
            br, "graph", side_effect=[dict(id="act_12345", timezone_name=zone), dict(data=entries)]
        ):
            r = br.perform(p, "ads", lambda: None)
        assert r["error"] and "网站购买归因" not in r["metrics"]
        assert ("展示" in r["metrics"]) == bool(entries and zone == "UTC")


def test_local_evidence_window_requires_site_bound_exact_bytes(r):
    import hashlib
    from pathlib import Path

    p = br.profiles(r.s.home, r.now, with_secrets=True)[0]
    path = Path(p["config"]["events"])
    start = dt.datetime.fromisoformat(p["day"]).replace(tzinfo=dt.timezone.utc)
    if time.time() < start.timestamp() + 180:
        start -= dt.timedelta(days=1)
        p["day"] = start.date().isoformat()
    obj = dict(
        kind="historical",
        site="SiteA",
        day=p["day"],
        zone="UTC",
        begin=start.isoformat(),
        end=(start + dt.timedelta(seconds=60)).isoformat(),
        browser=1,
        server=1,
        evidence="0" * 64,
    )
    path.write_text(json.dumps(obj))
    p["config"]["sample"] = hashlib.sha256(path.read_bytes()).hexdigest()
    prior = br.perform(p, "events", lambda: None)
    assert prior["metrics"]["历史浏览器 Purchase"] == 1
    assert "历史样本" in dx.render(p, [prior], {}, ["events"])
    path.write_text(json.dumps(dict(obj, server=10)))
    assert not br.perform(p, "events", lambda: None)["metrics"]


def test_source_keys_never_read_on_behalf_of_panel(r):
    f = r.s.home / "business" / "source"
    f.write_text("fixture-read")
    f.chmod(0o600)
    file = r.s.home / br.FILE
    cfg = json.loads(file.read_text())
    cfg["profiles"][0].update(pixel="123456", metaFile=str(f.resolve()))
    file.write_text(json.dumps(cfg))
    original = br.private_file

    def pinned(path, **kw):
        if path == f.resolve():
            assert kw["stamp"]
        return original(path, **kw)

    with patch.object(br, "private_file", side_effect=pinned):
        cid = begin(r)
        assert r.find(cid)["diagnostic"]["active"]
        assert step(r)
    f.write_text("different")
    assert execute(r) == ("blocked", [])


def test_bad_business_operation_keeps_credentials_local(r):
    with patch.object(br, "request", side_effect=AssertionError):
        with pytest.raises(ValueError):
            br.perform({"allowed": ["orders"]}, "ads", lambda: None)


@pytest.mark.parametrize(
    "status,content",
    [
        (302, {}),
        (401, {}),
        (403, {}),
        (429, {}),
        (400, {"error": {"code": 100, "message": "permission denied"}}),
        (200, {"error": {"message": "no"}}),
        (200, {"paging": {"next": "do-not-follow"}}),
        (200, {"errors": []}),
    ],
)
def test_http_errors_and_partial_pagination_do_not_prove_anything(status, content):
    with patch("http.client.HTTPSConnection") as https:
        response = https.return_value.getresponse.return_value
        response.status = status
        response.read.return_value = json.dumps(content).encode()
        with pytest.raises(br.Unavailable):
            br.request("fixture.invalid", "/read", {}, lambda: None)
        assert https.call_count == 1 and https.return_value.request.call_count == 1


def test_recheck_never_fires_after_revoke(r):
    cid = begin(r)
    assert step(r)
    assert execute(r)[0] == "done"
    r.change(cid, "revokeRead")
    assert not step(r, 4000)
    assert "浏览器 Purchase" in r.find(cid)["diagnostic"]["evidence"]


def test_invalid_owner_and_symlinked_registration(r):
    path = r.s.home / br.FILE
    settings = json.loads(path.read_text())
    settings["binding"] = "unrelated"
    path.write_text(json.dumps(settings))
    assert not dx.menu(r.s.home, r.now)
    alias = path.with_suffix(".tmp")
    path.rename(alias)
    path.symlink_to(alias)
    assert not dx.menu(r.s.home, r.now)


@pytest.mark.parametrize("review", ['{"checks":[]}', '{"checks":["unknown"]}', "unverified output"])
def test_missing_second_opinion_keeps_readings_not_untrusted_text(r, review):
    cid = begin(r)
    assert step(r) and execute(r, review=review)[0] == "done"
    card = r.find(cid)["diagnostic"]
    assert "浏览器 Purchase 2" in card["evidence"] and "暂无模型建议" in card["evidence"]
    assert review not in card["evidence"] and "计划复验" in card["next"]
    r.restart()
    assert step(r, 3601) and execute(r)[0] == "done"
    assert "较上次 +0" in r.find(cid)["diagnostic"]["evidence"]


@pytest.mark.parametrize("duration", [0, 130])
def test_nearby_message_resets_one_future_recheck(r, duration):
    cid = begin(r)
    assert step(r) and execute(r)[0] == "done"
    r.add("extra", "站甲 请求复核", 3450, parent="a")
    assert step(r, 3500)
    assert execute(r, before_review=lambda: setattr(r, "now", r.now + duration))[0] == "done"
    assert not step(r, 150)
    assert step(r, 3500) and execute(r)[0] == "done"
    assert not step(r, 3700)
    assert r.find(cid)["rounds"] == 3


def test_empty_credential_is_not_a_ready_source(r):
    path = (r.s.home / "business" / "empty").resolve()
    path.touch(mode=0o600)
    with pytest.raises(ValueError):
        br.private_file(path, stamp=True)


@pytest.mark.parametrize("invalid", [True, False])
def test_last_round_never_promises_another_read(r, invalid):
    from bridge import case_plan

    cid = begin(r)
    assert step(r) and execute(r)[0] == "done"
    with r.s.store._transaction() as db:
        db.execute("UPDATE desk_case_auto SET rounds=? WHERE related=?", (case_plan.LIMIT - 1, cid))
    r.add("extra", "站甲 请求复核", 90, parent="a")
    assert step(r, 100)
    assert execute(r, plan="bad" if invalid else '{"calls":["events"]}')[0] == ("blocked" if invalid else "done")
    card = desk_api.snapshot(r.s)["cases"]["items"][0]
    assert card["atLimit"] and "不再安排" in card["diagnostic"]["next"]
    assert not step(r, 4000)
    r.change(cid, "revokeRead")
    assert not r.find(cid)["diagnostic"]["active"]
