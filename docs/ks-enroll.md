# 同事机自上报（`ks-enroll`）：安装时自己登记，管理员不用登录同事机

> 解决的问题：以前放行一台同事机要在 **KS 主机**上加两行白名单，而拿那台机的 `open_id` /
> tailnet IP 又得**登录同事机**去查——两头都要人。现在改成：管理员只签一个**单次令牌**，
> 同事机在 `install.py` 里自己上报，服务端原子地把两条白名单都加上。

## 1. 链路

```
管理员（在 KS 主机）                    同事机（一条命令）
────────────────────────               ──────────────────────────────────────────
tools/ks-enroll-admin.py issue    ──▶   install.py --enroll --enroll-token-file <file>
  → 打印一次 token                        ├─ 已入 tailnet（--tailnet-join）
  （存盘只留 sha256）                       ├─ POST http://<ks>:8478/v1/enroll
                                          │     {token, open_id, label, name}
                                          ▼
                                   KS 主机：ks-enroll.service
                                          ├─ 校验 token（单次/未过期/未吊销）
                                          ├─ 校验来源 IP 在 100.64.0.0/10
                                          ├─ 加 /etc/ks-tailnet-allow.list   → restart ks-tailnet-guard
                                          ├─ 加 /etc/feishu-knowledge/allowed-open-ids → reload KS
                                          └─ 消费 token，回 {applied_ip, applied_ks}
```

## 2. KS 主机上的部署（一次性）

```bash
mkdir -p /opt/ks-enroll /etc/ks-enroll /var/lib/ks-enroll
install -m 755 tools/ks-enroll-service.py tools/ks-enroll-admin.py /opt/ks-enroll/
# /etc/systemd/system/ks-enroll.service：
#   [Service] ExecStart=/usr/bin/python3 /opt/ks-enroll/ks-enroll-service.py --listen <tailnet-ip>:8478
#             Restart=always
#   [Install] WantedBy=multi-user.target
systemctl daemon-reload && systemctl enable --now ks-enroll.service
/opt/ks-enroll/ks-enroll-service.py --check   # 令牌库/目录自检
curl -m 5 -sS http://<tailnet-ip>:8478/healthz
```

服务**只监听 tailnet 地址**（不是 0.0.0.0），因此只有已入网的机器够得着。**注意**：8478 不受
nftables 来源白名单（那只过滤 8477）保护，它唯一的门禁是"tailnet 内 + 令牌"——所以令牌必须
**绑定 open_id**（`--open-id`）、单次、短 TTL；没有令牌的 tailnet 成员只能拿到 401。

## 3. 令牌生命周期

```bash
# 签发（打印一次；存盘只留 sha256）
python3 /opt/ks-enroll/ks-enroll-admin.py issue --label dev-machine --name <姓名>研发机 \
  --open-id ou_你本人的 --ttl 900
# 列出（打码，含 used/expired/revoked 状态）
python3 /opt/ks-enroll/ks-enroll-admin.py list
# 吊销未使用的
python3 /opt/ks-enroll/ks-enroll-admin.py revoke --label dev-machine
```

纪律：**单次**（用掉即失效）、**有 TTL**（默认 1 小时）、**只存哈希**、只走 0600 文件
（或 `KS_ENROLL_TOKEN` 环境变量），不进 argv/日志/config/git；**强烈建议 `--open-id` 绑定到人**
（令牌被转发/贴群时，别人拿着它也登记不了自己的 open_id）。

## 4. 同事机侧（一条命令）

```bash
# 管理员把 token 放到那台机（scp 或让本人自己复制），chmod 600
sudo python3 install.py --identity-mode bot ... \
  --tailnet-join --tailnet-ks-host <ks-magicdns> --tailnet-label dev-machine \
  --enroll --enroll-token-file ~/dev-enroll.token
```

事后补登记（已装好、只差权限）：

```bash
feishu-bridge enroll --token-file ~/dev-enroll.token      # 用本机 config 的 open_id/label
feishu-bridge enroll --check                              # 只检查服务可达与配置
```

## 5. 判据（2026-12-01 实测，含负向）

| 场景 | 期望 |
|---|---|
| 移除两条白名单后 | 该机 `healthz` → `000`（被守卫丢弃） |
| 签发令牌 + 该机 `install.py --enroll` | 输出 `enroll: 已登记（tailnet 来源=新加，KS 身份=新加）` |
| KS 侧复查 | `grep -c <ip> allow.list`=1、`grep -c <label> allowed-open-ids`=1、`nft list set` 含该 IP |
| 该机复查 | `healthz` → `200` |
| 同一令牌再用一次 | `409 already_used`（单次令牌） |

## 6. 回滚

```bash
systemctl disable --now ks-enroll.service        # 关掉自上报，回到"人工加白名单"
# 已登记过的机器不受影响（白名单是数据，不是服务）
```

删人/换机仍然只能由管理员在主机上做（`ks-enroll` 只增加放行，没有任何删除/提权能力）。
