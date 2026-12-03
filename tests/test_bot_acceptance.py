"""as_bot 真机验收工具的判据（只读检查，不起服务）。"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_tool():
    spec = importlib.util.spec_from_file_location('bot_acceptance', ROOT / 'tools' / 'bot-acceptance.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bot_config(**bot):
    payload = {'app_id': 'cli_abcdefghijklmnop', 'bot_open_id': 'ou_bot_000000000001',
               'sidecar': 'service'}
    payload.update(bot)
    return {'target_open_id': 'ou_owner_00000000001',
            'identity': {'mode': 'bot', 'bot': payload}}


def bot_status(states=None, source='probe'):
    states = states or {'reply': 'verified', 'send_dm': 'verified', 'upload_file': 'verified',
                        'inbound_attachment': 'verified', 'read_message': 'verified',
                        'list_chats': 'verified', 'read_p2p': 'unavailable'}
    return {'identity_mode': 'bot',
            'capabilities': {'source': source, 'identity_mode': 'bot',
                             'summary': {'verified': len(states)},
                             'capabilities': {name: {'state': state} for name, state in states.items()}}}


class BotAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_identity_check_requires_bot_mode_and_fields(self):
        ok = self.tool.check_identity(bot_config())
        self.assertTrue(ok['ok'], ok['problems'])
        self.assertNotIn('cli_abcdefghijklmnop', ok['detail'], '输出要打码')

        user_mode = {'target_open_id': 'ou_owner', 'identity': {'mode': 'user'}}
        bad = self.tool.check_identity(user_mode)
        self.assertFalse(bad['ok'])
        self.assertTrue(any('不是 bot 身份' in item for item in bad['problems']))

        missing = self.tool.check_identity({'identity': {'mode': 'bot', 'bot': {}}})
        self.assertFalse(missing['ok'])
        self.assertTrue(any('app_id' in item for item in missing['problems']))

    def test_snapshot_check_wants_probe_and_per_capability_states(self):
        good = self.tool.check_snapshot(bot_status())
        self.assertTrue(good['ok'], good['problems'])

        static = self.tool.check_snapshot(bot_status(source='static'))
        self.assertFalse(static['ok'])
        self.assertTrue(any('source' in item for item in static['problems']))

        missing_upload = self.tool.check_snapshot(
            bot_status({'reply': 'verified', 'upload_file': 'degraded',
                        'read_p2p': 'unavailable'}))
        self.assertFalse(missing_upload['ok'])
        self.assertTrue(any('upload_file' in item for item in missing_upload['problems']))

        borrowed = self.tool.check_snapshot(bot_status({'reply': 'verified', 'read_p2p': 'verified'}))
        self.assertFalse(borrowed['ok'], 'bot 侧 read_p2p 是平台做不到，不该 verified')

    def test_a_user_mode_home_fails_the_whole_acceptance(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / 'config.json').write_text(json.dumps(
                {'target_open_id': 'ou_owner', 'identity': {'mode': 'user'}}))
            (home / 'status.json').write_text(json.dumps(
                {'capabilities': {'source': 'probe', 'identity_mode': 'user', 'capabilities': {}}}))
            with mock.patch.object(self.tool.host, 'service_state',
                                   return_value={'loaded': False, 'pid': None}), \
                 mock.patch.object(self.tool.socket, 'create_connection',
                                   side_effect=OSError('refused')):
                result = self.tool.run(home)
        self.assertEqual(result['verdict'], 'fail')
        names = [item['name'] for item in result['checks']]
        for expected in ('identity_config', 'capabilities_probe', 'sidecar_unit',
                         'ingest_gateway', 'ingest_evidence'):
            self.assertIn(expected, names)

    def test_a_configured_bot_home_passes_the_readable_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / 'config.json').write_text(json.dumps(bot_config()))
            (home / 'status.json').write_text(json.dumps(bot_status()))
            token = home / 'gateway-token'
            token.write_text('x')
            token.chmod(0o600)
            with mock.patch.object(self.tool.host, 'service_state',
                                   return_value={'loaded': True, 'pid': 99}), \
                 mock.patch.object(self.tool.socket, 'create_connection') as connect, \
                 mock.patch.object(self.tool, 'check_ingest_evidence',
                                   return_value={'name': 'ingest_evidence', 'ok': True,
                                                 'detail': 'stub', 'problems': []}):
                connect.return_value.__enter__.return_value = True
                result = self.tool.run(home)
        self.assertEqual(result['verdict'], 'ok', result)


if __name__ == '__main__':
    unittest.main()
