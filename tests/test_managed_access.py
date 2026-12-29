"""Isolated employees, no actual app, credentials or messages."""

import json
import time
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
import pytest

from bridge import access, company, desk_flow, assistant_login, office_user, personal
from tests.test_pilot import setup_company, change, CHANNEL
from tests import test_pilot

service = test_pilot.service
from tools.office_service import Office, SCOPES, TOKEN, Fernet, Exhausted

ORIGIN = 'https://assistant.example.org'
APP = 'cli_example'
EMPLOYEE = 'ou_alpha'
MODELS = ['flash-01', 'pro-02']


@pytest.fixture
def tenant(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    vault = tmp_path / 'key'
    access.put(vault, Fernet.generate_key().decode())
    server = Office(tmp_path / 'office', vault)
    server.configure(ORIGIN, APP, 'application-secret', 'enterprise', CHANNEL['url'], MODELS)
    server.mock_accounts = {
        'upstream-' + label: dict(
            schema='personal-wallet-v1',
            audit='metadata',
            dlp='enforce',
            user_id=n,
            token_id=n + 20,
            wallet_remaining=100 + n,
            token_remaining=None,
        )
        for n, label in enumerate(('alpha', 'beta'), 10)
    }
    user = dict(open_id=EMPLOYEE, name='Sample', tenant_key='enterprise')

    def request(base, path, *, payload=None, bearer='', ca=''):
        if base == ORIGIN:
            if path == '/pair':
                return server.begin()
            if path == '/claim':
                return server.claim(**payload)
            if path == '/account':
                return server.account(bearer)
        if base == ORIGIN + '/v1' and path == '/models':
            return dict(data=[dict(id=i) for i in server.model(bearer, None)])
        if base == CHANNEL['url'] and path == '/assistant/account':
            return server.mock_accounts[bearer]
        if base == CHANNEL['url'] and path == '/models':
            assert bearer in ('upstream-alpha', 'upstream-beta')
            return dict(data=[dict(id=i) for i in MODELS + ['other']])
        assert base == 'https://open.feishu.cn'
        if path == TOKEN:
            assert payload['client_id'] == APP
            if payload['grant_type'] == 'authorization_code':
                assert payload['code_verifier'] and payload['redirect_uri'] == ORIGIN + '/callback'
            return dict(
                scope=' '.join(SCOPES),
                access_token='user-access',
                refresh_token='user-refresh',
                expires_in=3600,
            )
        assert bearer == 'user-access' and path.endswith('/user_info')
        return dict(data=user)

    monkeypatch.setattr(access, 'request', request)
    monkeypatch.setattr(assistant_login, 'qr', lambda url: 'QR')
    server.assign(EMPLOYEE, 'upstream-alpha', MODELS[:1], 10, 30)
    server.assign('ou_beta', 'upstream-beta', MODELS, 11, 31)
    yield server, user
    server.db.close()


def callback(server, p):
    args = parse_qs(urlsplit(p['url']).query)
    assert args['code_challenge_method'] == ['S256'] and 'claim' not in args
    return server.callback(args['state'][0], 'sample-code')


def test_enrollment_and_revocation(tenant):
    office, user = tenant
    pair = assistant_login.Pair(ORIGIN)
    start = pair.handle(dict(op='begin', confirm=personal.ACK))
    assert 'claim' not in start
    pin = callback(office, start)
    with pytest.raises(ValueError):
        callback(office, start)
    with pytest.raises(ValueError):
        pair.handle(dict(op='claim', pin='abcdef', confirm=personal.ACK))
    assert pair.handle(dict(op='claim', pin=pin, confirm=personal.ACK)) == dict(ok=True)
    with pytest.raises(ValueError):
        office.claim(pair.pending[0], pin)
    owner, path = pair.done
    assert owner == EMPLOYEE == assistant_login.profile_owner(path)
    cfg = {}
    company.provision(path.parent, cfg, True)
    channel = company.ready(cfg)
    assert list(channel.models) == MODELS[:1] and channel.url == ORIGIN + '/v1'
    model = company._credential(channel)
    assert (access.private(cfg) / 'model/.credentials.yaml').read_text().startswith('version: 1\nrefs:\n')
    for f in access.store().rglob('*'):
        if f.is_file():
            assert not f.stat().st_mode & 0o077
            for field in (
                'user-access',
                'user-refresh',
                'upstream-alpha',
                'application-secret',
                access.identity(cfg)['auth'],
            ):
                assert field not in f.read_text()
    with pytest.raises(ValueError):
        office.account(model)
    with pytest.raises(ValueError):
        office.model(model, dict(model='pro-02', messages=[]))
    assert office.model(model, dict(model='flash-01', messages=[]))[1] == 'upstream-alpha'
    with pytest.raises(ValueError):
        company.ready(dict(cfg, target_open_id='ou_beta'))
    office.revoke(EMPLOYEE)
    with pytest.raises(ValueError):
        office_user.session(cfg)
    with pytest.raises(ValueError):
        office.model(model, None)


def test_pair_expiry_tenant_scope_and_failure_cap(tenant):
    office, user = tenant
    user.update(tenant_key='other')
    with pytest.raises(ValueError):
        callback(office, office.begin())
    user.update(tenant_key='enterprise', open_id='ou_missing')
    with pytest.raises(ValueError):
        callback(office, office.begin())
    user.update(open_id='ou_beta')
    p = office.begin()
    pin = callback(office, p)
    for _ in range(5):
        with pytest.raises(ValueError):
            office.claim(p['claim'], 'invalid')
    with pytest.raises(ValueError):
        office.claim(p['claim'], pin)
    p = office.begin()
    pin = callback(office, p)
    office.revoke(EMPLOYEE)
    claim = office.claim(p['claim'], pin)
    assert office.model(claim['model'], None) == MODELS
    p = office.begin()
    with patch('time.time', return_value=time.time() + 301):
        with pytest.raises(ValueError):
            callback(office, p)
    with patch('time.time', return_value=time.time() + 3600):
        assert office.account(claim['auth'])['owner'] == 'ou_beta'
    with patch('time.time', return_value=time.time() + 31 * 86400):
        with pytest.raises(ValueError):
            office.account(claim['auth'])


def test_switch_requires_fresh_proof(service, tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    old = setup_company(service, tmp_path, monkeypatch)
    change(service, 'mining', 'on')
    with patch.object(assistant_login, 'local_status', return_value=(APP, service.identity['openId'])):
        info = access.models(service, dict(op='info'))
    assert info['app'] == APP and 'example-only' not in str(info)
    req = dict(
        op='test',
        key='replacement-value',
        url=CHANNEL['url'],
        version=info['version'],
        confirm=personal.ACK,
        default=MODELS[0],
    )
    with patch.object(
        access, 'request', return_value=dict(data=[dict(id='flash-01'), dict(id='other')])
    ) as rpc:
        with pytest.raises(ValueError):
            access.models(service, dict(req, url=ORIGIN + '/v1'))
        assert not rpc.called
        checked = access.models(service, req)
        assert checked['models'] == MODELS[:1] and req['key'] not in str(checked)
        req.update(op='save', proof=checked['proof'])
        with pytest.raises(ValueError):
            access.models(service, dict(req, key='different-value'))
        access.models(service, req)
        with pytest.raises(ValueError):
            access.models(service, req)
    cfg = personal.config(service.home)
    assert 'example-only' in old.read_text() and req['key'] not in str(cfg)
    assert not company.permitted(service.home, 'mining')
    assert company._credential(company.ready(cfg)) == req['key']


def test_explicit_source_csv_contract():
    task = dict(desk_local=True, card='生成 orders.csv')
    assert desk_flow.material_facts('选段末尾数值是总金额', '样例 87') == '87'
    assert not desk_flow.material_facts('整理订单', '样例 87')
    assert not desk_flow.requested_csv(dict(card='不要生成 orders.csv'))
    for raw, passed in (
        (b'', False),
        (b'incomplete', False),
        (b'item,qty,total\nA,3,86\nTOTAL,3,86', False),
        (b'item,qty,total\nA,3,87\nTOTAL,3,87', True),
    ):
        record = dict(state='done', answer='done', artifacts=[dict(path='orders.csv')] if raw else [])
        with patch.object(desk_flow, 'artifact', return_value=('orders.csv', raw)):
            desk_flow.check_record(None, task, record, expected_total='87')
        assert (record['state'] == 'done') == passed


def test_company_rotation_and_source_budget(tenant):
    office, user = tenant
    for _ in range(12):
        office.begin('192.0.2.1')
    with pytest.raises(ValueError):
        office.begin('192.0.2.1')
    pair = office.begin('192.0.2.2')
    pin = callback(office, pair)
    login = office.claim(pair['claim'], pin)
    with patch('time.time', return_value=time.time() + 3600):
        assert office.model(login['model'], None) == MODELS[:1]
    with pytest.raises(ValueError):
        office.configure(ORIGIN, APP, 'new-secret', 'enterprise', 'https://alt.example.org', MODELS)
    office.configure(ORIGIN, APP, 'new-secret', 'enterprise', CHANNEL['url'], MODELS[1:])
    assert office.settings()['secret'] == 'new-secret'
    with pytest.raises(ValueError):
        office.model(login['model'], dict(model=MODELS[0], messages=[]))


def test_direct_onboarding_no_secret_in_process_arguments(tenant):
    import subprocess

    pair = assistant_login.Pair()
    fields = dict(confirm=personal.ACK, key='upstream-alpha', url=CHANNEL['url'])
    data = pair.handle(dict(fields, op='catalog'))
    assert 'upstream' not in str(data)
    with (
        patch.object(assistant_login, 'local_status', return_value=(APP, EMPLOYEE)),
        patch.object(assistant_login, 'verify_profile', return_value=EMPLOYEE),
        patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run,
    ):
        pair.handle(
            dict(fields, op='save', proof=data['proof'], default=MODELS[0], app=APP, secret='sample-secret')
        )
        assert run.call_args.kwargs['input'] == b'sample-secret'
        assert 'sample-secret' not in str(run.call_args.args)
    assert assistant_login.profile_owner(pair.done[1]) == EMPLOYEE
    with pytest.raises(ValueError):
        access.office_origin('https://office.example.org/something')


def test_old_credentials_cannot_report_ready(service, tmp_path, monkeypatch):
    creds = setup_company(service, tmp_path, monkeypatch)
    creds.write_text(creds.read_text().replace('version: 1\n', ''))
    with pytest.raises(ValueError, match='version 1'):
        company.ready(personal.config(service.home))


def test_real_loopback_proxy_and_model_stream(tenant):
    import http.client
    import threading
    import re
    from tools.office_service import Handler, ThreadingHTTPServer

    office, _ = tenant
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.office = office
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        def query(path, body=None, token='', ip='192.0.2.1', status=200):
            c = http.client.HTTPConnection(*server.server_address, timeout=4)
            try:
                headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}
                if ip:
                    headers['X-Real-IP'] = ip
                c.request(
                    'GET' if body is None else 'POST',
                    path,
                    None if body is None else json.dumps(body),
                    headers,
                )
                r = c.getresponse()
                assert r.status == status
                raw = r.read().decode()
                assert 'upstream-alpha' not in raw and 'user-refresh' not in raw
                return json.loads(raw) if raw.startswith('{') else raw
            finally:
                c.close()

        try:
            query('/pair', {}, ip='', status=503)
            p = query('/pair', {})
            state = parse_qs(urlsplit(p['url']).query)['state'][0]
            pin = re.search(r'\d{6}', query('/callback?code=example&state=' + state)).group()
            login = query('/claim', dict(claim=p['claim'], pin=pin))
            assert query('/account', {}, login['auth'])['owner'] == EMPLOYEE
            query('/account', {}, login['model'], status=403)
            query('/v1/assistant/account', token=login['auth'], status=403)
            report = query('/v1/assistant/account', token=login['model'])
            assert report['wallet_remaining'] == 110 and 'user_id' not in report and 'token_id' not in report
            assert query('/v1/models', token=login['model'])['data'] == [dict(id=MODELS[0])]
            with patch('http.client.HTTPSConnection') as remote:
                response = remote.return_value.getresponse.return_value
                response.status = 200
                response.getheader.return_value = 'text/event-stream'
                response.read1.side_effect = [b'data: [DONE]\n\n', b'']
                result = query(
                    '/v1/chat/completions', dict(model=MODELS[0], messages=[], stream=True), login['model']
                )
                assert result == 'data: [DONE]\n\n'
                assert (
                    remote.return_value.request.call_args.args[-1]['Authorization'] == 'Bearer upstream-alpha'
                )
        finally:
            server.shutdown()
            th.join()


def test_dedicated_rotation_retires_only_previous_private_key(service, tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    original = setup_company(service, tmp_path, monkeypatch)
    change(service, 'mining', 'on')

    def update(values, secret):
        data = access.models(service, dict(op='info'))
        req = dict(
            op='test',
            url=data['url'],
            version=data['version'],
            key=secret,
            default='flash-01',
            confirm=personal.ACK,
        )
        with patch.object(access, 'request', return_value=dict(data=[dict(id=v) for v in values])):
            receipt = access.models(service, req)
            access.models(service, dict(req, op='save', proof=receipt['proof']))
        return personal.config(service.home)

    with patch.object(assistant_login, 'local_status', return_value=(APP, service.identity['openId'])):
        first = update(['flash-01'], 'replacement-one')
        assert list(company.ready(first).models) == ['flash-01']
        second = update(MODELS, 'replacement-two')
        assert list(company.ready(second).models) == MODELS
        assert access.identity(first) is None
        assert not (access.private(first) / 'model/.credentials.yaml').exists()
        assert 'example-only' in original.read_text()
        assert company._credential(company.ready(second)) == 'replacement-two'


def test_repair_with_new_per_employee_models_and_ignore_untrusted_addresses(tenant):
    office, user = tenant
    for bad in ('0.0.0.0', '127.1', '2130706433', '169.254.169.254', '0x7f000001', 'localhost.'):
        with pytest.raises(ValueError):
            access.endpoint('https://' + bad)

    def login(existing=None):
        pair = assistant_login.Pair(ORIGIN, existing)
        pin = callback(office, pair.handle(dict(op='begin', confirm=personal.ACK)))
        pair.handle(dict(op='claim', pin=pin, confirm=personal.ACK))
        return pair.done[1]

    path = login()
    cfg = {}
    company.provision(path.parent, cfg, True)
    with pytest.raises(ValueError):
        office.assign(EMPLOYEE, 'upstream-alpha', [], 10, 30)
    assert office_user.session(cfg)['owner'] == EMPLOYEE
    office.assign(EMPLOYEE, 'upstream-alpha', MODELS, 10, 30)
    newpath = login(cfg)
    next_record = access.desk_models.read_channel(newpath)
    access.retire(cfg['assistant_channel'], next_record)
    assert access.desk_models.read_channel(path) == next_record
    assert next_record['models'] == MODELS
    assert not (access.login_dir() / cfg['assistant_channel']['provider']).exists()


def test_wallet_not_billing_no_identity_disclosure(tenant):
    office, user = tenant

    def sign_in():
        pair = office.begin()
        return office.claim(pair['claim'], callback(office, pair))

    a, second = sign_in(), sign_in()
    user['open_id'] = 'ou_beta'
    b = sign_in()
    assert office.permissions(a['model'])[3]['wallet_remaining'] == 110
    assert office.permissions(second['model'])[3]['wallet_remaining'] == 110
    assert office.permissions(b['model'])[3]['wallet_remaining'] == 111
    for expected, secret, uid, token_id in [
        ('ou_beta', 'upstream-alpha', 10, 30),
        ('ou_third', 'upstream-alpha', 10, 30),
        (EMPLOYEE, 'upstream-beta', 10, 31),
        (EMPLOYEE, 'upstream-alpha', 10, 31),
    ]:
        with pytest.raises(ValueError):
            office.assign(expected, secret, MODELS, uid, token_id)
    sample = dict(model=MODELS[0], messages=[])
    record = office.mock_accounts['upstream-alpha']
    for key, val in [
        ('token_id', 31),
        ('user_id', 11),
        ('audit', 'full'),
        ('dlp', 'shadow'),
        ('schema', 'unverified'),
        ('wallet_remaining', True),
        ('token_remaining', '0'),
    ]:
        with patch.dict(record, {key: val}), pytest.raises(ValueError):
            office.model(a['model'], sample)
    for key in ('wallet_remaining', 'token_remaining'):
        with patch.dict(record, {key: 0}):
            assert office.permissions(second['model'])[3][key] == 0
            with pytest.raises(Exhausted):
                office.model(a['model'], sample)
            assert office.model(b['model'], sample)[1] == 'upstream-beta'
    record.update(wallet_remaining=0)
    user['open_id'] = EMPLOYEE
    zero = sign_in()
    assert record['wallet_remaining'] == 0
    with pytest.raises(Exhausted):
        office.model(zero['model'], sample)
    office.revoke(EMPLOYEE)
    for device in [a, second, zero]:
        with pytest.raises(ValueError):
            office.account(device['auth'])
        with pytest.raises(ValueError):
            office.model(device['model'], None)
    assert office.model(b['model'], None) == MODELS


def test_secrets_and_corrections(tenant, tmp_path):
    server, _ = tenant
    pair = server.begin()
    row = server.claim(pair['claim'], callback(server, pair))
    data = (server.root / 'office.sqlite3').read_bytes()
    for secret in (
        'application-secret',
        'upstream-alpha',
        'user-refresh',
        'user-access',
        row['auth'],
        row['model'],
    ):
        assert secret.encode() not in data
    alternate = tmp_path / 'separate'
    access.put(alternate, Fernet.generate_key().decode())
    invalid = Office(server.root, alternate)
    with pytest.raises(ValueError):
        invalid.settings()
    invalid.db.close()
    server.configure(ORIGIN, APP, 'new', 'enterprise', CHANNEL['url'], MODELS[1:])
    server.configure(ORIGIN, APP, 'new', 'enterprise', CHANNEL['url'], MODELS)
    with pytest.raises(ValueError):
        server.model(row['model'], None)


def test_wallet_check_bound_to_me(service, tmp_path, monkeypatch):
    setup_company(service, tmp_path, monkeypatch)
    req = dict(version=personal.settings(service)['version'], confirm=personal.ACK, account='yes')
    models = dict(
        data=[dict(id=MODELS[0], max_input_tokens=5000), dict(id='unauthorized', max_input_tokens=9)]
    )
    report = dict(
        schema='personal-wallet-v1',
        wallet_remaining=0,
        token_remaining=None,
        audit='metadata',
        dlp='enforce',
        user_id=321,
        token_id=777,
        name='employee-private',
    )
    with patch.object(company, '_call', side_effect=[models, report]) as calls:
        out = company.directory(service, req)
        assert [c.args[1] for c in calls.call_args_list] == ['/models', '/assistant/account']
        assert all(c.args[2] is None for c in calls.call_args_list)
        assert out['limits'] == {MODELS[0]: 5000}
        assert company.exhausted(out['wallet']) and out['wallet']['wallet_remaining'] == 0
        for private in ['unauthorized', 'user_id', 'token_id', 'employee-private']:
            assert private not in str(out)
    for unknown in [ValueError('HTTP 404'), dict(hard_limit_usd=100), dict(report, audit='full')]:
        with patch.object(company, '_call', side_effect=[models, unknown]):
            assert company.directory(service, req)['wallet'] is None
    assert access.reject(402) != access.reject(429)
