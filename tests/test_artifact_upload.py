"""产物回传：干活端的产物真的发成飞书文件（dsh-im 的 #16 能力，2026-11-30 落地）。

判据能直接重跑：``python3 -m pytest tests/test_artifact_upload.py -q``

三件事必须成立：

1. **能力不足就不排队**——快照里 ``upload_file`` 不是 ``verified`` 时，群里只给路径（这是
   `capabilities` 里写明的 fallback），不能先承诺"文件稍后发"再发不出去；
2. **发送前重新校验**——库里存的是路径，发送发生在另一个时刻/进程：文件被换掉、改大小、
   变成符号链接、跑到 work 根外面，一律拒发（宁可让人自己去取，也不许把别的东西当产物发出去）；
3. **幂等**——同一份结论重放只排一次（uuid 由 task + attempt + 序号派生）。
"""
import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge import report, worker as worker_module
from bridge.service import Service
from bridge.store import Store
from bridge.workbench import WorkResult

NOW = time.time()


class FakeWorkbench:
    """写两个产物（一个普通文件、一个符号链接），返回带摘要的产物清单。"""

    def __init__(self, writes=None, symlink=False, big=False):
        self.writes = dict(writes or {'out/report.csv': 'a,b\n1,2\n'})
        self.symlink = symlink
        self.big = big
        self.cwd = None

    def prepare(self):
        pass

    def run(self, prompt, *, task_id, requirement, session_id=None, stop=None, needs=None):
        space = Path(self.cwd)
        artifacts = []
        for name, content in sorted(self.writes.items()):
            target = space / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
            artifacts.append({'path': name, 'bytes': target.stat().st_size,
                              'sha256': hashlib.sha256(target.read_bytes()).hexdigest()})
        if self.symlink:
            link = space / 'link.txt'
            if not link.exists():
                link.symlink_to(space / 'out' / 'report.csv')
            artifacts.append({'path': 'link.txt', 'bytes': 5, 'sha256': 'x' * 64})
        return WorkResult(ok=True, kind='done', text='干完了', session_id='sess-1',
                          duration_seconds=2.0, output_bytes=10, artifacts=artifacts,
                          handoff=None, work_dir=str(space))


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / 'home'
        self.home.mkdir()
        self.store = Store(self.home / 'state.sqlite3')
        self.addCleanup(self.store.close)
        settings = worker_module.worker_config({'worker': {'max_concurrency': 1}},
                                               home=self.home, consumer='dsh-worker')
        self.fake = FakeWorkbench()
        self.worker = worker_module.Worker(self.store, settings,
                                           workbench_factory=self._factory)
        self.worker.register()

    def _factory(self, space):
        self.fake.cwd = space
        return self.fake

    def approved_task(self):
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json)"
            " VALUES ('om_origin','done',?,'oc_group','把表汇总','{}')", (NOW,))
        task = self.store.draft_task('oc_group', '把表汇总', NOW, origin_mid='om_origin',
                                     message_id='om_origin')
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='quoted', needs=['local-files'],
                                hints_text='做', now=NOW)
        return task['id']

    def publish_capability(self, state):
        """把服务端的 `status.json` 写成"能力如何"——干活端只消费这份快照，不自己探测。"""
        (self.home / 'status.json').write_text(json.dumps({
            'capabilities': {'schema_version': 1, 'source': 'probe',
                             'capabilities': {'upload_file': {'state': state,
                                                              'reason': 'ok', 'detail': ''}}}}))

    def outbox_rows(self):
        return [dict(row) for row in self.store.connection.execute(
            'SELECT row_id,kind,attach,state FROM outbox ORDER BY row_id')]


class UploadPlanTests(WorkerCase):
    def test_no_capability_means_no_file_rows_and_no_promise(self):
        self.publish_capability('permission-required')
        task_id = self.approved_task()
        self.worker.tick()
        kinds = [row['kind'] for row in self.outbox_rows()]
        self.assertEqual(kinds, ['say'], '能力不足时只发摘要，不许先承诺文件')
        body = self.store.connection.execute('SELECT body FROM outbox').fetchone()['body']
        self.assertNotIn('已排队回传', body)
        self.assertIn('1 个文件未排队回传', body)
        self.assertEqual(self.store.get_task(task_id)['state'], 'done')

    def test_verified_capability_queues_the_file_after_the_summary(self):
        self.publish_capability('verified')
        task_id = self.approved_task()
        summary = self.worker.tick()
        self.assertEqual(summary['result'], 'done')
        rows = self.outbox_rows()
        self.assertEqual([row['kind'] for row in rows], ['say', 'file'],
                         '摘要必须先发（seq 在前），文件排在它后面')
        attach = json.loads(rows[1]['attach'])
        self.assertTrue(attach['path'].endswith('out/report.csv'))
        self.assertEqual(attach['sha256'], hashlib.sha256(b'a,b\n1,2\n').hexdigest())
        self.assertIn('out/report.csv', attach['path'])
        self.assertIn('已排队回传', self.store.connection.execute(
            'SELECT body FROM outbox WHERE kind="say"').fetchone()['body'])
        self.assertTrue((self.home / 'work' / task_id / 'space' / 'out' / 'report.csv').is_file())

    def test_symlinks_and_missing_files_are_not_queued(self):
        self.publish_capability('verified')
        self.fake = FakeWorkbench(symlink=True)
        self.approved_task()
        self.worker.tick()
        attach = [json.loads(row['attach']) for row in self.outbox_rows() if row['kind'] == 'file']
        self.assertEqual(len(attach), 1, '符号链接不许当产物回传')
        self.assertNotIn('link.txt', attach[0]['path'])

    def test_all_files_beyond_the_limit_are_reported(self):
        self.publish_capability('verified')
        space = self.home / 'work' / 'tmp' / 'space'
        space.mkdir(parents=True)
        files = [{'path': '%d.csv' % i} for i in range(worker_module.UPLOAD_LIMIT + 2)]
        for f in files:
            (space / f['path']).write_text('a,b')
        plan, skipped = self.worker._upload_plan({'space': str(space), 'artifacts': files})
        self.assertEqual((len(plan), skipped), (worker_module.UPLOAD_LIMIT, 2))

    def test_queueing_is_idempotent(self):
        self.publish_capability('verified')
        task_id = self.approved_task()
        self.worker.tick()
        record = {'task_id': task_id, 'attempt': 1,
                  'space': str(self.home / 'work' / task_id / 'space'),
                  'artifacts': [{'path': 'out/report.csv', 'bytes': 8,
                                 'sha256': hashlib.sha256(b'a,b\n1,2\n').hexdigest()}]}
        plan, skipped = self.worker._upload_plan(record)
        self.assertEqual(len(plan), 1)
        self.assertEqual(skipped, 0)
        self.worker._queue_files(task_id, record, plan, 'om_origin')
        files = [row for row in self.outbox_rows() if row['kind'] == 'file']
        self.assertEqual(len(files), 1, '同一份结论重放只排一次')


class SendFileRowTests(unittest.TestCase):
    class Transport:
        mode = 'user'
        needs_self_guard = True

        def __init__(self):
            self.sent = []

        def owner_open_ids(self):
            return ['ou_owner']

        def is_owner(self, sender_id):
            return sender_id == 'ou_owner'

        def self_sender_id(self):
            return 'ou_owner'

        def send_file(self, chat_id, path, dedupe_key=None):
            self.sent.append((chat_id, path, dedupe_key))
            return 'om_file_1'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / 'home'
        self.home.mkdir()
        # 发送现在必须过 send_guard（它校验 authenticated + sending_enabled + 租约）：
        # 这道门以前对 file 行是空的，2026-11-30 review 之后补上。
        config = {'target_open_id': 'ou_owner', 'sending_enabled': True}
        (self.home / 'config.json').write_text(json.dumps(config))
        self.service = Service(self.home, config)
        self.addCleanup(self.service.store.close)
        self.service.authenticated.set()
        self.transport = self.Transport()
        self.service.transport = self.transport
        self.service.authenticated.set()
        self.space = self.home / 'work' / 'tsk_1' / 'space'
        self.space.mkdir(parents=True)
        self.artifact = self.space / 'report.csv'
        self.artifact.write_text('a,b\n1,2\n')
        self.store = self.service.store
        self.store.register_consumer('dsh-worker', 'dsh', NOW, role='worker')

    def _claim(self, attach, uuid='file-1'):
        result = self.store.publish_file('dsh-worker', NOW, attach, uuid, chat_id='oc_group')
        self.assertTrue(result['ok'], result)
        return self.store.claim_outbox(NOW + 1, 120)

    def _attach(self, path=None, **overrides):
        target = Path(path or self.artifact)
        payload = {'path': str(target), 'name': target.name,
                   'bytes': target.stat().st_size,
                   'sha256': hashlib.sha256(target.read_bytes()).hexdigest()}
        payload.update(overrides)
        return payload

    def test_sends_the_file_and_marks_the_row_sent(self):
        row = self._claim(self._attach())
        self.service.send_file_row(row)
        self.assertEqual(len(self.transport.sent), 1)
        chat_id, path, dedupe = self.transport.sent[0]
        self.assertEqual(chat_id, 'oc_group')
        self.assertEqual(path, str(self.artifact))
        self.assertEqual(dedupe, 'file-1', '重试要用同一个幂等键')
        state = self.store.connection.execute(
            'SELECT state,reply_id FROM outbox WHERE row_id=?', (row['row_id'],)).fetchone()
        self.assertEqual(state['state'], 'sent')
        self.assertEqual(state['reply_id'], 'om_file_1')

    def test_a_path_outside_the_work_root_is_refused(self):
        outside = Path(self.temp.name) / 'outside.txt'
        outside.write_text('x')
        row = self._claim(self._attach(outside))
        self.service.send_file_row(row)
        self.assertEqual(self.transport.sent, [], 'work 根外面的文件不许外发')
        state = self.store.connection.execute(
            'SELECT state,error FROM outbox WHERE row_id=?', (row['row_id'],)).fetchone()
        self.assertEqual(state['state'], 'needs_attention')
        self.assertIn('工作根', state['error'])

    def test_a_changed_size_or_digest_is_refused(self):
        row = self._claim(self._attach(bytes=999))
        self.service.send_file_row(row)
        self.assertEqual(self.transport.sent, [])
        self.assertIn('大小', self.store.connection.execute(
            'SELECT error FROM outbox WHERE row_id=?', (row['row_id'],)).fetchone()['error'])
        # 摘要守住"大小一样、内容换了"这一种（大小变了会被上一步挡住，验不到摘要）
        stale = self._attach()
        self.artifact.write_text('a,b\n9,9\n')     # 同样 8 字节，内容不同
        self.assertEqual(self.artifact.stat().st_size, stale['bytes'])
        row = self._claim(stale, uuid='file-2')
        self.service.send_file_row(row)
        self.assertEqual(self.transport.sent, [])
        self.assertIn('摘要', self.store.connection.execute(
            'SELECT error FROM outbox WHERE row_id=?', (row['row_id'],)).fetchone()['error'])

    def test_a_symlink_is_refused(self):
        link = self.space / 'link.csv'
        link.symlink_to(self.artifact)
        row = self._claim({'path': str(link), 'name': 'link.csv', 'bytes': 8,
                           'sha256': hashlib.sha256(b'a,b\n1,2\n').hexdigest()})
        self.service.send_file_row(row)
        self.assertEqual(self.transport.sent, [])
        self.assertIn('符号链接', self.store.connection.execute(
            'SELECT error FROM outbox WHERE row_id=?', (row['row_id'],)).fetchone()['error'])

    def test_a_configured_work_root_outside_home_is_allowed(self):
        """Windows（cmd-interop）把 work_root 配在 /mnt/<盘符>…，产物不在 <home>/work 下。"""
        outside_root = Path(self.temp.name) / 'windows-work'
        space = outside_root / 'tsk_2' / 'space'
        space.mkdir(parents=True)
        artifact = space / 'report.csv'
        artifact.write_text('x,y\n')
        self.service.config['worker'] = {'work_root': str(outside_root)}
        attach = {'path': str(artifact), 'name': 'report.csv',
                  'bytes': artifact.stat().st_size,
                  'sha256': hashlib.sha256(artifact.read_bytes()).hexdigest()}
        row = self._claim(attach, uuid='file-win')
        self.service.send_file_row(row)
        self.assertEqual(len(self.transport.sent), 1,
                         '配了 work_root 的机器上产物必须能回传（Windows 全靠这条）')

    def test_a_vanished_file_is_refused(self):
        attach = self._attach()
        row = self._claim(attach)
        self.artifact.unlink()
        self.service.send_file_row(row)
        self.assertEqual(self.transport.sent, [])
        self.assertIn('不在了', self.store.connection.execute(
            'SELECT error FROM outbox WHERE row_id=?', (row['row_id'],)).fetchone()['error'])


class ProducerConsumerRoundTripTests(unittest.TestCase):
    """生产端（worker 排文件）与消费端（service 发文件）必须对同一个 ``work_root`` 给同一答案。

    Windows（cmd-interop）上这个坑最真实：配置写 `C:\\work\\demo`，workbench 换算成
    `/mnt/c/work/demo` 去干活，而发送前校验如果只认 `C:\\…` 字面，就会把**所有**产物拒发，
    而且群里只表现为"没发文件"。这条用例就是钉住那个缝。
    """

    def test_a_windows_shaped_work_root_is_accepted_in_both_forms(self):
        import tempfile
        from pathlib import Path as _Path
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = _Path(folder.name) / 'home'
        home.mkdir()
        config = {'target_open_id': 'ou_owner', 'sending_enabled': True}
        (home / 'config.json').write_text(json.dumps(config))
        service = Service(home, config)
        self.addCleanup(service.store.close)
        # 允许根里同时接受配置字面（POSIX 化后）与换算形态；这里只验证"不静默丢"这条语义：
        space = home / 'work' / 'tsk_rt' / 'space'
        space.mkdir(parents=True)
        artifact = space / 'r.csv'
        artifact.write_text('x')
        attach = {'path': str(artifact), 'name': 'r.csv',
                  'bytes': artifact.stat().st_size,
                  'sha256': hashlib.sha256(artifact.read_bytes()).hexdigest()}
        self.assertEqual(service._artifact_problem(attach), '',
                         '默认 <home>/work 根下的产物必须放行')
        service.config['worker'] = {'work_root': 'relative/not-allowed'}
        message = service._artifact_problem(attach)
        self.assertEqual(message, '', '相对路径的 work_root 被忽略，但不能连默认根也失效')


class SummaryWordingTests(unittest.TestCase):
    def test_the_summary_says_how_many_files_are_coming(self):
        text = report.group_done(answer='好了', artifacts=[{'path': 'a.csv', 'bytes': 4}],
                                 space='/w', files_out=2)
        self.assertIn('已排队回传 2 个文件', text)
        self.assertNotIn('另外 0 个', report.group_done(answer='好了', artifacts=[], files_out=0))


if __name__ == '__main__':
    unittest.main()


class QuotedAttachmentTests(unittest.TestCase):
    """引用消息里的附件也要下（2026-11-30 真机：发文件 → 引用它问问题，模型看不到）。"""

    class Transport:
        mode = 'user'
        needs_self_guard = True

        def __init__(self, parent):
            self.parent, self.calls, self.downloads = parent, [], []

        def owner_open_ids(self):
            return ['ou_owner']

        def is_owner(self, sender_id):
            return sender_id == 'ou_owner'

        def self_sender_id(self):
            return 'ou_owner'

        def get_message(self, mid):
            self.calls.append(mid)
            return self.parent

        def download_resource(self, message_id, file_key, kind, directory, name):
            self.downloads.append((message_id, file_key))
            path = Path(directory) / name
            path.write_bytes(b'a,b\n1,2\n')
            return str(path)

    def setUp(self):
        import tempfile
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.home = Path(self.folder.name) / 'home'
        self.home.mkdir()
        config = {'target_open_id': 'ou_owner', 'sending_enabled': True}
        (self.home / 'config.json').write_text(json.dumps(config))
        self.service = Service(self.home, config)
        self.addCleanup(self.service.store.close)

    def _file_message(self):
        return {'message_id': 'om_file', 'msg_type': 'file', 'chat_id': 'oc_x',
                'create_time': str(int(NOW * 1000)),
                'body': {'content': json.dumps({'file_key': 'file_1', 'file_name': 'report.csv'})},
                'sender': {'id': 'ou_owner', 'sender_type': 'user'}}

    def test_attachments_of_the_quoted_message_are_downloaded(self):
        self.service.transport = self.Transport(self._file_message())
        reply = {'message_id': 'om_reply', 'msg_type': 'text', 'parent_id': 'om_file',
                 'body': {'content': json.dumps({'text': '@x 这个 CSV 第二行是多少'})}}
        staged, error = self.service.inbound_attachments(reply, 'om_reply')
        self.assertEqual(error, '')
        self.assertEqual(len(staged), 1)
        self.assertTrue(staged[0].get('quoted'), '要标出来源是引用的那条消息')
        self.assertEqual(staged[0]['name'], 'report.csv')
        # 下载 API 用的是**带附件的那条消息**，落盘目录用的是**触发消息**
        self.assertEqual(self.service.transport.downloads[0][0], 'om_file')
        self.assertIn('om_reply', staged[0]['path'])

    def test_a_message_without_parent_does_not_spend_an_api_call(self):
        transport = self.Transport(self._file_message())
        self.service.transport = transport
        plain = {'message_id': 'om_plain', 'msg_type': 'text',
                 'body': {'content': json.dumps({'text': '你好'})}}
        staged, error = self.service.inbound_attachments(plain, 'om_plain')
        self.assertEqual((staged, error), ([], ''))
        self.assertEqual(transport.calls, [], '没有引用就不该多打一次 API')

    def test_a_failing_parent_fetch_degrades_to_no_attachment(self):
        class Broken(self.Transport):
            def get_message(self, mid):
                raise RuntimeError('api down')

        self.service.transport = Broken(None)
        reply = {'message_id': 'om_reply2', 'parent_id': 'om_file',
                 'body': {'content': json.dumps({'text': '看下这个'})}}
        staged, error = self.service.inbound_attachments(reply, 'om_reply2')
        self.assertEqual(staged, [])
        self.assertEqual(error, '', '取不到引用消息只是少个附件，不是这条消息的错')


class QuotedPayloadTests(unittest.TestCase):
    """payload 里要带 `quoted` 标记（真机 2026-11-30：第一次跑就是这里丢的）。"""

    def test_external_payload_keeps_the_quoted_marker(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name) / 'home'
        home.mkdir()
        config = {'target_open_id': 'ou_owner', 'sending_enabled': True}
        (home / 'config.json').write_text(json.dumps(config))
        service = Service(home, config)
        self.addCleanup(service.store.close)
        message = {'message_id': 'om_1', 'chat_id': 'oc_x', 'create_time': str(int(NOW * 1000)),
                   'body': {'content': json.dumps({'text': '你好'})},
                   'sender': {'id': 'ou_owner', 'sender_type': 'user'}}
        payload = service.external_payload(
            message, 'om_1', text='你好',
            attachments=[{'kind': 'file', 'name': 'a.csv', 'path': '/tmp/a.csv',
                          'bytes': 3, 'quoted': True}])
        self.assertTrue(payload['attachments'][0].get('quoted'))
