"""Per-install connection profiles. Never expose an existing secret through an API."""

import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import stat
from urllib.parse import urlsplit

from . import company, desk_models, personal

PROFILE = re.compile(r'fpa-[0-9a-f]{20}')
KEY = re.compile(r'[A-Za-z0-9._~+/=-]{8,4096}')
MODEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._/-]{1,94}')


def private_dir(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('连接目录必须由本人独占，不能是链接。')
    return path


def store():
    return Path.home() / '.feishu-assistant-access'


def secure_read(path, limit=65536):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as fp:
        info = os.fstat(fp.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or info.st_size > limit
        ):
            raise ValueError('个人连接文件权限异常。')
        return fp.read(limit + 1).decode('utf-8')


def put(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as fp:
        fp.write(data if isinstance(data, str) else json.dumps(data))
        fp.flush()
        os.fsync(fp.fileno())


def directory(channel):
    if not isinstance(channel, desk_models.Channel) or not PROFILE.fullmatch(channel.provider):
        return None
    try:
        root = private_dir(private_dir(store()) / channel.provider)
        trusted = desk_models.gateway({'assistant_channel': json.loads(secure_read(root / 'channel.json'))})
        if trusted._replace(model=channel.model) == channel and channel.model in trusted.models:
            return root
    except (OSError, ValueError, TypeError):
        pass
    raise ValueError('个人连接已失效或通道发生变化，请重新连接。')


def private(cfg):
    return directory(desk_models.gateway(cfg))


def ca_path(channel):
    folder = directory(channel)
    if not folder:
        return None
    meta = json.loads(secure_read(folder / 'binding.json'))
    if not meta.get('ca'):
        return ''
    path = folder / 'company.pem'
    if digest_ca(secure_read(path)) != meta['ca']:
        raise ValueError('证书指纹已变化，请重新确认。')
    return str(path)


def env(channel):
    root = directory(channel)
    if not root:
        return {}
    return {'DSH_HOME': str(private_dir(root / 'model')), 'NODE_EXTRA_CA_CERTS': ca_path(channel) or ''}


def login_dir():
    return Path.home() / '.feishu-assistant-identities'


def discard(record):
    provider = record['provider']
    if not PROFILE.fullmatch(provider):
        raise ValueError('连接标识不正确。')
    shutil.rmtree(store() / provider, ignore_errors=True)
    (login_dir() / provider).unlink(missing_ok=True)


def identity(cfg):
    channel = desk_models.gateway(cfg)
    root = directory(channel)
    if not root:
        return None
    data = json.loads(secure_read(root / 'binding.json'))
    if data.get('owner') != cfg.get('target_open_id'):
        raise ValueError('此连接不属于当前飞书账号。')
    if data.get('mode') == 'office':
        data['auth'] = secure_read(private_dir(login_dir()) / channel.provider)
        return data
    return None


def digest_ca(pem):
    try:
        if not re.fullmatch(
            r'-----BEGIN CERTIFICATE-----\s+[a-zA-Z0-9+/=\r\n]+\s+-----END CERTIFICATE-----', pem.strip()
        ):
            raise ValueError
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.strip())).hexdigest()
    except (ValueError, UnicodeError):
        raise ValueError('请提供一份 PEM 格式的公司根证书，不要提供私钥。') from None


def check_ca(pem, fingerprint):
    if not pem and not fingerprint:
        return ''
    value = digest_ca(pem)
    if value != re.sub(r'[:\s]', '', fingerprint).lower():
        raise ValueError('证书指纹与管理员给出的 SHA-256 不符。')
    return value


def endpoint(raw):
    value = raw.strip().rstrip('/')
    try:
        url = urlsplit(value)
        if (
            not re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?(?:/[a-zA-Z0-9_-]+)*', value)
            or url.port == 0
            or not url.hostname
            or url.hostname.lower().rstrip('.') in ('localhost', 'api.deepseek.com', 'api.openai.com')
            or url.hostname.lower().rstrip('.').endswith(('.localhost', '.localdomain'))
            or url.hostname.startswith('127.')
        ):
            raise ValueError
        hostname = url.hostname.rstrip('.')
        try:
            address = ipaddress.ip_address(socket.inet_aton(hostname))
        except OSError:
            if not all(
                re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
                for label in hostname.split('.')
            ):
                raise ValueError
        else:
            if (
                str(address) != hostname
                or address.is_unspecified
                or address.is_loopback
                or address.is_link_local
                or address.is_multicast
                or address.is_reserved
            ):
                raise ValueError
        return value
    except ValueError:
        raise ValueError('请填写公司提供的完整 HTTPS 地址，不含密码、参数、片段或模型接口名。') from None


def office_origin(raw):
    origin = endpoint(raw)
    if urlsplit(origin).path:
        raise ValueError('公司登录入口只能是 HTTPS 域名和端口。')
    return origin


def failure(error):
    if isinstance(error, ssl.SSLError):
        return '证书校验失败。请核对公司根证书、地址和电脑时间，不能跳过证书验证。'
    if isinstance(error, socket.gaierror):
        return '无法解析公司服务地址。请检查公司 DNS，在家请确认已连接公司的 Tailscale。'
    return '无法连接公司服务。请检查地址和公司网络，在家请确认 Tailscale 已连接并有访问权限。'


def reject(status):
    if status == 503:
        return '公司服务尚未就绪，请管理员检查接入代理配置与服务状态。'
    if status in (401, 403):
        return '认证失败。请核对本人的凭据、设备有效期和授权范围。'
    if status == 402:
        return '可用额度不足，请核对个人钱包和令牌上限，或向管理员申请调整。'
    if status == 429:
        return '请求受限，请稍后再试。若持续出现，请管理员核对调用频率与用量限制。'
    if status == 404:
        return '此入口未提供所需接口（HTTP 404），请管理员核对网关版本和路径。'
    if 300 <= status < 400:
        return '公司接口发生 HTTP %d 跳转，已停止。请核对原始地址。' % status
    return '公司服务返回 HTTP %d，请核对接口或联系管理员。' % status


def request(base, path, *, payload=None, bearer='', ca='', timeout=15):
    url = urlsplit(endpoint(base))
    context = ssl.create_default_context()
    conn = None
    try:
        if ca:
            context.load_verify_locations(cadata=ca)
        conn = http.client.HTTPSConnection(url.hostname, url.port, context=context, timeout=timeout)
        headers = {'Content-Type': 'application/json'}
        if bearer:
            headers['Authorization'] = 'Bearer ' + bearer
        body = None if payload is None else json.dumps(payload).encode()
        conn.request('GET' if body is None else 'POST', url.path + path, body, headers)
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError(reject(res.status))
        raw = res.read(company.MAX_RESPONSE + 1)
        if len(raw) <= company.MAX_RESPONSE:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                pass
        raise ValueError('服务返回的数据格式异常，请核对地址。')
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError(failure(exc)) from None
    finally:
        if conn:
            conn.close()


def catalog(url, key, pem, approved=None):
    if not KEY.fullmatch(key):
        raise ValueError('请重新填写本人 API Key。')
    doc = request(url, '/models', bearer=key, ca=pem)
    rows = doc.get('data')
    if not isinstance(rows, list):
        raise ValueError('此地址未返回模型目录，请核对 Base URL。')
    models = list(
        dict.fromkeys(
            r['id']
            for r in rows
            if isinstance(r, dict)
            and isinstance(r.get('id'), str)
            and MODEL.fullmatch(r['id'])
            and r['id'] != 'auto'
            and (approved is None or r['id'] in approved)
        )
    )[:32]
    if not models:
        raise ValueError('没有可用的批准模型，请核对个人配额与管理员授权。')
    return models


def create(owner, url, key, models, default, *, pem='', fingerprint='', office=None, approved=None):
    ca = check_ca(pem, fingerprint)
    if not KEY.fullmatch(key) or not re.fullmatch(r'ou_[A-Za-z0-9_-]+', owner):
        raise ValueError('请核对本人账号和凭据。')
    provider = 'fpa-' + secrets.token_hex(10)
    record = dict(
        provider=provider,
        url=endpoint(url),
        default=default,
        models=models,
        reference=provider.upper().replace('-', '_') + '_API_KEY',
    )
    ch = desk_models.gateway(dict(assistant_channel=record))
    root = private_dir(store(), True) / provider
    root.mkdir(mode=0o700)
    try:
        model = private_dir(root / 'model', True)
        put(model / '.credentials.yaml', company.credentials_text(ch, key))
        put(root / 'channel.json', record)
        if office:
            put(private_dir(login_dir(), True) / provider, office['auth'])
        put(
            root / 'binding.json',
            dict(
                owner=owner,
                mode='office' if office else 'personal',
                approved=list(approved if approved is not None else models),
                ca=ca,
                app=office['app'] if office else '',
            ),
        )
        if ca:
            put(root / 'company.pem', pem)
        return record
    except BaseException:
        discard(record)
        raise


def retire(old, new):
    # Only this assistant's generated connection can be retired. Never delete a shared DSH store.
    from . import cli

    if not PROFILE.fullmatch(old['provider']) or old['provider'] == new['provider']:
        return
    root = private_dir(private_dir(store()) / old['provider'])
    (private_dir(root / 'model') / '.credentials.yaml').unlink(missing_ok=True)
    # The running direct Feishu transport still checks non-secret identity metadata until restart.
    if json.loads(secure_read(root / 'binding.json'))['mode'] == 'office':
        (private_dir(login_dir()) / old['provider']).unlink(missing_ok=True)
    path = Path.home() / '.feishu-personal-agent-channel.json'
    if path.exists() and desk_models.read_channel(path).get('provider') == old['provider']:
        cli._atomic_json(path, new)


def models(service, req):
    """Never replay an installed key to a URL supplied by a page."""
    from . import cli, desk_flow

    start = desk_flow.identity(service)
    cfg = personal.current(service)
    channel = desk_models.gateway(cfg)
    version = personal._version(cfg)
    office = identity(cfg)
    if req.get('op') == 'info':
        from . import assistant_login

        app = office['app'] if office else ''
        if not office:
            ref, owner = assistant_login.local_status(
                cfg.get('lark_binary') or assistant_login.host.default_lark_binary()
            )
            if owner == start[0]:
                app = ref
        return dict(
            url=channel.url if channel else '',
            default=channel.model if channel else '',
            models=list(channel.models) if channel else [],
            version=version,
            office=bool(office),
            app=app,
            ca=bool(ca_path(channel) if directory(channel) else company._tls_options()),
            configured=bool(channel),
        )
    if (
        not channel
        or office
        or req.get('confirm') != personal.ACK
        or req.get('version') != version
        or req.get('op') not in ('test', 'save')
        or service.held()
        or service.stop.is_set()
    ):
        raise ValueError('连接由公司管理、已暂停或发生变化，请重开设置。')
    url = endpoint(req.get('url', ''))
    if urlsplit(url).netloc.lower() != urlsplit(channel.url).netloc.lower():
        raise ValueError('仅可更改当前公司主机内的接口路径。换主机需由管理员更新公司通道。')
    key = req.get('key', '').strip()
    pem = req.get('pem', '')
    if pem:
        if directory(channel):
            old = json.loads(secure_read(directory(channel) / 'binding.json')).get('ca', '')
        else:
            current = company.workbench.extra_env().get('NODE_EXTRA_CA_CERTS')
            if current:
                company._tls_options(channel)
            old = digest_ca(Path(current).read_text()) if current else ''
        pin = check_ca(pem, req.get('pin', ''))
        if old and pin != old:
            raise ValueError('已绑定的公司证书更换需要管理员重新配置。')
    else:
        existing = ca_path(channel)
        if existing is None:
            existing = company.workbench.extra_env().get('NODE_EXTRA_CA_CERTS')
        if existing:
            company._tls_options(channel)
            pem = Path(existing).read_text()
        pin = digest_ca(pem) if pem else ''
    folder = directory(channel)
    approved = json.loads(secure_read(folder / 'binding.json'))['approved'] if folder else channel.models
    available = catalog(url, key, pem, approved)
    if personal.current(service) != cfg or desk_flow.identity(service) != start:
        raise ValueError('身份或设置已变化，请重新核对。')
    proof = personal._version([version, url, pin, available, req.get('default'), key])
    if req['op'] == 'test':
        return dict(models=available, proof=proof)
    if (
        req.get('proof') != proof
        or req.get('default') not in available
        or any(x != 'auto' and x not in available for x in desk_models.preferences(cfg).values())
    ):
        raise ValueError('请先重新检测连接，并确认选用的型号可用。')
    try:
        with cli._cli_lock(service.home):
            if (
                service.held()
                or service.stop.is_set()
                or desk_flow.identity(service) != start
                or personal.current(service) != cfg
            ):
                raise ValueError('账号或授权已变化，请重新核对。')
            old_record = cfg['assistant_channel']
            new = create(
                start[0], url, key, available, req['default'], pem=pem, fingerprint=pin, approved=approved
            )
            try:
                cfg['assistant_channel'] = new
                if personal.KEY not in cfg:
                    cfg[personal.KEY] = dict(
                        personal.first_run(start[0]), **{k: personal.allowed(cfg, k) for k in personal.GRANTS}
                    )
                policy = cfg[personal.KEY]
                if policy.get('models'):
                    policy['model_provider'] = new['provider']
                else:
                    policy.pop('model_provider', None)
                for flag in company.FLAGS:
                    policy[flag] = False
                policy.pop('bindings', None)
                knowledge = cfg.get('knowledge') or {}
                if 'send_query_text' in knowledge:
                    knowledge['send_query_text'] = False
                if knowledge.get('mining'):
                    knowledge['mining'].update(enabled=False, include_group=False)
                company.ready(cfg)
                cli._atomic_json(Path(service.home) / 'config.json', cfg)
            except BaseException:
                discard(new)
                raise
            if PROFILE.fullmatch(old_record['provider']):
                retire(old_record, new)
    except SystemExit:
        raise ValueError('正在升级或配置，请稍后再试。') from None
    return dict(saved=True)
