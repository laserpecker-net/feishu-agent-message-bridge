"""Local workspace integration. Synthetic identities only, all transports isolated."""

import datetime
import http.client
import json
import os
import time
import unittest
import uuid
from unittest.mock import patch

from bridge import desk_api, desk_flow, desk_language, desk_server, experience, teach
from bridge.desk_time import parse_due
from tests.test_commands import OWNER, SELF_CHAT, GROUP_CHAT, bodies, build_service, deliver, message


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        folder, s = build_service()
        self.addCleanup(folder.cleanup)
        self.addCleanup(s.close)
        self.s = s
        s.identity = {"openId": OWNER}
        self.now = time.time()
        teach.write_config(s.home, teach.default_channel(SELF_CHAT, int(self.now * 1000) - 5000))
        self.db = s.store.connection
        self.scope = experience.scope_key(OWNER, SELF_CHAT)

    def talk(self, text, parent=None):
        op = desk_language.classify(text)
        self.assertIsNotNone(op, text)
        with self.s.store._transaction() as db:
            return desk_language.execute(
                self.s.store,
                db,
                self.s.home,
                OWNER,
                SELF_CHAT,
                op,
                uuid.uuid4().hex,
                self.now,
                parent=parent,
            )

    def call(self, op, text="", key="", **kw):
        data = {"action": op, "text": text, "request": str(uuid.uuid4())}
        if key:
            snap = desk_api.snapshot(self.s)
            item = next(x for x in snap["entries"] + snap["methods"] + snap["tips"] if x["key"] == key)
            data.update(key=key, version=item["version"])
        return desk_api.action(self.s, dict(data, **kw))

    def done(self, title, chat=SELF_CHAT, delivered=True):
        task = self.s.store.draft_task(chat, title, self.now, message_id="msg" + title)
        self.db.execute("UPDATE tasks SET state='done',attempts=1 WHERE id=?", (task["id"],))
        if delivered:
            out = self.db.execute(
                """INSERT INTO outbox(chat_id,kind,body,uuid,created_at,state,reply_id)
                     VALUES(?,'say','已交付',hex(randomblob(16)),?,'sent',?)""",
                (chat, self.now, "reply" + title),
            )
            self.db.execute("INSERT INTO work_delivery VALUES(?,?,1)", (out.lastrowid, task["id"]))
        return task

    def test_real_details_routes_owner_only_once(self):
        for index, (sender, chat) in enumerate(
            [(OWNER, SELF_CHAT), ("ou_fake", SELF_CHAT), (OWNER, GROUP_CHAT)]
        ):
            mid = "om_t" + str(index)
            m = message("明天下午三点帮我跟进供应商发票", mid=mid, sender=sender, chat=chat)
            folder, s = build_service(m)
            try:
                deliver(s, [m, m])
                self.assertEqual(
                    s.store.connection.execute("select count(*) from desk_follow").fetchone()[0],
                    int(index == 0),
                )
                if index == 0:
                    self.assertIn("发票", bodies(s, mid)[0])
            finally:
                s.close()
                folder.cleanup()

    def test_lookup_ambiguity_quoted_and_scope(self):
        self.done("华东汇总表")
        self.done("日本站对账表")
        self.done("无权的表", GROUP_CHAT)
        choices = self.talk("那份表做得怎么样了？")
        self.assertIn("第二个", choices)
        self.assertNotIn("无权", choices)
        self.assertIn("华东", self.talk("第一个"))
        self.assertIn("已验收", self.talk("我看过了，可以验收", parent="reply日本站对账表"))
        self.assertNotIn("已验收", self.talk("华东汇总表可以验收", parent="reply日本站对账表"))
        self.assertEqual(self.db.execute("select count(*) from desk_review").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.call("验收", key="T3")

    def test_bad_inputs_do_not_apply(self):
        for text in [
            "上次日本站对账退回，口径不对",
            "我还没验收",
            "如果我说验收通过",
            "他说可以验收",
            "是不是能验收通过？",
            "不可验收通过",
            "不要帮我跟进汇款",
            "“可以验收”",
            "等我说可以验收",
            "先别退回，等财务回复",
            "帮我写进度报告",
        ]:
            self.assertIsNone(desk_language.classify(text), text)
        self.done("上月对账", delivered=False)
        self.assertIn("暂不能", self.talk("可以验收了"))
        self.assertFalse(self.db.execute("select * from desk_review").fetchall())

    def test_stale_choices_and_stale_pages(self):
        self.done("甲表")
        self.done("乙表")
        old = desk_api.snapshot(self.s)["entries"][0]
        self.talk("我看过了，可以验收")
        self.db.execute("update tasks set attempts=2")
        self.assertIn("没有修改", self.talk("第二个"))
        with self.assertRaises(ValueError):
            self.call("验收", key=old["key"], version=old["version"])
        with patch.object(self.s, "held", return_value=True), self.assertRaises(ValueError):
            self.call("new", "写报告")

    def test_one_click_no_double_work(self):
        key = str(uuid.uuid4())
        x = self.call("new", "整理日本站月末对账", request=key)
        self.assertEqual(x, self.call("new", "整理日本站月末对账", request=key))
        with self.assertRaises(ValueError):
            self.call("new", "别的任务", request=key)
        self.assertEqual(len(self.s.store.tasks()), 1)
        self.assertEqual(len(self.s.store.list_events()), 1)
        self.assertFalse(self.db.execute("SELECT * FROM outbox").fetchall())
        self.s.store.escalate_stale_work(time.time() + 4000)
        self.assertFalse(self.db.execute("SELECT * FROM outbox").fetchall())

    def test_local_file_manifest_and_missing_review(self):
        self.call("new", "整理表格")
        t = self.s.store.task_by_card_no(1)
        p = self.s.home / "work" / t["id"] / "space"
        p.mkdir(parents=True)
        (p / "bad").symlink_to(self.s.home / "config.json")
        self.db.execute(
            "UPDATE tasks SET state='done',artifacts=?",
            (json.dumps([dict(path="bad", bytes=3, sha256="a" * 64)]),),
        )
        self.db.execute("INSERT INTO desk_result VALUES(?,1,'有结果',?)", (t["id"], time.time()))
        with self.assertRaises(ValueError):
            self.call("验收", key="T1")
        for bad in ["../bad", "/tmp/bad", "bad"]:
            with self.assertRaises((ValueError, OSError)):
                desk_flow.artifact(self.s.home, dict(t, artifacts=[dict(path=bad)]), 0)
        self.assertFalse(self.db.execute("SELECT * FROM desk_review").fetchall())

    def test_natural_revision(self):
        self.talk("以后日本站对账都按到账日核算")
        self.assertIn("已生效", self.talk("以后也这么做"))
        self.assertIn("确认改用", self.talk("以后日本站对账，按申请日核算"))
        self.assertIn("到账日", desk_api.snapshot(self.s)["methods"][0]["body"])
        self.assertIn("已生效", self.talk("确认改用新做法"))
        self.assertIn("未改变", self.talk("确认改用新做法"))
        self.assertEqual(
            [x["state"] for x in desk_api.snapshot(self.s)["methods"]], ["active", "retired"]
        )

    def test_next_steps_and_automatic_capture(self):
        self.done("日本站月末对账")
        self.call("退回", "遗漏了退款明细", "T1")
        snap = desk_api.snapshot(self.s)
        self.assertEqual(snap["tips"][0]["topic"], "日本站对账")
        self.assertIn("退款明细", snap["tips"][0]["body"])
        self.assertFalse(snap["methods"])
        self.call("save", "日本站对账｜先看退款明细", "S1")
        self.assertIn("已生效", self.call("确认经验", key="E1")["message"])
        self.call("revise", "日本站核账，加上退款明细", "T1")
        task = self.s.store.task_by_card_no(2)
        self.assertIn("退款明细", experience.for_work(self.s.store, task, 1, self.now))
        self.call("经验反馈", "无用 过时", "E1")
        self.assertTrue(desk_api.snapshot(self.s)["methods"][0]["revisit"])
        self.call("纠正经验", "只按到账日统计", "E1")
        self.assertFalse(experience.for_work(self.s.store, task, 1, self.now))
        self.call("确认经验", key="E2")
        self.assertIn("到账日", experience.for_work(self.s.store, task, 1, self.now))
        self.assertFalse(experience.related("日本站对账", "欧洲站核账"))

    def test_deadline_rescheduled_closed_and_held(self):
        self.talk("明天下午三点提醒我跟进发票")
        self.talk("明天上午九点提醒我跟进报表")
        self.talk("发票已补齐")
        self.call("postpone", key="F2", when="后天下午四点")
        later = self.now + 4 * 86400
        with patch.object(self.s, "held", return_value=True):
            desk_flow.wake(self.s, later)
        self.assertFalse(self.db.execute("select * from outbox").fetchall())
        for _ in range(2):
            desk_flow.wake(self.s, later)
        rows = self.db.execute("select chat_id,body from outbox").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], SELF_CHAT)
        self.assertIn("报表", rows[0][1])

    def test_km_private_candidate_retry_and_approval(self):
        self.s.config["knowledge"] = {"console": {"enabled": True}, "label": "test"}
        (self.s.home / "config.json").write_text(json.dumps(self.s.config))
        self.talk("以后日本站对账，按到账日算退款")
        with self.assertRaises(ValueError):
            self.call("km", key="E1")
        self.talk("以后也这么做")
        self.call("km", key="E1")
        sent = []

        def request(cfg, verb, path, data):
            self.assertEqual((verb, path), ("POST", "/v1/report"))
            r = data["items"][0]
            sent.append(r["client_ref"])
            self.assertEqual((r["state"], r["expose"]), ("pending", "know"))
            self.assertNotIn("chat", str(data))
            return {"ok": len(sent) > 1, "body": {"accepted": [dict(client_ref=r["client_ref"], id="example")]}}

        with patch("bridge.knowledge_sync._request", side_effect=request):
            for offset in (1, 2, 70, 150):
                desk_flow.sync_one(self.s, self.now + offset)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(desk_api.snapshot(self.s)["methods"][0]["km"], "submitted")
        self.assertEqual(desk_api.library(self.s.home, "到账", owner=OWNER)["total"], 0)

    def test_http_private(self):
        srv = desk_server.start(self.s)
        self.assertEqual(os.stat(self.s.home / "workspace.html").st_mode & 0o777, 0o600)
        headers = {
            "Content-Type": "application/json",
            "Origin": "http://" + srv.host,
            "Authorization": "Bearer " + srv.session,
        }
        for override, code in [
            ({"Authorization": ""}, 403),
            ({"Origin": "null"}, 403),
            ({"Host": "invalid"}, 403),
            ({}, 200),
        ]:
            client = http.client.HTTPConnection(srv.host, timeout=3)
            client.request("POST", "/api", '{"action":"snapshot"}', dict(headers, **override))
            res = client.getresponse()
            self.assertEqual(res.status, code)
            self.assertNotIn(OWNER.encode(), res.read())
            client.close()


def test_parse_deadline():
    now = datetime.datetime(2026, 12, 28, 10).timestamp()
    for phrase, want in [
        ("明天下午三点半", "12-29 15:30"),
        ("后天 15:00", "12-30 15:00"),
        ("下周一早上九点", "01-04 09:00"),
        ("周五", "01-01 09:00"),
    ]:
        assert datetime.datetime.fromtimestamp(parse_due(phrase, now)).strftime("%m-%d %H:%M") == want
    import pytest

    for phrase in ("今天", "明天三点", "明天晚上", "明天 25:00", "2027-02-29", "明天上午十一点发给财务"):
        with pytest.raises(ValueError):
            parse_due(phrase, now)


def test_csv_verification_and_skip():
    ok = b"item,qty,price,total\nA,2,3,6\nTOTAL,2,,6\n"
    assert desk_flow.check_table(ok) == "ok"
    assert "合计" in desk_flow.check_table(ok.replace(b",,6", b",,9"))
    assert "单价" in desk_flow.check_table(ok.replace(b",3,6", b",4,6"))
    assert not desk_flow.check_table(b"a,b,c\n1,1,1\n2,3,4\n")


def test_implicit_and_explicit_boundaries():
    for s in (
        "那个已经解决了",
        "我已退回，数字不对",
        "想想上次退回，漏了附件",
        "看看昨天日本站对账退回，口径不对",
        "这次先这么做",
        "他说以后日本站对账，按退款处理",
    ):
        assert desk_language.classify(s) is None
    assert desk_language.classify("今天有哪些待办") == ["今日重点", ""]
    assert desk_language.classify("日本站月末对账现在进展如何？") == ["进展", "日本站月末对账"]
    assert not experience.related("日本站对账", "日本站对账不要沿用之前的经验")
    assert not experience.related("日本站对账", "比较日本站对账与欧洲站对账")
    assert experience.related("日本站对账", "日本站这次请核对账单")
