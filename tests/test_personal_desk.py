"""Personal assistant contract. No network, launchctl or live home."""

import datetime
import json
import time
import unittest
from unittest.mock import patch

from agent_prompt import build_prompt
from bridge import claim, commands, desk, experience, followups, teach
from bridge.store import Store
from tests.test_commands import OWNER, SELF_CHAT, bodies, build_service, deliver, message


class DeskCase(unittest.TestCase):
    def setUp(self):
        folder, self.service = build_service()
        self.addCleanup(folder.cleanup)
        self.store = self.service.store
        self.addCleanup(self.store.close)
        self.home = self.service.home
        self.db = self.store.connection
        self.now = time.time()
        self.num = 0

    def ask(self, text, chat=SELF_CHAT, owner=OWNER):
        self.num += 1
        verb, command = commands.match(text)
        self.assertEqual(verb, 'desk')
        with self.store._transaction() as db:
            return desk.respond(
                self.store,
                db,
                self.home,
                owner,
                chat,
                command,
                'msg_%d' % self.num,
                self.now + self.num,
                int(self.now * 1000),
            )

    def private_request(self, text='请核对新星对账'):
        payload = dict(
            message_id='om_source',
            chat_id=SELF_CHAT,
            sender_id=OWNER,
            sender_type='user',
            personal=True,
            chat_type='p2p',
            text=text,
        )
        self.db.execute(
            """INSERT INTO inbox(id,state,received_at,sender_id,chat_id,sender_type)
           VALUES('om_source','completed',?,?,?,'user')""",
            (self.now, OWNER, SELF_CHAT),
        )
        self.store.emit_event('message', 'message:om_source', payload, self.now)
        return payload

    def test_owner_private_path_and_duplicate_ingestion(self):
        msg = message('跟进 明天 核对退款')
        folder, s = build_service(msg)
        self.addCleanup(folder.cleanup)
        self.addCleanup(s.store.close)
        deliver(s, [msg, msg])
        self.assertEqual(len(bodies(s, 'om_cmd')), 1)
        self.assertIn('F1', bodies(s, 'om_cmd')[0])
        self.assertEqual(s.store.connection.execute('SELECT count(*) FROM desk_follow').fetchone()[0], 1)
        self.assertFalse(s.store.list_events())

    def test_foreign_group_old_and_deleted_cannot_change_desk(self):
        for override in [
            dict(chat_type='group'),
            dict(deleted=True),
            dict(create_time='1'),
            dict(sender={'id': 'ou_other', 'sender_type': 'user'}),
            dict(chat_id='oc_unknown'),
        ]:
            msg = dict(message('记经验 新星对账｜不应写入'), **override)
            folder, s = build_service(msg)
            with folder:
                try:
                    deliver(s, [msg])
                    self.assertEqual(
                        s.store.connection.execute('SELECT count(*) FROM desk_method').fetchone()[0],
                        0,
                        override,
                    )
                    self.assertFalse(bodies(s, 'om_cmd'))
                finally:
                    s.store.close()

    def test_receipt_and_source_are_one_transaction(self):
        self.store.begin_scan('live', 0, 1)
        self.store.ingest_search_page('live', ['om_one'], None, self.now)
        job = self.store.claim_message('details', self.now + 1, 60)
        fields = dict(chat_id=SELF_CHAT, sender_id=OWNER, create_ms=int(self.now * 1000))

        def attempt(token):
            self.service._desk_command('om_one', token, fields, ('跟进', '今天 写报告'))

        attempt('expired')
        with patch.object(self.service, 'held', return_value=True):
            attempt(job['attempt_id'])
        with (
            patch.object(self.store, 'announce', return_value={'ok': False}),
            self.assertRaises(RuntimeError),
        ):
            attempt(job['attempt_id'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM desk_follow').fetchone()[0], 0)
        self.assertEqual(self.store.message_row('om_one')['state'], 'details_running')
        attempt(job['attempt_id'])
        attempt(job['attempt_id'])
        self.assertEqual(len(bodies(self.service, 'om_one')), 1)
        self.assertIn('F1', bodies(self.service, 'om_one')[0])

    def test_find_material_with_exposure_and_revision_filter(self):
        with patch.object(teach, '_enqueue_sync'):
            teach.add_from_model(self.home, 'principle', '退款时用到账日期', 'm_1')
            teach.add_from_model(self.home, 'fact', '退款秘密数字', 'm_2', expose='know')
            item = teach.add_from_model(self.home, 'lesson', '退款旧办法', 'm_3')['entry']
            with patch.object(teach, '_enqueue_decision'):
                teach.disable(self.home, item['id'])
        result = self.ask('查证 退款')
        self.assertIn('到账日期', result)
        self.assertNotIn('秘密数字', result)
        self.assertNotIn('旧办法', result)
        self.assertIn('暂无匹配', self.ask('查证 未提及内容'))

    def test_pending_never_reused_confirmation_and_revision(self):
        p = self.private_request()

        def recall(data, ref='1'):
            return experience.reference(self.store, data, '问答', ref, self.now)

        self.assertIn('草稿 E1', self.ask('记经验 新星对账｜先核对退款'))
        self.assertFalse(recall(p))
        self.assertIn('已有经验', self.ask('记经验 新星对账｜新的做法'))
        self.assertIn('已生效', self.ask('确认经验 E1'))
        for changes in [
            dict(sender_id='ou_other'),
            dict(chat_type='group'),
            dict(personal=False),
            dict(chat_id='oc_other'),
            dict(text='无关主题'),
            dict(sender_type='app'),
            dict(message_id='om_unknown'),
        ]:
            self.assertFalse(recall(dict(p, **changes)))
        for _ in range(2):
            self.assertIn('先核对退款', recall(p))
        self.assertIn('问答 1 次', self.ask('经验 E1'))
        self.assertIn('已记录', self.ask('经验反馈 E1 无用 规则变更'))
        self.assertIn('反馈待复核', self.ask('今日重点'))
        self.assertIn('草稿 E2', self.ask('纠正经验 E1 先剔除未支付'))
        self.assertFalse(recall(p))
        self.assertIn('已停用', self.ask('确认经验 E1'))
        self.assertIn('规则变更', self.ask('经验 E1'))
        self.ask('确认经验 E2')
        self.assertIn('先剔除未支付', recall(p, '2'))
        self.assertNotIn('先核对退款', recall(p, '2'))
        self.assertIn('修订自 E1', self.ask('经验 E2'))
        self.assertIn('已停用', self.ask('停用经验 E2'))
        self.assertFalse(recall(p))
        self.assertFalse(teach.log_path(self.home).exists())

    def test_claim_and_worker_receive_same_method_and_preserve_scope(self):
        p = self.private_request()
        self.ask('记经验 新星对账｜先做交叉核对')
        self.ask('确认经验 E1')
        event = self.store.list_events()[0]
        payload = claim.attach_teachings(self.store, self.home, [event])[0]['payload']
        self.assertIn('先做交叉核对', build_prompt(payload))
        self.assertNotIn('先做交叉核对', build_prompt(dict(payload, chat_type='group')))
        task = dict(origin_mid=p['message_id'], chat_id=SELF_CHAT, id='tsk_example')
        self.assertIn('先做交叉核对', experience.for_work(self.store, task, 1, self.now))
        self.assertFalse(experience.for_work(self.store, dict(task, chat_id='oc_other'), 1, self.now))
        self.assertIn('执行 1 次', self.ask('经验 E1'))
        self.assertNotIn('交叉核对', self.store.list_events()[0]['payload'])
        self.assertNotIn('交叉核对', self.ask('经验', owner='ou_other'))

    def test_match_limit_and_latin_word_boundaries(self):
        p = self.private_request('read 日本站退款数据')
        for i, topic in enumerate(['AD', '日本站', '退款', '退款数据', '日本站退款'], 1):
            self.ask('记经验 %s｜方法%d' % (topic, i))
            self.ask('确认经验 E%d' % i)
        note = experience.reference(self.store, p, '问答', '1', self.now)
        self.assertNotIn('方法1', note)
        self.assertIn('方法5', note)
        self.assertEqual(len(json.loads(note.strip().splitlines()[-1])), 3)

    def test_unknown_scope_and_invalid_payload_are_safe(self):
        self.ask('记经验 新星对账｜先核价')
        for owner, chat in [(OWNER, 'oc_another'), ('ou_other', SELF_CHAT)]:
            with self.assertRaises(ValueError):
                self.ask('确认经验 E1', chat, owner)
        for text in [
            '确认经验 E1 E2',
            '停用经验 E1 E2',
            '记经验 没分隔符',
            '纠正经验 E1',
            '经验反馈 E1 有用',
            '纠正经验 E1 ' + '长' * 301,
        ]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.ask(text)
        self.assertIn('待确认', self.ask('经验 E1'))

    def test_followup_reopens_after_restart_and_clears(self):
        self.ask('帮我跟进 明天 核对到账')
        self.ask('更新跟进 F1 已拿到回单')
        with self.assertRaises(ValueError):
            self.ask('完成跟进 F1', 'oc_other')
        self.assertIn('已拿到回单', self.ask('今天有什么事情需要我关注？'))
        self.assertIn('核对到账', self.ask('今日重点'))
        other = Store(self.home / 'state.sqlite3')
        try:
            self.assertEqual(
                other.connection.execute('SELECT count(*) FROM desk_follow').fetchone()[0], 1
            )
        finally:
            other.close()
        self.ask('完成跟进 F1')
        self.assertNotIn('核对到账', self.ask('今日重点'))
        self.assertFalse(self.store.list_events())

    def _done(self):
        task = self.store.draft_task(SELF_CHAT, '月末对账', self.now)
        self.assertEqual(self.store.card_no_for(task['id']), 1)
        self.file = dict(path='out.csv', bytes=12, sha256='f' * 64)
        self.db.execute(
            "UPDATE tasks SET state='done',attempts=2,artifacts=? WHERE id=?",
            (json.dumps([self.file]), task['id']),
        )
        return task['id']

    def _deliver(self, task, kind='say', attempt=2, state='sent', chat=SELF_CHAT, digest=None):
        attach = dict(self.file, name='out.csv', sha256=digest or self.file['sha256'])
        row = self.db.execute(
            """INSERT INTO outbox(chat_id,kind,body,uuid,created_at,state,attach)
             VALUES(?,?,?,hex(randomblob(16)),?,?,?)""",
            (chat, kind, '已交付', self.now, state, json.dumps(attach)),
        )
        self.db.execute('INSERT INTO work_delivery VALUES(?,?,?)', (row.lastrowid, task, attempt))

    def test_pages_and_plain_reflection(self):
        self.assertIsNone(commands.match('复盘'))
        for i in range(13):
            self.ask('记经验 主题%d｜检查输入' % i)
            self.ask('跟进 事项%d' % i)
        self.assertIn('经验清单 2', self.ask('经验'))
        self.assertIn('主题0', self.ask('经验清单 2'))
        self.assertIn('事项10', self.ask('今日重点 3'))
        self.assertIn('今日重点 2', self.ask('今日重点'))
        self.assertIn('本页没有更多事项', self.ask('今日重点 4'))

    def test_receipt_requires_current_round_files_and_summary(self):
        task = self._done()
        self._deliver(task, attempt=1)
        self._deliver(task, 'file', attempt=1)
        self.assertIn('暂不能', self.ask('验收 1'))
        self._deliver(task)
        self.assertIn('未发齐', self.ask('验收 1'))
        self._deliver(task, 'file')
        self.assertIn('待验收', self.ask('今日重点'))
        self.assertIn('已验收', self.ask('验收 1'))
        self.assertIn('未重复', self.ask('验收 1'))
        self.assertIn('本人已验收', self.ask('复盘 1'))
        self.assertNotIn('待验收', self.ask('今日重点'))
        self.assertIn('草稿', self.ask('沉淀 1 对账｜校验合计'))
        self.assertIn('#1 第 2 轮', self.ask('经验 E1'))

    def test_uncertain_wrong_destination_and_wrong_file(self):
        task = self._done()
        self._deliver(task, 'file', digest='a' * 64)
        self._deliver(task)
        self.assertIn('暂不能', self.ask('验收 1'))
        self._deliver(task, chat='oc_other')
        self.assertIn('会话不符', self.ask('验收 1'))
        self._deliver(task, state='needs_attention')
        self.assertIn('待核实', self.ask('验收 1'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM desk_review').fetchone()[0], 0)

    def test_return_never_dispatches_again(self):
        task = self._done()
        self._deliver(task)
        self._deliver(task, 'file')
        self.assertIn('没有自动', self.ask('退回 1 口径有误'))
        self.assertIn('口径有误', self.ask('今日重点'))
        self.assertIn('口径有误', self.ask('复盘 1'))
        self.assertIn('口径有误', self.ask('沉淀 1 月末对账'))
        self.assertIn('待确认', self.ask('经验 E1'))
        self.assertIn('已办结', self.ask('办结退回 1'))
        self.assertNotIn('需修改', self.ask('今日重点'))
        self.assertIn('退回已办结', self.ask('复盘 1'))
        self.assertFalse(self.store.list_events())


class FollowupCase(unittest.TestCase):
    def test_dates_and_invalid_inputs(self):
        day = datetime.date(2028, 2, 28)
        for arg in ['2028-02-30 校验', '2028-2-29 校验', '明天办', '今天', '2026/01/01 校验', 'a' * 121]:
            with self.assertRaises(ValueError):
                followups.parse_followup(arg, day)
        self.assertEqual(followups.parse_followup('明天 检查', day), ('2028-02-29', '检查'))
        self.assertEqual(
            followups.parse_followup('后天 检查', datetime.date(2028, 12, 31))[0], '2029-01-02'
        )
        self.assertEqual(followups.parse_followup('检查', day), ('', '检查'))

    def test_sorting_is_deterministic_and_limited(self):
        rows = [
            dict(id=k, title='核对', due=dt)
            for k, dt in enumerate(['', '2026-01-03', '2026-01-01', '2026-01-02'])
        ]
        lines = followups.follow_lines(rows, datetime.date(2026, 1, 2), 3)
        self.assertEqual([x[:2] for x in lines], ['F2', 'F3', 'F1'])
        self.assertIn('逾期 1 天', lines[0])
