"""Owner controls for the local workspace. Never serialize the underlying config."""
import hashlib
import json
import time
from pathlib import Path

from . import desk_models, consumerctl, knowledge_sync, knowledge_mining, capabilities, teach

ROLES = {
    'general': ('通用', '整理待办', '整理以下事项，列出负责人、时间、还缺哪些依据。\n'),
    'operations': ('运营', '复盘活动', '复盘活动目标、投放计划和结果。区分事实与推测，不根据同期变化判断因果。\n'),
    'engineering': ('研发', '设计复验', '按原问题路径列出复现步骤、修复证据、例外与回归验收条件。\n'),
    'analysis': ('数据分析', '核对数据', '核对以下数据的口径、时间范围、分母和合计，说明异常与未知。\n'),
}
GRANTS = ('receive', 'execute', 'attachments', 'reuse', 'submit')
ACK = '本人确认'
KEY = 'personal_controls'


def first_run(owner):
    return dict(owner=owner, role='general', onboarded=False,
                **{key: key == 'receive' for key in GRANTS})


def config(home):
    try:
        value = json.loads((Path(home) / 'config.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def allowed(cfg, key):
    # Older installations already had these capabilities. A present but incomplete
    # policy never inherits a missing grant.
    if KEY not in cfg:
        return True
    policy = cfg[KEY]
    return (isinstance(policy, dict) and bool(cfg.get('target_open_id'))
            and policy.get('owner') == cfg['target_open_id'] and policy.get(key) is True)


def permits(home, key, owner=None):
    cfg = config(home)
    return bool(cfg and (owner is None or cfg.get('target_open_id') == owner) and allowed(cfg, key))


def current(service):
    cfg = config(service.home)
    owner = service.config.get('target_open_id')
    block = cfg.get(KEY, {})
    if (not owner or cfg.get('target_open_id') != owner
            or cfg.get('release_id') != service.config.get('release_id')
            or not isinstance(cfg.get('identity', {}), dict)
            or (cfg.get('identity') or {}).get('mode', 'user') != 'user'
            or not isinstance(block, dict) or (KEY in cfg and block.get('owner') != owner)
            or service.store.meta('workspace_owner', owner) != owner):
        raise ValueError('账号或版本与本机记录不一致，请从安装包运行连接检查。')
    return cfg


def _version(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:24]


def diagnostics(service):
    """Accessible before login with a valid local session. No business or account data."""
    try:
        cfg = current(service)
    except (TypeError, AttributeError, ValueError):
        return {'stage': 'conflict'}
    owner = cfg['target_open_id']
    if not service.authenticated.is_set() or service.identity.get('openId') != owner:
        return {'stage': 'login'}
    if not teach.enabled_chat(service.home):
        return {'stage': 'chat'}
    return {'stage': 'ready'}


def check(service):
    from . import desk_flow, workbench
    owner, chat, scope = desk_flow.identity(service)
    try:
        if service.transport.identity()['openId'] != owner:
            return {'stage': 'login'}
    except Exception as error:
        if getattr(error, 'kind', None) == 'authorization':
            return {'stage': 'login'}
        return {'stage': 'unavailable'}
    if (owner, chat, scope) != desk_flow.identity(service):
        raise ValueError('当前账号已变化。')
    root = Path(service.home)
    actual = (root / 'current').resolve().name
    expected = current(service).get('release_id')
    backup = root.parent / (root.name + '-Backups')
    try:
        latest = max((file.stat().st_mtime for file in backup.glob('*/[bp]*/hashes.json')
                      if file.parent.name in ('before', 'precut') and (file.parent / 'home/config.json').is_file()),
                     default=None)
    except OSError:
        latest = None
    cfg = current(service)
    if 'company_required' in cfg or (root / 'workspace.enabled').is_file():
        from . import company
        try:
            credential = bool(company.ready(cfg))
        except ValueError:
            credential = False
    else:
        credential = bool(workbench.credential_route())
    return dict(credential=credential, current=bool(expected and expected == actual),
                backup=time.strftime('%Y-%m-%d %H:%M', time.localtime(latest)) if latest else '',
                checked=time.strftime('%Y-%m-%d %H:%M'))


def settings(service, *, mining=None):
    from . import experience
    cfg = current(service)
    if mining is None:
        mining = knowledge_mining.status(service.home)
    chat = teach.enabled_chat(service.home)
    scope = experience.scope_key(cfg['target_open_id'], chat) if chat else None
    block = cfg.get(KEY, {})
    consumers = consumerctl.status(service.home)
    roles = {r['role'] for r in consumers['live_consumers']
             if not cfg.get('release_id') or r['running_release'] == cfg['release_id']}
    km = knowledge_sync.read_config(service.home)
    state = knowledge_sync.read_state(service.home)
    active = km['enabled'] and bool(km['label'] and km['host'])
    role = block.get('role', 'general')
    if role not in ROLES:
        role = 'general'
    console = (cfg.get('knowledge') or {}).get('console') or {}
    paused = bool(console.get('sync_paused'))
    last = state.get('last_ok_ms') or 0
    stale = not 0 <= time.time() - last / 1000 < 900
    status = ('paused' if paused else 'off' if not active else 'error' if state.get('last_error')
              else 'pending' if not last else 'stale' if stale else 'ok')
    permissions = {**{k: allowed(cfg, k) for k in GRANTS}, 'send': cfg.get('sending_enabled') is True}
    origins = {k: ('本人已确认' if block.get('confirmed', {}).get(k) is v else
                   '初始配置' if block.get('onboarded') is False else '沿用原设置')
               for k, v in permissions.items()}
    reasons = {}
    if not permissions['receive']:
        reasons['send'] = '接收已关闭'
    if not service.enabled():
        reasons['attachments'] = '飞书发送已关闭'
    elif not capabilities.can(service.home, 'upload_file'):
        reasons['attachments'] = '文件权限未核实'
    if 'worker' not in roles:
        reasons['execute'] = '执行服务未就绪'
    if status != 'ok' or km.get('upload_paused'):
        reasons['submit'] = '上传已暂停' if km.get('upload_paused') else '同步未就绪，请核查'
    if service.held():
        reasons.update(dict.fromkeys(permissions, '服务已挂起'))
    name = str((service.identity or {}).get('userName') or '')
    groups = [r for r in service.store.groups() if r.get('present')]
    try:
        channel = desk_models.gateway(cfg)
    except ValueError:
        channel = None
    from . import company
    for key in company.FLAGS:
        permissions[key] = company.consent(cfg, key, service.home)
        origins[key] = '本人已确认' if key in block else '初始关闭'
        if key in company.PURPOSES and not company.permitted(service.home, key) and permissions[key]:
            reasons[key] = '需要公司网关与双向 KM 连接'
        if key == 'query' and not (cfg.get('knowledge') or {}).get('enabled'):
            reasons[key] = '公司检索未配置'
    required = 'company_required' in cfg or (Path(service.home) / 'workspace.enabled').is_file()
    if required:
        try:
            channel = company.ready(cfg)
        except ValueError:
            channel = None
    return dict(gatewayDefault=channel.model if channel and not desk_models.managed(cfg) else "",
                gatewayFault=(required or "assistant_channel" in cfg) and (not channel or desk_models.managed(cfg)),
                modelEvidence=desk_models.seen(service.home,cfg,channel), modelChoices=desk_models.displayed(cfg), permissions=permissions, origins=origins, blocked=reasons, account=(name[:1] + '**') if name else '本人',
                groupCount=len(groups), readable=sum(r.get('access_ok') == 1 for r in groups),
                bots=service.config.get('reply_to_bots') is not False,
                pendingReports=len(knowledge_sync.read_outbox(service.home)),
                pendingMining=mining['pending_uploads'],
                pendingDesk=service.store.connection.execute(
                    """SELECT count(*) FROM desk_km k JOIN desk_method m ON k.method=m.id
                       WHERE m.scope=? AND k.state IN ('queued','retry')""", (scope,)).fetchone()[0],
                uploadPaused=bool(km.get('upload_paused')), syncPaused=paused, km=status,
                canConnect=bool(connectable(cfg)), syncMode=(
                    'off' if not (active or paused) else 'personal' if console.get('personal_pull') else 'existing'), managedModel=desk_models.managed(cfg),
                version=_version(cfg), release=cfg.get('release_id', '')[:16],
                first=block.get('onboarded') is False, role=role, templates=ROLES,
                reply='replier' in roles, worker='worker' in roles,
                customRoot=bool((cfg.get('worker') or {}).get('work_root')),
                unsent=service.store.connection.execute(
                    "SELECT count(*) FROM outbox WHERE state IN ('queued','retry_wait','send_started')"
                ).fetchone()[0],
                busy=any(r['busy'] for r in consumers['live_consumers']))


def _isolate_prior_messages(store):
    """Never replay an unsent message as a side effect of turning on auto-replies."""
    import time
    with store._transaction() as db:
        now = time.time()
        if db.execute("""SELECT 1 FROM outbox WHERE state='send_started'
                         AND lease_until>? LIMIT 1""", (now,)).fetchone():
            raise ValueError('还有发送中的消息。请稍后核对再开启。')
        # Verification is read-only and can resume independently.
        db.execute("""UPDATE inbox SET state='needs_attention',error='恢复发送前需核对'
            WHERE state IN ('reply_queued','external_queued') AND id IN
            (SELECT inbox_id FROM outbox WHERE kind='reply'
             AND state IN ('queued','retry_wait','send_started'))""")
        db.execute("""UPDATE outbox SET state=CASE WHEN first_send_at IS NULL THEN 'needs_attention'
                       ELSE 'outcome_unknown' END, attempt_id=NULL, lease_until=NULL,
                       error=COALESCE(error,'') || ' 恢复发送前需核对'
                    WHERE state IN ('queued','retry_wait','send_started')""")


def save(service, request):
    from . import cli, desk_flow
    key, val = request.get('key'), request.get('value')
    from . import company
    if (set(request) != {'action', 'key', 'value', 'version', 'confirm'}
            or request.get('confirm') != ACK or key not in (*GRANTS, *company.FLAGS, 'send', 'role', 'finish', 'connect', 'upload', 'sync', 'models')
            or not isinstance(val, str)
            or key != 'models' and (val not in ROLES if key == 'role' else val not in ('on', 'off'))):
        raise ValueError('请在设置页逐项确认。')
    initial = desk_flow.identity(service)
    if key == 'connect':
        original = current(service)
        profile = connectable(original)
        if (service.held() or not profile or val != 'on' or _version(original) != request['version']):
            raise ValueError('请管理员检查本机的 KM 授权。')
        result = knowledge_sync._request(profile, 'GET', '/v1/sync?after_rev=0&limit=1&tasks=0')
        if not result.get('ok'):
            raise ValueError('设备准入未通过，请检查公司网络及本人授权。')
    try:
        with cli._cli_lock(service.home):
            owner, _, scope = desk_flow.identity(service)
            cfg = current(service)
            version, route, _ = desk_models.state(cfg) if key == 'models' else (_version(cfg), None, None)
            if (owner, scope) != (initial[0], initial[2]) or request['version'] != version:
                raise ValueError('设置已变化，请刷新后核对。')
            if service.stop.is_set() or service.held():
                raise ValueError('助手已挂起，请先恢复服务。')
            policy = cfg.setdefault(KEY, dict(owner=owner, role='general', onboarded=True,
                                               **dict.fromkeys(GRANTS, True)))
            on = val == 'on'
            if key == 'connect':
                if profile != connectable(cfg) or owner != profile['open_id']:
                    raise ValueError('设备授权已变化，请重新检查。')
                cfg.setdefault('knowledge', {}).update(
                    label=profile['label'], console=dict(enabled=True, personal_pull=True,
                        host=profile['host'], port=profile['port']))
            elif key in ('upload', 'sync'):
                connection = (cfg.get('knowledge') or {}).get('console') or {}
                km = knowledge_sync.read_config(service.home)
                if not km['host'] or not km['label'] or not (km['enabled'] or connection.get('sync_paused')):
                    raise ValueError('请先连接已分配的 KM。')
                if key == 'sync':
                    connection.update(sync_paused=not on, enabled=on)
                else:
                    if connection.get('personal_pull'):
                        raise ValueError('仅下载的设备不能开启双向同步。')
                    connection['upload_paused'] = not on
            elif key in company.FLAGS:
                knowledge = cfg.get('knowledge') or {}
                if key == 'query':
                    if on and not knowledge.get('enabled'):
                        raise ValueError('公司知识检索尚未配置。')
                    knowledge['send_query_text'] = on
                else:
                    if on:
                        company.ready(cfg)
                        status = knowledge_sync.read_config(service.home)
                        if not status['enabled'] or status.get('personal_pull') or not status['label'] or not status['host']:
                            raise ValueError('仅双向 KM 设备在同步开启时可以启用提炼。')
                    if key == 'mining':
                        knowledge.setdefault('mining', {}).update(enabled=on, include_group=False)
                binding = policy.setdefault('bindings', {})
                if on:
                    binding[key] = company.binding(service.home, cfg, key)
                else:
                    binding.pop(key, None)
                policy[key] = on
            elif key == 'models':
                desk_models.configure(policy, val, route)
            elif key == 'role':
                policy[key] = val
            elif key == 'finish':
                policy['onboarded'] = True
            elif key == 'send':
                if on:
                    if not allowed(cfg, 'receive'):
                        raise ValueError('请先允许接收飞书消息。')
                    if cfg.get('sending_enabled') is not True:
                        _isolate_prior_messages(service.store)
                cfg['sending_enabled'] = on
            else:
                policy[key] = on
                if key == 'receive' and not on:
                    cfg['sending_enabled'] = False
                if key in ('receive', 'execute') and not on:
                    with service.store._transaction() as db:
                        db.execute("""UPDATE desk_case SET state='paused',revision=revision+1,draft='',draft_state=''
                                      WHERE scope=? AND state='active' AND (?='receive' OR mode='draft'
                                      OR id IN (SELECT related FROM desk_case_auto))""", (scope,key))
                if key == 'submit' and not on:
                    with service.store._transaction() as db:
                        db.execute("""UPDATE desk_km SET state='cancelled' WHERE state IN ('queued','retry')
                                   AND method IN (SELECT id FROM desk_method WHERE scope=?)""", (scope,))
            if key in (*GRANTS, 'send'):
                policy.setdefault('confirmed', {})[key] = on
                if key == 'receive' and not on:
                    policy['confirmed'].pop('send', None)
            cli._atomic_json(Path(service.home) / 'config.json', cfg)
    except SystemExit as err:
        raise ValueError('安装或配置正在进行，请稍后重试。') from err
    return {'saved': True}


def provisioned_console(owner):
    """Only the administrator may choose the device endpoint. No URL accepted from the UI."""
    import sys
    directory = (Path('/Library/Application Support/FeishuPersonalAgent')
                 if sys.platform == 'darwin' else Path('/etc/feishu-personal-agent'))
    path = directory / 'km-device.json'
    try:
        if directory.is_symlink() or path.is_symlink() or path.stat().st_size > 2048:
            return None
        if any(p.stat().st_uid != 0 or p.stat().st_mode & 0o022 for p in (directory, path)):
            return None
        return console_profile(json.loads(path.read_bytes()), owner)
    except (OSError, ValueError):
        return None


def console_profile(data, owner):
    import re
    if not isinstance(data, dict) or set(data) != {'owner', 'label', 'host', 'port'}:
        return None
    if (not owner or data['owner'] != owner or not isinstance(data['label'], str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,63}', data['label'])
            or not isinstance(data['host'], str)
            or not re.fullmatch(r'https://[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}', data['host'])
            or type(data['port']) is not int or not 1 <= data['port'] <= 65535):
        return None
    return dict(open_id=owner, host=data['host'], port=data['port'], label=data['label'])


def connectable(cfg):
    knowledge = cfg.get('knowledge') or {}
    profile = provisioned_console(cfg.get('target_open_id'))
    if (not profile or (knowledge.get('console') or {}).get('enabled')
            or (knowledge.get('console') or {}).get('sync_paused')
            or knowledge.get('label') not in (None, '', profile['label'])):
        return None
    return profile
