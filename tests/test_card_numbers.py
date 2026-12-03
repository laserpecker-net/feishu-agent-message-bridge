# -*- coding: utf-8 -*-
"""卡号 ↔ 任务：**一一对应、持久、只增、VACUUM 不重排**（2026-12-02 主人要求）。

教训：卡号最初用 `tasks.rowid`，而 `tasks` 是**隐式 rowid** 表（主键是 TEXT），
SQLite 的 VACUUM 会重排这类表的 rowid → "#12 是哪张卡"会变。现在卡号存在真表
`cards(task_id, card_no UNIQUE)` 里，这才是"能对应得上"的事实。
"""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from bridge.store import Store


class CardNumberInvariantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(str(self.path))
        self.addCleanup(self.store.close)
        self.now = time.time()

    def test_every_task_gets_exactly_one_card_number(self):
        tasks = [self.store.draft_task('oc_x', '任务%d' % index, self.now + index)
                 for index in range(3)]
        numbers = [self.store.card_no_for(task['id']) for task in tasks]
        self.assertEqual(len(numbers), len(set(numbers)))
        for task, number in zip(tasks, numbers):
            self.assertGreaterEqual(number, 1)
            self.assertEqual(self.store.task_by_card_no(number)['id'], task['id'])

    def test_numbers_are_monotonic_and_never_reused(self):
        first = self.store.draft_task('oc_x', '甲', self.now)
        second = self.store.draft_task('oc_x', '乙', self.now + 1)
        a, b = self.store.card_no_for(first['id']), self.store.card_no_for(second['id'])
        self.assertLess(a, b)
        # 卡片换状态（open→running→blocked）都不改卡号
        self.store.approve_task(first['id'], approval_mid='om_1', approval_kind='command',
                                hints_text='批准', now=self.now + 2)
        self.assertEqual(self.store.card_no_for(first['id']), a)

    def test_vacuum_does_not_renumber_cards(self):
        tasks = [self.store.draft_task('oc_x', '任务%d' % index, self.now + index)
                 for index in range(3)]
        before = {task['id']: self.store.card_no_for(task['id']) for task in tasks}
        self.store.connection.execute('VACUUM')
        for task_id, number in before.items():
            self.assertEqual(self.store.card_no_for(task_id), number, 'VACUUM 之后卡号不许变')
            self.assertEqual(self.store.task_by_card_no(number)['id'], task_id)

    def test_mapping_survives_reopen(self):
        task = self.store.draft_task('oc_x', '甲', self.now)
        number = self.store.card_no_for(task['id'])
        self.store.close()
        reopened = Store(str(self.path))
        try:
            self.assertEqual(reopened.card_no_for(task['id']), number)
            self.assertEqual(reopened.task_by_card_no(number)['id'], task['id'])
        finally:
            reopened.close()
        self.store = Store(str(self.path))

    def test_old_database_gets_a_backfilled_number(self):
        """升级前建的卡（没有 cards 行）第一次打开时补号，且补号不改老号。"""
        task = self.store.draft_task('oc_x', '老卡', self.now)
        number = self.store.card_no_for(task['id'])
        self.store.close()
        raw = sqlite3.connect(str(self.path))
        raw.execute("DELETE FROM cards WHERE task_id=?", (task['id'],))
        raw.commit()
        raw.close()
        reopened = Store(str(self.path))
        try:
            self.assertEqual(reopened.task_by_card_no(number)['id'], task['id'],
                             '补号后同一个编号还指向同一张卡')
        finally:
            reopened.close()
        self.store = Store(str(self.path))

    def test_the_database_refuses_two_tasks_with_the_same_number(self):
        task = self.store.draft_task('oc_x', '甲', self.now)
        other = self.store.draft_task('oc_x', '乙', self.now + 1)
        number = self.store.card_no_for(task['id'])
        raw = sqlite3.connect(str(self.path))
        with self.assertRaises(sqlite3.IntegrityError):
            raw.execute('UPDATE cards SET card_no=? WHERE task_id=?', (number, other['id']))
        raw.close()
