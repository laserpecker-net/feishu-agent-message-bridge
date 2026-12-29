"""精确命令表：判定是确定性字符串匹配，不是"猜主人的意思"。

2026-11-17 主人拍板：说明书里的每一句都是**命令**，必须一个字不差；
「停一下」「继续」这类口语说法不算命令——它们会被回一句"命令要精确"，但**不执行**。

这里钉住四件事：

1. :func:`bridge.commands.match` 只认表里的词（含前后空格、句末一个标点）；
2. 近似说法不执行，但也不静默（回引导语，且有节流）；
3. 服务端只在**本人 + 私聊**时执行，群里一律不执行；
4. 说明书里的命令词与 :data:`bridge.commands.COMMANDS` 逐字一致（防漂移）。
"""

from tests.identity_doubles import UserModeDouble
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from bridge import commands, help as help_manual, hold
from bridge.service import Service

OWNER = 'ou_owner'
SELF_CHAT = 'oc_selfchat'
DM_CHAT = 'oc_private_dm'
GROUP_CHAT = 'oc_a_group'


def message(text, *, chat=SELF_CHAT, sender=OWNER, sender_type='user', mid='om_cmd'):
    return {
        'message_id': mid, 'chat_id': chat, 'msg_type': 'text',
        'sender': {'id': sender, 'sender_type': sender_type},
        'mentions': [{'id': OWNER, 'name': '本人'}],
        'body': {'content': json.dumps({'text': text}, ensure_ascii=False)},
        'create_time': str(int(time.time() * 1000)), 'deleted': False,
    }


class FakeTransport(UserModeDouble):
    def __init__(self, payloads):
        self.payloads = payloads
        self.sent = []

    def context(self, message):
        return []

    def probe_group(self, chat):
        pass

    def inventory(self):
        return []

    def get_message(self, mid):
        return self.payloads[mid]

    def send_text(self, chat_id, body, dedupe_uuid=None):
        self.sent.append((chat_id, body, dedupe_uuid))
        return 'om_sent_%d' % len(self.sent)

    def reply(self, mid, body, dedupe_uuid=None):
        self.sent.append((mid, body, dedupe_uuid))
        return 'om_sent_%d' % len(self.sent)



FakeTransport.owner_id = OWNER

def build_service(*payloads):
    folder = tempfile.TemporaryDirectory()
    home = Path(folder.name)
    config = {'target_open_id': OWNER, 'sending_enabled': True, 'agent_timeout': 60,
              'cursor_binary': '/fake', 'lark_binary': '/fake', 'self_chat_ids': [SELF_CHAT]}
    (home / 'config.json').write_text(json.dumps(config))
    service = Service(home, config)
    service.transport = FakeTransport({item['message_id']: item for item in payloads})
    service.authenticated.set()
    service.store.set_meta('service_epoch_ms', int(time.time() * 1000) - 86400000)
    return folder, service


def deliver(service, items):
    """把若干消息喂给 details 线程，等它们落成终态，然后停线程。"""
    now = time.time()
    service.store.begin_scan('live', 0, 1)
    service.store.ingest_search_page('live', [item['message_id'] for item in items], None, now)
    thread = threading.Thread(target=service.details, daemon=True)
    thread.start()
    deadline = time.time() + 8
    try:
        while time.time() < deadline:
            states = [service.store.get_message(item['message_id']) for item in items]
            if all(state and state['state'] not in ('queued', 'details_started', None) for state in states):
                break
            time.sleep(0.05)
    finally:
        service.stop.set()
        thread.join(5)
        assert not thread.is_alive(), 'worker thread leaked: %s' % thread.name
    return [service.store.get_message(item['message_id']) for item in items]


def bodies(service, mid):
    """这条消息触发的回执（有的命令按会话发，挂载点不是 inbox 行，所以按 uuid 一起捞）。"""
    rows = service.store.connection.execute(
        'SELECT body FROM outbox WHERE inbox_id=? OR uuid LIKE ? ORDER BY row_id',
        (mid, 'cmd:%s:%%' % mid)).fetchall()
    return [row['body'] for row in rows]


class MatchTests(unittest.TestCase):
    def test_every_advertised_command_hits(self):
        # 带必填载荷的命令（`记下 <内容>`）光发命令词不算命令——这是"不许吞掉一句话"的判据。
        samples = {'记下': '记下 汇报先给结论', '取消': '取消 12'}
        for word in commands.ADVERTISED:
            text = samples.get(word, word)
            with self.subTest(word=word):
                self.assertIsNotNone(commands.match(text))
                self.assertIsNotNone(commands.match('  ' + text + '  '))
                self.assertIsNotNone(commands.match(text + '。'))
                self.assertIsNotNone(commands.match('@_user_1 ' + text + '！'))
            if word in samples:
                self.assertIsNone(commands.match(word))

    def test_help_is_case_insensitive(self):
        self.assertEqual(commands.match('HELP')[0], 'help')

    def test_remember_needs_payload(self):
        # 新写法（无冒号）+ 旧写法（有冒号）都算，**内容不能为空**。
        self.assertEqual(commands.match('记下 汇报先给结论'), ('remember', '汇报先给结论'))
        self.assertEqual(commands.match('记下汇报先给结论'), ('remember', '汇报先给结论'))
        self.assertEqual(commands.match('记住：汇报先给结论'), ('remember', '汇报先给结论'))
        self.assertEqual(commands.match('记住:汇报先给结论'), ('remember', '汇报先给结论'))
        self.assertEqual(commands.match('记住 汇报先给结论'), ('remember', '汇报先给结论'))
        for word in ('记下', '记下 ', '记住：', '记住'):
            with self.subTest(word=word):
                self.assertIsNone(commands.match(word))

    def test_hold_and_release_use_the_same_switch(self):
        self.assertEqual(commands.match('下班')[0], 'hold')
        self.assertEqual(commands.match('上班')[0], 'release')
        # 开关不再自带一份词表：控制通道与私聊命令共用这一个判定。
        self.assertFalse(hasattr(hold, 'command_for'))

    def test_near_miss_words_do_not_match(self):
        # 注意：**决定词**（取消/等等/算了/不要…）不在这里——它们是审批答复的一部分，
        # 放进来就会让"回哪个词"取决于 5 分钟节流窗口（2026-11-30 圆桌 P1）。
        # 2026-12-02 起「帮助/说明书」是**真命令**（help 的别名），不再算近似词。
        for word in ('停一下', '继续', '下班了', '上班了', '暂停', '恢复',
                     '怎么用', '帮助一下', '撤回一下', '状态如何'):
            with self.subTest(word=word):
                self.assertIsNone(commands.match(word))
                self.assertTrue(commands.looks_like_command(word))

    def test_approve_and_retry_are_two_words_two_objects(self):
        # 新词：批准 只批待批卡、重试 只管卡住的活——编号不再串队列。
        self.assertEqual(commands.match('批准'), ('approve', None))
        self.assertEqual(commands.match('批准 2'), ('approve', '2'))
        self.assertEqual(commands.match('重试'), ('retry', None))
        self.assertEqual(commands.match('重试 1'), ('retry', '1'))
        self.assertEqual(commands.match(' 批准 '), ('approve', None))
        self.assertEqual(commands.match('重试。'), ('retry', None))
        for word in ('批准了', '批准一下', '批准 2 张', '批准x', '批准 -1',
                     '重试了', '重试 1 张', '重试x'):
            with self.subTest(word=word):
                self.assertIsNone(commands.match(word))

    def test_the_old_execute_word_still_works_as_an_alias(self):
        # 旧词不消失（肌肉记忆/旧文档），但**不写在说明书里**：它只是别名。
        self.assertEqual(commands.match('执行'), ('execute', None))
        self.assertEqual(commands.match('执行 2'), ('execute', '2'))
        self.assertEqual(commands.match('执行 待批 2'), ('execute', '待批 2'))
        self.assertEqual(commands.match('执行 卡住 1'), ('execute', '卡住 1'))
        for word in ('执行了', '执行一下', '执行 2 张', '执行x', '执行 -1'):
            with self.subTest(word=word):
                self.assertIsNone(commands.match(word))

    def test_plain_sentence_is_not_a_command(self):
        self.assertIsNone(commands.match('帮我把那个表格看一下'))
        self.assertFalse(commands.looks_like_command('帮我把那个表格看一下'))

    def test_guide_names_the_precise_commands(self):
        # GUIDE 从 ADVERTISED 生成：新词必须在，旧词（别名）不在广告里。
        for word in ('下班', '上班', '状态', '记忆', '忘掉', '帮助', '批准', '重试'):
            self.assertIn(word, commands.guide())
        self.assertIn('[任务卡片编号]', commands.guide())
        self.assertIn('<需要记忆的内容>', commands.guide())

    def test_manual_matches_the_table(self):
        body = help_manual.text()
        for word in commands.ADVERTISED:
            with self.subTest(word=word):
                # 说明书用 usage（含 [] / <> 参数）作为命令标题：批准 [编号] / 记下 <内容>
                self.assertIn(commands.COMMANDS[word]['usage'], body)


class ManualTests(unittest.TestCase):
    def test_every_command_has_what_when_example(self):
        lines = help_manual.text().splitlines()
        for word in commands.ADVERTISED:
            with self.subTest(word=word):
                start = lines.index('- ' + commands.COMMANDS[word]['usage'])
                self.assertTrue(lines[start + 1].startswith('  做什么：'), lines[start + 1])
                self.assertTrue(lines[start + 2].startswith('  什么时候用：'), lines[start + 2])
                self.assertTrue(lines[start + 3].startswith('  示例：'), lines[start + 3])
                # 四行都非空：只说"做什么"不算，得真的写了什么时候用、给了例子
                self.assertGreater(len(lines[start + 2].strip()), len('什么时候用：'))
                self.assertGreater(len(lines[start + 3].strip()), len('示例：'))

    def test_manual_lists_commands_in_table_order(self):
        body = help_manual.text()
        positions = [body.index('- ' + commands.COMMANDS[word]['usage'])
                     for word in commands.ADVERTISED]
        self.assertEqual(positions, sorted(positions))
        # 每个 usage 只出现一次（没有重复广告）
        for word in commands.ADVERTISED:
            self.assertEqual(body.count('- ' + commands.COMMANDS[word]['usage']), 1)

    def test_manual_explains_numbering(self):
        body = help_manual.text()
        self.assertIn('批准 12', body)          # 示例用固定卡号
        self.assertIn('重试 7', body)
        self.assertIn('卡号', body)
        self.assertIn('不会变', body)


class DeliveryTests(unittest.TestCase):
    def run_one(self, text, *, chat=SELF_CHAT, mid='om_cmd'):
        folder, service = build_service(message(text, chat=chat, mid=mid))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        deliver(service, [message(text, chat=chat, mid=mid)])
        return service, bodies(service, mid)

    def test_status_reports_running_and_pending(self):
        service, said = self.run_one('状态')
        self.assertEqual(len(said), 1)
        self.assertIn('正常接待', said[0])
        self.assertIn('等你批的卡', said[0])
        self.assertEqual(service.store.get_message('om_cmd')['error'], 'command:status')

    def test_hold_then_status_then_release(self):
        folder, service = build_service(message('下班', mid='om_down'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        deliver(service, [message('下班', mid='om_down')])
        self.assertTrue(hold.read_state(service.home).get('active'))
        self.assertIn('已下班', service.transport.sent[0][1])
        self.assertIn('我已下班', service.status_line(time.time()))
        service.run_command('release', None, SELF_CHAT, 'om_up', time.time() + 1)
        self.assertFalse(hold.read_state(service.home).get('active'))
        self.assertIn('正常接待', service.status_line(time.time()))

    def test_remember_list_revert_roundtrip(self):
        folder, service = build_service(message('记住：汇报先给结论', mid='om_remember'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        deliver(service, [message('记住：汇报先给结论', mid='om_remember')])
        said = bodies(service, 'om_remember')
        self.assertEqual(len(said), 1)
        self.assertIn('记下了', said[0])
        self.assertIn('汇报先给结论', said[0])

        service.run_command('list', None, SELF_CHAT, 'om_list_1', time.time() + 1)
        self.assertIn('汇报先给结论', bodies(service, 'om_remember')[-1])

        service.run_command('revert', None, SELF_CHAT, 'om_revert', time.time() + 2)
        self.assertIn('已忘掉', bodies(service, 'om_revert')[-1])
        service.run_command('list', None, SELF_CHAT, 'om_list_2', time.time() + 3)
        self.assertIn('没有生效的记忆条目', bodies(service, 'om_list_2')[-1])

    def test_near_miss_gets_a_guide_but_does_nothing(self):
        service, said = self.run_one('停一下')
        self.assertEqual(len(said), 1)
        self.assertIn('命令要精确', said[0])
        self.assertFalse(hold.read_state(service.home).get('active'))
        self.assertEqual(service.store.get_message('om_cmd')['error'], 'command_unclear')

    def test_guide_is_throttled_per_chat(self):
        folder, service = build_service(
            message('停一下', mid='om_a'), message('继续', mid='om_b'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        deliver(service, [message('停一下', mid='om_a'), message('继续', mid='om_b')])
        self.assertEqual(len(bodies(service, 'om_a')), 1)
        self.assertEqual(bodies(service, 'om_b'), [])

    def test_group_command_is_not_executed(self):
        folder, service = build_service(message('状态', chat=GROUP_CHAT, mid='om_group'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        service.store.register_groups([{'chat_id': GROUP_CHAT, 'name': 'g', 'present': True}], time.time())
        deliver(service, [message('状态', chat=GROUP_CHAT, mid='om_group')])
        self.assertEqual(bodies(service, 'om_group'), [])
        self.assertNotEqual(service.store.get_message('om_group')['error'], 'command:status')

    def test_someone_else_command_is_not_executed(self):
        folder, service = build_service(message('状态', sender='ou_other', mid='om_other'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        deliver(service, [message('状态', sender='ou_other', mid='om_other')])
        self.assertEqual(bodies(service, 'om_other'), [])

    def test_replay_does_not_reply_twice(self):
        folder, service = build_service(message('状态', chat=DM_CHAT, mid='om_dm'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        deliver(service, [message('状态', chat=DM_CHAT, mid='om_dm')])
        first = len(bodies(service, 'om_dm'))
        service.run_command('status', None, DM_CHAT, 'om_dm', time.time() + 1)
        self.assertEqual(len(bodies(service, 'om_dm')), first)  # uuid 相同，不重发

    def test_private_dm_without_mention_still_works(self):
        folder, service = build_service(message('状态', chat=DM_CHAT, mid='om_dm2'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        deliver(service, [message('状态', chat=DM_CHAT, mid='om_dm2')])
        self.assertEqual(len(bodies(service, 'om_dm2')), 1)


if __name__ == '__main__':
    unittest.main()

class ExecuteTests(unittest.TestCase):
    """``执行``：批准一张待批卡；编号与 ``状态`` 同源。"""

    def setup_service(self, *titles, text='执行', mid='om_cmd', chat=SELF_CHAT, sender=OWNER,
                      register_group=False):
        payload = message(text, mid=mid, chat=chat, sender=sender)
        folder, service = build_service(payload)
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        if register_group:
            service.store.register_groups([{'chat_id': chat, 'name': 'g', 'present': True}],
                                          time.time())
        now = time.time()
        ids = [service.store.draft_task(SELF_CHAT, title, now + index)['id']
               for index, title in enumerate(titles)]
        deliver(service, [payload])
        return service, ids

    def task_state(self, service, task_id):
        return [task for task in service.store.tasks() if task['id'] == task_id][0]

    def test_single_pending_is_approved_as_command(self):
        service, ids = self.setup_service('补今天的项目日志')
        task = self.task_state(service, ids[0])
        self.assertEqual(task['state'], 'running')
        self.assertEqual(task['approval_kind'], 'command')
        self.assertEqual(task['approval_mid'], 'om_cmd')
        self.assertEqual([item['text'] for item in task['hints']], ['执行'])
        said = bodies(service, 'om_cmd')
        self.assertTrue(any('已批准' in body for body in said), said)

    def test_two_pending_without_number_lists_them_with_card_numbers(self):
        service, ids = self.setup_service('第一件事', '第二件事')
        self.assertEqual(self.task_state(service, ids[0])['state'], 'open')
        self.assertEqual(self.task_state(service, ids[1])['state'], 'open')
        said = bodies(service, 'om_cmd')
        # 列表带**固定卡号**（#N），不是 1./2. 这种会挪位的序号
        cards = [int(item['card_no']) for item in service.store.approval_queue()]
        self.assertTrue(any('#%d 第一件事' % cards[0] in body and '#%d 第二件事' % cards[1] in body
                            for body in said), said)

    def test_card_number_picks_that_card(self):
        service, ids = self.setup_service('第一件事', '第二件事')
        cards = [int(item['card_no']) for item in service.store.approval_queue()]
        now = time.time()
        service.run_command('approve', str(cards[1]), SELF_CHAT, 'om_cmd2', now,
                            text='批准 %d' % cards[1])
        self.assertEqual(self.task_state(service, ids[0])['state'], 'open')
        self.assertEqual(self.task_state(service, ids[1])['state'], 'running')
        self.assertEqual(self.task_state(service, ids[1])['approval_kind'], 'command')

    def test_unknown_card_number_does_nothing(self):
        service, ids = self.setup_service('唯一一件事', text='批准 999')
        self.assertEqual(self.task_state(service, ids[0])['state'], 'open')
        said = bodies(service, 'om_cmd')
        self.assertTrue(any('没有卡号 #999' in body for body in said), said)

    def test_no_pending_says_so(self):
        service, _ = self.setup_service()
        said = bodies(service, 'om_cmd')
        self.assertTrue(any('没有等你批的卡' in body for body in said), said)

    def test_repeating_execute_is_idempotent(self):
        service, ids = self.setup_service('补今天的项目日志')
        now = time.time()
        service.run_command('execute', None, SELF_CHAT, 'om_cmd', now, text='执行')
        task = self.task_state(service, ids[0])
        self.assertEqual(task['state'], 'running')
        self.assertEqual(len(task['hints']), 1)

    def test_group_command_is_not_executed(self):
        service, ids = self.setup_service('补今天的项目日志', chat=GROUP_CHAT,
                                          register_group=True)
        self.assertEqual(self.task_state(service, ids[0])['state'], 'open')
        self.assertNotEqual(service.store.get_message('om_cmd')['error'], 'command:execute')

    def test_someone_else_command_is_not_executed(self):
        service, ids = self.setup_service('补今天的项目日志', sender='ou_someone')
        self.assertEqual(self.task_state(service, ids[0])['state'], 'open')
        self.assertNotEqual(service.store.get_message('om_cmd')['error'], 'command:execute')

    def test_status_lists_cards_with_stable_numbers(self):
        payload = message('状态', mid='om_status')
        folder, service = build_service(payload)
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        now = time.time()
        service.store.draft_task(SELF_CHAT, '第一件事', now)
        service.store.draft_task(SELF_CHAT, '第二件事', now + 1)
        cards = [int(item['card_no']) for item in service.store.approval_queue()]
        deliver(service, [payload])
        said = bodies(service, 'om_status')
        self.assertTrue(any('#%d 第一件事' % cards[0] in body
                            and '#%d 第二件事' % cards[1] in body for body in said), said)


class CardNumberStabilityTests(unittest.TestCase):
    """卡号是**固定编号**（tasks.rowid，正整数递增），不是会挪位的列表序号。"""

    def test_card_numbers_are_positive_and_increasing(self):
        folder, service = build_service(message('状态', mid='om_x'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        now = time.time()
        drafted = []
        for index, title in enumerate(('甲', '乙', '丙')):
            task = service.store.draft_task(SELF_CHAT, title, now + index)
            numbers = {item['id']: int(item['card_no'])
                       for item in service.store.approval_queue()}
            drafted.append(numbers[task['id']])
        # 卡号 = rowid：正整数、按建卡顺序严格递增（列表展示顺序是另一回事）
        self.assertTrue(all(number >= 1 for number in drafted))
        self.assertEqual(drafted, sorted(drafted))
        self.assertEqual(len(set(drafted)), len(drafted))

    def test_a_new_card_does_not_renumber_existing_ones(self):
        """新卡进来后，老卡的卡号不变（这正是"序号会挪位"要解决的问题）。"""
        folder, service = build_service(message('状态', mid='om_x'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        now = time.time()
        service.store.draft_task(SELF_CHAT, '老的', now)
        first = int(service.store.approval_queue()[0]['card_no'])
        service.store.draft_task(SELF_CHAT, '新的', now + 1)
        cards = {int(item['card_no']): item['title'] for item in service.store.approval_queue()}
        self.assertEqual(cards[first], '老的')

    def test_cards_share_one_number_space_across_both_queues(self):
        folder, service = build_service(message('状态', mid='om_x'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(service.store.close)
        now = time.time()
        pending = service.store.draft_task(SELF_CHAT, '待批的', now)
        blocked = service.store.draft_task(SELF_CHAT, '卡住的', now + 1)
        service.store.set_task_state(blocked['id'], 'blocked', now)
        numbers = ([int(i['card_no']) for i in service.store.approval_queue()]
                   + [int(i['card_no']) for i in service.store.blocked_queue()])
        self.assertEqual(len(numbers), len(set(numbers)), '卡号不能同时属于两个队列')


class CardNumberReceiptTests(unittest.TestCase):
    """回执要按卡号说清楚，而且 CLI/测试直接调命令（没有 inbox 行）时也要发得出去。"""

    def setUp(self):
        folder, self.service = build_service(message('状态', mid='om_x'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(self.service.store.close)
        self.now = time.time()
        self.first = self.service.store.draft_task(SELF_CHAT, '第一件事', self.now)
        self.second = self.service.store.draft_task(SELF_CHAT, '第二件事', self.now + 1)

    def bodies(self):
        return [row['body'] for row in self.service.store.connection.execute(
            'SELECT body FROM outbox ORDER BY row_id').fetchall()]

    def test_approve_by_card_number_reports_that_number(self):
        cards = [int(item['card_no']) for item in self.service.store.approval_queue()]
        self.service.run_command('approve', str(cards[1]), SELF_CHAT, 'om_cmd',
                                 self.now + 10, text='批准 %d' % cards[1])
        said = self.bodies()
        self.assertTrue(any('已批准 #%d' % cards[1] in body for body in said), said)
        self.assertEqual(self.task_state(self.second['id'])['state'], 'running')
        self.assertEqual(self.task_state(self.first['id'])['state'], 'open')

    def test_unknown_card_number_is_reported_not_silently_ignored(self):
        self.service.run_command('approve', '999', SELF_CHAT, 'om_cmd', self.now + 10)
        said = self.bodies()
        self.assertTrue(any('没有卡号 #999' in body for body in said), said)
        self.assertEqual(self.task_state(self.first['id'])['state'], 'open')

    def test_a_card_in_the_other_queue_points_to_the_right_word(self):
        self.service.store.set_task_state(self.second['id'], 'blocked', self.now + 2)
        card = int(self.service.store.blocked_queue()[0]['card_no'])
        self.service.run_command('approve', str(card), SELF_CHAT, 'om_cmd', self.now + 10)
        said = self.bodies()
        self.assertTrue(any('卡住的活' in body and '重试 %d' % card in body for body in said), said)

    def task_state(self, task_id):
        return [task for task in self.service.store.tasks() if task['id'] == task_id][0]


class KnowledgeListCommandTests(unittest.TestCase):
    """`知识 [条数]`：列出已经入库（共享库）的知识，带来源；条数可选、有上限。"""

    def setUp(self):
        folder, self.service = build_service(message('状态', mid='om_x'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(self.service.store.close)
        self.now = time.time()

    def bodies(self):
        return [row['body'] for row in self.service.store.connection.execute(
            'SELECT body FROM outbox ORDER BY row_id').fetchall()]

    def fake_list(self, items, *, state='ok', has_more=False, replace=None):
        from unittest import mock
        result = {'state': state, 'teachings': items, 'has_more': has_more,
                  'error_code': None}
        if replace:
            result.update(replace)
        return mock.patch('bridge.shared_teach.list_teachings', return_value=result)

    def test_it_lists_entries_with_source_titles(self):
        items = [{'id': 'k-1', 'kind': 'fact', 'expose': 'say', 'text': '搜索联想规则：空输入不联想',
                  'source': {'title': '搜索联想规则'}},
                 {'id': 'k-2', 'kind': 'lesson', 'text': '别改数字', 'source': {}}]
        with self.fake_list(items, has_more=True):
            self.service.run_command('knowledge_list', None, SELF_CHAT, 'om_k', self.now)
        said = self.bodies()[-1]
        self.assertIn('[fact]', said)
        self.assertIn('来源：《搜索联想规则》', said)
        self.assertIn('还有更多', said)

    def test_it_caps_the_number_and_rejects_non_numbers(self):
        items = [{'id': 'k-%d' % i, 'kind': 'fact', 'text': '条目%d' % i} for i in range(3)]
        with self.fake_list(items) as patched:
            self.service.run_command('knowledge_list', '30', SELF_CHAT, 'om_k2', self.now)
        self.assertEqual(patched.call_args.kwargs.get('limit'), 30)
        self.service.run_command('knowledge_list', '很多', SELF_CHAT, 'om_k3', self.now)
        self.assertIn('只能跟条数', self.bodies()[-1])

    def test_disabled_shared_library_says_so_and_points_at_local_memory(self):
        with self.fake_list([], state='disabled'):
            self.service.run_command('knowledge_list', None, SELF_CHAT, 'om_k4', self.now)
        said = self.bodies()[-1]
        self.assertIn('共享库没开', said)
        self.assertIn('记忆', said)

    def test_an_unreachable_library_is_reported_not_silently_empty(self):
        with self.fake_list([], state='degraded', replace={'error_code': 'timeout'}):
            self.service.run_command('knowledge_list', None, SELF_CHAT, 'om_k5', self.now)
        said = self.bodies()[-1]
        self.assertIn('暂时读不到共享库', said)
        self.assertIn('timeout', said)


class CancelAndProgressTests(unittest.TestCase):
    """`取消 <卡号>` 与 `进度 [卡号]`：都要按卡号说话，找不到就明说。"""

    def setUp(self):
        folder, self.service = build_service(message('状态', mid='om_x'))
        self.addCleanup(folder.cleanup)
        self.addCleanup(self.service.store.close)
        self.now = time.time()
        self.task = self.service.store.draft_task(SELF_CHAT, '整理三月销售明细', self.now)
        self.number = self.service.store.card_no_for(self.task['id'])

    def bodies(self):
        return [row['body'] for row in self.service.store.connection.execute(
            'SELECT body FROM outbox ORDER BY row_id').fetchall()]

    def test_cancel_by_card_number_ends_the_task(self):
        self.service.run_command('cancel', str(self.number), SELF_CHAT, 'om_c1', self.now)
        task = self.service.store.get_task(self.task['id'])
        self.assertEqual(task['state'], 'cancelled')
        self.assertIn('已取消 #%d' % self.number, self.bodies()[-1])

    def test_cancel_unknown_card_says_so(self):
        self.service.run_command('cancel', '999', SELF_CHAT, 'om_c2', self.now)
        self.assertIn('没有卡号 #999', self.bodies()[-1])
        self.assertEqual(self.service.store.get_task(self.task['id'])['state'], 'open')

    def test_cancel_a_finished_task_is_a_no_op_with_explanation(self):
        self.service.store.set_task_state(self.task['id'], 'done', self.now)
        self.service.run_command('cancel', str(self.number), SELF_CHAT, 'om_c3', self.now)
        self.assertIn('已经结束了', self.bodies()[-1])

    def test_progress_shows_queue_before_worker_claim(self):
        self.service.store.approve_task(self.task['id'], approval_mid='om_go', approval_kind='panel',
                                        hints_text='', needs=['local-files'], now=self.now)
        body = self.service._card_progress(str(self.number), self.now)
        self.assertIn('排队中', body)
        self.assertNotIn('执行中', body)

    def test_progress_reports_sent_and_missing_files_without_cutting_an_amount(self):
        from unittest.mock import patch
        title = '核对 A 店和 B 店当天退单及物流明细，生成对账凭证文件及销售明细表，合计 169 元'
        task = dict(self.task, title=title, state='done', artifacts=[{'path':'a.csv'}],
                    steps=[{'note':'结论：done。反复列出很长的表格'}])
        info = {'delivery':{'sent'}, 'files_queued':1}
        with patch.object(self.service.store, 'work_progress', return_value=info):
            sent = self.service._render_progress([task], self.now)
            self.assertIn(title, sent)
            self.assertIn('结果已发送，含 1 个附件', sent)
            self.assertNotIn('很长的表格', sent)
            info['files_queued'] = 0
            self.assertIn('1 个文件未排队回传', self.service._render_progress([task], self.now))
            info['delivery'] = {'sent', 'needs_attention'}
            self.assertIn('需核实', self.service._render_progress([task], self.now))

    def test_progress_lists_active_cards_with_numbers(self):
        self.service.run_command('progress', None, SELF_CHAT, 'om_p1', self.now)
        said = self.bodies()[-1]
        self.assertIn('#%d' % self.number, said)
        self.assertIn('在办的事', said)

    def test_progress_for_one_card_and_unknown_card(self):
        self.service.run_command('progress', str(self.number), SELF_CHAT, 'om_p2', self.now)
        self.assertIn('#%d' % self.number, self.bodies()[-1])
        self.service.run_command('progress', '999', SELF_CHAT, 'om_p3', self.now)
        self.assertIn('没有卡号 #999', self.bodies()[-1])
