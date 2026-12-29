"""Short-lived user identity for centrally enrolled assistants. No local CLI fallback."""

import http.client
import json
import re
import time
from urllib.parse import urlencode
from . import access
from .identity.base import TransportError



def session(cfg):
    profile = access.identity(cfg)
    if not profile:
        raise ValueError('需要公司扫码登录。')
    channel = access.desk_models.gateway(cfg)
    result = access.request(channel.url.removesuffix('/v1'), '/account', bearer=profile['auth'], payload={})
    if (
        result.get('owner') != cfg['target_open_id']
        or not result.get('access')
        or result.get('until', 0) < time.time() + 10
    ):
        raise ValueError('飞书授权过期或账号与已绑定工作台不符。')
    return result


def call(cfg, method, path, params=None, data=None):
    if method not in ('GET', 'POST', 'DELETE') or not re.fullmatch(
        r'/open-apis/(?:im|docx|wiki)/[a-zA-Z0-9_/-]+', path
    ):
        raise ValueError('此功能尚未开通。')
    user = session(cfg)
    if not path.startswith('/open-apis/im/') and not user.get('documents'):
        raise ValueError('未开启文档访问。')
    connection = http.client.HTTPSConnection('open.feishu.cn', timeout=28)
    try:
        query = ('?' + urlencode(params, doseq=True)) if params else ''
        connection.request(
            method,
            path + query,
            json.dumps(data).encode() if data is not None else None,
            {'Authorization': 'Bearer ' + user['access'], 'Content-Type': 'application/json'},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise TransportError('飞书请求未完成，请核对服务和授权。', 'api', response.status)
        raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError('飞书返回超限。')
        obj = json.loads(raw)
        if not isinstance(obj, dict) or obj.get('code') != 0:
            code = obj.get('code') if isinstance(obj, dict) else None
            kind = 'rate_limit' if code in (230020, 99991400) else 'api'
            raise TransportError('飞书接口未通过，请核对本人权限。', kind, code)
        return obj.get('data') or {}
    finally:
        connection.close()


def run(cfg, args):
    def option(name):
        return args[args.index(name) + 1] if name in args else None

    try:
        if args == ['auth', 'status', '--json']:
            user = session(cfg)
            return dict(
                identities=dict(
                    user=dict(
                        available=True,
                        userName=user['user'],
                        openId=user['owner'],
                        scope=user['scope'],
                        tokenStatus='valid',
                        expiresAt=int(user['until']),
                    )
                )
            )
        if args[:2] == ['im', '+chat-list']:
            params = dict(page_size=100, sort_type='ByCreateTimeAsc', user_id_type='open_id')
            if option('--types'):
                params['types'] = option('--types')
            if option('--page-token'):
                params['page_token'] = option('--page-token')
            data = call(cfg, 'GET', '/open-apis/im/v1/chats', params)
            return dict(
                data=dict(
                    chats=data.get('items', data.get('chats')),
                    has_more=data.get('has_more'),
                    page_token=data.get('page_token'),
                )
            )
        if args[0] == 'api' and option('--as') == 'user':
            return dict(
                data=call(
                    cfg,
                    args[1],
                    args[2],
                    json.loads(option('--params') or 'null'),
                    json.loads(option('--data') or 'null'),
                )
            )
    except (KeyError, TypeError, ValueError, OSError, http.client.HTTPException):
        raise TransportError(
            '公司登录或飞书连接不可用，请核对网络并重新扫码。', 'authorization', retryable=False
        ) from None
    raise TransportError('扫码版暂不支持此附件操作，已停止。', 'authorization', retryable=False)


def document(cfg, url):
    from urllib.parse import urlsplit
    from .knowledge_extract import ExtractError

    parsed = urlsplit(url)
    match = re.fullmatch(r'/(docx|wiki)/([a-zA-Z0-9]+)/?', parsed.path)
    if not (parsed.scheme == 'https' and (parsed.hostname or '').endswith('.feishu.cn') and match):
        raise ExtractError('请选择本人有权限的飞书新版文档。')
    kind, key = match.groups()
    try:
        if kind == 'wiki':
            node = call(cfg, 'GET', '/open-apis/wiki/v2/spaces/get_node', dict(token=key))['node']
            if node.get('obj_type') != 'docx':
                raise ValueError
            key = node['obj_token']
        return call(cfg, 'GET', '/open-apis/docx/v1/documents/' + key + '/raw_content')['content']
    except (OSError, KeyError, TypeError, ValueError, TransportError, http.client.HTTPException):
        raise ExtractError('请核对本人对飞书文档的权限及应用文档读取范围。') from None
