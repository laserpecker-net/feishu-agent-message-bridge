# -*- coding: utf-8 -*-
"""F-09 客户端配置与身份来源：``config.json`` 的 ``knowledge`` 段怎么读、读坏怎么办。

判据来源：``KS-SPEC.md`` §4.1（身份：open_id + label，无 token）、``KS-IMPLEMENTATION.md``
§11.1（安装项：open_id 来源 / label / 配置键 / 缺省=关闭）、``KS-PROTOCOL.md`` §11
（``test_knowledge_disabled_zero_socket``）。

三条原则在这里被钉住：

1. **缺省=关闭**：没有 ``knowledge`` 段（或 ``enabled`` 不是 ``true``）时，客户端与旧版逐字节
   相同——不连网、不写状态、不构造 socket。
2. **配置坏了要看得见**（AGENTS §1）：非法 port/scope/label/身份不是"悄悄用默认值"，而是
   ``config.error`` 非空、``enabled()==False``、``knowledge status`` 给出"修 config.json"。
3. **身份只有一个来源**：``target_open_id``（as_user）或唯一的 ``identity.owner_open_ids``
   （as_bot）；多个 owner 直接拒绝——猜错就是"以别人的名义"写共享条目。
"""
import json
import re
import socket
from pathlib import Path

import pytest

from bridge import shared_teach
from tests.ks_double import DEFAULT_LABEL, DEFAULT_OPEN_ID

OPEN_ID_A = 'ou_botowner0000000000000000'
OPEN_ID_B = 'ou_botowner0000000000000001'


def write_config(home, *, knowledge=None, target_open_id=DEFAULT_OPEN_ID, identity=None,
                 raw=None):
    """写一个最小 ``config.json``；``raw`` 给了就原样写（用于坏 JSON 用例）。"""
    path = Path(home) / 'config.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        path.write_text(raw, encoding='utf-8')
        return Path(home)
    data = {}
    if target_open_id is not None:
        data['target_open_id'] = target_open_id
    if identity is not None:
        data['identity'] = identity
    if knowledge is not None:
        data['knowledge'] = knowledge
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Path(home)


def knowledge(**overrides):
    block = {'enabled': True, 'scopes': ['company'], 'label': DEFAULT_LABEL}
    block.update(overrides)
    return block


# ---------------------------------------------------------------------------
# 缺省 = 关闭
# ---------------------------------------------------------------------------


def test_missing_knowledge_block_is_disabled(tmp_path):
    home = write_config(tmp_path)  # 只有 target_open_id
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False
    assert cfg['error'] is None
    assert shared_teach.enabled(home) is False
    assert shared_teach.gate(home)['reason'] == 'disabled'


def test_missing_config_file_is_disabled_not_error(tmp_path):
    cfg = shared_teach.config(tmp_path)
    assert cfg['enabled'] is False and cfg['error'] is None
    assert re.match(r'^[A-Za-z0-9._-]{1,32}$', cfg['label'])  # 关闭也能回答 whoami


def test_enabled_false_is_disabled(tmp_path):
    home = write_config(tmp_path, knowledge={'enabled': False})
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False and cfg['error'] is None


def test_disabled_needs_no_identity(tmp_path):
    """关闭时不需要身份：没配 open_id 也不是错误（旧机器的典型状态）。"""
    home = write_config(tmp_path, target_open_id=None, knowledge=None)
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False and cfg['error'] is None


def test_broken_config_json_is_visible_and_disabled(tmp_path):
    home = write_config(tmp_path, raw='{not json')
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False
    assert 'config.json' in cfg['error']
    report = shared_teach.status(home)
    assert report['config_error']
    assert 'config.json' in report['next_action']


# ---------------------------------------------------------------------------
# 合法默认值与配置键
# ---------------------------------------------------------------------------


def test_minimal_valid_config_uses_documented_defaults(tmp_path):
    home = write_config(tmp_path, knowledge={'enabled': True})
    cfg = shared_teach.config(home)
    assert cfg['error'] is None
    assert cfg['enabled'] is True
    assert cfg['host'] == shared_teach.DEFAULT_HOST == '127.0.0.1'
    assert cfg['port'] == shared_teach.DEFAULT_PORT == 8477
    assert cfg['scopes'] == ['company']
    assert cfg['send_query_text'] is True
    assert cfg['open_id'] == DEFAULT_OPEN_ID


def test_port_and_host_overrides_are_honored(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(port=9999, host='127.0.0.2'))
    cfg = shared_teach.config(home)
    assert cfg['port'] == 9999 and cfg['host'] == '127.0.0.2'
    assert shared_teach.endpoint(cfg) == 'http://127.0.0.2:9999'


def test_send_query_text_false_is_allowed(tmp_path):
    """``send_query_text=false``：只发 event_ref、不发正文（PLAN §10 的隐私开关）。"""
    home = write_config(tmp_path, knowledge=knowledge(send_query_text=False))
    cfg = shared_teach.config(home)
    assert cfg['send_query_text'] is False and cfg['error'] is None


def test_config_is_reread_on_every_call(tmp_path):
    """没有缓存：改 ``config.json`` 后下一轮立刻生效（关闭 ↔ 开启都能来回切）。"""
    home = write_config(tmp_path, knowledge={'enabled': False})
    assert shared_teach.enabled(home) is False
    write_config(home, knowledge=knowledge())
    assert shared_teach.enabled(home) is True
    write_config(home, knowledge=knowledge(enabled=False))
    assert shared_teach.enabled(home) is False


# ---------------------------------------------------------------------------
# 非法值：拒绝并且让 status 看得见（不是静默取默认）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('override,needle', [
    ({'enabled': 'yes'}, 'enabled'),
    ({'enabled': 1}, 'enabled'),
    ({'port': 0}, 'port'),
    ({'port': -1}, 'port'),
    ({'port': 65536}, 'port'),
    ({'port': '8477'}, 'port'),
    ({'port': True}, 'port'),
    ({'host': ''}, 'host'),
    ({'host': 123}, 'host'),
    ({'scopes': []}, 'scopes'),
    ({'scopes': ['team']}, 'scopes'),
    ({'scopes': 'company'}, 'scopes'),
    ({'scopes': ['company', 'team']}, 'scopes'),
    ({'send_query_text': 'on'}, 'send_query_text'),
    ({'label': 'bad label!'}, 'label'),
    ({'label': 'x' * 33}, 'label'),
    ({'label': '机器名'}, 'label'),
    ({'label': 42}, 'label'),
])
def test_invalid_config_values_are_rejected_and_visible(tmp_path, override, needle):
    home = write_config(tmp_path, knowledge=dict(knowledge(**override)))
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False, override
    assert cfg['error'] and needle in cfg['error'], (override, cfg['error'])
    assert shared_teach.enabled(home) is False
    assert shared_teach.fetch_remote(home, [{'event_ref': 'e1', 'text': '包装尺寸表在哪'}])[
        'state'] == 'disabled'
    assert 'config.json' in shared_teach.status(home)['next_action']


def test_knowledge_block_must_be_object(tmp_path):
    home = write_config(tmp_path, raw=json.dumps({'target_open_id': DEFAULT_OPEN_ID,
                                                 'knowledge': ['enabled']}))
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False and 'knowledge' in cfg['error']


# ---------------------------------------------------------------------------
# 身份来源（SPEC §4.1）：as_user / as_bot，只认一个答案
# ---------------------------------------------------------------------------


def test_as_user_open_id_comes_from_target_open_id(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge())
    cfg = shared_teach.config(home)
    assert cfg['open_id'] == DEFAULT_OPEN_ID


def test_as_user_target_wins_over_bot_owners(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(),
                        identity={'owner_open_ids': [OPEN_ID_A, OPEN_ID_B]})
    cfg = shared_teach.config(home)
    assert cfg['open_id'] == DEFAULT_OPEN_ID and cfg['error'] is None


def test_as_bot_single_owner_is_used(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(), target_open_id=None,
                        identity={'mode': 'bot', 'owner_open_ids': [OPEN_ID_A]})
    cfg = shared_teach.config(home)
    assert cfg['open_id'] == OPEN_ID_A
    assert cfg['error'] is None


def test_as_bot_duplicate_same_owner_counts_once(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(), target_open_id=None,
                        identity={'mode': 'bot', 'owner_open_ids': [OPEN_ID_A, OPEN_ID_A]})
    assert shared_teach.config(home)['open_id'] == OPEN_ID_A


def test_as_bot_multiple_owners_rejected(tmp_path):
    """多 owner 不能猜：猜错就是"以别人的名义"写共享条目（AGENTS §0）。"""
    home = write_config(tmp_path, knowledge=knowledge(), target_open_id=None,
                        identity={'mode': 'bot', 'owner_open_ids': [OPEN_ID_A, OPEN_ID_B]})
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False
    assert cfg['open_id'] is None
    assert 'owner_open_ids' in cfg['error']


def test_as_bot_without_owner_rejected(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(), target_open_id=None,
                        identity={'mode': 'bot'})
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False and 'target_open_id' in cfg['error']


def test_bad_target_open_id_is_rejected(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(), target_open_id='oc_not_a_user')
    cfg = shared_teach.config(home)
    assert cfg['enabled'] is False and 'open_id' in cfg['error']


def test_label_defaults_to_stable_short_hash(tmp_path):
    """label 缺省 = hostname 短哈希（IMPL §11.1）：同一台机器每次算出同一个值。"""
    first = shared_teach.config(write_config(tmp_path / 'a', knowledge=knowledge()))['label']
    second = shared_teach.config(write_config(tmp_path / 'b', knowledge=knowledge()))['label']
    assert first == second
    assert shared_teach._LABEL.match(first)
    assert first != socket.gethostname()


def test_configured_label_overrides_default(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(label='mac-jinxue'))
    assert shared_teach.config(home)['label'] == 'mac-jinxue'


def test_whoami_identity_is_exposed_for_cli(tmp_path):
    """``knowledge whoami`` 只要 config() 的两个字段，不需要额外解析。"""
    home = write_config(tmp_path, knowledge=knowledge(label='mac-1'))
    cfg = shared_teach.config(home)
    assert (cfg['open_id'], cfg['label']) == (DEFAULT_OPEN_ID, 'mac-1')


# ---------------------------------------------------------------------------
# 身份头与关联头（SPEC §5 / PROTOCOL §7）
# ---------------------------------------------------------------------------


def test_identity_headers_never_half_identity():
    """open_id/label 任一不合格式就整组不发：半个身份只会换来 401，还暴露本机 label。"""
    assert shared_teach.identity_headers(None, 'mac-1') == {}
    assert shared_teach.identity_headers('ou_short', 'mac-1') == {}
    assert shared_teach.identity_headers(DEFAULT_OPEN_ID, None) == {}
    assert shared_teach.identity_headers(DEFAULT_OPEN_ID, 'bad label') == {}
    assert shared_teach.identity_headers(DEFAULT_OPEN_ID, 'mac-1', 'req-1') == {
        'X-KS-Open-Id': DEFAULT_OPEN_ID, 'X-KS-Label': 'mac-1',
        'X-KS-Client-Req-Id': 'req-1'}


def test_headers_helper_reads_config(tmp_path):
    home = write_config(tmp_path, knowledge=knowledge(label='mac-1'))
    assert shared_teach.headers(home) == {'X-KS-Open-Id': DEFAULT_OPEN_ID,
                                          'X-KS-Label': 'mac-1'}


def test_client_req_id_is_bounded_and_sanitized():
    value = shared_teach.make_client_req_id(DEFAULT_OPEN_ID, 'injected', 'evt/../x', 2)
    assert len(value) <= 64
    assert '/' not in value and ' ' not in value
    assert value.startswith(DEFAULT_OPEN_ID[:8])
    assert shared_teach.make_client_req_id_value('   ') is None
    assert len(shared_teach.make_client_req_id_value('x' * 200)) == 64


# ---------------------------------------------------------------------------
# 关闭时零 socket（PROTOCOL §11 的判据名）
# ---------------------------------------------------------------------------


def test_knowledge_disabled_zero_socket(tmp_path, monkeypatch):
    """关闭时四个入口全部 disabled，且一个 socket 都不许构造。"""
    home = write_config(tmp_path)  # 只有 target_open_id，没有 knowledge 段

    opened = []
    real_socket = socket.socket

    def guard(*args, **kwargs):
        opened.append(args)
        raise AssertionError('关闭状态下不许构造 socket：%r %r' % (args, kwargs))

    monkeypatch.setattr(socket, 'socket', guard)
    try:
        fetched = shared_teach.fetch_remote(home, [{'event_ref': 'evt-0001',
                                                    'text': '包装尺寸表在哪'}])
        used = shared_teach.report_usage(home, {'evt-0001': ['k-1']})
        probed = shared_teach.probe(home)
        reported = shared_teach.status(home)
        decided = shared_teach.gate(home)
    finally:
        monkeypatch.setattr(socket, 'socket', real_socket)

    assert [fetched['state'], used['state'], probed['state'], reported['state'],
            decided['state']] == ['disabled'] * 5
    assert opened == []
    assert fetched['sent'] is False and fetched['results'] == {}
    assert reported['enabled'] is False
    assert '未开启' in reported['next_action']
    # 关闭时不写状态文件（没有可信的计数可记）
    assert not (Path(home) / 'knowledge-state.json').exists()
