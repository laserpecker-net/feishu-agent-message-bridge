# KS tailnet 来源白名单（`ks-tailnet-guard`）

> 这是**云主机侧**的部署产物记录（不进 release，只在本仓库留档，便于重建/审计）。
> 作用：`ks-tailnet.socket` 只监听 tailnet IP；本白名单再把"谁能连 8477"收敛到具体设备。
> 与 tailnet ACL 的区别见 [onboard-colleague-host.md](onboard-colleague-host.md) §3。

## 文件

### `/etc/ks-tailnet-allow.list`（0644）

```
# KS 的 tailnet 来源白名单：一行一个 tailnet IPv4（# 注释）。
# 加同事机 = 加一行 + systemctl restart ks-tailnet-guard，然后用 healthz 验一遍。
100.64.0.10   # <owner>-mac
100.64.0.11   # <colleague>-dev
```

### `/usr/local/bin/ks-tailnet-guard-apply`（0755）

```bash
#!/bin/bash
# 把 tailnet 上 8477 的来源收敛到白名单：白名单外的 tailnet 设备直接被丢。
set -euo pipefail
LIST=/etc/ks-tailnet-allow.list
addrs=$(awk '!/^[[:space:]]*(#|$)/{printf "%s%s", sep, $1; sep=", "}' "$LIST")
if [ -z "$addrs" ]; then
  echo "allowlist 为空，拒绝应用（否则会把所有人都锁在门外）" >&2
  exit 2
fi
tmp=$(mktemp)
cat >"$tmp" <<NFT
table inet ksguard {
  set allow {
    type ipv4_addr
    flags interval
    elements = { $addrs }
  }
  chain input {
    type filter hook input priority filter; policy accept;
    iifname "tailscale0" tcp dport 8477 ip saddr @allow accept
    iifname "tailscale0" tcp dport 8477 drop
  }
}
NFT
# **单事务**：先删表再建表；任何一条失败 nft 会整份回滚，旧规则继续生效。
{ echo 'delete table inet ksguard'; cat "$tmp"; } | nft -f -
rm -f "$tmp"
```

> 2026-12-01 圆桌修正：以前是"先 `nft delete table`、再 `nft -f`"，第二次加载失败（白名单混进
> 坏行）时表已被删 → `policy accept` 且没有 drop 规则 → 整个 tailnet 都能连 8477。

### `/etc/systemd/system/ks-tailnet-guard.service`（0644）

```ini
[Unit]
Description=KS tailnet source allowlist (nftables)
After=tailscaled.service
Before=ks-tailnet.socket

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ks-tailnet-guard-apply
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
```

### `/etc/systemd/system/ks-tailnet.socket`（tailnet 入口）

```ini
[Unit]
Description=KS tailnet ingress (<tailnet-ip>:8477 -> 127.0.0.1:8477)

[Socket]
ListenStream=<tailnet-ip>:8477
NoDelay=yes

[Install]
WantedBy=sockets.target
```

### `/etc/systemd/system/ks-tailnet.service`（转发器）

```ini
[Unit]
Description=KS tailnet proxy (to 127.0.0.1:8477)
Requires=ks-tailnet.socket
After=ks-tailnet.socket

[Service]
ExecStart=/lib/systemd/systemd-socket-proxyd 127.0.0.1:8477
NoNewPrivileges=yes
PrivateTmp=yes
```

> 没有它，云主机重建后就只剩"KS 只听回环"——tailnet 侧没有任何入口。
> 注意：**不要**把 KS 本体（`KS_LISTEN`）改成 tailnet 地址，`validateListen` 会拒绝；
> 对外暴露只经这一层转发。

## 维护

```bash
vim /etc/ks-tailnet-allow.list          # 加/删一行
systemctl restart ks-tailnet-guard      # 重载规则
nft list set inet ksguard allow         # 确认元素
nft list table inet ksguard             # 查看 accept/drop 规则
```

## 判据（含负向测试，2026-12-01 实测）

```bash
# 正向：白名单里的机器
curl -m 8 -sS -o /dev/null -w '%{http_code}\n' http://<ks-tailnet>:8477/healthz    # 200

# 负向：把某台机的 IP 从白名单拿掉并重载 → 它应当超时（000），别的机器仍 200
sed -i '/100.64.0.11/d' /etc/ks-tailnet-allow.list && systemctl restart ks-tailnet-guard
#   <该机> curl → 000（超时）
# 恢复：把那一行加回去 → systemctl restart ks-tailnet-guard → 200
```

## 注意

- 白名单是 **tailnet 源地址**；Tailscale 的设备 IP 稳定但换机/重装会变，换机时同步改这一行。
- 白名单为空时脚本**拒绝应用**（`exit 2`），避免误清空把所有人锁在门外。
- 这层是"网络层"；KS 自己的 `(open_id, label)` 白名单仍是"应用层"，两层都要有。
