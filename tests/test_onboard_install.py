# -*- coding: utf-8 -*-
"""`install.py --onboard-file`：一次给全参数——格式、相对路径、权限、身份推断、缺项报错。"""
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

import sys
sys.path.insert(0, str(ROOT))

import install  # noqa: E402


def namespace(**overrides):
    """造一个和 argparse 结果同形状的命名空间（只填 onboard 会用到的字段）。"""
    import argparse
    base = dict(tailnet_label=None, tailnet_ks_host=None, tailnet_hostname=None,
                tailnet_authkey_file=None, tailnet_tag=None, tailnet_join=False,
                enroll=False, enroll_token_file=None, enroll_url=None, enroll_name=None,
                identity_mode=None, owner_open_id=None, bot_app_id=None,
                bot_open_id=None, bot_app_secret_file=None, signature=None,
                target_open_id=None, with_dsh_consumer=False, dsh_kind='dsh',
                dsh_workspace=None, onboard_file=None)
    base.update(overrides)
    return argparse.Namespace(**base)


class OnboardFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        for name in ('authkey', 'enroll.token', 'bot-app-secret'):
            path = self.base / name
            path.write_text('x\n')
            path.chmod(0o600)

    def write(self, payload, name='onboard.json'):
        path = self.base / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def bot_payload(self, **overrides):
        payload = {
            'label': 'colleague-01',
            'ks_host': 'ks.example.ts.net',
            'authkey_file': 'authkey',
            'enroll_token_file': 'enroll.token',
            'tailnet_tag': 'tag:feishu-kb-client',
            'identity': {'mode': 'bot', 'app_id': 'cli_demo', 'bot_open_id': 'ou_bot',
                         'app_secret_file': 'bot-app-secret', 'owner_open_ids': ['ou_owner']},
            'target_open_id': 'ou_owner',
            'with_dsh_consumer': True,
        }
        payload.update(overrides)
        return payload

    def test_relative_paths_are_resolved_next_to_the_file(self):
        onboard = install.load_onboard_file(self.write(self.bot_payload()))
        self.assertEqual(onboard['authkey_file'], str(self.base / 'authkey'))
        self.assertEqual(onboard['enroll_token_file'], str(self.base / 'enroll.token'))
        self.assertEqual(onboard['identity']['app_secret_file'], str(self.base / 'bot-app-secret'))

    def test_merging_fills_every_switch_from_the_file(self):
        onboard = install.load_onboard_file(self.write(self.bot_payload()))
        merged = install.apply_onboard(namespace(), onboard)
        self.assertEqual(merged.tailnet_label, 'colleague-01')
        self.assertEqual(merged.tailnet_ks_host, 'ks.example.ts.net')
        self.assertTrue(merged.tailnet_join)
        self.assertTrue(merged.enroll)
        self.assertEqual(merged.identity_mode, 'bot')
        self.assertEqual(merged.bot_app_id, 'cli_demo')
        self.assertEqual(merged.owner_open_id, ['ou_owner'])
        self.assertEqual(merged.target_open_id, 'ou_owner')
        self.assertTrue(merged.with_dsh_consumer)
        self.assertEqual(merged.tailnet_tag, ['tag:feishu-kb-client'])

    def test_explicit_switches_win_over_the_file(self):
        onboard = install.load_onboard_file(self.write(self.bot_payload()))
        merged = install.apply_onboard(
            namespace(tailnet_label='manual-label', signature='手动署名'), onboard)
        self.assertEqual(merged.tailnet_label, 'manual-label')
        self.assertEqual(merged.signature, '手动署名')

    def test_mode_is_inferred_from_app_id(self):
        payload = self.bot_payload()
        payload['identity'] = {'app_id': 'cli_demo', 'app_secret_file': 'bot-app-secret',
                               'owner_open_ids': ['ou_owner']}
        merged = install.apply_onboard(namespace(), install.load_onboard_file(self.write(payload)))
        self.assertEqual(merged.identity_mode, 'bot')

    def test_wide_permissions_on_a_secret_are_refused(self):
        (self.base / 'authkey').chmod(0o644)
        with self.assertRaises(RuntimeError) as caught:
            install.load_onboard_file(self.write(self.bot_payload()))
        self.assertIn('chmod 600', str(caught.exception))

    def test_missing_label_is_reported_with_the_schema(self):
        payload = self.bot_payload()
        payload.pop('label')
        with self.assertRaises(RuntimeError) as caught:
            install.apply_onboard(namespace(), install.load_onboard_file(self.write(payload)))
        self.assertIn('label', str(caught.exception))
        self.assertIn('identity', str(caught.exception))

    def test_bot_mode_without_owner_is_left_to_identity_validate(self):
        # bot 模式缺 owner 不在 apply_onboard 里判：身份契约由 identity_validate 统一给（一处维护）。
        payload = self.bot_payload()
        payload['identity'] = {'mode': 'bot', 'app_id': 'cli_demo',
                               'app_secret_file': 'bot-app-secret'}
        merged = install.apply_onboard(namespace(), install.load_onboard_file(self.write(payload)))
        block = install.identity_config({}, mode=merged.identity_mode,
                                        bot_app_id=merged.bot_app_id,
                                        bot_app_secret_file=merged.bot_app_secret_file)
        with self.assertRaises(RuntimeError) as caught:
            install.identity_validate(block, target_open_id=None)
        self.assertIn('owner_open_ids', str(caught.exception))

    def test_not_json_is_reported(self):
        path = self.base / 'bad.json'
        path.write_text('{oops')
        with self.assertRaises(RuntimeError) as caught:
            install.load_onboard_file(path)
        self.assertIn('不是合法 JSON', str(caught.exception))


class TargetDerivationTests(unittest.TestCase):
    """as_user 首装可以从 lark-cli 登录态推导本人 open_id；bot 模式绝不推导。"""

    def test_derives_from_lark_cli_status(self):
        class Done:
            returncode = 0
            stdout = json.dumps({'identities': {'user': {'openId': 'ou_me'}}})
        self.assertEqual(install.target_open_id_from_lark_cli(runner=lambda argv: Done()), 'ou_me')

    def test_alternate_shapes(self):
        class Done:
            returncode = 0
            stdout = json.dumps({'openId': 'ou_flat'})
        self.assertEqual(install.target_open_id_from_lark_cli(runner=lambda argv: Done()), 'ou_flat')

    def test_unlogged_or_garbage_returns_none(self):
        class Bad:
            returncode = 1
            stdout = ''
        class Garbage:
            returncode = 0
            stdout = 'not json'
        self.assertIsNone(install.target_open_id_from_lark_cli(runner=lambda argv: Bad()))
        self.assertIsNone(install.target_open_id_from_lark_cli(runner=lambda argv: Garbage()))

    def test_derived_value_is_used_when_nothing_else_is_given(self):
        self.assertEqual(install.resolve_target_open_id({}, {}, derived='ou_me'), 'ou_me')

    def test_explicit_env_beats_derived(self):
        self.assertEqual(install.resolve_target_open_id({}, {'TARGET_OPEN_ID': 'ou_env'},
                                                       derived='ou_me'), 'ou_env')


class MainIntegrationTests(unittest.TestCase):
    """`install.py --onboard-file` 端到端（把 install() 换成假的，验证参数真的传到了安装流程）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        for name in ('authkey', 'enroll.token', 'bot-app-secret'):
            path = self.base / name
            path.write_text('x\n')
            path.chmod(0o600)
        payload = {
            'label': 'colleague-01', 'ks_host': 'ks.example.ts.net',
            'authkey_file': 'authkey', 'enroll_token_file': 'enroll.token',
            'tailnet_tag': ['tag:feishu-kb-client'],
            'identity': {'mode': 'bot', 'app_id': 'cli_demo', 'bot_open_id': 'ou_bot',
                         'app_secret_file': 'bot-app-secret', 'owner_open_ids': ['ou_owner']},
            'target_open_id': 'ou_owner', 'with_dsh_consumer': True,
            'signature': '演示署名',
        }
        self.onboard = self.base / 'onboard.json'
        self.onboard.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')

    def test_main_passes_everything_from_the_file_to_install(self):
        from unittest import mock
        captured = {}

        def fake_install(**kwargs):
            captured.update(kwargs)
            # main() 的退出码判据：bridge 跑起来 + 消费者 live（否则 rc=3）
            return {'release_id': 'demo', 'home': str(self.base),
                    'activation': {'bridge': {'ok': True},
                                   'dsh_consumer': {'live': True}}}

        argv = ['install.py', '--onboard-file', str(self.onboard)]
        with mock.patch.object(install, 'install', side_effect=fake_install), \
                mock.patch.object(sys, 'argv', argv):
            install.main()
        self.assertTrue(captured['tailnet_join'])
        self.assertEqual(captured['tailnet_ks_host'], 'ks.example.ts.net')
        self.assertEqual(captured['tailnet_label'], 'colleague-01')
        self.assertEqual(captured['tailnet_tags'], ['tag:feishu-kb-client'])
        self.assertTrue(captured['enroll'])
        self.assertEqual(captured['enroll_token_file'], str(self.base / 'enroll.token'))
        self.assertEqual(captured['identity_mode'], 'bot')
        self.assertEqual(captured['bot_app_id'], 'cli_demo')
        self.assertEqual(captured['bot_app_secret_file'], str(self.base / 'bot-app-secret'))
        self.assertEqual(captured['owner_open_ids'], ['ou_owner'])
        self.assertEqual(captured['target_open_id'], 'ou_owner')
        self.assertTrue(captured['with_dsh_consumer'])
        self.assertEqual(captured['signature'], '演示署名')
