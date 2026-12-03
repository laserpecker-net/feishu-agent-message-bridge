"""附件两个方向的 **CLI 契约**（假 lark-cli 钉 argv，不钉实现）。

判据能直接重跑：``python3 -m pytest tests/test_attachment_cli_contract.py -q``

为什么单测替身不够：`test_inbound.py` / `test_artifact_upload.py` 用的是**方法级**假替身，
它们证明"我们调了 `download_resource` / `send_file`"，证明不了"这两个方法拼出的命令行是对的"。
而 lark-cli 有两条硬规矩，踩了就是整条功能不可用：

* `--file` / `--output` **只收 cwd 相对路径**（绝对路径直接被拒）；
* 身份必须显式 `--as user|bot`，否则按 CLI 默认身份发——个人账号桥可能用机器人名义发出去。

这里用一个假的 lark-cli 可执行文件把这些钉住：它把 argv 与 cwd 记进日志，然后按剧本写文件/回 JSON。
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.identity.user import UserIdentity

FAKE_CLI = '''#!{python}
import json, os, sys
log = os.environ.get('FAKE_LARK_LOG')
with open(log, 'a', encoding='utf-8') as stream:
    stream.write(json.dumps({{'argv': sys.argv[1:], 'cwd': os.getcwd()}}) + '\\n')
args = sys.argv[1:]


def value(flag):
    return args[args.index(flag) + 1] if flag in args else None


if 'auth' in args and 'status' in args:
    print(json.dumps({{'ok': True, 'identities': {{'user': {{
        'available': True, 'openId': 'ou_self', 'userName': 'me',
        'scope': 'im:chat:read im:message im:message.group_msg:get_as_user '
                 'im:message.send_as_user search:message im:resource'}}}}}}))
elif '+messages-resources-download' in args:
    name = value('--output') or 'unnamed'
    with open(os.path.join(os.getcwd(), name), 'wb') as stream:
        stream.write(b'attachment-bytes')
    print(json.dumps({{'ok': True, 'data': {{}}}}))
elif '+messages-send' in args:
    print(json.dumps({{'ok': True, 'data': {{'message_id': 'om_sent_1'}}}}))
else:
    print(json.dumps({{'ok': True, 'data': {{}}}}))
'''


class CliContractTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.log = root / 'lark.log'
        self.binary = root / 'lark-cli'
        self.binary.write_text(FAKE_CLI.format(python=sys.executable))
        self.binary.chmod(0o700)
        # 只改自己加的那一个环境变量，**绝不清空整个环境**（清了会把同进程后面的用例带崩）。
        self._previous_log = os.environ.get('FAKE_LARK_LOG')
        os.environ['FAKE_LARK_LOG'] = str(self.log)
        self.addCleanup(self._restore_env)
        self.identity = UserIdentity({'target_open_id': 'ou_self',
                                      'lark_binary': str(self.binary)},
                                     threading.Event())

    def _restore_env(self):
        if self._previous_log is None:
            os.environ.pop('FAKE_LARK_LOG', None)
        else:
            os.environ['FAKE_LARK_LOG'] = self._previous_log

    def recorded(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def test_download_runs_in_the_target_directory_with_a_relative_output(self):
        target = Path(self.folder.name) / 'inbound' / 'om_1'
        path = self.identity.download_resource('om_1', 'img_abc', 'image',
                                               str(target), 'picture.png')
        self.assertEqual(path, str(target / 'picture.png'))
        self.assertTrue(os.path.isfile(path))
        call = self.recorded()[-1]
        argv = call['argv']
        self.assertIn('+messages-resources-download', argv)
        self.assertEqual(argv[argv.index('--as') + 1], 'user', '必须显式 --as user')
        self.assertEqual(argv[argv.index('--message-id') + 1], 'om_1')
        self.assertEqual(argv[argv.index('--file-key') + 1], 'img_abc')
        self.assertEqual(argv[argv.index('--type') + 1], 'image')
        self.assertEqual(argv[argv.index('--output') + 1], 'picture.png',
                         '--output 只能是文件名（绝对路径会被 CLI 拒绝）')
        self.assertEqual(os.path.realpath(call['cwd']), os.path.realpath(str(target)),
                         'cwd 必须是目标目录：相对路径是相对它解析的')

    def test_file_type_is_used_for_non_images(self):
        target = Path(self.folder.name) / 'inbound' / 'om_2'
        self.identity.download_resource('om_2', 'file_abc', 'file', str(target), 'a.csv')
        argv = self.recorded()[-1]['argv']
        self.assertEqual(argv[argv.index('--type') + 1], 'file')

    def test_send_file_uses_a_bare_name_and_an_idempotency_key(self):
        space = Path(self.folder.name) / 'space'
        space.mkdir()
        artifact = space / 'report.csv'
        artifact.write_text('a,b\n')
        message_id = self.identity.send_file('oc_group', str(artifact), dedupe_key='u' * 40)
        self.assertEqual(message_id, 'om_sent_1')
        call = self.recorded()[-1]
        argv = call['argv']
        self.assertIn('+messages-send', argv)
        self.assertEqual(argv[argv.index('--as') + 1], 'user')
        self.assertEqual(argv[argv.index('--chat-id') + 1], 'oc_group')
        self.assertEqual(argv[argv.index('--file') + 1], 'report.csv',
                         '--file 只给文件名；给绝对路径 CLI 会拒')
        self.assertNotIn('/', argv[argv.index('--file') + 1])
        self.assertEqual(argv[argv.index('--idempotency-key') + 1], 'u' * 40)
        self.assertEqual(os.path.realpath(call['cwd']), os.path.realpath(str(space)))

    def test_idempotency_key_is_capped_at_fifty_characters(self):
        space = Path(self.folder.name) / 'space2'
        space.mkdir()
        artifact = space / 'a.csv'
        artifact.write_text('x')
        self.identity.send_file('oc_group', str(artifact), dedupe_key='k' * 80)
        argv = self.recorded()[-1]['argv']
        self.assertEqual(len(argv[argv.index('--idempotency-key') + 1]), 50)

    def test_scope_probe_reads_the_same_cli(self):
        scopes = self.identity.user_scopes()
        self.assertIn('im:resource', scopes)
        # 与能力快照用的是同一个来源：能力表说 upload_file 需要它
        from bridge import capabilities
        self.assertIn('im:resource', capabilities.SPEC['upload_file']['scopes'])

    def test_missing_message_id_in_the_response_degrades_to_none(self):
        """CLI 成功但没回 message_id：返回 None，让调用方记"发出去了但没回执"，不编一个 id。"""
        space = Path(self.folder.name) / 'space3'
        space.mkdir()
        artifact = space / 'b.csv'
        artifact.write_text('y')
        original = FAKE_CLI.format(python=sys.executable).replace(
            "'message_id': 'om_sent_1'", "'other': 1")
        self.binary.write_text(original)
        self.assertEqual(self.identity.send_file('oc_group', str(artifact)), None)


if __name__ == '__main__':
    unittest.main()
