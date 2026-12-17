"""边界记忆（2026-12-09）：退回记录的读取与提示词注入。

两条硬要求：
1. **只喂类别与原因，不把标题/任务 id 搬进提示词**（记忆是给模型做判断的，不是原话搬运）；
2. 文件缺失/坏行不许抛错（起草不能因为记忆坏了而失败）。
"""
import json
import tempfile
import unittest
from pathlib import Path

import agent_prompt
from bridge.boundary import load_boundary_notes, render_boundary_notes


class BoundaryMemoryCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.path = self.home / 'worker-boundary.jsonl'

    def tearDown(self):
        self.temp.cleanup()

    def write(self, rows):
        with self.path.open('w', encoding='utf-8') as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + '\n')

    def test_missing_file_returns_empty(self):
        self.assertEqual(load_boundary_notes(self.home), [])
        self.assertEqual(render_boundary_notes([]), '')

    def test_bad_lines_are_skipped(self):
        self.path.write_text('{not json}\n[]\n', encoding='utf-8')
        self.assertEqual(load_boundary_notes(self.home), [])

    def test_only_needs_and_reason_survive(self):
        self.write([{
            'at': 1, 'task_id': 'tsk_secret_id', 'title': '某客户的原话标题',
            'needs': ['external-system', 'credentials'],
            'reason': '要登录 BI 查数，我没有账号',
        }])
        notes = load_boundary_notes(self.home)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]['needs'], ['external-system', 'credentials'])
        self.assertIn('BI', notes[0]['reason'])
        self.assertNotIn('tsk_secret_id', json.dumps(notes, ensure_ascii=False))
        self.assertNotIn('某客户', json.dumps(notes, ensure_ascii=False))

    def test_reason_is_truncated_and_whitespace_flattened(self):
        self.write([{'needs': ['browser'], 'reason': '第一行\n第二行 ' + '很长' * 80}])
        note = load_boundary_notes(self.home)[0]
        self.assertNotIn('\n', note['reason'])
        self.assertLessEqual(len(note['reason']), 60)

    def test_limit_keeps_latest(self):
        self.write([{'needs': ['browser'], 'reason': '第%d条' % index} for index in range(20)])
        notes = load_boundary_notes(self.home, limit=3)
        self.assertEqual(len(notes), 3)
        self.assertEqual(notes[-1]['reason'], '第19条')

    def test_prompt_section_injected_only_for_group(self):
        notes = render_boundary_notes([{'needs': ['external-system'], 'reason': '要登录 BI'}])
        group = agent_prompt.build_prompt(
            {'text': '群里的活', 'chat_type': 'group', 'chat_name': '群'},
            boundary_notes=notes)
        p2p = agent_prompt.build_prompt(
            {'text': '私聊的话', 'chat_type': 'p2p', 'chat_name': '私聊'},
            boundary_notes=notes)
        self.assertIn('能力边界记忆', group)
        self.assertIn('external-system', group)
        self.assertNotIn('能力边界记忆', p2p)
        self.assertNotIn('能力边界记忆', agent_prompt.build_prompt(
            {'text': '群里的活', 'chat_type': 'group', 'chat_name': '群'}))


if __name__ == '__main__':
    unittest.main()
