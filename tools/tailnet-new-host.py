#!/usr/bin/env python3
"""给"下一台机器"发一把**带 tag 的 Tailscale 预授权 key**（外加打印登记令牌的命令）。

为什么需要它：ACL 收紧之后，KS 的 8477/8478 只对 **tag:feishu-kb-client** 与 **管理员** 开放。
同事的机器通常在**另一个 Tailscale 账号**下（不是本 tailnet 的 admin），所以必须用带 tag 的
预授权 key 入网，否则它连不上 KS。

两条纪律（与 `tools/tailnet-acl.py` 一致）：

1. **默认 dry-run**：只打印"将要创建什么 + 之后要跑哪两条命令"，不调 API；
2. token 只从 `--token-file`（0600）或 `TAILSCALE_API_TOKEN` 读；新 key 只写进 0600 文件
   （`--out`），**不打印明文**（避免进聊天/日志）。

用法::

    # 1) 生成（dry-run，先看清楚）
    python3 tools/tailnet-new-host.py --label colleague-01 --name 张三 \
        --token-file ~/Documents/dsh-ops/tailscale-api-token --out ~/colleague-01.authkey

    # 2) 真的建（会把 key 写进 --out，0600）
    python3 tools/tailnet-new-host.py ... --apply

    # 3) 到 KS 主机上签发登记令牌（绑定那个人的 open_id）
    python3 /opt/ks-enroll/ks-enroll-admin.py issue --label colleague-01 \
        --name 张三 --open-id ou_xxx --ttl 900
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

API_BASE = 'https://api.tailscale.com/api/v2'
DEFAULT_TAG = 'tag:feishu-kb-client'


def normalize_tag(tag):
    tag = str(tag or DEFAULT_TAG).strip()
    if not tag.startswith('tag:'):
        tag = 'tag:' + tag
    return tag


def create_key_body(tag, ttl_seconds, description):
    """预授权 key：单次、非临时、带 tag（入网后就是 tag 设备，不受"人"的身份影响）。"""
    return {
        'capabilities': {'devices': {'create': {
            'reusable': False,
            'ephemeral': False,
            'preauthorized': True,
            'tags': [tag],
        }}},
        'expirySeconds': max(300, int(ttl_seconds)),
        'description': description[:200],
    }


def create_auth_key(token, tag, ttl_seconds, description, tailnet='-'):
    url = '%s/tailnet/%s/keys' % (API_BASE, tailnet)
    raw = json.dumps(create_key_body(tag, ttl_seconds, description)).encode('utf-8')
    request = urllib.request.Request(url, data=raw, method='POST',
                                     headers={'Authorization': 'Bearer ' + token,
                                              'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b'{}')


def write_key_file(path, key):
    path = os.path.expanduser(path)
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(key.strip() + '\n')
    os.chmod(path, 0o600)
    return path


def follow_up_commands(label, name, out_path):
    """装完之后管理员还要做的两件事（在**另一台**机器上跑），原样打印。"""
    return [
        '# 1) 到 KS 云主机上签发登记令牌（绑定那台机主人的 open_id，单次、TTL 15 分钟）',
        'python3 /opt/ks-enroll/ks-enroll-admin.py issue --label %s --name %s --open-id <对方 open_id> --ttl 900'
        % (label, name),
        '',
        '# 2) 把那台机 join 到 tailnet 之后，刷新 ACL 的设备枚举（否则别的机器连不到它）',
        'python3 tools/tailnet-acl.py --ks-host <ks-magicdns> --token-file <0600 token> '
        '--enumerate-devices --apply',
        '',
        '# 3) 把那台机上要跑的安装命令（一条）给对方',
        'sudo -v && python3 install.py --tailnet-join --tailnet-authkey-file %s \\' % out_path,
        '  --tailnet-ks-host <ks-magicdns> --tailnet-label %s \\' % label,
        '  --enroll --enroll-token-file <token 文件> --identity-mode bot \\',
        '  --bot-app-id <app> --bot-app-secret-file <secret 文件> --owner-open-id <owner open_id>',
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='给下一台机器发带 tag 的 Tailscale 预授权 key（默认 dry-run，不打印明文 key）')
    parser.add_argument('--label', required=True, help='那台机在 KS 白名单里的 label')
    parser.add_argument('--name', default='', help='白名单姓名列（中文姓名/称呼）')
    parser.add_argument('--tag', default=DEFAULT_TAG, help='设备 tag（默认 tag:feishu-kb-client）')
    parser.add_argument('--ttl', type=int, default=3600, help='key 有效期秒数（默认 1 小时）')
    parser.add_argument('--out', default=None, help='把 key 写进这个 0600 文件（- 表示不写）')
    parser.add_argument('--description', default=None, help='管理台里显示的备注')
    parser.add_argument('--tailnet', default='-')
    parser.add_argument('--token-file', default=None, help='API token 文件（0600）')
    parser.add_argument('--apply', action='store_true', help='真的创建（默认只打印计划）')
    args = parser.parse_args(argv)

    from importlib.machinery import SourceFileLoader
    import importlib.util
    acl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tailnet-acl.py')
    spec = importlib.util.spec_from_loader('tailnet_acl_for_new_host',
                                           SourceFileLoader('tailnet_acl_for_new_host', acl_path))
    acl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(acl)

    tag = normalize_tag(args.tag)
    out_path = os.path.expanduser(args.out) if args.out else os.path.expanduser(
        '~/%s.authkey' % args.label)
    description = args.description or ('feishu-bridge host %s' % args.label)
    body = create_key_body(tag, args.ttl, description)
    plan = {'label': args.label, 'name': args.name, 'tag': tag,
            'ttl_seconds': max(300, int(args.ttl)), 'out': out_path,
            'key_body': body, 'follow_up': follow_up_commands(args.label, args.name, out_path)}
    if not args.apply:
        plan['dry_run'] = True
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        print('\n（dry-run：加 --apply 才会真的创建；key 只写进 %s，不打印明文）' % out_path,
              file=sys.stderr)
        return 0
    try:
        token, origin = acl.resolve_token(args.token_file)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2
    if not token:
        print('--apply 需要 API token（--token-file 或 TAILSCALE_API_TOKEN）', file=sys.stderr)
        return 2
    try:
        response = create_auth_key(token, tag, args.ttl, description, args.tailnet)
    except urllib.error.HTTPError as error:
        print('创建失败：HTTP %s %s' % (error.code, error.read()[:400]), file=sys.stderr)
        return 2
    key = response.get('key')
    if not isinstance(key, str) or not key.startswith('tskey-'):
        print('返回里没有可用 key：%s' % str(response)[:300], file=sys.stderr)
        return 2
    written = write_key_file(out_path, key) if args.out != '-' else None
    result = {'ok': True, 'created': True, 'label': args.label, 'tag': tag,
              'expires_at': response.get('expires'),
              'key_file': written, 'follow_up': plan['follow_up']}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if written:
        print('\nkey 已写入 %s（0600）；用完后可在管理台 Settings → Keys 里 Revoke。' % written,
              file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
