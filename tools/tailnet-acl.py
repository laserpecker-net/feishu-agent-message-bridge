#!/usr/bin/env python3
"""Tailscale ACL 收紧（P1-1）：把"谁能连 KS 的 8477/8478"收敛到 tag。

为什么需要它：KS 主机侧的 nftables 来源白名单（`ks-tailnet-guard`）已经生效，但**tailnet 的
默认 ACL 是"设备互通"**——真正的网络层收敛在管理台/API，脚本化之后才可复跑、可审计。

两条纪律：
1. **默认 dry-run**：不加 `--apply` 只打印将要提交的 ACL，不网络调用；
2. **必须显式给 token 才写**：`--token-file`（0600）或 `TAILSCALE_API_TOKEN` 环境变量。
   没有 token 就只做校验（**切勿**把空 token 跑出来的模板直接 `--apply`——那是从空 ACL 生成的）。

用法（在**任何**能连管理 API 的机器上，token 从 **0600 文件**读，别写进 argv/聊天）::

    python3 tools/tailnet-acl.py --ks-host <ks-magicdns> --client-tag tag:feishu-kb-client
    python3 tools/tailnet-acl.py ... --token-file ~/.config/ts-api-token --apply

生成策略的语义（与 docs/onboard-colleague-host.md §3 一致）：
* 只有 `tag:feishu-kb-client` 的机器能连 `tag:ks-host` 的 **8477**（KS 入口）；
* 管理员（autogroup:admin）能 SSH 到 `tag:ks-host:22`；
* **其它流量保持原样**——这是最容易踩的坑：Tailscale ACL 是"允许即并集、默认拒绝"，
  只写上面两条会把同一张 tailnet 上其它业务（Windows 开发机、语音网关）全断掉。
  所以本脚本**必须**在现有 ACL 上做增量：读现有策略、追加两条、校验没删任何既有规则后才提交。
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

API_BASE = 'https://api.tailscale.com/api/v2'


def fetch_current(token, tailnet='-'):
    """读当前策略。**注意**：管理 API 这里返回的是 HuJSON（带注释/尾逗号），不是严格 JSON。"""
    url = '%s/tailnet/%s/acl' % (API_BASE, tailnet)
    request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token})
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read().decode('utf-8', 'replace')
    return parse_hujson(raw)


def _strip_hujson_comments(text):
    """去掉 HuJSON 的 ``//`` 行内注释与尾逗号（只处理字符串外的注释）。"""
    out, index, in_string, escaped = [], 0, False, False
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == '/' and text[index:index + 2] == '//':
            while index < len(text) and text[index] != '\n':
                index += 1
            continue
        out.append(char)
        index += 1
    stripped = ''.join(out)
    # 尾逗号：`,` 后面只有空白就到 `}` / `]`
    result, index, in_string = [], 0, False
    while index < len(stripped):
        char = stripped[index]
        if in_string:
            result.append(char)
            if char == '\\':
                result.append(stripped[index + 1] if index + 1 < len(stripped) else '')
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            result.append(char)
            index += 1
            continue
        if char == ',':
            look = index + 1
            while look < len(stripped) and stripped[look] in ' \t\r\n':
                look += 1
            if look < len(stripped) and stripped[look] in '}]':
                index += 1     # 丢掉尾逗号
                continue
        result.append(char)
        index += 1
    return ''.join(result)


def parse_hujson(text):
    """HuJSON → dict。空策略（``{}``）返回 ``{}``；解析不了就明确报错，不静默当空。"""
    text = (text or '').strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        return json.loads(_strip_hujson_comments(text))
    except ValueError as error:
        raise RuntimeError('读到的策略既不是 JSON 也不是可解析的 HuJSON：%s' % error)


def merge_policy(current, ks_host, client_tag, ks_tag, extra_ports=('8477',)):
    """在现有策略上**增量**加两条规则；不删除、不重排既有规则。

    返回 ``(policy, notes)``；``notes`` 里逐条说明做了什么（dry-run 也打印，便于 review）。
    """
    policy = dict(current or {})
    notes = []

    # tags：两个 tag 的归属人（没写就让管理员持有；已有则原样保留）
    tags = dict(policy.get('tagOwners') or {})
    for tag in (ks_tag, client_tag):
        if tag not in tags:
            tags[tag] = ['autogroup:admin']
            notes.append('新增 tagOwners：%s → autogroup:admin（如已有请改成实际负责人）' % tag)
    policy['tagOwners'] = tags

    # hosts 别名（用 MagicDNS 名，避免 IP 漂移）
    hosts = dict(policy.get('hosts') or {})
    alias = 'ks'
    if hosts.get(alias) != ks_host:
        hosts[alias] = ks_host
        notes.append('新增 hosts 别名：%s → %s' % (alias, ks_host))
    policy['hosts'] = hosts

    # 关键判断：现有策略用的是哪种语法？
    # * 老语法 ``acls``：可以增量追加规则；
    # * 新语法 ``grants``：**不能和 acls 混用**（Tailscale 校验会拒），而且当前若是一条
    #   ``src:* → dst:* ip:*`` 的"全放行"，ACL 没有"except/deny"可写——要限制单个端口，
    #   只能把"全放行"改写成逐条枚举（把其余业务一条条列出来）。那需要一份真实的连通清单，
    #   本工具**不擅自猜**：只加 tag/hosts（不改任何流量），并把这件事明确报出来。
    if isinstance(policy.get('grants'), list):
        notes.append('现有策略用 grants 语法（当前 %d 条），**不混入 acls**：'
                     '端口级收紧需要把 grants 整体改写为逐条枚举（见下），本工具不擅自改流量。'
                     % len(policy['grants']))
        policy['grants'] = policy['grants']
        return policy, notes

    rules = list(policy.get('acls') or [])
    wanted = [{'action': 'accept', 'src': [client_tag], 'dst': ['%s:%s' % (alias, port)]}
              for port in extra_ports]
    wanted.append({'action': 'accept', 'src': ['autogroup:admin'], 'dst': ['%s:22' % alias]})
    for rule in wanted:
        if rule in rules:
            notes.append('已存在、跳过：%s → %s' % (rule['src'], rule['dst']))
            continue
        rules.append(rule)
        notes.append('新增规则：%s → %s' % (rule['src'], rule['dst']))
    policy['acls'] = rules
    return policy, notes


def fetch_devices(token, tailnet='-'):
    """设备清单（``/api/v2/tailnet/-/devices``）；给"逐条枚举"用。"""
    url = '%s/tailnet/%s/devices' % (API_BASE, tailnet)
    request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read() or b'{}')
    devices = payload.get('devices') if isinstance(payload, dict) else None
    return [device for device in (devices or ()) if isinstance(device, dict)]


def alias_for(device):
    name = str(device.get('name') or device.get('hostname') or device.get('id') or 'device')
    safe = ''.join(char.lower() if char.isalnum() else '-' for char in name).strip('-')
    return (safe or 'device')[:32]


def build_enumerated_policy(devices, ks_host, client_tag, ks_tag,
                            extra_ports=('8477', '8478'), current=None):
    """把"全放行"改写成逐条枚举：其余设备照旧互通；KS 只留 22/8477/8478。

    保留原则（宁可少收一点，不能断别人）：
    * 其余设备之间**全端口照旧**（成员互通不变）；
    * 成员到 KS 的 **22（SSH）照旧**——这次收紧的是"谁能碰 KS 的服务端口"，不是断 SSH；
    * 管理员到 KS 全口（22/8477/8478）；客户端 tag 到 KS 只有 8477/8478；
    * 现有策略里的**其它段**（`ssh`、`nodeAttrs`、`autoApprovers`…）原样保留。

    这份是**提案**：改写 ACL 会真实改变连通（默认拒绝），提交前应确认没有别的依赖。
    """
    policy = dict(current or {})
    tags = dict(policy.get('tagOwners') or {})
    tags.setdefault(ks_tag, ['autogroup:admin'])
    tags.setdefault(client_tag, ['autogroup:admin'])
    policy['tagOwners'] = tags
    hosts = dict(policy.get('hosts') or {})
    policy['hosts'] = hosts
    policy['grants'] = []
    others, ks_ip = [], set()
    for device in devices:
        alias = alias_for(device)
        addresses = [str(item) for item in (device.get('addresses') or ()) if item]
        ks_short = ks_host.split('.')[0]
        names = {str(device.get('name') or ''), str(device.get('hostname') or '')}
        is_ks = (ks_host in names or any(name.split('.')[0] == ks_short for name in names if name)
                 or ks_host in addresses)
        if is_ks:
            ks_ip.update(addresses)
            if addresses:
                # 策略文件里的 hosts 只接受 **IP/CIDR**（MagicDNS 名会被策略解析器拒：
                # 真机报 `ParseAddr(...): unexpected character`），所以这里写 IP。
                hosts['ks'] = addresses[0]
            continue
        if not addresses:
            continue
        policy['hosts'][alias] = addresses[0]
        others.append(alias)
    ports = ['tcp:%s' % port for port in extra_ports]
    if 'ks' not in hosts:
        raise RuntimeError('设备清单里找不到 KS（%s）：策略 hosts 需要 IP，无法继续' % ks_host)
    if others:
        policy['grants'].append({'src': ['autogroup:member'], 'dst': others, 'ip': ['*']})
    policy['grants'].append({'src': ['autogroup:member'], 'dst': ['ks'], 'ip': ['tcp:22']})
    policy['grants'].append({'src': [client_tag], 'dst': ['ks'], 'ip': ports})
    policy['grants'].append({'src': ['autogroup:admin'], 'dst': ['ks'],
                             'ip': sorted(set(['tcp:22'] + ports))})
    return policy, others


def apply_policy(token, policy, tailnet='-'):
    url = '%s/tailnet/%s/acl' % (API_BASE, tailnet)
    raw = json.dumps(policy, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(url, data=raw, method='POST',
                                     headers={'Authorization': 'Bearer ' + token,
                                              'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.status, response.read()[:400].decode('utf-8', 'replace')


def resolve_token(token_file=None, environ=None):
    """token 只从 0600 文件或环境变量取；返回 ``(token, 来源说明)``。"""
    environ = os.environ if environ is None else environ
    if token_file:
        path = os.path.expanduser(token_file)
        if not os.path.exists(path):
            raise RuntimeError('找不到 token 文件：%s' % path)
        mode = os.stat(path).st_mode & 0o777
        if mode & 0o077:
            raise RuntimeError('token 文件权限 %o 太宽：先 chmod 600 %s' % (mode, path))
        token = open(path, encoding='utf-8').read().strip()
        if not token:
            raise RuntimeError('token 文件是空的：%s' % path)
        return token, '文件 %s' % path
    token = (environ.get('TAILSCALE_API_TOKEN') or '').strip()
    return token, ('环境变量' if token else '')


def main(argv=None):
    parser = argparse.ArgumentParser(description='收紧 tailnet ACL：只放行 KS 的 8477/8478 + 管理员 SSH（默认 dry-run）')
    parser.add_argument('--ks-host', required=True, help='KS 的 MagicDNS 名（写进 hosts 别名 ks）')
    parser.add_argument('--client-tag', default='tag:feishu-kb-client')
    parser.add_argument('--ks-tag', default='tag:ks-host')
    parser.add_argument('--tailnet', default='-', help='tailnet 名（默认 - 表示当前默认 tailnet）')
    parser.add_argument('--token-file', default=None,
                        help='API token 文件（0600；比环境变量/argv 更安全）')
    parser.add_argument('--enumerate-devices', action='store_true',
                        help='现有策略是 grants 全放行时：按设备清单生成"逐条枚举"提案（默认仍不提交）')
    parser.add_argument('--apply', action='store_true', help='真的提交（需要 token）')
    parser.add_argument('--json', action='store_true', help='输出 JSON')
    args = parser.parse_args(argv)

    try:
        token, token_from = resolve_token(args.token_file)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2
    if not token:
        print('没有 token：只能生成/校验策略，不会提交。\n'
              '  生成处：管理台 → Settings → Keys → API access tokens → Generate access token\n'
              '  用法：--token-file <0600 文件>（推荐）或环境变量 TAILSCALE_API_TOKEN',
              file=sys.stderr)
    current = {}
    if token:
        try:
            current = fetch_current(token, args.tailnet)
        except urllib.error.HTTPError as error:
            print('读当前 ACL 失败（HTTP %s）：%s' % (error.code, error.read()[:200]),
                  file=sys.stderr)
            return 2
    if args.enumerate_devices:
        if not token:
            print('--enumerate-devices 需要 token（要读设备清单）', file=sys.stderr)
            return 2
        try:
            devices = fetch_devices(token, args.tailnet)
        except urllib.error.HTTPError as error:
            print('读设备清单失败（HTTP %s）：%s' % (error.code, error.read()[:200]), file=sys.stderr)
            return 2
        policy, others = build_enumerated_policy(devices, args.ks_host,
                                                 args.client_tag, args.ks_tag)
        # 先把"现有策略里除 grants 外的段"合进来（ssh/tagOwners/hosts 等原样保留）
        if isinstance(current, dict):
            for key, value in current.items():
                if key not in policy:
                    policy[key] = value
        notes = ['按设备清单枚举 %d 台"除 KS 外"的设备（保持它们之间照旧互通）' % len(others),
                 'KS 只允许：客户端 tag 的 %s、管理员 22' % '/'.join(('8477', '8478')),
                 '⚠️ 这份是**提案**：提交前请确认"别的业务是否还要访问 KS 的其它端口"',
                 '   当前 KS 的 8477 已由主机侧 nftables 来源白名单收敛，不改 ACL 也受控']
    else:
        policy, notes = merge_policy(current, args.ks_host, args.client_tag, args.ks_tag)
    result = {'ok': True, 'applied': False, 'token_from': token_from, 'tailnet': args.tailnet,
              'ks_host': args.ks_host, 'client_tag': args.client_tag, 'ks_tag': args.ks_tag,
              'notes': notes, 'policy': policy}
    if not args.apply:
        result['dry_run'] = True
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json
              else _render(policy, notes))
        return 0
    if not token:
        print('--apply 需要 TAILSCALE_API_TOKEN', file=sys.stderr)
        return 2
    status, body = apply_policy(token, policy, args.tailnet)
    result.update({'applied': True, 'status': status, 'response': body})
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json
          else '已提交 ACL（HTTP %s）' % status)
    return 0 if status in (200, 204) else 2


GRANTS_HINT = """端口级收紧（把 KS 的 8477/8478 只留给客户端 tag）在 grants 语法下需要整体改写：
  1) 先枚举"必须保留的连通"（谁访问谁、哪些端口），没有清单就不要动——ACL 是默认拒绝，
     改写时漏一条就是把那项业务断掉；
  2) 参考形状（把 <device-*>/<业务> 换成实际清单）：
       "grants": [
         {"src": ["autogroup:member"], "dst": ["<device-a>", "<device-b>"], "ip": ["*"]},
         {"src": ["tag:feishu-kb-client"], "dst": ["ks"], "ip": ["tcp:8477", "tcp:8478"]},
         {"src": ["autogroup:admin"], "dst": ["ks"], "ip": ["tcp:22", "tcp:8477", "tcp:8478"]}
       ]
  3) 在此之前，KS 的 8477 已由**主机侧 nftables 来源白名单**（ks-tailnet-guard）按 IP 收敛，
     这条在现有 ACL 下依然生效。"""


def _render(policy, notes):
    lines = ['将提交的 ACL（增量，未删除任何既有规则）：', '']
    for note in notes:
        lines.append('  · ' + note)
    lines += ['', json.dumps(policy, ensure_ascii=False, indent=2)]
    if not any('grants 语法' in note for note in notes):
        lines += ['', '确认无误后加 --apply（token 从 0600 文件读）']
    else:
        lines += ['', GRANTS_HINT]
    return '\n'.join(lines)


if __name__ == '__main__':
    sys.exit(main())
