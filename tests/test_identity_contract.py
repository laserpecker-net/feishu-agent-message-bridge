"""身份契约测试：同一份语义，`as_user` 与 `as_bot` 必须给同一个答案（借 dsh-im 的契约测试写法）。

为什么要有它：一台机器只有**一种**身份（`identity.mode = user | bot`），业务层不许写
``if mode == 'bot'``。这条纪律的安全网一直是"两个身份各自的单测"——但两边各写各的，
**分叉了也没人知道**（`user.command_chat_ok` 和 `bot.command_chat_ok` 就是两个实现）。
dsh-im 的做法是把同一份契约循环跑遍所有实现（它的 `all nine Host RPCs` 那类用例）：
一个 `for` 循环 + `subTest`，任何一边"语义漂了"当场红。

判定原则：**只断言两边真正共享的语义**。设计上本来就不同的（谁的私聊能发命令、控制通道要不要轮询）
写成"各自成立的事实"，并在注释里点明差异是设计而不是 bug——否则这个测试会逼着两边改成一样，
那才是真的错（`CONTRACTS.md` §身份层 那张表就是这样分工的）。
"""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge.identity.base import Identity
from bridge.identity.bot import BotIdentity
from bridge.identity.user import UserIdentity

OWNER = 'ou_owner_0001'
APP_ID = 'cli_demo0000000000'
BOT_OPEN_ID = 'ou_bot_0001'


#: 假 lark-cli：只回答"这台机器上有什么会话"（对账窗口要用）。真机行为不在这里验证。
FAKE_LARK = '#!/bin/sh\nprintf \'{"ok":true,"data":{"chats":[]}}\'\n'


def user_config(**extra):
    config = {'target_open_id': OWNER, 'signature': '测试署名'}
    config.update(extra)
    return config


def bot_config(lark_binary=None, **bot):
    payload = {'app_id': APP_ID, 'bot_open_id': BOT_OPEN_ID}
    payload.update(bot)
    config = {'target_open_id': OWNER, 'identity': {'mode': 'bot', 'bot': payload}}
    if lark_binary:
        config['lark_binary'] = lark_binary
    return config


def build(mode, lark_binary):
    """两种身份都**真的**实例化：替身能过、真类过不了，才是真契约。"""
    if mode == 'user':
        return UserIdentity(user_config(lark_binary=lark_binary), threading.Event())
    return BotIdentity(bot_config(lark_binary=lark_binary))


#: 循环的清单就是"本仓全部身份实现"。新增第三种身份时，把它加进来，
#: 下面每个契约用例会自动开始要求它也满足同一份语义。
MODES = ('user', 'bot')


class IdentityContractTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        binary = Path(folder.name) / 'lark-cli'
        binary.write_text(FAKE_LARK)
        binary.chmod(0o700)
        self.lark_binary = str(binary)

    def each(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                yield mode, build(mode, self.lark_binary)

    def test_both_are_identity_instances_with_distinct_self_guard(self):
        """身份守卫是**唯一**允许两边不同的开关：个人账号要防"回自己的话"，机器人天然不用。"""
        seen = {}
        for mode, identity in self.each():
            self.assertIsInstance(identity, Identity)
            self.assertEqual(identity.mode, mode)
            seen[mode] = identity.needs_self_guard
        self.assertTrue(seen['user'])
        self.assertFalse(seen['bot'])

    def test_owner_is_the_configured_target_and_nobody_else(self):
        for _mode, identity in self.each():
            self.assertTrue(identity.is_owner(OWNER), '配置里的本人必须能批、能发命令')
            self.assertFalse(identity.is_owner('ou_someone_else'))
            self.assertFalse(identity.is_owner(''))
            self.assertFalse(identity.is_owner(None))
            owners = list(identity.owner_open_ids())
            self.assertIn(OWNER, owners)
            self.assertTrue(all(isinstance(item, str) and item for item in owners))

    def test_self_sender_id_is_the_platform_sender_identity(self):
        """回读校验靠它：**谁是"我发的"**由身份层回答，业务层不猜。"""
        expect = {'user': OWNER, 'bot': APP_ID}
        for mode, identity in self.each():
            sender = identity.self_sender_id()
            self.assertTrue(isinstance(sender, str) and sender, mode)
            self.assertEqual(sender, expect[mode])
            self.assertNotEqual(sender, 'ou_someone_else')

    def test_commands_never_run_in_an_unlisted_group(self):
        """群聊里不执行命令是两边共享的安全语义（个人账号只为白名单自聊会话破例）。"""
        for _mode, identity in self.each():
            self.assertFalse(identity.command_chat_ok('oc_some_group', self_chat_ids=(),
                                                      chat_type='group', known_group=True))

    def test_commands_run_in_a_one_to_one_conversation(self):
        for _mode, identity in self.each():
            self.assertTrue(identity.command_chat_ok('oc_dm', self_chat_ids=(),
                                                     chat_type='p2p', known_group=False))

    def test_control_channels_may_be_empty_but_must_be_a_clean_set(self):
        """空集的意思是"这种身份不需要轮询"，不是"不支持"——业务层只看返回值。"""
        config = {'self_chat_ids': ['oc_self']}
        seen = {}
        for mode, identity in self.each():
            chats = identity.control_chat_ids(config)
            self.assertIsInstance(chats, set)
            self.assertTrue(all(isinstance(item, str) and item for item in chats))
            self.assertTrue(chats <= {'oc_self'}, '只能返回配置里的会话，不许自己加')
            seen[mode] = chats
        self.assertEqual(seen['user'], {'oc_self'})
        self.assertEqual(seen['bot'], set(), '机器人有推送 DM，不需要轮询（设计如此，不是缺口）')

    def test_describe_masks_every_identifier(self):
        """体检行会打印给人看/贴进 issue：完整标识不许出现。"""
        for _mode, identity in self.each():
            rows = identity.describe()
            self.assertIsInstance(rows, list)
            names = []
            for row in rows:
                self.assertEqual(len(row), 3)
                name, value, ok = row
                self.assertIsInstance(name, str)
                self.assertIsInstance(value, str)
                self.assertIsInstance(ok, bool)
                names.append(name)
            self.assertIn('identity', names)
            text = ' '.join(value for _name, value, _ok in rows)
            self.assertNotIn(OWNER, text)
            self.assertNotIn(APP_ID, text)

    def test_a_message_that_mentions_nobody_is_not_addressed_to_us(self):
        for _mode, identity in self.each():
            self.assertFalse(identity.is_mentioned({'mentions': []}))
            self.assertFalse(identity.is_mentioned({}))

    def test_collect_is_either_a_window_or_none_and_never_a_bare_bool(self):
        """对账能力用返回值表达，不用"模式"表达：``None`` = 没有这个能力。"""
        for _mode, identity in self.each():
            value = identity.collect('live', 0, 1000)
            if value is None:
                continue
            self.assertIsInstance(value, dict)
            self.assertIsInstance(value.get('ids'), list)
            self.assertIn('next_token', value)


if __name__ == '__main__':
    unittest.main()


class ParityGateTests(unittest.TestCase):
    """**身份一致性闸门**：两种身份共享的语义必须是**同一份实现**，不是两份看起来像的。

    为什么用 `is` 而不是"行为断言"（2026-12-01）：行为断言只在被测到的那几条路径上成立；
    `BotIdentity.reply is UserIdentity.reply` 这一条一旦被人复制出一份"给 bot 专门改的
    reply"，当场红——而那种分叉正是最难发现、也最容易在真机上咬人的。
    """

    #: 必须**逐字共用**的方法：出站（回复/私聊/发文件）、入站（读消息/下载资源/上下文）、
    #: 以及两种身份共用的传输层（api/run）与错误分类。
    #: 2026-12-01 圆桌：以前列表里混进了两个**两边都不存在**的名字（recall/topic_reply），
    #: 被 `if base is None and bot is None: continue` 静默跳过——等于 12 条判据里只有 10 条在跑。
    #: 名字必须真实存在：不存在的直接让测试红（而不是悄悄少测）。
    SHARED = ('api', 'run', 'reply', 'send', 'send_dm', 'send_file', 'get_message',
              'chat_messages', 'context', 'download_resource')

    def test_shared_operations_are_the_same_function(self):
        for name in self.SHARED:
            base = getattr(UserIdentity, name, None)
            self.assertIsNotNone(base, '%s 不在 UserIdentity 上：共享面清单写错了' % name)
            bot = getattr(BotIdentity, name, None)
            self.assertIsNotNone(bot, '%s 不在 BotIdentity 上：共享面被撕开了' % name)
            self.assertIs(bot, base,
                          '%s 被 bot 单独实现了一份——两套实现必然各自演化' % name)

    def test_both_identities_expose_the_same_probe_entry(self):
        """能力快照的唯一输入：`granted_scopes()` 必须两边都有（名字空间不同，入口相同）。"""
        for mode in MODES:
            with self.subTest(mode=mode):
                identity = build(mode, None)
                self.assertTrue(callable(getattr(identity, 'granted_scopes', None)))

    def test_business_layer_has_no_identity_branches_outside_the_whitelist(self):
        """业务层不许写 `if mode == 'bot'`：身份差异只允许出现在这两个位置（有注释为证）。

        白名单：① 服务的能力探测（两种身份的权限体系不同）；② doctor 的 sidecar 检查
        （bot 多一条长连接硬判据）。其它地方出现身份分支 = 同一功能两套逻辑。
        """
        import re
        root = Path(__file__).resolve().parents[1]
        pattern = re.compile(r"identity_mode\([^)]*\)\s*(?:==|!=)\s*['\"]")
        offenders = []
        for path in sorted(root.glob('*.py')) + sorted((root / 'bridge').glob('*.py')):
            if path.name.startswith('test_'):
                continue
            if path.parent.name == 'identity':
                continue          # 身份层内部当然按身份分支
            lines = path.read_text(encoding='utf-8').splitlines()
            for number, line in enumerate(lines, 1):
                if not pattern.search(line):
                    continue
                # 允许：显式打了 `identity-branch:` 标记的（注释写明"这是多一项检查/两种权限体系"，
                # 而不是同一功能两套逻辑）。没有标记的分支一律红线。
                context = '\n'.join(lines[max(0, number - 4):number])
                if 'identity-branch:' not in context:
                    offenders.append('%s:%d' % (path.name, number))
        self.assertEqual(offenders, [], '业务层出现身份分支：%s' % offenders)
