"""Company model channel and purpose-specific consent."""
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import stat
from urllib.parse import urlsplit

from . import desk_models, knowledge_sync, personal, workbench

PURPOSES = ('mining', 'digest')
FLAGS = PURPOSES + ('query',)
MAX_RESPONSE = 2 * 1024 * 1024


def binding(home, cfg, purpose):
    """Scope this opt-in to this installation, owner and destination, not a portable config."""
    knowledge = cfg.get('knowledge') or {}
    console = knowledge.get('console') or {}
    channel = cfg.get('assistant_channel') or {}
    info = Path(home).stat()
    return personal._version([purpose, cfg.get('target_open_id'), os.getuid(),
        str(Path(home).resolve()), info.st_dev, info.st_ino, knowledge.get('label'),
        knowledge.get('host'), knowledge.get('port'), console.get('host'), console.get('port'),
        channel.get('provider'), channel.get('url'), channel.get('reference')])


def consent(cfg, purpose, home=None):
    block = cfg.get(personal.KEY)
    return bool(purpose in FLAGS and isinstance(block, dict) and cfg.get('target_open_id')
                and block.get('owner') == cfg['target_open_id'] and block.get(purpose) is True
                and home and isinstance(block.get('bindings'), dict)
                and block['bindings'].get(purpose) == binding(home, cfg, purpose)
                and (cfg.get('identity') or {}).get('mode', 'user') == 'user')


def permitted(home, purpose):
    cfg = personal.config(home)
    sync = knowledge_sync.read_config(home)
    try:
        return bool(purpose in PURPOSES and consent(cfg, purpose, home) and sync['enabled']
                    and not sync.get('personal_pull') and sync['open_id'] == cfg['target_open_id']
                    and sync['host'] and sync['label'] and desk_models.gateway(cfg)
                    and not desk_models.managed(cfg))
    except (ValueError, TypeError, KeyError):
        return False


def credentials_text(channel,key):
    return 'version: 1\nrefs:\n  %s: %s\n' % (channel.reference,key)


def _credential(channel):
    """Accept just the scalar refs entry for this provider in the private DSH store."""
    from . import access
    slot = access.directory(channel)
    path = (access.private_dir(slot/'model') if slot else workbench.dsh_home()) / '.credentials.yaml'
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
            info = os.fstat(f.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 262144):
                raise ValueError
            lines = f.read(262145).decode('utf8').splitlines()
        if [x.strip() for x in lines if x.startswith('version:')] != ['version: 1'] or lines.count('refs:') != 1:
            raise ValueError('请使用 DSH version 1 的个人凭据。')
        inside = False
        values = []
        for line in lines:
            if line and not line.startswith((' ', '#')):
                inside = line.rstrip() == 'refs:'
            if inside and line.startswith('  ' + channel.reference + ':'):
                values.append(line.partition(':')[2].strip())
        if (len(values) == 1 and re.fullmatch(r'[A-Za-z0-9._~+/=-]{8,4096}', values[0])
                and not os.environ.get(channel.reference)):
            return values[0]
    except (OSError, ValueError):
        pass
    raise ValueError('公司模型凭据缺失、冲突或不可用。请管理员核对本人 DSH 凭据格式（version 1）、来源和文件权限。')


def _tls_options(channel=None):
    from . import access
    ca = access.ca_path(channel)
    if ca is None:
        ca = workbench.extra_env().get('NODE_EXTRA_CA_CERTS')
    if not ca:
        return {}
    try:
        path = Path(ca)
        info = path.lstat()
        if (not path.is_absolute() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
                or info.st_uid not in (0, os.getuid())):
            raise ValueError
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=ca)
        return {'context': context}
    except (OSError, ValueError):
        raise ValueError('请 IT 核对公司根证书的位置、格式和文件权限。') from None


def ready(cfg):
    channel = desk_models.gateway(cfg)
    if desk_models.managed(cfg):
        raise ValueError('检测到 DSH 机器补丁、环境注入或自定义启动器，不能叠加公司通道。请 IT 备份并移除冲突设置后重试。')
    if not channel:
        raise ValueError('请管理员配置唯一的公司模型通道，核对地址和个人凭据。')
    from . import access
    if access.directory(channel):
        access.identity(cfg)
    elif workbench.credential_route() != 'stored':
        raise ValueError('公司通道要求本人 DSH 受管凭据，请检查登录和临时环境配置。')
    _tls_options(channel)
    desk_models.preferences(cfg)
    _credential(channel)
    return channel


def _call(channel, endpoint, payload, timeout):
    # HTTPSConnection never follows a redirect with the bearer header.
    url = urlsplit(channel.url)
    secret = _credential(channel)
    conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=min(timeout, 120), **_tls_options(channel))
    try:
        body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        conn.request('GET' if body is None else 'POST', url.path.rstrip('/') + endpoint, body,
                     {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + secret})
        response = conn.getresponse()
        if response.status != 200:
            from . import access
            raise ValueError(access.reject(response.status))
        data = response.read(MAX_RESPONSE + 1)
        if len(data) <= MAX_RESPONSE:
            try:
                value = json.loads(data)
                if isinstance(value, dict):
                    return value
            except ValueError:
                pass
        raise ValueError('公司网关响应格式或大小不符合要求。')
    except (OSError, http.client.HTTPException) as exc:
        from . import access
        raise ValueError(access.failure(exc)) from None
    finally:
        conn.close()


def text_reply(channel, messages, timeout):
    """Validated, text-only response. Callers own their purpose-specific authorization."""
    data = _call(channel, '/chat/completions', dict(model=channel.model, messages=messages,
                                                  stream=False, temperature=0), timeout)
    try:
        if 'model' in data and data['model'] not in channel.models:
            raise ValueError('模型响应与公司批准目录不一致，已停用本次结果。')
        answer = data['choices'][0]['message']['content']
        if not isinstance(answer, str) or not answer.strip():
            raise KeyError
    except (KeyError, IndexError, TypeError):
        raise ValueError('公司模型未返回有效内容。') from None
    return answer


def complete(home, purpose, messages, timeout=60):
    cfg = personal.config(home)
    channel = ready(cfg)
    if not permitted(home, purpose) or cfg != personal.config(home):
        raise ValueError('知识提炼尚未授权或同步已暂停。')
    ok = False
    try:
        answer = text_reply(channel, messages, timeout)
        if not permitted(home, purpose) or cfg != personal.config(home):
            raise ValueError('提炼权限已变化，已放弃本次结果。')
        ok = True
        return answer
    finally:
        desk_models.record_call(home, purpose, channel, ok)


def wallet(raw):
    """Only an explicit personal-wallet response can prove a balance."""
    if (not isinstance(raw, dict) or raw.get('schema') != 'personal-wallet-v1'
            or raw.get('audit') != 'metadata' or raw.get('dlp') != 'enforce'
            or 'token_remaining' not in raw):
        raise ValueError('个人账户或审计策略未核实，请联系管理员。')
    funds, limit = raw.get('wallet_remaining'), raw['token_remaining']
    for value in [funds] + ([] if limit is None else [limit]):
        if type(value) is not int or abs(value) > 2**53 - 1:
            raise ValueError('网关返回的额度格式无效，请联系管理员。')
    return dict(schema='personal-wallet-v1', audit='metadata', dlp='enforce',
                wallet_remaining=funds, token_remaining=limit)


def exhausted(info):
    return info['wallet_remaining'] <= 0 or (
        info['token_remaining'] is not None and info['token_remaining'] <= 0)


def directory(service, request):
    """Check the installed channel. Never send any prompts, files or employee IDs."""
    cfg = personal.current(service)
    channel = ready(cfg)
    if (service.held() or service.stop.is_set() or request.get('confirm') != personal.ACK
            or request.get('version') != personal._version(cfg)):
        raise ValueError('设置已变化或尚未确认，请重新打开设置。')
    result = _call(channel, '/models', None, 10)
    if not isinstance(result.get('data'), list):
        raise ValueError('无法核对网关目录，请检查接口和授权。')
    ids = {row['id']: row for row in result['data'] if isinstance(row, dict)
           and isinstance(row.get('id'), str) and row['id'] in channel.models}
    report = {'available': [x for x in channel.models if x in ids],
              'missing': [x for x in channel.models if x not in ids]}
    if request.get('account') == 'yes':
        report['limits'] = {m: row['max_input_tokens'] for m, row in ids.items()
                            if type(row.get('max_input_tokens')) is int and 0 < row['max_input_tokens'] <= 10**9}
        try:
            report['wallet'] = wallet(_call(channel, '/assistant/account', None, 8))
        except ValueError as exc:
            report['wallet'] = None
            report['notice'] = str(exc)
    if personal.current(service) != cfg or service.held() or service.stop.is_set():
        raise ValueError('身份或设置已变化，已放弃本次核对。')
    return report


def provision(home, cfg, personal_install):
    path = os.environ.get('FEISHU_ASSISTANT_CHANNEL_FILE')
    if not path and personal_install and 'assistant_channel' not in cfg:
        path = Path.home() / '.feishu-personal-agent-channel.json'
    if path:
        old_channel = cfg.get('assistant_channel')
        try:
            cfg['assistant_channel'] = desk_models.read_channel(Path(path))
        except (OSError, ValueError):
            raise ValueError('未找到有效的公司模型目录，请管理员为本人配置网关文件并检查权限。') from None
        policy = cfg.get(personal.KEY)
        if old_channel != cfg['assistant_channel'] and isinstance(policy, dict) and policy.get('models'):
            # Explicit channel migration only. Keep pins still valid for this provider.
            pins = policy['models']
            route = desk_models.gateway(cfg)
            if not isinstance(pins, dict) or set(pins) - set(desk_models.ROLES):
                raise ValueError('个人模型选项异常，请核对原设置。')
            kept = {key: v for key, v in pins.items() if v in route.models
                    and policy.get('model_provider') == route.provider}
            if kept != pins:
                print('公司通道已变更，原通道不再可用的型号将使用新的公司默认型号，可在设置与连接重新选择。')
                policy['models'] = kept
                if not kept:
                    policy.pop('model_provider', None)
    if personal_install or path:
        from . import access
        root=access.private(cfg)
        if root and not cfg.get('target_open_id'):
            cfg['target_open_id']=json.loads(access.secure_read(root/'binding.json'))['owner']
        ready(cfg)
        cfg['company_required'] = True
        knowledge = cfg.get('knowledge') or {}
        if 'send_query_text' in knowledge and not consent(cfg, 'query', home):
            knowledge['send_query_text'] = False
        if 'mining' in knowledge:
            knowledge['mining']['include_group'] = False
            if not consent(cfg, 'mining', home):
                knowledge['mining']['enabled'] = False


def bootstrap(profile, new_key=False, app_id=None):
    """IT-only setup in the employee account. Never overwrite an existing profile or credential store."""
    import subprocess
    import sys
    if os.geteuid() == 0:
        raise ValueError('请在本人操作系统账号下运行。')
    cfg = dict(assistant_channel=desk_models.read_channel(Path(profile)))
    channel = desk_models.gateway(cfg)
    target = Path.home() / '.feishu-personal-agent-channel.json'
    if target.is_symlink() or (target.exists() and desk_models.read_channel(target) != cfg['assistant_channel']):
        raise ValueError('设备已有其他通道。请核对现有安装和换源授权。')
    if app_id and not re.fullmatch(r'cli_[A-Za-z0-9]{6,80}', app_id):
        raise ValueError('应用标识无效。')
    if new_key:
        if app_id or sys.stdin.isatty():
            raise ValueError('请单独通过受管标准输入提供个人网关凭据。')
        key = sys.stdin.buffer.read(4097).strip()
        if not re.fullmatch(rb'[A-Za-z0-9._~+/=-]{8,4096}', key):
            raise ValueError('个人网关凭据格式有误。')
        base = workbench.dsh_home()
        base.mkdir(mode=0o700, exist_ok=True)
        if base.is_symlink() or base.stat().st_uid != os.getuid() or base.stat().st_mode & 0o022:
            raise ValueError('请核对 DSH 目录归属与权限。')
        with os.fdopen(os.open(base / '.credentials.yaml', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),'wb') as f:
            f.write(credentials_text(channel,key.decode('ascii')).encode('ascii'))
    ready(cfg)
    if not target.exists():
        with os.fdopen(os.open(target,os.O_CREAT | os.O_EXCL | os.O_WRONLY,0o600),'w') as f:
            json.dump(cfg['assistant_channel'],f)
    if app_id:
        if sys.stdin.isatty() or (Path.home()/'.lark-cli').exists():
            raise ValueError('已有飞书配置或缺少受管输入。请由管理员核对已绑定应用。')
        proc = subprocess.run(['lark-cli','config','init','--brand','feishu','--app-id',app_id,
                               '--app-secret-stdin'],stdin=sys.stdin,stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,timeout=45)
        if proc.returncode:
            raise ValueError('飞书应用初始化未成功，请核对企业应用配置。')
    print('公司通道及凭据引用已核对，下一步由本人登录飞书并安装。')


if __name__ == '__main__':
    import argparse
    import subprocess
    parser = argparse.ArgumentParser(description='管理员在员工账号下预配置。凭据只从受管标准输入读取。')
    parser.add_argument('--profile',required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--new-key-stdin',action='store_true')
    mode.add_argument('--new-app-id')
    args = parser.parse_args()
    try:
        bootstrap(args.profile,args.new_key_stdin,args.new_app_id)
    except (OSError,subprocess.SubprocessError):
        parser.exit(2,'初始化未成功，请检查目录权限、已有凭据及飞书工具。不会覆盖原凭据。\n')
    except ValueError as err:
        parser.exit(2,str(err)+'\n')
