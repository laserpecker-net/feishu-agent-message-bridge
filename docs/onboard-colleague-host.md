# 给同事装一台主机：一条命令，不再手工配隧道

> 目标：**同事只需要跑一条命令**（或双击一个脚本），装 Tailscale、加入 tailnet、把 KS 地址写进
> `config.json` 并自检，全由安装器完成。手工复制私钥、手改配置、手起隧道的流程作废。

## 0. 谁做什么（2026-12-03 起：ACL 收紧 + 自上报后的真实流程）

| 角色 | 一次性动作 | 之后 |
|---|---|---|
| 管理员 | ① 发一把**带 tag** 的预授权 key（`tag:feishu-kb-client`）<br>② 在 KS 主机签发**绑定对方 open_id** 的登记令牌<br>③ 那台机入网后**刷新一次 ACL 设备枚举** | 不再碰每台机器 |
| 同事 | 一条安装命令（§1），带两个文件：auth key、登记令牌 | 不再手工配网络/白名单 |

> 为什么还要 tag：ACL 收紧后 KS 的 **8477/8478 只对 `tag:feishu-kb-client` 与管理员开放**。
> 你自己的新机（同一 Tailscale 账号 = admin）不带 tag 也能连；**同事的机器**通常是别的账号，
> 必须带 tag，否则入网了也连不上 KS。

## 1. 管理员三件事

```bash
# ① 发 key（在本机跑；token 从 0600 文件读，key 直写 0600 文件、不打印明文）
python3 tools/tailnet-new-host.py --label colleague-01 --name <姓名> \
    --token-file ~/Documents/dsh-ops/tailscale-api-token \
    --out ~/colleague-01.authkey --apply

# ② 到 KS 云主机签发登记令牌（单次、TTL 15 分钟、绑定那个人）
ssh root@<ks-host> "python3 /opt/ks-enroll/ks-enroll-admin.py issue \
    --label colleague-01 --name <姓名> --open-id <对方 open_id> --ttl 900"

# ③ 把那台机需要的两个文件送过去：colleague-01.authkey、登记令牌文件（都 0600）
```

## 2. 同事机器：**双击就装，不跑命令**（面向市场/运营）

管理员把那台机的包打出来（一条命令，管理员在自己机器上跑）：

```bash
python3 tools/make-onboard-bundle.py --label colleague-01 --name <姓名> \
    --ks-host <ks-magicdns> \
    --authkey-file ~/colleague-01.authkey \
    --enroll-token-file ~/colleague-01.enroll.token \
    --identity-mode bot --bot-app-id <app> --bot-open-id <bot open_id> \
    --owner-open-id <owner open_id> --bot-app-secret-file <secret 文件> \
    --out ~/Documents/dsh-ops/bundles
# 产物：~/Documents/dsh-ops/bundles/feishu-onboard-colleague-01.zip
```

把 zip 发给同事，同事**只做一件事**（`onboard-host.sh` 跑完会直接打出一段**可复制粘贴**的飞书消息，
里面已经写好 Mac/Windows 两步和"Windows 可能要重启一次"的提示，照抄发给同事即可）：

- **macOS**：双击 **`双击我安装.app`** → 「开始安装」→ 输一次开机密码 → 等 3 分钟。
  安装器会自动装 Tailscale（下载官方 pkg）与 Command Line Tools（苹果弹窗点安装）；
  若提示"来自身份不明的开发者"：右键 → 打开（只需一次）。`.command` 是 Finder 不认 `.app` 时的兜底。
- **Windows**：双击 **`双击我安装.cmd`** → 图形窗口点「开始安装」→ UAC 点「是」→ 等它跑完。
  第一次装会补 WSL2/依赖，可能需要重启一次；重启后再双击同一文件继续（已完成的步骤会跳过）。

包里已经带了：仓库树、`authkey`（0600）、`enroll.token`（0600）、`onboard.json`（label/KS 地址/
身份参数）、以及两个平台入口脚本。入口做的事和"手跑一条命令"完全一样：
装 Tailscale → 带 tag 入网（`--tailnet-join --tailnet-tag`）→ 写 `knowledge` →
**自上报**（登记服务把 tailnet 源 IP 加进 nftables 白名单、把 `(open_id,label)` 加进 KS 白名单）→ 激活。

零散验证过：mac 入口 `ONBOARD_DRY_RUN=1` 打印的 install.py 参数逐项正确；
Windows 入口 `-DryRun` 在真 Windows 上解析 `onboard.json` 并打印 `install-windows.ps1`
的完整参数、不执行安装。

## 3. 入网之后：刷新一次 ACL 设备枚举（管理员，一次性）

因为 ACL 是**逐条枚举**（不是 `*`），新设备不在 `dst` 列表里 → **别的机器连不到它**：

```bash
python3 tools/tailnet-acl.py --ks-host <ks-magicdns> \
    --token-file ~/Documents/dsh-ops/tailscale-api-token \
    --enumerate-devices --apply
```

之后按 §4 判据验一遍即可。

## 4. 判据（装完立刻跑）

```bash
feishu-bridge tailnet status            # installed/up/dns_name
curl -fsS http://feishu-ks.example-tailnet.ts.net:8477/healthz    # db_ok:true
python3 -c "from bridge import shared_teach, host; print(shared_teach.list_teachings(host.default_home(), limit=3)['state'])"   # ok
feishu-bridge doctor --assert            # knowledge 检查应为 ok（而不是"未开启"）
```

`knowledge status` **不是**连通性判据（它只看本机计数）——用 `healthz` 或 `list_teachings`。

## 5. 访问收敛：三层（已实施）

KS 不再是"任何 tailnet 设备都能连"。现在是三层叠加，任何一层单独失手都不会把库暴露出去：

| 层 | 落点 | 作用 | 判据 |
|---|---|---|---|
| ① 绑定 | `ks-tailnet.socket` | 只监听 `tailscale0` 的 8477（不是 0.0.0.0），KS 本体仍只听回环 | `ss -ltn \| grep 8477` 只看到 `127.0.0.1:8477` 与 `<tailnet-ip>:8477` |
| ② 来源白名单 | `ks-tailnet-guard.service` + `/etc/ks-tailnet-allow.list`（nftables） | tailnet 上**只有白名单里的 IP** 能连 **8477**，其余 `drop`；**8478（登记服务）不在这一层**，它的门禁只有"tailnet 内 + 单次令牌（建议 --open-id 绑定到人）" | 拿掉某台机的 IP → 它 `curl 8477` 超时（`000`），别的机器仍 `200` |
| ③ 应用身份 | KS `allowed-open-ids` | 每个请求按 `X-KS-Open-Id` + `X-KS-Label` 校验 `(open_id, label)` | `healthz` 的 `you_allowed:true` |

### ② 的来源白名单怎么维护

```bash
# /etc/ks-tailnet-allow.list —— 一行一个 tailnet IPv4
100.64.0.10   # <同事>-mac
100.64.0.11   # <同事>-dev

# 加人/换机：改这一行 → 重载
systemctl restart ks-tailnet-guard.service
nft list set inet ksguard allow          # 确认元素已更新
```

脚本与单元（`/usr/local/bin/ks-tailnet-guard-apply`、`/etc/systemd/system/ks-tailnet-guard.service`）
的完整内容见仓库 `docs/ks-tailnet-guard.md`；**白名单为空时脚本拒绝应用**（否则会把所有人锁在门外）。

### ② 的维护：加一台机器要做什么

来源白名单是"按 tailnet 源 IP"放行的，所以**加机器 = 加一行 + 重载**：

```bash
# KS 主机上（root）
echo '<100.x.y.z>   # <同事机名>' >> /etc/ks-tailnet-allow.list
systemctl restart ks-tailnet-guard
nft list set inet ksguard allow        # 确认元素
```

如果那台机还会用登记服务（`install.py --enroll`），登记成功时会**自动**把它自己的 tailnet IP
加进这个白名单，管理员不用手加（见 `docs/ks-enroll.md`）。

## 6. Tailscale ACL：已按"逐条枚举"收紧（2026-12-03 实际提交）

> 这一段是**实际生效**的策略，不是提案。改之前/之后都备份在本机
> `~/Documents/dsh-ops/tailnet-acl-before-<时间戳>.json`（0600，可原样贴回回滚）。

**起因**：这张 tailnet 原来是 `grants: [{src:["*"], dst:["*"], ip:["*"]}]`——全放行。
Tailscale ACL 没有 except/deny，想只限制 KS 的端口只能改成"逐条枚举"（默认拒绝）。

**现在的策略**（`tools/tailnet-acl.py --enumerate-devices` 生成并提交）：

```json
"hosts": { "ks": "<ks-tailnet-ip>", ...其余 7 台设备各一个别名（写 IP，策略里不接受 MagicDNS 名） },
"grants": [
  { "src": ["autogroup:member"], "dst": [<其余 7 台>], "ip": ["*"] },        // 设备之间照旧全通
  { "src": ["autogroup:member"], "dst": ["ks"], "ip": ["tcp:22"] },          // SSH 照旧
  { "src": ["tag:feishu-kb-client"], "dst": ["ks"], "ip": ["tcp:8477","tcp:8478"] },
  { "src": ["autogroup:admin"], "dst": ["ks"], "ip": ["tcp:22","tcp:8477","tcp:8478"] }
]
```

**效果**：KS 的 8477/8478 现在只有 **管理员** 与 **带 `tag:feishu-kb-client` 的机器**能连；
其余 tailnet 成员只能 SSH（22）到 KS；设备之间互通不变。`ssh`（Tailscale SSH）段原样保留。

**已知维护成本（重要）**：

- 新增设备后，它**不在** `dst` 枚举里 → 别的机器连不到它；加完机重跑一次
  `python3 tools/tailnet-acl.py --ks-host <ks-magicdns> --token-file <0600 token> --enumerate-devices --apply` 即可刷新。
- 想让某台机只作为 KS 客户端（不再依赖管理员身份），给它打 tag：
  `tailscale up --advertise-tags=tag:feishu-kb-client`（会要求重新认证；tagOwners 已放行 autogroup:admin）。
- token 从管理台 **Settings → Keys → API access tokens → Generate** 生成，存成 0600 文件用
  `--token-file` 传，别写进 argv/聊天；用完可 Revoke。

## 6.5 自上报细节（§2 已经用它，这里只讲边界）

> 详见 [ks-enroll.md](ks-enroll.md)。管理员只做一次「签发单次令牌」，剩下的由那台机自己在
> `install.py` 里上报（tailnet 来源 + KS 身份两条白名单一起加）。

```bash
# ① 管理员在 KS 主机签发（一次；默认 1 小时有效、单次使用）
python3 /opt/ks-enroll/ks-enroll-admin.py issue --label dev-machine --name <姓名>研发机

# ② 把 token 交给那台机（scp / 本人复制），chmod 600

# ③ 同事机一条命令：装 + 入网 + 写配置 + 自上报
sudo python3 install.py --identity-mode bot ... \
  --tailnet-join --tailnet-ks-host <ks-magicdns> --tailnet-label dev-machine \
  --enroll --enroll-token-file ~/dev-enroll.token
```

事后补登记（已装好、只差 KS 权限时）：`feishu-bridge enroll --token-file <file>`。

### 手动兜底（自上报服务不可用时）

在 **KS 主机**（root）执行，`open_id`/`label` 由那台机的 `feishu-bridge knowledge whoami` 给出：

```bash
echo '<100.x.y.z>   # <同事机名>' >> /etc/ks-tailnet-allow.list
echo '<open_id> <label> <姓名>' >> /etc/feishu-knowledge/allowed-open-ids
systemctl restart ks-tailnet-guard && systemctl reload io.feishu-agent.knowledge
```

## 6.6 miner 凭证（本地挖掘用的 LLM key）

- 载体：`<bridge home>/miner.env`（**0600**，`KEY=VALUE`）：`MINER_LLM_BASE` / `MINER_LLM_MODEL` / `MINER_LLM_KEY`；
- **现行策略**：研发机**复用 owner（mac）上的同一把 DeepSeek key**——owner 统一管理，换 key 时两台一起换；
- 不进 shell profile、不进 git、不进 systemd 单元；`tools/mine_teachings.py` 启动时自动加载
  （进程里已有的同名环境变量优先；文件权限 >0600 拒绝加载）；
- 以后若要"一机一键"：只替换那台机 `miner.env` 里的 `MINER_LLM_KEY`，代码不动。
- 真值清单见 [local-only.md](local-only.md)。

## 7. 回滚

```bash
feishu-bridge tailnet logout --down     # 断网 + 登出（设备在管理台可再删掉）
python3 - <<'PY'                         # 把 knowledge 关掉即回到"不联网"的旧状态
import json, pathlib
p = pathlib.Path.home() / '.feishu-personal-agent' / 'config.json'
cfg = json.loads(p.read_text()); cfg.pop('knowledge', None)
p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n')
PY
```

## 8. 历史：A 方案（SSH 隧道）

mac 上那条 `io.feishu-agent.knowledge-tunnel`（`ssh -L 127.0.0.1:8477:…`）在迁移期保留作回滚；
等所有机器都走 tailnet 后按 `INSTALL-MACOS.md` §12.5 的反向操作移除，私钥只留运维本机。
