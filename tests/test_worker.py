"""PR-3 判据（二）：干活端——领活、在独立目录里干、把结论落账并送回飞书。

用假的工作台（``Workbench`` 换成一个返回固定结果的替身）测"账本与工作目录"这一层；
真的跑 ``dsh headless`` 是收尾真机验收的事。

**这一版的核心判据：不假设机器上有 git**（主人 2026-11-19 定：同事机没有 git）。
所以夹具里**故意不建 git 仓库**——如果哪天代码又悄悄依赖 git，这些用例会直接红。
"""

import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from bridge import worker as worker_module
from bridge.store import Store
from bridge.workbench import ARTIFACT_LIMIT, Handoff, WorkResult


class FakeWorkbench:
    """替身：不真跑 dsh，只按剧本返回结果，同时记录"被传进来的 cwd"。"""

    def __init__(self, result=None, error=None, writes=None, artifacts=None):
        self.result = result
        self.error = error
        #: 模拟"模型在工作目录里写了东西"：{相对路径: 内容}
        self.writes = dict(writes or {})
        self.artifacts = artifacts
        self.calls = []

    def prepare(self):
        if self.error:
            raise self.error

    def run(self, prompt, *, task_id, requirement, session_id=None, stop=None, needs=None):
        self.calls.append({'prompt': prompt, 'task_id': task_id, 'cwd': Path(self.cwd),
                           'session_id': session_id})
        for name, content in self.writes.items():
            target = Path(self.cwd) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
        if self.result is not None:
            return self.result
        listed = self.artifacts
        if listed is None:
            listed = [{'path': name, 'bytes': len(content.encode('utf-8'))}
                      for name, content in sorted(self.writes.items())]
        return WorkResult(ok=True, kind='done', text='干完了', session_id='sess-1',
                          duration_seconds=1.5, output_bytes=42, artifacts=list(listed),
                          handoff=None, work_dir=str(self.cwd))


def handoff_for(kind, failure):
    return Handoff(task_id='t', requirement='把表汇总', last_step='调用工具',
                   progress_lines=['读需求'], artifacts=[], workspace='/wt',
                   space='/wt', session_id='sess-1', resume_command='dsh headless',
                   failure=failure)


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        # 刻意**不**建 git 仓库：干活端不许假设机器上有 git。
        self.store = Store(self.home / 'state.sqlite3')
        self.settings = worker_module.worker_config(
            {'worker': {'max_concurrency': 1}}, home=self.home, consumer='dsh-worker')
        self.fake = FakeWorkbench(writes={'out/表.csv': 'a,b\n1,2\n'})
        self.worker = worker_module.Worker(self.store, self.settings,
                                          workbench_factory=self._factory)
        self.worker.register()
        self.now = time.time()

    def _factory(self, space):
        self.fake.cwd = space
        return self.fake

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    # -- 夹具 ---------------------------------------------------------------
    def approved_task(self, card=None, origin_text='把表汇总'):
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json)"
            " VALUES ('om_origin','done',?,'oc_group',?,'{}')", (self.now, origin_text))
        task = self.store.draft_task('oc_group', '把表汇总', self.now, origin_mid='om_origin',
                                     message_id='om_origin', card=card)
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='quoted', needs=['local-files'],
                                hints_text='做', now=self.now)
        return task['id']

    def claim_work(self):
        self.worker.register()
        return self.store.claim_events('dsh-worker', time.time(), kind='work')

    # -- 1 干完、产物、账本 --------------------------------------------------
    def test_approved_group_job_prepares_local_result_without_progress_or_delivery(self):
        import hashlib
        from bridge import desk_flow
        cfg = dict(target_open_id='ou_owner')
        self.worker.raw_config = cfg
        (self.home/'config.json').write_text(json.dumps(cfg))
        task_id = self.approved_task()
        db = self.store.connection
        db.execute("INSERT INTO task_notice VALUES(?, 'sent', ?)", (task_id, self.now))
        self.fake.private_desk = False
        raw = b'verified'
        self.fake.writes = {'verified.txt':raw.decode()}
        self.fake.artifacts = [dict(path='verified.txt',bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())]
        self.assertEqual(self.worker.tick()['result'], 'done')
        self.assertTrue(self.fake.private_desk)
        self.assertEqual(db.execute("SELECT kind FROM task_evidence").fetchone()[0],'prepared')
        self.assertIsNone(db.execute("SELECT 1 FROM outbox").fetchone())
        self.assertEqual(desk_flow.artifact(self.home,self.store.get_task(task_id),0,db)[1],raw)

    def test_delivery_state_independent_of_work_completion(self):
        task_id = self.approved_task()
        self.assertEqual(self.worker.tick()['result'], 'done')
        self.assertTrue(self.store.work_progress(task_id, time.time())['delivery'])
        self.store.connection.execute("UPDATE outbox SET state='needs_attention'")
        self.assertEqual(self.store.work_progress(task_id, time.time())['delivery'], {'needs_attention'})

    def test_tick_runs_the_work_in_its_own_space_and_marks_the_task_done(self):
        task_id = self.approved_task()
        summary = self.worker.tick()
        self.assertEqual(summary['result'], 'done')
        task = self.store.get_task(task_id)
        self.assertEqual(task['state'], 'done')
        self.assertEqual(task['executor'], 'dsh-web@' + worker_module.machine_name())
        space = self.home / 'work' / task_id / 'space'
        self.assertEqual(self.fake.calls[0]['cwd'], space,
                         '活必须在自己的独立目录里跑，不是别处')
        self.assertTrue((space / 'out' / '表.csv').is_file())
        self.assertEqual(task['artifacts'],
                         [{'path': 'out/表.csv', 'bytes': len('a,b\n1,2\n'.encode())}])
        events = self.store.connection.execute(
            "SELECT state FROM events WHERE kind='work'").fetchall()
        self.assertEqual([row['state'] for row in events], ['done'], '结论落账后事件要 ack 掉')

    def test_hold_while_running_interrupts_and_saves_handoff(self):
        task_id = self.approved_task()
        run = self.fake.run
        def interrupted(*args, **kwargs):
            worker_module.hold.write_state(self.home, {'active': True, 'since_ms': int(time.time()*1000)})
            self.store.drop_pending(time.time())
            self.assertTrue(kwargs['stop'].is_set())
            return run(*args, **kwargs)
        self.fake.run = interrupted
        self.assertEqual(self.worker.tick()['kind'], 'held')
        self.assertEqual(self.store.get_task(task_id)['state'], 'failed')
        self.assertTrue((self.home / 'work' / task_id / 'handoff.md').is_file())
        self.assertIsNone(self.store.claim_outbox(time.time(), 120))

    def test_hold_after_final_write_rolls_back_before_commit(self):
        task_id = self.approved_task()
        commit = self.worker._commit_result

        def interrupt(*args):
            result = commit(*args)
            worker_module.hold.write_state(self.home, {'active': True, 'since_ms': int(time.time()*1000)})
            return result

        self.worker._commit_result = interrupt
        self.assertEqual(self.worker.tick()['kind'], 'held')
        self.assertEqual(self.store.get_task(task_id)['state'], 'failed')
        self.assertIsNone(self.store.claim_outbox(time.time(), 120))

    def test_hold_after_commit_preserves_unattempted_work_delivery(self):
        task_id = self.approved_task()
        self.assertEqual(self.worker.tick()['result'], 'done')
        self.store.drop_pending(time.time())
        self.store.drop_pending(time.time())
        self.assertEqual(self.store.get_task(task_id)['state'], 'done')
        self.assertEqual(self.store.claim_outbox(time.time(), 120)['kind'], 'say')

    def test_failed_ack_rolls_back_task_and_conclusion(self):
        task_id = self.approved_task()
        self.store.ack_event = lambda *args, **kwargs: False
        self.assertEqual(self.worker.tick()['result'], 'lease_lost')
        self.assertEqual(self.store.get_task(task_id)['state'], 'running')
        self.assertIsNone(self.store.claim_outbox(time.time(), 120))

    def test_report_failure_keeps_task_running_and_retries_result_delivery(self):
        """2026-12-17 回归：投递失败曾先把任务置 failed，重领时被当 stale ack，结论永久丢失。"""
        task_id = self.approved_task()
        original = self.store.publish_say
        attempts = {'n': 0}

        def flaky(*args, **kwargs):
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise RuntimeError('transient publish failure')
            return original(*args, **kwargs)

        self.store.publish_say = flaky
        try:
            first = self.worker.tick()
        finally:
            self.store.publish_say = original
        self.assertEqual(first.get('kind'), 'report_failed')
        task = self.store.get_task(task_id)
        self.assertEqual(task['state'], 'running',
                         '投递失败不是活失败；保持 running 才能重领补发')
        event = self.store.connection.execute(
            "SELECT state,consumer,next_due FROM events WHERE kind='work'").fetchone()
        self.assertEqual(event['state'], 'pending')
        # 让 30 秒后的重试立即发生
        self.store.connection.execute("UPDATE events SET next_due=0 WHERE kind='work'")
        second = self.worker.tick()
        self.assertEqual(second['result'], 'done')
        self.assertEqual(second.get('recovered'), True, '重领应走 result.json 补发而不是重跑')
        self.assertEqual(self.store.get_task(task_id)['state'], 'done')
        self.assertEqual(len(self.fake.calls), 1, '补发不能重新跑一遍模型')
        bodies = [row['body'] for row in self.store.connection.execute(
            "SELECT body FROM outbox WHERE kind='say'")]
        self.assertTrue(any('干完了' in body for body in bodies),
                        '补发必须真的把结论排进 outbox')
        self.assertEqual(self.store.connection.execute(
            "SELECT state FROM events WHERE kind='work'").fetchone()['state'], 'done')

    def test_skipped_symlinks_are_reported_not_silently_dropped(self):
        """少报要让人知道：清单跳过链接，群里那句也得说一句（否则等于悄悄改了事实）。"""
        task_id = self.approved_task()
        self.fake.result = WorkResult(ok=True, kind='done', text='干完了', session_id='sess-1',
                                      duration_seconds=1.0, output_bytes=10,
                                      artifacts=[{'path': 'out/表.csv', 'bytes': 8}],
                                      artifacts_skipped=2, handoff=None, work_dir=str(self.home))
        summary = self.worker.tick()
        self.assertEqual(summary['result'], 'done')
        bodies = [row['body'] for row in self.store.connection.execute(
            'SELECT body FROM outbox')]
        self.assertTrue(any('2 个符号链接' in body for body in bodies),
                        '跳过的链接数量必须出现在群里那句里：%r' % bodies)
        self.assertEqual(self.store.get_task(task_id)['state'], 'done')

    # -- 绑定闸门（dsh-im 的 Binding Gate）------------------------------------
    class CancellingWorkbench(FakeWorkbench):
        """跑着跑着活被作废了：模拟主人在活跑完之前 `task state <id> cancelled`。"""

        def __init__(self, store, task_id, **kwargs):
            super().__init__(**kwargs)
            self.store, self.keep_task_id = store, task_id

        def run(self, prompt, *, task_id, requirement, session_id=None, stop=None, needs=None):
            self.store.set_task_state(self.keep_task_id, 'cancelled', time.time())
            return super().run(prompt, task_id=task_id, requirement=requirement,
                               session_id=session_id, stop=stop, needs=needs)

    def test_conclusion_is_not_posted_when_the_task_was_cancelled_mid_run(self):
        """投递前再判一次归属：收件人没了就不许往群里说，但**必须留痕**。"""
        task_id = self.approved_task()
        self.fake = self.CancellingWorkbench(self.store, task_id,
                                             writes={'out/表.csv': 'a,b\n1,2\n'})
        summary = self.worker.tick()
        self.assertEqual(summary.get('gated'), 'task-cancelled')
        rows = self.store.connection.execute('SELECT COUNT(*) AS n FROM outbox').fetchone()
        self.assertEqual(rows['n'], 0, '已作废的活不许再往群里报"跑完了"')
        task = self.store.get_task(task_id)
        self.assertEqual(task['state'], 'cancelled', '闸门只挡投递，不许把状态翻回去')
        self.assertTrue(any('没有投递' in json.dumps(step, ensure_ascii=False)
                            for step in task['steps']),
                        '悄悄什么都不做是不可接受的：账本里要能查到为什么没发')
        self.assertTrue((self.home / 'work' / task_id / 'result-a1.json').is_file(),
                        '结论本身要留在 result.json，人可以自己去看')
        events = self.store.connection.execute(
            "SELECT state FROM events WHERE kind='work'").fetchall()
        self.assertEqual([row['state'] for row in events], ['done'], '事件仍要收尾，不能挂着')

    def test_the_gate_reports_a_missing_task(self):
        self.assertEqual(self.worker._binding_gap('tsk_nope'), 'task-missing')

    def test_a_running_task_passes_the_gate(self):
        task_id = self.approved_task()
        self.assertEqual(self.worker._binding_gap(task_id), '')

    def test_the_space_directory_is_private(self):
        task_id = self.approved_task()
        self.worker.tick()
        mode = stat.S_IMODE((self.home / 'work' / task_id / 'space').stat().st_mode)
        self.assertEqual(mode, 0o700)

    def test_a_run_without_artifacts_is_done_and_says_so(self):
        self.fake.writes = {}
        task_id = self.approved_task()
        summary = self.worker.tick()
        self.assertEqual(summary['result'], 'done')
        task = self.store.get_task(task_id)
        self.assertEqual(task['state'], 'done')
        self.assertEqual(task['artifacts'], [])
        self.assertIn('没有产出文件', task['steps'][-1]['note'])

    def test_artifacts_are_relative_paths_with_sizes(self):
        self.fake.writes = {'报告.md': '一二三', 'data/a.csv': 'x' * 2048}
        task_id = self.approved_task()
        self.worker.tick()
        listed = self.store.get_task(task_id)['artifacts']
        paths = [item['path'] for item in listed]
        self.assertIn('报告.md', paths)
        self.assertIn('data/a.csv', paths)
        sizes = {item['path']: item['bytes'] for item in listed}
        self.assertEqual(sizes['data/a.csv'], 2048)

    def test_a_truncated_artifact_list_is_done_and_says_it_is_truncated(self):
        self.fake.writes = {}
        self.fake.artifacts = [{'path': 'f%d.txt' % i, 'bytes': 1}
                               for i in range(ARTIFACT_LIMIT)]
        self.fake.result = WorkResult(ok=True, kind='done', text='干完了', session_id='s',
                                      duration_seconds=1.0, output_bytes=1,
                                      artifacts=self.fake.artifacts,
                                      artifacts_truncated=True, handoff=None,
                                      work_dir=str(self.home))
        task_id = self.approved_task()
        self.assertEqual(self.worker.tick()['result'], 'done')
        note = self.store.get_task(task_id)['steps'][-1]['note']
        self.assertIn('只列前', note)
        self.assertNotIn('没有产出文件', note)

    # -- 2 失败与拦截 --------------------------------------------------------
    def test_lock_conflict_is_blocked_with_a_handoff(self):
        self.fake.result = WorkResult(
            ok=False, kind='lock_conflict', text='那个会话你正开着',
            session_id='sess-1', duration_seconds=3.0, output_bytes=10, artifacts=[],
            handoff=handoff_for('lock_conflict', '会话被占用'), work_dir='/tmp/w')
        task_id = self.approved_task()
        summary = self.worker.tick()
        self.assertEqual(summary['result'], 'blocked')
        task = self.store.get_task(task_id)
        self.assertEqual(task['state'], 'blocked')
        self.assertTrue(task['open_question'], '被拦住时要留下一个问题，人能直接回「执行」')
        self.assertIsNotNone(task['origin_mid'])

    def test_timeout_is_failed_not_blocked(self):
        self.fake.result = WorkResult(
            ok=False, kind='timeout', text='超时了', session_id='sess-1',
            duration_seconds=1800.0, output_bytes=10, artifacts=[],
            handoff=handoff_for('timeout', '超时了'), work_dir='/tmp/w')
        task_id = self.approved_task()
        self.assertEqual(self.worker.tick()['result'], 'failed')
        self.assertEqual(self.store.get_task(task_id)['state'], 'failed')

    def test_a_space_that_cannot_be_created_blocks_instead_of_crashing(self):
        task_id = self.approved_task()
        # 让这件活的工作目录位置被一个普通文件占住：准备目录必然失败，但 home/work 本身正常。
        blocker = self.home / 'work'
        blocker.mkdir(parents=True, exist_ok=True)
        (blocker / task_id).write_text('occupied', encoding='utf-8')
        summary = self.worker.tick()
        self.assertEqual(summary['result'], 'blocked')
        self.assertEqual(summary.get('reason'), 'workdir')
        self.assertEqual(self.store.get_task(task_id)['state'], 'blocked')

    def test_no_work_means_skip(self):
        self.assertEqual(self.worker.tick(), {'skipped': 'no_work'})

    # -- 3 任务包 ------------------------------------------------------------
    def test_the_prompt_carries_requirement_hints_and_the_space(self):
        task_id = self.approved_task(card='【活】把表汇总\n我打算：① 拉数据')
        self.worker.tick()
        prompt = self.fake.calls[0]['prompt']
        self.assertIn('把表汇总', prompt)
        self.assertIn('做', prompt, '主人批卡时说的话要带上')
        self.assertIn(str(self.home / 'work' / task_id / 'space'), prompt)

    def test_the_prompt_forbids_git_and_probing(self):
        self.approved_task()
        self.worker.tick()
        prompt = self.fake.calls[0]['prompt']
        self.assertIn('不要执行任何 git 命令', prompt)
        self.assertIn('不要探测环境', prompt)
        self.assertIn('产物', prompt)

    # -- 4 自检：不依赖 git ---------------------------------------------------
    def test_prepare_creates_the_work_root_and_does_not_need_git(self):
        self.assertFalse((self.home / 'work').exists())
        self.worker.prepare()
        self.assertTrue((self.home / 'work').is_dir())
        self.assertFalse((self.root / '.git').exists())
        self.assertFalse((self.home / '.git').exists())

    def test_prepare_fails_loudly_when_the_work_root_cannot_be_created(self):
        blocker = self.home / 'work'
        blocker.write_text('not a directory', encoding='utf-8')
        with self.assertRaises(RuntimeError) as caught:
            self.worker.prepare()
        self.assertIn('工作目录根', str(caught.exception))

    # -- 5 补发：干完但没发出去的，重领要补发而不是重跑 ----------------------
    def test_a_saved_result_is_resent_without_running_again(self):
        task_id = self.approved_task()
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 1)
        # 模拟"结论已落盘（result-a1.json）、但 Lead 在落账/ack 之前崩了"：
        # 任务仍是 running，事件被放回 pending。重领时必须补发，而不是再干一遍。
        self.store.connection.execute("UPDATE tasks SET state='running' WHERE id=?", (task_id,))
        self.store.connection.execute(
            "UPDATE events SET state='pending', consumer=NULL, claim_token=NULL, lease_until=NULL"
            " WHERE kind='work'")
        self.store.connection.commit()
        summary = self.worker.tick()
        self.assertTrue(summary.get('recovered'))
        self.assertEqual(len(self.fake.calls), 1, '补发不许再跑一遍')
        self.assertEqual(self.store.get_task(task_id)['state'], 'done')


class NoGitDependencyTests(unittest.TestCase):
    """代码层判据：干活端与工作台里**不许有 git 调用**（同事机上没有 git）。"""

    def test_worker_and_workbench_never_shell_out_to_git(self):
        root = Path(__file__).resolve().parent.parent
        offenders = []
        for name in ('bridge/worker.py', 'bridge/workbench.py'):
            text = (root / name).read_text(encoding='utf-8')
            for needle in ("['git'", '"git"', 'git worktree', 'git commit', 'git status',
                           'commit_worktree', 'worktree_root'):
                if needle in text:
                    offenders.append('%s → %s' % (name, needle))
        self.assertEqual([], offenders, '干活端不假设 git 存在：%s' % offenders)


if __name__ == '__main__':
    unittest.main()


class ProgressNoticeTests(unittest.TestCase):
    """长活期间要和主人保持可见：定期一条 say，条数有上限，重派幂等。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.addCleanup(self.store.close)
        self.store.register_consumer('dsh-worker', 'dsh', time.time(), role='worker')
        self.task = self.store.draft_task('oc_group', '重构报表脚本', 100, origin_mid='om_1')
        self.store.approve_task(self.task['id'], approval_mid='om_ok', approval_kind='quoted', needs=['local-files'],
                                hints_text='做', now=101)
        self.store.set_task_state(self.task['id'], 'running', 102)

    def test_it_publishes_bounded_progress_says(self):
        clock = [1000.0]
        task = self.store.get_task(self.task['id'])
        notice = worker_module._ProgressNotice(self.store, 'dsh-worker', task,
                                        now=lambda: clock[0], interval=0.02, limit=3).start()
        try:
            deadline = time.time() + 5
            while time.time() < deadline:
                rows = self.store.connection.execute(
                    "SELECT body,uuid FROM outbox WHERE kind='say'").fetchall()
                if len(rows) >= 3:
                    break
                time.sleep(0.01)
            clock[0] += 200
            time.sleep(0.1)
        finally:
            notice.stop()
        rows = self.store.connection.execute(
            "SELECT body,uuid FROM outbox WHERE kind='say' ORDER BY row_id").fetchall()
        self.assertEqual(len(rows), 3, '上限 3 条，不许刷屏')
        self.assertTrue(all('还在干' in row['body'] for row in rows), [r['body'] for r in rows])
        self.assertTrue(all('重构报表脚本' in row['body'] for row in rows))
        self.assertEqual(len({row['uuid'] for row in rows}), 3, 'uuid 带序号，互不相同')
        self.assertTrue(all(str(row['uuid']).startswith('work-progress:%s:' % self.task['id'])
                            for row in rows))

    def test_progress_failure_does_not_raise(self):
        task = self.store.get_task(self.task['id'])
        notice = worker_module._ProgressNotice(self.store, 'missing-consumer', task,
                                        now=time.time, interval=0.01, limit=1).start()
        try:
            time.sleep(0.1)
        finally:
            notice.stop()   # 内部吞掉异常：这里只要不抛


class LeaseRenewalTests(unittest.TestCase):
    """跑活期间续租：租约到期被回收再领 = 同一件活两个进程同时写。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'state.sqlite3')
        self.addCleanup(self.store.close)
        self.store.register_consumer('dsh-worker', 'dsh', time.time(), role='worker')
        self.task = self.store.draft_task('oc_group', '长活', 100, origin_mid='om_1')
        # 批准即派活（work 事件与状态改动同一个事务）
        self.store.approve_task(self.task['id'], approval_mid='om_ok', approval_kind='quoted', needs=['local-files'],
                                hints_text='做', now=101)
        events = self.store.claim_events('dsh-worker', 104, limit=1, lease_seconds=100,
                                        kind='work')
        self.assertEqual(len(events), 1, '批准之后必须有一条可领的 work 事件')
        self.event = events[0]

    def lease(self):
        return self.store.connection.execute(
            'SELECT lease_until FROM events WHERE id=?', (self.event['id'],)).fetchone()[0]

    def test_a_live_lease_can_be_extended(self):
        before = self.lease()
        ok = self.store.renew_event('dsh-worker', self.event['id'], 150, 600,
                                    claim_token=self.event['claim_token'])
        self.assertTrue(ok)
        self.assertAlmostEqual(self.lease(), 750, delta=1)

    def test_an_expired_lease_cannot_be_extended(self):
        self.assertFalse(self.store.renew_event('dsh-worker', self.event['id'], 500, 600,
                                                claim_token=self.event['claim_token']))

    def test_another_claim_token_cannot_extend(self):
        self.assertFalse(self.store.renew_event('dsh-worker', self.event['id'], 150, 600,
                                                claim_token='b' * 32))

    def test_the_heartbeat_extends_and_notices_loss(self):
        clock = [150.0]
        beat = worker_module._LeaseHeartbeat(self.store, 'dsh-worker', self.event,
                                             now=lambda: clock[0], interval=0.02, lease=600).start()
        try:
            deadline = time.time() + 3
            while time.time() < deadline and self.lease() <= 200:
                clock[0] += 1
                time.sleep(0.01)
            self.assertGreater(self.lease(), 200, '续租线程必须真的把租约往后推')
        finally:
            beat.stop()
        self.assertFalse(beat.lost)


class RunDirPruneTests(unittest.TestCase):
    """运行目录不能无限长：留最近 N 个 + 删太老的。"""

    def test_it_keeps_the_newest_and_drops_the_rest(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'dsh_consumer_t', Path(__file__).resolve().parents[1] / 'dsh-consumer.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base = time.time() - 100
            for index in range(6):
                run = root / ('run-%02d' % index)
                run.mkdir()
                (run / 'stdout.ndjson').write_text('x')
                os.utime(run, (base + index, base + index))   # 都很新，只按"数量"淘汰
            removed = module._prune_runs(root, keep=2, days=3650)
            left = sorted(path.name for path in root.iterdir())
        self.assertEqual(removed, 4)
        self.assertEqual(left, ['run-04', 'run-05'], '按 mtime 留最新的')

    def test_old_runs_are_removed_even_under_the_count(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'dsh_consumer_t2', Path(__file__).resolve().parents[1] / 'dsh-consumer.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / 'run-old'
            old.mkdir()
            os.utime(old, (1000, 1000))
            fresh = root / 'run-new'
            fresh.mkdir()
            module._prune_runs(root, keep=100, days=1)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
