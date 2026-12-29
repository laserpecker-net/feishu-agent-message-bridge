import unittest

from bridge.desk_intent import parse


class DeskIntentTest(unittest.TestCase):
    def check(self, cases):
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(parse(text), expected)

    def test_status(self):
        self.check([
            ("这件事进展如何？", ("status", "")),
            ("现在到哪一步了", ("status", "")),
            ("现在到哪一步了？", ("status", "")),
        ])

    def test_watch(self):
        self.check([
            ("明天下午三点只提醒我核对附件，先别联系群里", ("watch", "明天下午三点")),
            ("明天下午三点提醒我跟进", ("watch", "明天下午三点")),
            ("下周一上午九点提醒我", ("watch", "下周一上午九点")),
            ("提醒我明天下午三点检查一下", ("watch", "明天下午三点")),
            ("明天三点提醒我", ("watch", "明天三点")),
            ("记住，提醒我明天下午三点看说明书", ("watch", "明天下午三点")),
        ])

    def test_draft(self):
        text = "把缺的两项整理成给原群的回复，先给我看"
        self.check([
            (text, ("draft", text)),
            ("帮我起草回复", ("draft", "帮我起草回复")),
            ("请帮我写一份给原群的回复，先给我看", ("draft", "请帮我写一份给原群的回复，先给我看")),
        ])

    def test_note_and_alias(self):
        self.check([
            ("备注：等对方给出时间", ("note", "等对方给出时间")),
            ("备注: 等对方给出时间。", ("note", "等对方给出时间。")),
            ("改名为日本站复盘", ("alias", "日本站复盘")),
            ("改名为日本站复盘。", ("alias", "日本站复盘")),
        ])

    def test_refuse_unselected_actions_and_ambiguity(self):
        self.check([
            ("不要提醒我", ("", "")),
            ("不需要提醒我明天下午三点", ("", "")),
            ("如果明天下午三点提醒我", ("", "")),
            ("他说提醒我明天下午三点", ("", "")),
            ("小王说提醒我明天下午三点", ("", "")),
            ("同事说明天下午三点提醒我", ("", "")),
            ("明天下午三点可能提醒我", ("", "")),
            ("明天下午三点提醒我？", ("", "")),
            ("提醒小王明天下午三点跟进", ("", "")),
            ("帮我发到原群", ("", "")),
            ("把回复转发给客户", ("", "")),
            ("通过这个任务", ("", "")),
            ("重派给小王", ("", "")),
            ("取消这个任务", ("", "")),
            ("删除任务", ("", "")),
            ("帮我起草回复并发到群里", ("", "")),
            ("这件事进展如何？帮我催一下", ("", "")),
            ("先别联系群里", ("", "")),
            ("", ("", "")),
            (None, ("", "")),
        ])


if __name__ == "__main__":
    unittest.main()
