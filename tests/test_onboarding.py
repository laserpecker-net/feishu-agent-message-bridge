"""Synthetic onboarding, access changes, and per-account boundaries."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import time
from unittest.mock import patch
import uuid

import pytest

from bridge import desk_api, desk_server, desk_flow, personal, teach
from tests.test_commands import OWNER, SELF_CHAT, build_service
from tests.test_install import InstallFixture
from tests.test_km_governance import make_work
from tests import test_worker as wt
from tools import assistant_setup as setup


@pytest.fixture
def service():
    folder, s = build_service()
    try:
        s.identity = {'openId': OWNER}
        teach.write_config(s.home, teach.default_channel(SELF_CHAT, 1))
        yield s
    finally:
        s.close()
        folder.cleanup()


def change(s, key, value, **fields):
    body = dict(action='settings', key=key, value=value,
                version=personal.settings(s)['version'], confirm='本人确认')
    return personal.save(s, dict(body, **fields))


def post(s, action, **kw):
    return desk_api.action(s, dict({'action':action,'text':'按月复查退款表','request':uuid.uuid4().hex}, **kw))


def test_local_use_without_authorizing_send(service):
    s = service
    change(s, 'send', 'off')
    assert not s.enabled()
    assert not desk_api.snapshot(s)['held']
    post(s, 'follow')
    post(s, 'method', text='月末复查｜每月复查退款表')
    post(s, 'new')
    assert len(s.store.tasks()) == 1
    assert not s.store.connection.execute('SELECT 1 FROM outbox').fetchall()
    change(s, 'execute', 'off')
    with pytest.raises(ValueError, match='执行未开启'):
        post(s, 'new')
    with patch.object(s, 'held', return_value=True):
        with pytest.raises(ValueError, match='挂起'):
            post(s, 'follow')
        with pytest.raises(ValueError, match='挂起'):
            change(s,'send','on')
    assert not s.enabled()


def test_opt_in_conflicts_and_identity(service):
    s = service
    cfg = personal.config(s.home)
    cfg.update(personal_controls=personal.first_run(OWNER), sending_enabled=False,
               api_token='secret-marker')
    path = s.home / 'config.json'
    path.write_text(json.dumps(cfg))
    info = personal.settings(s)
    assert info['first'] and info['permissions']['receive']
    assert sum(info['permissions'].values()) == 1
    assert all(x not in json.dumps(info) for x in (OWNER, 'secret-marker', str(s.home)))
    for arguments in ({'confirm': ''}, {'key': 'directory'}, {'value':'true'}, {'path':'arbitrary'}):
        with pytest.raises(ValueError):
            change(s, **dict(dict(key='send', value='on'), **arguments))
    change(s,'role','engineering')
    with pytest.raises(ValueError, match='变化'):
        change(s,'send','on', version=info['version'])
    change(s, 'finish', 'on')
    assert not personal.settings(s)['first'] and not s.enabled()
    assert json.loads(path.read_text())['api_token'] == 'secret-marker'
    assert path.stat().st_mode & 0o777 == 0o600
    change(s, 'receive', 'off')
    with pytest.raises(ValueError, match='接收'):
        change(s,'send','on')
    change(s,'receive','on')
    assert not s.enabled()
    assert not s.store.tasks()
    s.store.set_meta('workspace_owner', 'ou_other')
    with pytest.raises(ValueError):
        desk_api.snapshot(s)
    with pytest.raises(ValueError):
        change(s, 'role', 'analysis')


def test_cold_start_auth_and_session_binding(service):
    s = service
    s.authenticated.clear()
    Path(teach.config_path(s.home)).unlink()
    srv = desk_server.start(s)
    def request(action='snapshot', **fields):
        conn = http.client.HTTPConnection(srv.host, timeout=5)
        try:
            conn.request('POST','/api',json.dumps(dict(action=action, **fields)),
                         {'Origin':'http://'+srv.host, 'Content-Type':'application/json',
                          'Authorization':'Bearer '+srv.session})
            answer=conn.getresponse()
            return answer.status, json.loads(answer.read())
        finally:
            conn.close()
    assert request('diagnostics')==(200,{'stage':'login'})
    assert request()[0]==400
    s.authenticated.set()
    assert request('diagnostics')==(200,{'stage':'chat'})
    teach.write_config(s.home, teach.default_channel(SELF_CHAT, 1))
    code, snap=request()
    assert code==200
    assert request('settings', key='send', value='off', confirm='本人确认',
                   version=snap['settings']['version'])==(200,{'saved':True})
    assert not s.enabled()
    teach.write_config(s.home, teach.default_channel('oc_different',5))
    assert request()[0]==400
    assert request('knowledge')[0]==400
    assert request('settings', key='send', value='on', confirm='本人确认',
                   version=snap['settings']['version'])[0]==400
    assert not s.enabled()


def test_revocation_applies_when_worker_claims_and_stays_local():
    c=wt.WorkerCase()
    c.setUp()
    try:
        make_work(c,True)
        path=c.home/'config.json'
        cfg=personal.config(c.home)
        cfg.update(personal_controls=personal.first_run(OWNER),sending_enabled=False)
        path.write_text(json.dumps(cfg))
        c.worker.tick()
        assert not c.fake.calls
        assert c.store.connection.execute('SELECT state FROM tasks').fetchone()[0]=='blocked'
        assert not c.store.connection.execute('SELECT 1 FROM outbox').fetchall()
    finally:
        c.tearDown()


def test_local_delivery_with_no_model_reuse():
    c=wt.WorkerCase()
    c.setUp()
    try:
        make_work(c,True)
        cfg=personal.config(c.home)
        cfg.update(personal_controls=dict(personal.first_run(OWNER),execute=True),sending_enabled=False)
        (c.home/'config.json').write_text(json.dumps(cfg))
        c.fake.artifacts = [dict(path=k,bytes=len(v.encode()),sha256=hashlib.sha256(v.encode()).hexdigest())
                            for k,v in c.fake.writes.items()]
        with patch('bridge.km.work_context',side_effect=AssertionError), \
             patch('bridge.experience.for_work',side_effect=AssertionError):
            assert c.worker.tick()['result']=='done'
        assert len(c.fake.calls)==1
        assert c.store.connection.execute('SELECT 1 FROM desk_result').fetchone()
        assert not c.store.connection.execute('SELECT 1 FROM outbox').fetchall()
    finally:
        c.tearDown()


def test_disabled_submit_never_enqueues(service):
    change(service,'submit','off')
    with pytest.raises(ValueError, match='候选未开启'):
        desk_flow.queue_method(service.store.connection, 'other', 0, service.home, time.time())
    assert not service.store.connection.execute('SELECT 1 FROM desk_km').fetchall()


def test_first_install_and_upgrade_keep_consent(tmp_path, monkeypatch):
    from tests.test_pilot import provision
    provision(tmp_path, monkeypatch)
    f=InstallFixture(tmp_path)
    f.home.mkdir()
    (f.home/'workspace.enabled').touch()
    f.install(activate=False)
    cfg=f.config()
    assert not cfg['sending_enabled'] and cfg[personal.KEY]==personal.first_run(f.target)
    cfg[personal.KEY].update(execute=True,role='analysis',onboarded=True)
    (f.home/'config.json').write_text(json.dumps(cfg))
    f.install(activate=False)
    assert cfg==f.config()
    with pytest.raises(RuntimeError, match='绑定其他账号'):
        f.install(activate=False,target_open_id='ou_else')
    assert cfg==f.config()


def test_setup_rejects_unbound_data_and_mismatched_login(tmp_path):
    (tmp_path/'state.sqlite3').touch()
    with pytest.raises(ValueError,match='历史'):
        setup.previous_install(tmp_path)
    with patch.object(setup.install,'target_open_id_from_lark_cli',return_value='ou_else'):
        with pytest.raises(ValueError,match='原飞书'):
            setup.account(__file__,dict(target_open_id=OWNER))


def test_backup_existing_preserves_live_ledger(service,tmp_path):
    # Use a sandbox sibling so the backup directory also lives below pytest tmp_path.
    import shutil
    dest=tmp_path/'sample'
    dest.mkdir()
    shutil.copy2(service.home/'config.json',dest/'config.json')
    with sqlite3.connect(dest/'state.sqlite3') as db:
        db.execute('create table tasks(id text)')
        db.execute("insert into tasks values('t1')")
    old=setup.backup(dest,tmp_path/'missing.app')
    assert personal.config(old)==personal.config(dest)
    with sqlite3.connect(old/'state.sqlite3') as copied:
        assert copied.execute('select id from tasks').fetchall()==[('t1',)]
    assert old.stat().st_mode & 0o077 == 0


def test_windows_entry_is_private():
    root=Path(__file__).resolve().parents[1]/'dist/wsl2/windows'
    ps=(root/'workspace.ps1').read_text(encoding='utf-8-sig')
    assert 'Start-Process -FilePath' in ps and 'workspace_entry.py' in ps
    assert 'Get-Content' not in ps[ps.index('$page ='):]
    assert (root/'workspace_entry.py').read_bytes().isascii()
    entry=runpy.run_path(str(root/'workspace_entry.py'))
    with pytest.raises(ValueError):
        entry['run'](Path('/root'),True,0)


def test_admin_profile_and_explicit_download_only_connect(service):
    from bridge import knowledge_sync as ks, knowledge_tasks, knowledge_mining
    s = service
    profile = dict(owner=OWNER, label='test-device', host='https://km.example.invalid', port=443)
    eligible = personal.console_profile(profile, OWNER)
    assert eligible and not personal.console_profile(profile, 'ou_another')
    for change_to in (dict(host='http://else'), dict(host='https://a/b'), dict(label='T T'),
                      dict(port=True), dict(other=1), dict(port=70000)):
        assert not personal.console_profile(dict(profile, **change_to), OWNER)
    before = personal.config(s.home)
    with patch.object(personal, 'provisioned_console', return_value=eligible), \
            patch.object(ks, '_request', return_value={'ok': False}) as request:
        assert personal.settings(s)['canConnect']
        with pytest.raises(ValueError, match='设备准入'):
            change(s, 'connect', 'on')
        assert personal.config(s.home) == before
        request.return_value = dict(ok=True, body=dict(ok=True, items=[], rev=0, has_more=False))
        change(s, 'connect', 'on')
        assert not personal.settings(s)['canConnect']
        assert ks.read_config(s.home)['personal_pull']
        with patch.object(ks, '_report_outbox', side_effect=AssertionError):
            assert ks.sync_once(s.home)['ok']
        assert knowledge_tasks.run_once(s.home)['skipped'] == 'disabled'
        assert knowledge_mining.tick(s.home)['flushed'] is None
        assert not ks.bootstrap(s.home)['ok']
        assert all(c.args[1] == 'GET' and c.args[2].endswith('tasks=0') for c in request.call_args_list)


def test_changed_chat_while_connecting(service):
    s = service
    before = personal.config(s.home)
    def switch(*args):
        teach.write_config(s.home, teach.default_channel('oc_moved', 1))
        return {'ok': True}
    with patch.object(personal, 'provisioned_console', return_value=dict(open_id=OWNER, label='tester')), \
            patch('bridge.knowledge_sync._request', side_effect=switch):
        with pytest.raises(ValueError, match='变化'):
            change(s, 'connect', 'on')
    assert personal.config(s.home) == before


def test_reopening_does_not_replay_prior_unsent_messages(service):
    s = service
    change(s, 'send', 'off')
    row, _ = s.store.append_outbox(None, 'say', 'testing', chat_id=SELF_CHAT)
    assert personal.settings(s)['unsent'] == 1
    db = s.store.connection
    db.execute("UPDATE outbox SET state='send_started',lease_until=?", (time.time()+500,))
    with pytest.raises(ValueError, match='发送中'):
        change(s, 'send', 'on')
    assert not s.enabled()
    db.execute("UPDATE outbox SET state='queued',lease_until=NULL")
    change(s, 'send', 'on')
    assert s.enabled()
    assert s.store.get_outbox(row)['state'] == 'needs_attention'
    assert personal.settings(s)['unsent'] == 0


def test_other_chat_omits_title_and_private_details(service):
    s = service
    post(s, 'new', text='内部材料请勿泄露')
    s.store.connection.execute("UPDATE tasks SET chat_id='oc_another'")
    visible = desk_api.snapshot(s)['entries']
    assert visible and all(not item['context'] for item in visible)
    assert '内部材料' not in json.dumps(visible, ensure_ascii=False)
    for row in visible:
        assert all(not row[k] for k in ('files', 'effect', 'km_issue', 'supplied', 'refs', 'topic', 'parent'))


def test_disabled_workspace_still_bound_and_wsl_first_run(tmp_path, monkeypatch):
    from tests.test_pilot import provision
    provision(tmp_path, monkeypatch)
    monkeypatch.setenv('FEISHU_PERSONAL_SETUP', '1')
    f = InstallFixture(tmp_path)
    f.install(activate=False)
    initial = f.config()
    assert not initial['sending_enabled'] and initial[personal.KEY] == personal.first_run(f.target)
    del initial[personal.KEY]
    (f.home/'config.json').write_text(json.dumps(initial))
    with pytest.raises(RuntimeError, match='绑定其他账号'):
        f.install(activate=False, target_open_id='ou_new')
    assert initial == f.config()


def test_wsl_user_confirmation_for_stopped_service(tmp_path):
    base = tmp_path/'tester'
    root = base/'.feishu-personal-agent'
    rid = 'a'*16
    version = root/'releases'/rid
    (version/'bridge').mkdir(parents=True)
    (version/'bridge/desk_server.py').touch()
    (root/'current').symlink_to(version)
    (root/'bin').mkdir()
    (root/'bin/feishu-bridge').touch()
    (base/'.local/bin').mkdir(parents=True)
    (base/'.local/bin/feishu-bridge').symlink_to(root/'bin/feishu-bridge')
    (root/'config.json').write_text(json.dumps(dict(target_open_id=OWNER, release_id=rid)))
    (root/'workspace.enabled').touch()
    (root/'workspace.html').write_text('private')
    (root/'workspace.html').chmod(0o600)
    calls = []
    def call(cmd, **kwargs):
        calls.append(cmd[-1])
        if 'restart' not in calls:
            return subprocess.CompletedProcess(cmd, 1, b'')
        return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(process_running=True, running_release=rid)))
    entry = runpy.run_path(str(Path(__file__).resolve().parents[1]/'dist/wsl2/windows/workspace_entry.py'))
    uid = os.getuid()
    with patch.object(Path, 'stat', autospec=True, side_effect=_fake_stat_if_root(Path.stat, uid)):
        assert entry['run'](base, False, uid or 501, call) == 'CONFIRM'
        assert calls == ['status']
        assert entry['run'](base, True, uid or 501, call) == 'READY tester'
    assert calls == ['status', 'status', 'restart', 'status']


def _fake_stat_if_root(stat, uid):
    def wrapped(path, *args, **kwargs):
        result = stat(path, *args, **kwargs)
        if uid:
            return result
        values = list(result)
        values[4] = 501
        return os.stat_result(values)
    return wrapped


def test_upgrade_recovery_uses_previous_version(tmp_path, monkeypatch):
    from tests.test_pilot import provision
    provision(tmp_path, monkeypatch)
    home = tmp_path/'assistant'
    home.mkdir()
    (home/'config.json').write_text(json.dumps(dict(target_open_id=OWNER, release_id='old')))
    (home/'current').symlink_to(home/'old')
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup.os, 'geteuid', lambda: 501)
    monkeypatch.setattr(setup.os, 'umask', lambda value: None)
    monkeypatch.setattr(setup.os, 'environ', dict(os.environ))
    monkeypatch.setattr(setup.host, 'default_home', lambda: home)
    monkeypatch.setattr(setup.host, 'default_lark_binary', lambda: 'test')
    monkeypatch.setattr(setup.host, 'service_path', lambda label: home)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(setup, 'account', lambda *args: (OWNER, 'test'))
    monkeypatch.setattr(setup.release, 'release_id', lambda *args, **kw: 'new')
    monkeypatch.setattr(setup.install, 'target_open_id_from_lark_cli', lambda binary: OWNER)
    monkeypatch.setattr(setup.runpy, 'run_path', lambda *args: dict(build=lambda path: path.mkdir()))
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if '--verify' in cmd and cmd[0] != '/usr/bin/codesign':
            (home/'current').unlink()
            (home/'current').symlink_to(home/'new')
            raise subprocess.CalledProcessError(3, cmd)
        if 'rollback' in cmd:
            (home/'current').unlink()
            (home/'current').symlink_to(home/'old')
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(setup.subprocess, 'run', run)
    monkeypatch.setattr(setup, 'confirm', lambda *args: False)
    setup.setup('install')
    assert not calls and not (home/'workspace.enabled').exists()
    monkeypatch.setattr(setup, 'confirm', lambda *args: True)
    with pytest.raises(subprocess.CalledProcessError):
        setup.setup('install')
    assert calls[-1][1:] == ['rollback', '--to', 'old']
    assert (home/'current').resolve().name == 'old'
    assert not (home/'workspace.enabled').exists()
