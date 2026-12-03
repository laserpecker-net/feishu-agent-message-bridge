#!/usr/bin/env python3
"""在 KS 云主机上签发/吊销「入网登记令牌」（给同事机自动上报用）。

用法（**在 KS 云主机上**，root）：

    python3 tools/ks-enroll-admin.py issue --label dev-machine --name <姓名>研发机
    python3 tools/ks-enroll-admin.py list
    python3 tools/ks-enroll-admin.py revoke --label dev-machine

令牌只打印一次（明文），存盘只存 sha256 + 标签 + 到期时间；**不进日志、不进 git**。
同事机在安装时把它交给登记服务（`ks-enroll.service`），服务再自动做两件事：
① 把它的 tailnet 源 IP 加进 nftables 来源白名单；② 把 `(open_id, label)` 加进 KS 白名单。
"""
import argparse
import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path

DEFAULT_STORE = Path('/etc/ks-enroll/tokens.jsonl')
TOKEN_PREFIX = 'ksenroll-'
DEFAULT_TTL = 3600


def _hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _read(store):
    rows = []
    try:
        text = store.read_text(encoding='utf-8')
    except OSError:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _lock(store):
    """令牌库写锁：issue/revoke 与服务的 consume 并发时，没有锁会丢令牌/复活已用令牌。"""
    import fcntl
    path = store.with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, 'a+')
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _append(store, row):
    store.parent.mkdir(parents=True, exist_ok=True)
    with store.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + '\n')
    os.chmod(store, 0o600)


NAME = __import__('re').compile(r'^[^#\r\n\x00-\x1f\x7f]{0,40}$')


def issue(label, name, store=DEFAULT_STORE, ttl=DEFAULT_TTL, now=None, open_id=None):
    """签发单次令牌（打印一次）。name 会写进 KS 白名单 → 必须整行安全。

    ``open_id``（强烈建议给）：把令牌绑定到"这个人"，登记服务会拒绝用同一令牌登记别的身份
    （否则拿到令牌的人可以冒用老板的 open_id 写教材/读全量，2026-12-01 圆桌 P0）。
    """
    now = time.time() if now is None else now
    if open_id is not None:
        if not __import__('re').match(r'^ou_[A-Za-z0-9]{8,64}$', str(open_id)):
            raise RuntimeError('--open-id 形状不对（应 ou_ 开头、8..64 位字母数字）')
    if not NAME.match(str(name or '')):
        raise RuntimeError('姓名列不许换行/#/控制字符（它会被写进 KS 白名单文件）')
    if not __import__('re').match(r'^[A-Za-z0-9._-]{1,32}$', str(label or '')):
        raise RuntimeError('label 必须是 1..32 位 [A-Za-z0-9._-]')
    token = TOKEN_PREFIX + secrets.token_hex(24)
    row = {'label': label, 'name': name, 'open_id': open_id, 'token_sha256': _hash(token),
           'issued_at': int(now), 'expires_at': int(now + ttl),
           'consumed_at': None, 'revoked_at': None}
    lock = _lock(store)
    try:
        _append(store, row)
    finally:
        lock.close()
    return token, row


def active_token(token, store=DEFAULT_STORE, now=None):
    """令牌是否可用：存在、未过期、未使用、未吊销。返回命中的记录或 ``None``。"""
    now = time.time() if now is None else now
    digest = _hash(token)
    latest = None
    for row in _read(store):
        if row.get('token_sha256') != digest:
            continue
        latest = row
    if not latest:
        return None
    if latest.get('revoked_at') or latest.get('consumed_at'):
        return None
    if int(latest.get('expires_at') or 0) <= int(now):
        return None
    return latest


def consume(token, store=DEFAULT_STORE, now=None):
    """把令牌标记为已使用（单次）：重写整份文件，保留历史行。"""
    now = time.time() if now is None else now
    digest = _hash(token)
    rows = _read(store)
    changed = False
    for row in rows:
        if row.get('token_sha256') == digest and not row.get('consumed_at'):
            row['consumed_at'] = int(now)
            changed = True
    if changed:
        tmp = store.with_suffix('.tmp')
        tmp.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows),
                       encoding='utf-8')
        os.chmod(tmp, 0o600)
        tmp.replace(store)
    return changed


def revoke(label, store=DEFAULT_STORE, now=None):
    now = time.time() if now is None else now
    lock = _lock(store)
    try:
        return _revoke_locked(label, store, now)
    finally:
        lock.close()


def _revoke_locked(label, store, now):
    rows = _read(store)
    hit = 0
    for row in rows:
        if row.get('label') == label and not row.get('consumed_at') and not row.get('revoked_at'):
            row['revoked_at'] = int(now)
            hit += 1
    if hit:
        tmp = store.with_suffix('.tmp')
        tmp.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows),
                       encoding='utf-8')
        os.chmod(tmp, 0o600)
        tmp.replace(store)
    return hit


def main(argv=None):
    parser = argparse.ArgumentParser(description='KS 入网登记令牌：签发 / 列出 / 吊销（只动令牌库，不碰白名单）')
    parser.add_argument('--store', default=str(DEFAULT_STORE))
    actions = parser.add_subparsers(dest='action', required=True)
    issuing = actions.add_parser('issue', help='给一台机器签一个单次令牌（打印一次）')
    issuing.add_argument('--label', required=True, help='与那台机 --tailnet-label 一致')
    issuing.add_argument('--name', required=True, help='白名单里的姓名列')
    issuing.add_argument('--ttl', type=int, default=DEFAULT_TTL, help='有效期秒数（默认 1h）')
    issuing.add_argument('--open-id', default=None, metavar='ou_...',
                         help='把令牌绑定到这个人（强烈建议）：登记别的 open_id 会被拒')
    actions.add_parser('list', help='列出令牌（打码）')
    revoking = actions.add_parser('revoke', help='按 label 吊销未使用的令牌')
    revoking.add_argument('--label', required=True)
    args = parser.parse_args(argv)
    store = Path(args.store)
    if args.action == 'issue':
        token, row = issue(args.label, args.name, store=store, ttl=args.ttl,
                           open_id=args.open_id)
        print(json.dumps({'token': token, 'label': args.label, 'expires_at': row['expires_at'],
                          'next': '把这个 token 交给那台机：install.py --enroll-token-file <文件>'},
                         ensure_ascii=False, indent=2))
        return 0
    if args.action == 'revoke':
        print('revoked: %d' % revoke(args.label, store=store))
        return 0
    now = time.time()
    rows = []
    for row in _read(store):
        item = dict(row)
        item.pop('token_sha256', None)
        item['state'] = ('revoked' if row.get('revoked_at') else
                         'used' if row.get('consumed_at') else
                         'expired' if int(row.get('expires_at') or 0) <= now else 'active')
        rows.append(item)
    print(json.dumps({'count': len(rows), 'tokens': rows}, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
