"""Desktop pilot, with no real credentials or network."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from bridge import company, desk_flow, desk_models, personal, places, shared_teach
from tests.test_onboarding import service, change, post
from tests.test_resume_input import consumer

CHANNEL = dict(provider='example-ai', default='flash-01', models=['flash-01', 'pro-02'],
               reference='EXAMPLE_AI_API_KEY', url='https://gateway.example.org/v1')


def provision(tmp_path, monkeypatch):
    monkeypatch.setattr('install._dsh_binary', lambda: '/mock/dsh')
    path = tmp_path/'channel.json'
    path.write_text(json.dumps(CHANNEL))
    path.chmod(0o600)
    monkeypatch.setenv('FEISHU_ASSISTANT_CHANNEL_FILE', str(path))
    monkeypatch.setenv('DSH_HOME', str(tmp_path))
    creds = tmp_path/'.credentials.yaml'
    creds.write_text('version: 1\nrefs:\n  EXAMPLE_AI_API_KEY: example-only\n')
    creds.chmod(0o600)
    return creds


def setup_company(s, tmp_path, monkeypatch):
    creds = provision(tmp_path, monkeypatch)
    cfg = personal.config(s.home)
    cfg.update(knowledge=dict(enabled=True, label='test', host='https://gateway.example.org',
                              console=dict(enabled=True, host='https://km.example.org')))
    company.provision(s.home, cfg, True)
    (s.home/'config.json').write_text(json.dumps(cfg))
    return creds


def test_knowledge_scope_and_credential(service, tmp_path, monkeypatch):
    s = service
    creds = setup_company(s, tmp_path, monkeypatch)
    assert not any(company.permitted(s.home, x) for x in company.PURPOSES)
    change(s, 'mining','on')
    assert company.permitted(s.home,'mining') and not company.permitted(s.home,'digest')
    with patch.object(company,'_call',return_value={'choices':[{'message':{'content':'[]'}}]}) as call:
        assert company.complete(s.home,'mining',[]) == '[]'
        assert call.call_args.args[0].url == CHANNEL['url']
        assert 'mining' in personal.settings(s)['modelEvidence']
        with pytest.raises(ValueError):
            company.complete(s.home,'digest',[])
        change(s,'upload','off')
        assert not company.permitted(s.home,'mining')
        change(s,'upload','on')
        change(s,'mining','off')
        assert not company.permitted(s.home,'mining')
        assert call.call_count == 1
    assert 'example-only' not in str(personal.settings(s))
    for how in ['public', 'missing']:
        if how == 'public':
            creds.chmod(0o644)
        else:
            creds.unlink()
        with pytest.raises(ValueError):
            desk_models.selected(s.home,'worker','dummy')
    cfg = personal.config(s.home)
    cfg.pop('assistant_channel')
    (s.home/'config.json').write_text(json.dumps(cfg))
    with pytest.raises(ValueError):
        desk_models.selected(s.home,'replier','dummy')


def test_directory_and_no_redirect(service,tmp_path,monkeypatch):
    s = service
    setup_company(s,tmp_path,monkeypatch)
    with patch.object(company,'_call',return_value={'data':[{'id':'flash-01'},{'id':'not-allowed'}]}) as call:
        with pytest.raises(ValueError):
            company.directory(s, {})
        info=company.directory(s,dict(version=personal.settings(s)['version'],confirm=personal.ACK))
        assert info == dict(available=['flash-01'], missing=['pro-02'])
        assert call.call_count == 1
    with patch.object(company.http.client,'HTTPSConnection') as c:
        c.return_value.getresponse.return_value.status=302
        with pytest.raises(ValueError,match='302'):
            company._call(desk_models.gateway(personal.config(s.home)), '/models', None, 5)
        assert c.return_value.request.call_count==1
    with pytest.raises(ValueError):
        desk_models.gateway(dict(assistant_channel=dict(CHANNEL,url='https://api.deepseek.com/v1')))


def test_query_opt_in(service,tmp_path,monkeypatch):
    s = service
    setup_company(s,tmp_path,monkeypatch)
    cfg=dict(enabled=True,host='https://kb.example.org',port=443,label='test',send_query_text=True,
             open_id=s.config['target_open_id'],error=None)
    def fetch():
        shared_teach.fetch_remote(s.home,[dict(event_ref='test',text='monthly report')])
    with patch.object(shared_teach,'config',return_value=cfg), patch.object(shared_teach,'_call') as call:
        fetch()
        assert not call.called
        change(s,'query','on')
        fetch()
        assert call.call_count == 1
        change(s,'query','off')
        fetch()
        assert call.call_count == 1


@pytest.fixture
def area(tmp_path,monkeypatch,service):
    monkeypatch.setenv('HOME',str(tmp_path.resolve()))
    root=Path.home()/'Documents'
    root.mkdir(mode=0o700)
    docs=root/'sources'
    docs.mkdir(mode=0o700)
    (docs/'report.md').write_text('标题\n三笔订单\n保密附录')
    return docs


def folder(s,op='info',**args):
    if op not in ('info','pick'):
        args.setdefault('version',folder(s)['version'])
    if op in ('add','work') and 'proof' not in args:
        args['proof']=folder(s,'plan',kind=op,**args)['proof']
    return places.handle(s,dict(op=op,confirm=personal.ACK,**args))


def select(s,area):
    d=folder(s,'add',path=str(area))
    key=d['sources'][0]['key']
    v=folder(s,'preview',key=key,name='report.md')
    return dict(source=key,name='report.md',start='3',size='4',fingerprint=v['fingerprint'],
                folderVersion=d['version'],confirm=personal.ACK)


def test_preview_revocation_and_link_guard(service,area):
    s=service
    with pytest.raises(ValueError):
        places.handle(s,dict(op='add',path=str(area.parent),version=folder(s)['version'],confirm=personal.ACK))
    info=select(s,area)
    key=info['source']
    (area/'linked.md').symlink_to(area/'report.md')
    (area/'secret.env').write_text('restricted')
    assert folder(s,'list',key=key)['names']==['report.md']
    for bad in ['linked.md','../report.md','secret.env','.hidden.md']:
        with pytest.raises((ValueError,OSError)):
            folder(s,'preview',key=key,name=bad)
    with pytest.raises(ValueError):
        folder(s,'work',path=str(area))
    os.link(area/'report.md',area/'second.md')
    with pytest.raises(ValueError):
        folder(s,'preview',key=key,name='second.md')
    area.rename(area.with_name('old'))
    area.mkdir()
    with pytest.raises(ValueError):
        folder(s,'list',key=key)
    folder(s,'remove',key=key)
    with pytest.raises(ValueError):
        post(s,'withExcerpt',**info)
    assert not s.store.tasks()


@pytest.mark.parametrize('event',['revoke','change','valid'])
def test_confirmed_excerpt_rechecked_at_claim(service,area,event):
    s=service
    w,model=consumer(s)
    fields=select(s,area)
    post(s,'withExcerpt',**fields)
    assert '三笔订单' not in str(s.store.tasks())
    if event=='revoke':
        folder(s,'remove',key=fields['source'])
    elif event=='change':
        (area/'report.md').write_text('已换版')
    result=w.tick()
    if event=='valid':
        assert result['result']=='done'
        assert '三笔订单' in str(model.calls) and '保密附录' not in str(model.calls)
    else:
        assert result['result']=='blocked' and not model.calls
    assert not s.store.connection.execute('SELECT 1 FROM outbox').fetchone()


def test_bound_workspace_preserves_previous_task(service,area):
    s = service
    w, fake = consumer(s)
    fake.writes={'report.txt':'verified'}
    import hashlib
    fake.artifacts=[dict(path="report.txt",bytes=8,sha256=hashlib.sha256(b"verified").hexdigest())]
    folder(s,'work',path='~/FeishuAssistant')
    post(s,'new')
    folder(s,'remove',key='work')
    assert w.tick()['result']=='done'
    assert fake.cwd.is_relative_to(Path.home()/'FeishuAssistant'/'飞书助理任务')
    first=s.store.task_by_card_no(1)
    assert desk_flow.artifact(s.home,first,0,s.store.connection)[1]==b'verified'
    post(s,'new')
    assert w.tick()['result']=='done'
    assert not fake.cwd.is_relative_to(Path.home()/'FeishuAssistant')
    assert desk_flow.artifact(s.home,first,0,s.store.connection)[1]==b'verified'

    folder(s,'work',path='~/FeishuAssistant')
    folder(s,'remove',key='work')
    old = Path.home()/'FeishuAssistant'/'飞书助理任务'
    old.rename(old.with_name('old'))
    old.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        folder(s,'work',path='~/FeishuAssistant')


def test_company_initialization_and_refusal(tmp_path, monkeypatch, capsys):
    import io
    import sys
    from types import SimpleNamespace
    root = tmp_path.resolve()
    monkeypatch.setenv('HOME', str(root))
    monkeypatch.setenv('DSH_HOME', str(root/'.dsh'))
    monkeypatch.setattr(os, 'geteuid', lambda: 501)
    profile = root/'profile.json'
    profile.write_text(json.dumps(CHANNEL))
    profile.chmod(0o600)
    monkeypatch.setattr(sys,'stdin',SimpleNamespace(buffer=io.BytesIO(b'example-only'),isatty=lambda:False))
    company.bootstrap(profile,new_key=True)
    target=root/'.feishu-personal-agent-channel.json'
    assert 'example-only' not in capsys.readouterr().out + target.read_text()
    assert target.stat().st_mode & 0o777 == 0o600
    assert json.loads(target.read_text()) == CHANNEL
    monkeypatch.setattr(sys,'stdin',SimpleNamespace(buffer=io.BytesIO(b'example-other'),isatty=lambda:False))
    with pytest.raises(FileExistsError):
        company.bootstrap(profile,new_key=True)
    with patch('subprocess.run') as run:
        run.return_value.returncode = 0
        company.bootstrap(profile,app_id='cli_demo123')
        assert '--app-secret-stdin' in run.call_args.args[0]
        assert run.call_args.kwargs['stdin'] is sys.stdin


def test_old_flags_do_not_authorize_new_channels(tmp_path,monkeypatch):
    provision(tmp_path,monkeypatch)
    cfg=dict(target_open_id='example',knowledge=dict(send_query_text=True,mining=dict(enabled=True,include_group=True)))
    company.provision(tmp_path,cfg,True)
    assert cfg['knowledge']==dict(send_query_text=False,mining=dict(enabled=False,include_group=False))
    assert cfg['company_required']
    assert not any(company.consent(cfg,k) for k in company.FLAGS)


def test_digest_does_not_export_private_sources_or_delegate_consent(service, tmp_path, monkeypatch):
    from bridge import knowledge_digest, knowledge_extract
    setup_company(service, tmp_path, monkeypatch)
    change(service, 'digest', 'on')
    with patch.object(company, '_call') as call:
        with pytest.raises(knowledge_digest.DigestError):
            knowledge_digest.digest(service.home, 'https://example.org/doc', '机密文本')
        call.assert_not_called()
    rows = knowledge_digest.digest(service.home, 'https://example.org/doc', '流程说明',
        llm=lambda _: [dict(name='验收', text='回到原路径复查结果。', expose='say')])
    assert rows[0]['expose']=='know'
    for target in ('file:///etc/hosts','http://example.org', 'https://127.0.0.1/', 'https://[::1]/'):
        with pytest.raises(knowledge_extract.ExtractError):
            knowledge_extract._fetch_web(target)
    with pytest.raises(knowledge_extract.ExtractError):
        knowledge_extract._fetch_feishu('https://example.org/docx/test')


def test_channel_change_resets_only_incompatible_model_pins(tmp_path, monkeypatch):
    provision(tmp_path, monkeypatch)
    choices = dict(replier='pro-02',worker='retired')
    cfg = dict(assistant_channel=dict(CHANNEL, models=['flash-01', 'pro-02', 'retired']),
               personal_controls=dict(models=choices,model_provider=CHANNEL['provider']))
    company.provision(tmp_path, cfg, True)
    assert desk_models.preferences(cfg) == dict(replier='pro-02', worker='auto')
    with patch.object(desk_models,'managed',return_value=True), pytest.raises(ValueError,match='机器补丁'):
        company.provision(tmp_path, cfg, True)


def test_copied_policy_and_replaced_destinations_cannot_reuse_consent(service,tmp_path,monkeypatch):
    s=service
    setup_company(s,tmp_path,monkeypatch)
    for key in company.FLAGS:
        change(s,key,'on')
    cfg=personal.config(s.home)
    assert all(company.consent(cfg,k,s.home) for k in company.FLAGS)
    other=tmp_path/'other-copy'
    other.mkdir()
    (other/'config.json').write_text(json.dumps(cfg))
    assert not any(company.consent(cfg,k,other) for k in company.FLAGS)
    assert not company.permitted(other,'mining')
    cfg['knowledge']['console']['host']='https://changed.example.org'
    assert not any(company.consent(cfg,k,s.home) for k in company.FLAGS)


@pytest.mark.parametrize('revoke',[True,False])
def test_reopen_retains_granted_excerpt_and_new_input(service,area,revoke):
    import time
    from tests.test_resume_input import approve
    s=service
    w, fake=consumer(s)
    info=select(s,area)
    post(s,'withExcerpt',**info)
    task=s.store.task_by_card_no(1)
    s.store.record_work_result(task['id'],state='blocked',now=time.time(),note='缺少资料')
    data='请使用当日汇总的含税口径'
    post(s,'resume',**approve(s,'T1',dict(data=data)))
    if revoke:
        folder(s,'remove',key=info['source'])
        assert w.tick()['result']=='blocked' and not fake.calls
    else:
        assert w.tick()['result']=='done'
        prompt=fake.calls[0]['prompt']
        assert data in prompt and '三笔订单' in prompt and '保密附录' not in prompt


def test_certificate_only_environment_and_unknown_model(service,tmp_path,monkeypatch):
    s=service
    setup_company(s,tmp_path,monkeypatch)
    change(s,'digest','on')
    ca=tmp_path/'company-ca.pem'
    ca.write_text('fixture')
    ca.chmod(0o600)
    with patch.object(company.workbench,'extra_env',return_value=dict(NODE_EXTRA_CA_CERTS=str(ca))), \
            patch.object(company.ssl,'create_default_context') as ctx:
        company.ready(personal.config(s.home))
        ctx.return_value.load_verify_locations.assert_called_once_with(cafile=str(ca))
        ca.chmod(0o666)
        with pytest.raises(ValueError,match='证书'):
            company.ready(personal.config(s.home))
    with patch.object(company,'_call',return_value=dict(model='unapproved')):
        with pytest.raises(ValueError,match='批准目录'):
            company.complete(s.home,'digest',[])


@pytest.mark.parametrize('replace',['move','link','child'])
def test_default_work_directory_is_bound_before_claim(service,area,replace):
    s=service
    w,fake=consumer(s)
    post(s,'new')
    root=places.default_root(personal.config(s.home),s.home)
    task=s.store.task_by_card_no(1)
    elsewhere=area/'other'
    elsewhere.mkdir()
    if replace=='child':
        (root/task['id']).symlink_to(elsewhere,target_is_directory=True)
    else:
        root.rename(root.with_name('moved'))
        if replace=='link':
            root.symlink_to(elsewhere,target_is_directory=True)
        else:
            root.mkdir(mode=0o700)
    assert w.tick()['result']=='blocked' and not fake.calls
    assert not list(elsewhere.iterdir())


@pytest.mark.parametrize('root', ['FeishuAssistant', 'feishu-work'])
def test_root_preview_creates_only_confirmed_private_child(service,area,root):
    s=service
    path=Path.home()/root
    path.mkdir(mode=0o700,exist_ok=True)
    (path/'unrelated.md').write_text('do not open')
    child=path/'飞书助理资料'
    before=folder(s)
    preview=folder(s,'plan',kind='add',path=str(path)+'/')
    assert preview['reason'] and preview['create'] and preview['label'].endswith('/飞书助理资料')
    assert before==folder(s) and not child.exists()
    with pytest.raises(ValueError):
        folder(s,'add',path=str(path),proof='bad')
    assert not child.exists()
    saved=folder(s,'add',path=str(path),proof=preview['proof'])
    assert len(saved['sources'])==1 and child.is_dir() and child.stat().st_mode & 0o777 == 0o700
    key=saved['sources'][0]['key']
    assert not folder(s,'list',key=key)['names']
    (child/'sample.md').write_text('ok')
    assert folder(s,'list',key=key)['names']==['sample.md']
    folder(s,'remove',key=key)
    assert (child/'sample.md').read_text()=='ok'
    again=folder(s,'plan',kind='add',path=str(path))
    assert not again['create'] and again['proof']!=preview['proof']
    with pytest.raises(ValueError):
        folder(s,'add',path=str(path),proof=preview['proof'])


def test_recheck_before_grant_and_reject_unapproved_folder(service,area):
    s=service
    parent=area.parent
    direct=folder(s,'plan',kind='add',path=str(area))
    area.rename(area.with_name('old-source'))
    area.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        folder(s,'add',path=str(area),proof=direct['proof'])
    parent=Path.home()/'FeishuAssistant'
    parent.mkdir(mode=0o700)
    plan=folder(s,'plan',kind='add',path=str(parent))
    (parent/'飞书助理资料').symlink_to(area,target_is_directory=True)
    with pytest.raises(ValueError):
        folder(s,'add',path=str(parent),proof=plan['proof'])
    for bad in ('~/.ssh','/Volumes/External','~/Documents/unknown','~/Downloads/../Documents','~/Documents/.private'):
        with pytest.raises(ValueError):
            folder(s,'plan',kind='add',path=bad)
    assert not folder(s)['sources'] and not (parent/'unknown').exists()


def test_plan_default_positions_no_read_through_to_work_or_other_folder(service,area):
    s=service
    plan=folder(s,'plan',path='~',kind='add')
    assert not (Path.home()/'FeishuAssistant').exists()
    assert plan['label']=='~' and plan['tree']
    with pytest.raises(ValueError):
        folder(s,'work',path='~',proof=plan['proof'])
    folder(s,'add',path='~',proof=plan['proof'])
    work=folder(s,'work',path='~')
    assert work['work']=='~/FeishuAssistant/飞书助理任务'
    with pytest.raises(ValueError):
        folder(s,'plan',kind='add',path=work['work'])
    key=work['sources'][0]['key']
    assert '飞书助理任务' not in folder(s,'list',key=key,folder='FeishuAssistant')['folders']
    with pytest.raises(ValueError):
        folder(s,'list',key=key,folder='FeishuAssistant/飞书助理任务')


@pytest.mark.parametrize('top',['~','Documents','Downloads','Desktop'])
def test_root_is_the_actual_existing_location(service,area,top):
    s=service
    root=Path.home() if top=='~' else Path.home()/top
    root.mkdir(mode=0o700,exist_ok=True)
    (root/'brief.md').write_text('ok')
    before=folder(s)
    plan=folder(s,'plan',kind='add',path=str(root)+'/')
    assert before==folder(s) and not plan['create'] and plan['tree']
    assert plan['label']==('~' if top=='~' else '~/'+top)
    with pytest.raises(ValueError):
        folder(s,'add',path=str(root),proof='other')
    key=folder(s,'add',path=str(root),proof=plan['proof'])['sources'][0]['key']
    assert not (root/'飞书助理资料').exists()
    assert 'brief.md' in folder(s,'list',key=key,term='BRIEF')['names']
    assert folder(s,'preview',key=key,name='brief.md')['text']=='ok'
    folder(s,'remove',key=key)
    with pytest.raises(ValueError):
        folder(s,'preview',key=key,name='brief.md')


def test_root_keeps_exclusions_and_excerpt_boundary(service,area):
    s=service
    d=folder(s,'add',path='~')
    key=d['sources'][0]['key']
    (Path.home()/'private').mkdir()
    (Path.home()/'private/confidential.txt').write_text('no')
    (area/'link').symlink_to(area,target_is_directory=True)
    (area/'.hidden').mkdir()
    (area/'shared').mkdir()
    (area/'shared').chmod(0o777)
    assert folder(s,'list',key=key)['folders']==['Documents']
    assert folder(s,'list',key=key,folder='Documents')['folders']==['sources']
    view=folder(s,'list',key=key,folder='Documents/sources')
    assert view['names']==['report.md'] and not view['folders']
    for name in ('../report.md','/report.md','private/confidential.txt','Documents/../private/confidential.txt',
                 'Documents/sources/link/report.md','Documents//sources/report.md','Documents/.hidden/report.md'):
        with pytest.raises(ValueError):
            folder(s,'preview',key=key,name=name)
    name='Documents/sources/report.md'
    data=folder(s,'preview',key=key,name=name)
    fields=dict(source=key,folderVersion=d['version'],name=name,start='3',size='4',
                fingerprint=data['fingerprint'],confirm=personal.ACK)
    post(s,'withExcerpt',text='请准备订单',**fields)
    db=s.store.connection
    task=db.execute('select task from desk_excerpt').fetchone()[0]
    scope=desk_flow.identity(s)[2]
    assert places.material(db,scope,s.home,task)=='三笔订单'
    (area/'report.md').write_text('different')
    with pytest.raises(ValueError):
        places.material(db,scope,s.home,task)
    folder(s,'remove',key=key)
    with pytest.raises(ValueError):
        places.material(db,scope,s.home,task)


def test_tree_scope_does_not_expand_existing_access(service,area):
    s=service
    (area/'nested').mkdir()
    (area/'nested/info.txt').write_text('no')
    key=folder(s,'add',path=str(area))['sources'][0]['key']
    with pytest.raises(ValueError):
        folder(s,'add',path='~/Documents')
    with pytest.raises(ValueError):
        folder(s,'preview',key=key,name='nested/info.txt')
    assert not folder(s,'list',key=key)['folders']
    folder(s,'remove',key=key)
    path=area.parent
    p=folder(s,'plan',kind='add',path=str(path))
    path.rename(path.with_name('before'))
    path.mkdir()
    with pytest.raises(ValueError):
        folder(s,'add',path=str(path),proof=p['proof'])


@pytest.mark.parametrize('bad',['C:/','D:','D:/other','/mnt/d','/','//network/files'])
def test_invalid_drives_rejected_before_access(service,area,bad):
    with patch.object(places.drive_source,'_call',side_effect=AssertionError),pytest.raises(ValueError):
        folder(service,'plan',kind='add',path=bad)


def test_windows_data_root_transport_and_change(service,area,monkeypatch):
    import subprocess
    win=places.drive_source
    monkeypatch.setattr(win,'available',lambda:True)
    volume='\\\\?\\Volume{12345678-1234-1234-1234-123456789abc}\\'
    serial=27
    def windows(args,**kwargs):
        payload=json.loads(kwargs['input'])
        assert payload['root']=='D:\\' and args[-1]==win._SCRIPT
        if payload['op']!='identity':
            assert payload['volume']==volume and payload['serial']==27
        return subprocess.CompletedProcess(args,0,stdout=json.dumps(dict(volume=volume,serial=serial,
            items=[dict(name='运营',folder=True),dict(name='Windows',folder=True),dict(name='ok.csv',folder=False)],
            limited=False,data='dGVzdA==')).encode())
    with patch.object(win.subprocess,'run',side_effect=windows):
        s=service
        d=folder(s,'add',path='d:/')
        key=d['sources'][0]['key']
        assert d['sources'][0]['label']=='D:\\'
        assert folder(s,'list',key=key)['folders']==['运营']
        assert folder(s,'preview',key=key,name='运营/ok.csv')['text']=='test'
        for bad in ('Windows/ok.csv','运营/ok.csv:other.txt','运营/NUL.txt','OPS~1/ok.csv','../a.txt'):
            with pytest.raises(ValueError):
                folder(s,'preview',key=key,name=bad)
        serial=28
        with pytest.raises(ValueError):
            folder(s,'preview',key=key,name='运营/ok.csv')
        monkeypatch.setattr(win,'available',lambda:False)
        with pytest.raises(ValueError):
            folder(s,'list',key=key)
        folder(s,'remove',key=key)
