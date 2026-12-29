"""Natural-language source search over already-authorized folders."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from bridge import places, source_search
from tests import test_pilot

area, folder, service = test_pilot.area, test_pilot.folder, test_pilot.service


def grant(s, path):
    info = folder(s, 'add', path=str(path))
    return info['sources'][-1]['key'], info


def run(s, text, keys, version=None):
    if version is None:
        version = folder(s)['version']
    return source_search.search(s, dict(text=text, version=version, keys=keys))


def test_q7_leads_multi_level_and_filename_priority(service, area):
    s = service
    docs = Path.home() / 'Documents'
    deep = docs / 'Q7' / 'leads' / '2026'
    deep.mkdir(parents=True)
    for path in (docs / 'Q7', docs / 'Q7' / 'leads', deep):
        path.chmod(0o700)
    (deep / 'Q7-leads-客户名单.csv').write_text('客户,金额\n甲公司,1200\n')
    (docs / 'Q7' / 'leads' / 'notes.md').write_text('这里汇总 Q7 leads 的客户名单和后续跟进。')
    (docs / 'Q7' / 'leads' / 'secret.txt').write_text('-----BEGIN RSA PRIVATE KEY-----\nMIIE\n')
    (docs / 'Q7' / 'leads' / 'memo.txt').write_text('api_key = "0123456789abcdef0123"\n')
    (docs / 'Q7' / 'leads' / 'passwords.csv').write_text('user,password\n')

    key, info = grant(s, docs)
    out = run(s, '帮我找一下 Q7 leads 2026 的客户名单', key)

    assert out['version'] == info['version']
    assert out['items'], 'expected filename and content matches'
    assert out['items'][0]['name'] == 'Q7/leads/2026/Q7-leads-客户名单.csv'
    assert out['items'][0]['key'] == key
    assert out['items'][0]['label'] == '~/Documents'
    assert '文件名匹配' in out['items'][0]['reason']
    assert {item['name'] for item in out['items']} == {
        'Q7/leads/2026/Q7-leads-客户名单.csv',
        'Q7/leads/notes.md',
    }
    assert all(
        'secret' not in item['name'] and 'memo' not in item['name'] and 'passwords' not in item['name']
        for item in out['items']
    )
    for item in out['items']:
        assert item['size'] >= 0
        assert len(item['fingerprint']) == 64
        assert 'text' not in item


def test_content_hit_returns_only_metadata(service, area):
    s = service
    body = '内部标记 绝密附注XYZ\n本季度 ACME-42 年度复盘材料\n后续行动\n'
    (area / 'memo.md').write_text(body)
    key, _ = grant(s, area)

    out = run(s, 'ACME-42 年度复盘', key)
    item = out['items'][0]
    assert item['name'] == 'memo.md'
    assert '正文匹配' in item['reason']
    assert item['start'] <= body.index('ACME-42')
    assert item['start'] + item['size'] <= min(6000, len(body))
    assert item['size'] > 0
    assert '绝密附注XYZ' not in json.dumps(out, ensure_ascii=False)
    assert not {'text', 'body', 'content'} & set(item)

    small = run(s, '复盘', key)
    assert [entry['name'] for entry in small['items']] == ['memo.md']


def test_no_result_is_empty_not_forced(service, area):
    s = service
    key, info = grant(s, area)
    out = run(s, 'ZZZ-999 完全不存在', key)
    assert out == dict(items=[], limited=False, unavailable=0, version=info['version'])


def test_no_keys_forbids_search_and_limits_to_twelve(service, area):
    s = service
    key, _ = grant(s, area)
    version = folder(s)['version']
    with patch.object(places, 'handle', side_effect=AssertionError('must not read')):
        for keys in ('', '   ', ' , '):
            with pytest.raises(ValueError, match='目录'):
                source_search.search(s, dict(text='report', version=version, keys=keys))
        with pytest.raises(ValueError, match='12'):
            source_search.search(
                s, dict(text='report', version=version, keys=','.join('k%02d' % index for index in range(13)))
            )

    out = run(s, 'report', key + ',not-authorized')
    assert out['unavailable'] == 1
    assert [item['name'] for item in out['items']] == ['report.md']
    assert out['items'][0]['key'] == key


def test_expired_version_is_refused(service, area):
    s = service
    key, info = grant(s, area)
    old = info['version']
    other = Path.home() / 'Documents' / 'other'
    other.mkdir(mode=0o700)
    (other / 'other.md').write_text('nothing')
    grant(s, other)

    with pytest.raises(ValueError, match='变化'):
        run(s, 'report', key, version=old)
    assert run(s, 'report', key)['items'][0]['name'] == 'report.md'


def test_revoked_key_is_unavailable_without_stale_items(service, area):
    s = service
    other = Path.home() / 'Documents' / 'other'
    other.mkdir(mode=0o700)
    (other / 'report.md').write_text('other report')
    key, info = grant(s, area)
    old = info['version']
    second, _ = grant(s, other)

    with pytest.raises(ValueError, match='变化'):
        run(s, 'report', key + ',' + second, version=old)

    folder(s, 'remove', key=second)
    current = folder(s)['version']
    out = run(s, 'report', key + ',' + second, version=current)
    assert out['unavailable'] == 1
    assert out['items'] and all(item['key'] == key for item in out['items'])
    assert all(item['name'] != 'report.md' or item['key'] == key for item in out['items'])


def test_old_single_layer_grant_does_not_descend(service, area):
    s = service
    key, _ = grant(s, area)
    nested = area / 'nested'
    nested.mkdir(mode=0o700)
    (nested / 'deep.md').write_text('Zebra7 深层')
    (area / 'top.md').write_text('Zebra7 顶层')

    out = run(s, 'Zebra7', key)
    assert [item['name'] for item in out['items']] == ['top.md']


def test_result_budget_and_truncation_are_explicit(service, area, monkeypatch):
    s = service
    for index in range(7):
        (area / ('report%d.md' % index)).write_text('alpha')
    key, _ = grant(s, area)

    out = run(s, 'report', key)
    assert len(out['items']) == 6 and out['limited'] is True

    monkeypatch.setattr(source_search, 'MAX_FILES', 1)
    out = run(s, 'report', key)
    assert len(out['items']) <= 1 and out['limited'] is True

    monkeypatch.setattr(source_search, 'BUDGET_SECONDS', 0)
    out = run(s, 'report', key)
    assert out['items'] == [] and out['limited'] is True
    assert out['unavailable'] == 0


def test_business_code_requires_its_own_token(service, area):
    s = service
    (area / 'Q7-leads-客户名单.csv').write_text('leads 客户名单\n')
    (area / 'q-7-leads.csv').write_text('leads 客户名单\n')
    (area / 'Q_7-leads.md').write_text('leads 客户名单\n')
    (area / 'notes.md').write_text('Q7 leads 客户名单\n')
    (area / 'Q70-leads-客户名单.csv').write_text('Q70 leads 客户名单\n')
    (area / 'content.md').write_text('Q70 leads 客户名单\n')
    (area / 'Q8-leads-客户名单.csv').write_text('U2 leads 客户名单\n')
    (area / 'XQ7-leads.md').write_text('leads 客户名单\n')
    (area / 'Q-70-leads.md').write_text('leads 客户名单\n')
    key, _ = grant(s, area)

    expected = {'Q7-leads-客户名单.csv', 'q-7-leads.csv', 'Q_7-leads.md', 'notes.md'}
    for text in ('Q7 leads 客户名单', 'q7 leads 客户名单', 'Q-7 leads 客户名单'):
        out = run(s, text, key)
        assert {item['name'] for item in out['items']} == expected


def test_empty_or_blank_files_are_not_recommended(service, area):
    s = service
    (area / 'Q7-empty.md').write_text('')
    (area / 'Q7-blank.md').write_text(' \n\t\n')
    (area / 'Q7-filled.md').write_text('Q7 客户名单\n')
    key, _ = grant(s, area)

    out = run(s, 'Q7', key)
    assert [item['name'] for item in out['items']] == ['Q7-filled.md']


def test_drive_depth_cut_is_marked_limited(service, area, monkeypatch):
    s = service
    docs = Path.home() / 'Documents'
    deep = docs / 'Q7' / 'leads' / '2026'
    deep.mkdir(parents=True)
    for path in (docs / 'Q7', docs / 'Q7' / 'leads', deep):
        path.chmod(0o700)
    (docs / 'top.md').write_text('Q7 leads 客户名单\n')
    (docs / 'Q7' / 'Q7-leads.md').write_text('Q7 leads 客户名单\n')
    (deep / 'Q7-deep.md').write_text('Q7 leads 客户名单\n')
    key, _ = grant(s, docs)
    monkeypatch.setattr(source_search, '_drive', lambda source: True)

    out = run(s, 'Q7 leads', key)
    names = {item['name'] for item in out['items']}
    assert out['limited'] is True
    assert 'Q7/Q7-leads.md' in names
    assert 'Q7/leads/2026/Q7-deep.md' not in names

    monkeypatch.setattr(source_search, 'DRIVE_DEPTH', 3)
    out = run(s, 'Q7 leads', key)
    assert out['limited'] is False
    assert 'Q7/leads/2026/Q7-deep.md' in {item['name'] for item in out['items']}


def test_opt_in_is_versioned_and_never_inherited(service, area):
    key, first = grant(service, area)
    assert first['sources'][0]['suggest'] is False
    enabled = folder(service, 'suggest', key=key, enable='yes')
    assert first['version'] != enabled['version'] and enabled['sources'][0]['suggest']
    with pytest.raises(ValueError):
        folder(service, 'suggest', key=key, enable='no', version=first['version'])
    folder(service, 'remove', key=key)
    second, info = grant(service, area)
    assert second != key and not info['sources'][0]['suggest']


def test_find_automation_is_separate_from_single_request(service, area):
    key, info = grant(service, area)
    req = dict(text='核对订单', keys=key, version=info['version'])
    source_search.search(service, req)
    with pytest.raises(ValueError):
        source_search.search(service, dict(req, automatic='yes'))
    enabled = folder(service, 'suggest', key=key, enable='yes')
    source_search.search(service, dict(req, version=enabled['version'], automatic='yes'))


@pytest.mark.parametrize('variant', ['complete', 'mismatch', 'tracking', 'gap', 'raw', 'ambiguous'])
def test_selected_daily_totals_never_send_lead_rows_to_a_model(service, area, variant):
    from tests.test_resume_input import DATA, EXACT, consumer, post

    text = EXACT
    raw = DATA
    if variant == 'mismatch':
        raw = raw.replace('P1', 'P10')
    if variant == 'tracking':
        text += ' 是否有回传'
    if variant == 'gap':
        raw = raw.splitlines()[0] + '\n' + raw.splitlines()[1]
    if variant == 'raw':
        raw = '一般周报中没有完整日数据'
    if variant == 'ambiguous':
        text = '核查 P1 leads'
    (area / 'daily.csv').write_text(raw)
    key, info = grant(service, area)
    file = folder(service, 'preview', key=key, name='daily.csv')
    w, model = consumer(service)
    post(
        service,
        'withExcerpt',
        text=text,
        source=key,
        name='daily.csv',
        fingerprint=file['fingerprint'],
        start='0',
        size=str(len(raw)),
        folderVersion=info['version'],
        confirm='本人确认',
    )
    tick = w.tick()
    assert not model.calls
    assert tick['result'] == ('done' if variant == 'complete' else 'blocked')
    if variant == 'complete':
        result = service.store.connection.execute('select * from desk_result').fetchone()
        assert '合计 3 条' in str(tuple(result))
    assert not service.store.connection.execute('select 1 from outbox').fetchone()
