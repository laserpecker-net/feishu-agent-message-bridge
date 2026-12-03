"""同事机安装时**自己上报**（不再需要管理员登录到同事机上操作）。

链路：管理员在 KS 主机签一个单次令牌 → 同事机 `install.py --enroll` 入网 tailnet 后，
把 ``{open_id, label, name}`` POST 给 KS 的登记服务（只监听 tailnet 地址）→ 服务端原子地
把「tailnet 源 IP」与「KS (open_id,label)」两条白名单一起加上并 reload。

边界：
* 令牌只从 0600 文件或环境变量读，**不进 argv、不进日志、不进 config**；
* 客户端不重试 401/403（那是配置/权限问题，重试只会多等）；5xx 才重试一次；
* 失败**不静默**：返回给安装器，由安装器决定 warn/fail（见 install.py --enroll）。
"""
import http.client
import json
import os
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

TIMEOUT = 12
RETRY_DELAYS = (1.0,)


def token_from_file(path):
    """读令牌文件；权限必须 0600（沿用 tailnet authkey 的同一条纪律）。"""
    path = Path(path).expanduser()
    if not path.exists():
        raise RuntimeError('找不到登记令牌文件：%s' % path)
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise RuntimeError('登记令牌文件权限 %o 太宽：请先 chmod 600 %s' % (mode, path))
    token = path.read_text(encoding='utf-8').strip()
    if not token:
        raise RuntimeError('登记令牌文件是空的：%s' % path)
    return token


def resolve_token(token=None, token_file=None):
    if token:
        return token.strip()
    if token_file:
        return token_from_file(token_file)
    env = os.environ.get('KS_ENROLL_TOKEN', '').strip()
    if env:
        return env
    raise RuntimeError('需要登记令牌：--enroll-token-file（0600）或环境变量 KS_ENROLL_TOKEN；'
                       '令牌由管理员在 KS 主机用 tools/ks-enroll-admin.py issue 生成')


def _post(url, payload, timeout=TIMEOUT):
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise RuntimeError('登记地址必须是 http(s)：%r' % (url,))
    if parsed.scheme == 'https':
        connection = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443,
                                                 timeout=timeout)
    else:
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port or 80,
                                                timeout=timeout)
    path = parsed.path or '/'
    raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    try:
        connection.request('POST', path, body=raw,
                           headers={'Content-Type': 'application/json; charset=utf-8',
                                    'Accept': 'application/json'})
        response = connection.getresponse()
        body = response.read()
        status = response.status
    except (OSError, socket.timeout) as error:
        raise RuntimeError('连不上登记服务（%s）：%s' % (url, type(error).__name__)) from None
    finally:
        connection.close()
    try:
        data = json.loads(body or b'{}')
    except ValueError:
        data = {'raw': body[:200].decode('utf-8', 'replace')}
    return status, data


def enroll(*, base_url, token, open_id, label, name='', timeout=TIMEOUT,
           retry_delays=RETRY_DELAYS):
    """上报一台机器；成功返回服务端回执，失败抛 ``RuntimeError``（带可行动文案）。"""
    if not base_url:
        raise RuntimeError('缺登记地址：--enroll-url http://<ks-host>:8478')
    url = base_url.rstrip('/') + '/v1/enroll'
    payload = {'token': token, 'open_id': open_id, 'label': label, 'name': name}
    attempts = 1 + len(retry_delays or ())
    last = None
    for attempt in range(attempts):
        status, data = _post(url, payload, timeout=timeout)
        if status == 200 and isinstance(data, dict) and data.get('ok'):
            return data
        if status in (400, 401, 403, 409):
            code = (data or {}).get('code')
            message = (data or {}).get('message')
            hint = {
                'expired': '令牌过期了：让管理员重新 issue 一个（TTL 默认 1 小时）',
                'already_used': '令牌已被用过（单次令牌）：重新 issue 一个',
                'revoked': '令牌已被吊销：重新 issue 一个',
                'label_mismatch': '令牌是发给另一台机器的：确认 --tailnet-label 与签发时一致',
                'not_tailnet': '来源不在 tailnet 段：先确认 tailnet 已入网（feishu-bridge tailnet status）',
                'unknown_token': '令牌不认识：核对是否来自这台 KS 主机的令牌库',
            }.get(code, '')
            raise RuntimeError('登记被拒绝（%s %s）%s%s'
                               % (status, code or '', message or '',
                                  ('；' + hint) if hint else ''))
        last = (status, data)
        if attempt + 1 < attempts and retry_delays:
            time.sleep(retry_delays[attempt])
    raise RuntimeError('登记失败（服务端返回 %s：%s）' % (last[0] if last else '?',
                                                   str(last[1])[:200] if last else ''))


def health(base_url, timeout=TIMEOUT):
    """登记服务健康检查（给 doctor / 排障用）：返回 ``{ok, status}``。"""
    url = base_url.rstrip('/') + '/healthz'
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise RuntimeError('登记地址必须是 http(s)：%r' % (url,))
    connection = (http.client.HTTPSConnection if parsed.scheme == 'https'
                  else http.client.HTTPConnection)(parsed.hostname, parsed.port or
                                                   (443 if parsed.scheme == 'https' else 80),
                                                   timeout=timeout)
    try:
        connection.request('GET', parsed.path or '/healthz')
        response = connection.getresponse()
        body = response.read()
        return {'ok': response.status == 200, 'status': response.status,
                'body': body[:200].decode('utf-8', 'replace')}
    finally:
        connection.close()
