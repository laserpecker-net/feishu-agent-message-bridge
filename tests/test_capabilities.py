"""能力快照：这台机器"现在到底能不能做某件事"，必须带状态和原因，且**不许乐观**。

判据能直接重跑：``python3 -m pytest tests/test_capabilities.py -q``

为什么这条边界值得单独钉（借 dsh-im 的 ChannelCapabilitySnapshot）：

* 以前"缺哪个 scope"散在三处：启动门禁（`identity/user.py`）、教材通道判定、以及各地调用前
  自己拼的 if。同一个事实三个说法，最先错的总是最晚被看见的那处；
* "我们没实现上传文件"这件事没有任何地方说过——它表现为"某天有人试了才发现"。
  能力表里写 ``unavailable`` 就是**公开声明**，`status`/`doctor` 会照实说；
* 探测失败与真的缺授权必须分开：前者是 ``degraded``（不知道），后者是
  ``permission-required``（人可以做一步）。把不知道当成能用，比缺授权更危险。
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import capabilities
from bridge import cli
from bridge.service import Service

ALL = frozenset({'im:chat:read', 'im:message', 'im:message.group_msg:get_as_user',
                 'im:message.send_as_user', 'search:message',
                 'im:message.p2p_msg:get_as_user', 'im:resource'})


def snap(scopes=ALL, mode='user', probe_error=None, missing=None):
    return capabilities.snapshot(scopes=scopes, mode=mode, now=1000, probe_error=probe_error,
                                 missing=missing)


class SingleSourceTests(unittest.TestCase):
    def test_startup_gate_uses_the_same_table(self):
        """启动门禁的 scope 集合必须**就是**能力表算出来的那份，不许各写一份。"""
        from bridge.identity import user as user_identity
        self.assertEqual(set(user_identity.REQUIRED_SCOPES), set(capabilities.REQUIRED_SCOPES))
        self.assertEqual(set(capabilities.REQUIRED_SCOPES),
                         {'im:chat:read', 'im:message', 'im:message.group_msg:get_as_user',
                          'im:message.send_as_user', 'search:message'})

    def test_required_names_are_declared(self):
        self.assertEqual(set(capabilities.REQUIRED_NAMES),
                         {'reply', 'send_dm', 'search_messages', 'list_chats', 'read_group_context'})


class SnapshotShapeTests(unittest.TestCase):
    def test_versioned_snapshot_with_all_four_state_buckets(self):
        value = snap()
        self.assertEqual(value['schema_version'], capabilities.SCHEMA_VERSION)
        self.assertEqual(value['observed_at'], 1000)
        self.assertEqual(value['identity_mode'], 'user')
        self.assertEqual(value['source'], 'probe')
        self.assertTrue(set(capabilities.STATES) <= set(value['summary']))
        self.assertEqual(sum(value['summary'].values()), len(value['capabilities']))
        self.assertEqual(sum(value['summary'].values()), len(capabilities.CAPABILITIES))
        json.dumps(value)  # 必须能直接进 status.json

    def test_every_declared_capability_carries_state_reason_detail(self):
        for name, entry in snap()['capabilities'].items():
            self.assertIn(entry['state'], capabilities.STATES, name)
            self.assertTrue(entry['reason'], name)
            self.assertTrue(entry['detail'], name)
            self.assertIsInstance(entry['required'], bool)


class NoOptimismTests(unittest.TestCase):
    def test_all_scopes_means_required_are_verified(self):
        value = snap()
        for name in capabilities.REQUIRED_NAMES:
            self.assertEqual(value['capabilities'][name]['state'], 'verified', name)
        self.assertEqual(capabilities.gaps(value), [])

    def test_missing_scope_is_permission_required_not_verified(self):
        value = snap(scopes=ALL - {'im:message.group_msg:get_as_user'})
        entry = value['capabilities']['read_group_context']
        self.assertEqual(entry['state'], 'permission-required')
        self.assertEqual(entry['reason'], capabilities.REASON_MISSING_SCOPE)
        self.assertIn('im:message.group_msg:get_as_user', entry['detail'])
        # 这一项是必需的：必须出现在 gaps 里（doctor 据此判 fail）
        self.assertEqual([item['name'] for item in capabilities.gaps(value)], ['read_group_context'])

    def test_optional_missing_scope_is_not_a_required_gap(self):
        value = snap(scopes=ALL - {'im:message.p2p_msg:get_as_user'})
        self.assertEqual(value['capabilities']['read_p2p']['state'], 'permission-required')
        self.assertEqual(capabilities.gaps(value), [], '可选能力缺授权不该把医生判红')

    def test_probe_failure_never_claims_verified(self):
        value = snap(scopes=None, probe_error='TimeoutExpired')
        self.assertEqual(value['source'], 'static')
        for name, entry in value['capabilities'].items():
            if capabilities.SPEC[name]['scopes'] and capabilities.SPEC[name]['implemented']:
                self.assertEqual(entry['state'], 'degraded', name)
                self.assertEqual(entry['reason'], capabilities.REASON_PROBE_FAILED)
                self.assertIn('TimeoutExpired', entry['detail'])
        self.assertEqual(capabilities.gaps(value), [], '"不知道"不是"明确做不了"')

    def test_bot_mode_judges_app_permissions_not_user_scopes(self):
        """as_bot 用**应用权限**判定：给了 im:resource 就说能做（附件回传两端一致），
        缺了就说缺，而读私聊那种"用户 token 才有的能力"明确判 unavailable。

        2026-12-01 之前这里整段是 degraded：bot 模式没有 scope 探测 → 能力快照永远 static →
        `capabilities.can()` 只认 verified → 同一台机器换成 bot 身份后，产物回传/入站附件
        **静默变成"不能"**。两边功能一致必须建立在这张快照真能判定上。
        """
        bot_scopes = {'im:message:send_as_bot', 'im:resource', 'im:message', 'im:chat:readonly'}
        value = snap(scopes=bot_scopes, mode='bot')
        self.assertEqual(value['identity_mode'], 'bot')
        self.assertEqual(value['source'], 'probe')
        for name in ('reply', 'send_dm', 'upload_file', 'inbound_attachment',
                     'read_message', 'read_group_context', 'search_messages', 'list_chats'):
            self.assertEqual(value['capabilities'][name]['state'], 'verified', name)
        # 2026-12-01 真机核对：read_p2p 对 as_bot 不是"做不了"——bot 能读已知 chat_id 的自己参与的
        # 私聊（im:message 就够），只是不能枚举 p2p 会话。所以这里判 verified，并在 detail 里说清边界。
        self.assertEqual(value['capabilities']['read_p2p']['state'], 'verified')
        self.assertIn('不能列', value['capabilities']['read_p2p']['detail'])
        self.assertEqual(capabilities.gaps(value), [])

    def test_bot_mode_without_a_permission_says_permission_required(self):
        """测过且确认没有被拒的权限 → permission-required；没测到的仍是 degraded。"""
        value = snap(scopes={'im:message:send_as_bot'}, mode='bot',
                     missing={'im:resource'})
        self.assertEqual(value['capabilities']['upload_file']['state'], 'permission-required')
        self.assertIn('im:resource', value['capabilities']['upload_file']['detail'])
        self.assertIn('开放平台', value['capabilities']['upload_file']['detail'])
        self.assertEqual(value['capabilities']['reply']['state'], 'verified')
        # 同一份快照里，没测过的（chat 权限）不许被说成"缺"
        self.assertEqual(value['capabilities']['list_chats']['state'], 'degraded')

    def test_bot_mode_without_probe_stays_honest(self):
        value = snap(scopes=None, mode='bot')
        self.assertEqual(value['source'], 'static')
        self.assertEqual(value['capabilities']['upload_file']['state'], 'degraded')
        self.assertEqual(value['capabilities']['upload_file']['reason'],
                         capabilities.REASON_PROBE_FAILED)
        # `can()` 只认 verified：没探测出应用权限时，"发文件"必须判不能（宁可少发一次）
        self.assertFalse(capabilities.state_of(value, 'upload_file') == 'verified')

    def test_unimplemented_is_declared_even_when_permitted(self):
        """给了 im:resource 也不能把"我们没实现"说成"能做"。"""
        value = snap()
        self.assertTrue(set(capabilities.UNIMPLEMENTED) >=
                        {'message_edit', 'card_stream', 'interactive_card', 'voice_reply'})
        for name in capabilities.UNIMPLEMENTED:
            entry = value['capabilities'][name]
            self.assertEqual(entry['state'], 'unavailable', name)
            self.assertEqual(entry['reason'], capabilities.REASON_NOT_IMPLEMENTED, name)
            self.assertIn('没有实现', entry['detail'])

    def test_every_capability_states_what_the_platform_can_do_and_what_we_do_instead(self):
        """「平台能做我们没做」和「平台就不行」是两种债：平台事实与替代方案都必须写下来。"""
        for name, spec in capabilities.SPEC.items():
            self.assertTrue(spec['platform'], '%s 没写平台事实' % name)
            if not spec['implemented']:
                self.assertTrue(spec['fallback'], '%s 没实现却没写替代方案' % name)
        self.assertIn('bot only', capabilities.SPEC['message_edit']['platform'])
        self.assertTrue(capabilities.SPEC['message_edit']['platform'].startswith('**平台限制**'),
                        '「平台就不行」要能被一眼认出来')
        # 2026-11-30：能做的两项已经实现了，平台事实仍要写清楚（证据 = 哪条命令）
        self.assertTrue(capabilities.SPEC['upload_file']['implemented'])
        self.assertIn('--file', capabilities.SPEC['upload_file']['platform'])
        self.assertTrue(capabilities.SPEC['inbound_attachment']['implemented'])
        self.assertIn('messages-resources-download',
                      capabilities.SPEC['inbound_attachment']['platform'])

    def test_scope_free_implemented_capability_is_verified(self):
        self.assertEqual(snap(scopes=set())['capabilities']['topic_route']['state'], 'verified')


class FormattingTests(unittest.TestCase):
    def test_lines_separate_the_three_kinds(self):
        lines = capabilities.format_lines(snap(scopes=ALL - {'search:message'}))
        self.assertTrue(any(line.startswith('缺授权') for line in lines))
        self.assertTrue(any(line.startswith('本仓未实现') for line in lines))
        self.assertIn('search_messages', lines[0])
        # 未实现的那几项必须带上"替代是什么"，否则人只知道不行、不知道该指望什么
        unimplemented = [line for line in lines if line.startswith('本仓未实现')][0]
        self.assertIn('替代：', unimplemented)

    def test_all_good_says_so(self):
        healthy = capabilities.snapshot(scopes=ALL, mode='user', now=1)
        for name in capabilities.UNIMPLEMENTED:
            healthy['capabilities'][name] = {'state': 'verified', 'reason': 'ok',
                                             'detail': '', 'required': False}
        self.assertEqual(capabilities.format_lines(healthy), ['全部能力 verified'])

    def test_missing_snapshot_is_explained_not_crashed(self):
        self.assertIn('能力快照缺失', capabilities.format_lines(None)[0])
        self.assertIsNone(capabilities.state_of(None, 'reply'))
        self.assertEqual(capabilities.gaps(None), [])


class DoctorTests(unittest.TestCase):
    def _check(self, status_data):
        report = {'pid': 1, 'heartbeat_age_seconds': 1.0, 'mode': 'running',
                  'workers': {'collector': True, 'details': True, 'sender': True, 'knowledge': True}}
        checks = cli._doctor_checks(report, status_data, {'target_open_id': 'ou_target'}, True)
        lines = [check for check in checks if check['name'] == 'capabilities']
        self.assertEqual(len(lines), 1, 'doctor 必须始终给出恰好一条 capabilities 行')
        return lines[0]

    def test_healthy_snapshot_is_ok(self):
        line = self._check({'capabilities': snap()})
        self.assertEqual(line['status'], 'ok')
        self.assertIn('verified', line['detail'])

    def test_required_gap_is_fail(self):
        line = self._check({'capabilities': snap(scopes=ALL - {'search:message'})})
        self.assertEqual(line['status'], 'fail')
        self.assertIn('search_messages', line['detail'])

    def test_unknown_is_warn_not_fail(self):
        """探测失败只 warn：把"不知道"判死，会让一次 CLI 抖动变成一次假故障。"""
        line = self._check({'capabilities': snap(scopes=None, probe_error='Timeout')})
        self.assertEqual(line['status'], 'warn')
        self.assertIn('未判定', line['detail'])

    def test_old_release_without_snapshot_is_warn(self):
        line = self._check({})
        self.assertEqual(line['status'], 'warn')
        self.assertIn('旧版本', line['detail'])


class ScopeProbeTests(unittest.TestCase):
    """`Service.scope_probe`：一次探测同时喂能力快照与教材通道，且带缓存。"""

    class Double:
        mode = 'user'
        needs_self_guard = True

        def __init__(self, scopes=None, error=None):
            self.scopes, self.error, self.calls = scopes, error, 0

        def user_scopes(self):
            self.calls += 1
            if self.error is not None:
                raise self.error
            return set(self.scopes or ())

    def _service(self, double):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        config = {'target_open_id': 'ou_target', 'sending_enabled': False}
        (home / 'config.json').write_text(json.dumps(config))
        service = Service(home, config)
        self.addCleanup(service.store.close)
        service.transport = double
        return service

    def test_snapshot_uses_the_probe_and_caches_it(self):
        double = self.Double(scopes=ALL)
        service = self._service(double)
        first = service.capability_snapshot(now=1000)
        second = service.capability_snapshot(now=1001)
        self.assertEqual(first['capabilities']['reply']['state'], 'verified')
        self.assertEqual(double.calls, 1, '一个探测周期内只该问一次 auth status')
        self.assertEqual(second['capabilities'], first['capabilities'])

    def test_missing_scope_surfaces_as_permission_required(self):
        service = self._service(self.Double(scopes=ALL - {'im:chat:read'}))
        snapshot = service.capability_snapshot(now=1000)
        self.assertEqual(snapshot['capabilities']['list_chats']['state'], 'permission-required')

    def test_probe_exception_degrades_instead_of_raising(self):
        service = self._service(self.Double(error=RuntimeError('lark-cli down')))
        snapshot = service.capability_snapshot(now=1000)
        self.assertEqual(snapshot['source'], 'static')
        self.assertEqual(snapshot['capabilities']['reply']['state'], 'degraded')
        self.assertIn('RuntimeError', snapshot['capabilities']['reply']['detail'])

    def test_failed_probe_retries_sooner_than_a_good_one(self):
        double = self.Double(error=RuntimeError('flaky'))
        service = self._service(double)
        service.capability_snapshot(now=1000)
        service.capability_snapshot(now=1000 + Service.CAPABILITY_PROBE_ERROR_SECONDS + 1)
        self.assertEqual(double.calls, 2, '探测失败要更快重试，让一次抖动自己恢复')
        double.error = None
        service.capability_snapshot(now=2000 + Service.CAPABILITY_PROBE_SECONDS + 1)
        service.capability_snapshot(now=2000 + Service.CAPABILITY_PROBE_SECONDS + 2)
        self.assertEqual(double.calls, 3, '探测成功后回到长缓存')

    def test_bot_mode_needs_evidence_not_a_declaration(self):
        """bot 模式**不认"声明的权限"**：`granted_scopes()` 报了也得有真实调用做证据。

        lark-cli 不报 bot 应用权限，所以 bot 走的是 `Service._bot_scope_probe`（只读调用换证据）。
        一个只有声明、没有任何可探测证据的身份，只能判 degraded——这是"不乐观"。
        """
        class BotDouble(self.Double):
            def granted_scopes(self):
                self.calls += 1
                return {'im:message:send_as_bot', 'im:resource', 'im:message',
                        'im:chat:readonly'}

        double = BotDouble(scopes=set())
        service = self._service(double)
        service.config = dict(service.config, identity={'mode': 'bot'})
        snapshot = service.capability_snapshot(now=1000)
        self.assertEqual(snapshot['identity_mode'], 'bot')
        self.assertEqual(snapshot['capabilities']['upload_file']['state'], 'degraded')

    def test_status_file_carries_the_snapshot(self):
        double = self.Double(scopes=ALL)
        service = self._service(double)
        service.write_status()
        written = json.loads((service.home / 'status.json').read_text())
        self.assertEqual(written['capabilities']['schema_version'], capabilities.SCHEMA_VERSION)
        self.assertIn('reply', written['capabilities']['capabilities'])
        self.assertIsInstance(written['capabilities']['observed_at'], int)


if __name__ == '__main__':
    unittest.main()


class BotEvidenceProbeTests(unittest.TestCase):
    """bot 模式没有 scope 清单可读：用**只读真实调用**换证据（2026-12-01）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        config = {'target_open_id': 'ou_owner', 'sending_enabled': False,
                  'identity': {'mode': 'bot', 'bot': {'app_id': 'cli_probe000000',
                                                      'sidecar': 'service'}}}
        (self.home / 'config.json').write_text(json.dumps(config))
        self.service = Service(self.home, config)
        self.addCleanup(self.service.store.close)
        self.downloads = []

    def seed(self, *, with_attachment=True, sent_reply=True):
        now = time.time()
        raw = json.dumps({'msg_type': 'image' if with_attachment else 'text',
                          'body': {'content': json.dumps(
                              {'image_key': 'img_v3_probe'} if with_attachment else {'text': 'hi'})}})
        self.service.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json)"
            " VALUES ('om_probe','completed',?,'oc_x','hi',?)", (now, raw))
        if sent_reply:
            self.service.store.connection.execute(
                "INSERT INTO outbox(chat_id,seq,kind,body,body_hash,uuid,created_at,next_due,"
                "state,reply_id,sent_at) VALUES ('oc_x',1,'reply','x','h','u-probe',?,0,"
                "'reply_verified','om_r',?)", (now, now))
        self.service.store.connection.commit()

    def transport(self, *, inventory_ok=True, read_ok=True, download_ok=True):
        outer = self

        class ProbeTransport:
            def inventory(self):
                if not inventory_ok:
                    raise RuntimeError('chat-list failed')
                return [{'chat_id': 'oc_x'}]

            def get_message(self, mid):
                if not read_ok:
                    raise RuntimeError('mget failed')
                return {'message_id': mid, 'chat_id': 'oc_x'}

            def download_resource(self, message_id, file_key, kind, directory, name):
                if not download_ok:
                    raise RuntimeError('download failed')
                outer.downloads.append((message_id, file_key, kind))
                target = Path(directory) / 'probe.bin'
                target.write_bytes(b'x')
                return str(target)

        return ProbeTransport()

    def test_read_only_calls_become_verified_capabilities(self):
        self.seed()
        self.service.transport = self.transport()
        snapshot = self.service.capability_snapshot(now=time.time())
        self.assertEqual(snapshot['source'], 'probe', snapshot)
        self.assertEqual(snapshot['identity_mode'], 'bot')
        for name in ('reply', 'send_dm', 'upload_file', 'inbound_attachment',
                     'read_message', 'list_chats', 'search_messages'):
            self.assertEqual(snapshot['capabilities'][name]['state'], 'verified', name)
        # 平台做不到的仍必须说"做不了"
        self.assertEqual(snapshot['capabilities']['read_p2p']['state'], 'verified')
        self.assertTrue(self.downloads, 'im:resource 必须靠一次真实下载换证据')

    def test_verified_attachment_evidence_is_cached_for_an_hour(self):
        """下载证据不能在每 300s 的探测里反复真下载：1 小时内复用（2026-12-01 圆桌 P2）。"""
        self.seed()
        self.service.transport = self.transport()
        now = time.time()
        self.service.capability_snapshot(now=now)
        first = len(self.downloads)
        self.assertEqual(first, 1)
        # 超过探测缓存 TTL（300s）但仍在证据 TTL（1h）内：不该再下载
        self.service._scopes_at = 0
        self.service.capability_snapshot(now=now + 400)
        self.assertEqual(len(self.downloads), first, '1 小时内复用已验证的 im:resource')
        # 超过 1 小时：重新验证一次
        self.service._scopes_at = 0
        self.service.capability_snapshot(now=now + 3700)
        self.assertEqual(len(self.downloads), first + 1)

    def test_missing_evidence_stays_honest(self):
        self.seed(with_attachment=False, sent_reply=False)
        self.service.transport = self.transport(inventory_ok=False)
        snapshot = self.service.capability_snapshot(now=time.time())
        # 普通失败（网络/接口错）**不等于**"没有权限"：一律 degraded（不知道，不猜）。
        self.assertEqual(snapshot['capabilities']['upload_file']['state'], 'degraded')
        self.assertEqual(snapshot['capabilities']['list_chats']['state'], 'degraded')
        self.assertEqual(snapshot['capabilities']['reply']['state'], 'degraded')

    def test_a_platform_denial_is_permission_required(self):
        """只有"测过且被平台明确拒绝（authorization）"才说缺权限。"""
        from bridge.transport import TransportError
        self.seed()
        outer = self

        class Denied(self.transport().__class__):
            def download_resource(self, message_id, file_key, kind, directory, name):
                raise TransportError('permission denied', 'authorization', retryable=False)

        self.service.transport = Denied()
        snapshot = self.service.capability_snapshot(now=time.time())
        self.assertEqual(snapshot['capabilities']['upload_file']['state'], 'permission-required')
        self.assertIn('im:resource', snapshot['capabilities']['upload_file']['detail'])

    def test_download_failure_does_not_grant_the_resource_scope(self):
        self.seed()
        self.service.transport = self.transport(download_ok=False)
        snapshot = self.service.capability_snapshot(now=time.time())
        self.assertEqual(snapshot['capabilities']['upload_file']['state'], 'degraded',
                         '下载失败就不能说"文件能发"（没有证据，也不臆断缺权限）')


class BotP2pTests(unittest.TestCase):
    """as_bot 的私聊事实（2026-12-01 真机核对）：

    bot **能**读"已知 chat_id、自己参与的私聊"（`im +chat-messages-list --chat-id`，im:message 就够），
    **不能**枚举 p2p 会话（`--types p2p` 平台拒绝）。教材私聊 = owner↔bot 的 DM，会话由事件登记。
    """

    def test_the_identity_layer_carries_the_p2p_difference(self):
        from bridge.identity.bot import BotIdentity
        from bridge.identity.user import UserIdentity
        self.assertEqual(BotIdentity.p2p_history_scope, 'im:message')
        self.assertEqual(UserIdentity.p2p_history_scope, 'im:message.p2p_msg:get_as_user')
        self.assertTrue(BotIdentity.teach_channel_from_events)
        self.assertFalse(UserIdentity.teach_channel_from_events)

    def test_read_p2p_is_verified_for_bot_once_im_message_is_proven(self):
        from bridge import capabilities
        value = capabilities.snapshot(scopes={'im:message'}, mode='bot')
        self.assertEqual(value['capabilities']['read_p2p']['state'], 'verified')
        # 缺 im:message 时不能乐观：只能是"不知道/缺权限"，绝不是 verified
        missing = capabilities.snapshot(scopes={'im:chat:readonly'}, mode='bot')
        self.assertIn(missing['capabilities']['read_p2p']['state'],
                      ('degraded', 'permission-required'))
