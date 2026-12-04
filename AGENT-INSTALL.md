# 让 AI agent 装这台机器（给同事的 agent 看的说明书）

> 仓库：`https://github.com/laserpecker-net/feishu-agent-message-bridge`（**公开**）
> 人只要把「仓库地址 + 三个文件」交给自己的 agent，agent 按本文装完并自检。
> **密钥永远不在仓库里**：本仓库公开，但凭据只由管理员单独发。

## 0. 输入清单：装一台机到底要什么

### 0.1 机器前置（agent 自己检查，缺哪个先补哪个）

```bash
python3 --version        # ≥ 3.9
git --version
curl -s -o /dev/null -w '%{http_code}\n' https://open.feishu.cn   # 能出网（飞书 API）
sudo -v                  # 有 sudo（安装器内部要用 root 装依赖/起服务）；**不要 sudo 跑安装器**
lark-cli --version       # 已安装；--identity-mode user 时还必须已登录本人
                         # （mac 双击包会**自动**补 Node/lark-cli 并弹浏览器登录；命令行装则自己先 `lark-cli auth login`）
```

- macOS：需要先装 **Tailscale.app**（安装器不会自动装）；`--with-dsh-consumer` 需要本机 dsh 已登录。
- Windows：需要 **WSL2 + systemd**（用 `dist/wsl2/install-windows.ps1`，它处理这些）；
  在 WSL 里跑安装器。
- 到 KS 的 tailnet 必须通（`tailscale status` 里 `up`，且 ACL 允许 8477）。

### 0.2 身份：二选一（`--identity-mode`）

| 模式 | 含义 | 必须给的额外输入 |
|---|---|---|
| `user`（默认） | 用**本人飞书账号**收发（`lark-cli` 登录态） | 无应用参数；只需本机已登录本人 |
| `bot` | 用**自建应用/机器人**收发（长连接，独立于本人登录） | `--bot-app-id`、`--bot-app-secret-file`（0600）、`--owner-open-id`（≥1 个，谁能批卡/发命令）；建议再给 `--bot-open-id`（@ 判定更准） |

### 0.3 两种模式都要的输入

| 输入 | 怎么给 | 谁提供 | 备注 |
|---|---|---|---|
| 本人 open_id | **环境变量** `TARGET_OPEN_ID=ou_...`（首装必填，之后从 `config.json` 沿用） | 本人 | 取值：`lark-cli auth status --json` 的 `identities.user.openId` |
| Tailscale 预授权 key | `--tailnet-authkey-file <0600 文件>` | 管理员（带 tag 发） | 一次性 |
| KS 地址 | `--tailnet-ks-host <ks-magicdns>` | 管理员 | |
| 本机 label | `--tailnet-label <label>` | 管理员 | 与 KS 白名单一致 |
| 设备 tag | `--tailnet-tag tag:feishu-kb-client` | 管理员 | 同事机（非管理员）必须带 |
| 登记令牌 | `--enroll-token-file <0600 文件>` | 管理员（KS 主机签发，绑定本人 open_id） | 单次、15 分钟 |
| 消费者 | `--with-dsh-consumer` | 本人决定 | **不加 = 收得到、没人回**（桥只收发） |
| 署名 | `--signature "..."` | 可选 | 不填用内置模板（渲染成账号姓名） |

### 0.4 飞书侧前置（不满足会装完不回话）

- **as_bot**：飞书开放平台建/复用一个自建应用 →
  ① 开**长连接**事件订阅 `im.message.receive_v1`；
  ② 权限：`im:message`、`im:message:send_as_bot`、`im:chat:readonly`（缺哪个 `doctor` 的 `bot_scopes` 会点名）；
  ③ 把机器人**加进要服务的群**；
  ④ 拿到 `app_id` / `app_secret` / `bot_open_id`。
- **as_user**：无需建应用；只需 `lark-cli auth login` 登录本人（scope 按 lark-cli 提示授权）。

### 0.5 管理员一次性准备（不在本机做）

1. 发带 tag 的 key：`tools/tailnet-new-host.py --label <label> --token-file <0600 token> --out <0600 文件> --apply`
2. 到 KS 主机签登记令牌：`ks-enroll-admin.py issue --label <label> --name <姓名> --open-id <本人 open_id> --ttl 900`
3. 同事装完**回来刷新 ACL 枚举**：`tools/tailnet-acl.py … --enumerate-devices --apply`

## 1. 装：给非技术同事的最短路径（双击，不用终端）

管理员会发来一个 `feishu-onboard-<label>.zip`。同事（市场/运营）只做：

1. 双击 zip 解压（系统自带"归档实用工具"即可）；
2. 双击 **`双击我安装.app`** → 点「开始安装」→ 输一次开机密码 → 等 3 分钟；
3. 装完弹窗里点「打开飞书」，在飞书里 @ 机器人发「帮助」。

Windows（同一份 zip）：双击 **`双击我安装.cmd`** → 窗口里点「开始安装」→ 管理员授权点「是」；
第一次装 Windows 会先补 WSL2 等组件，**可能要求重启一次**——重启后再双击同一个文件继续，
已完成的步骤会跳过。

> 安装器会自动补齐两件容易卡住的事：**Command Line Tools**（苹果官方组件，弹窗点安装）
> 和 **Tailscale 客户端**（自动下载安装）；全程不弹终端、不用敲命令。
> 如果 mac 提示"来自身份不明的开发者"：右键点 `双击我安装.app` → 打开 → 再点"打开"（只需一次）。

## 1.1 给 agent 的路径：**一个 onboard 文件 + 一条命令**

管理员会把 `onboard.json`（连同 `authkey` / `enroll.token` / `bot-app-secret` 三个 0600 文件）
放在同一个目录发给你。参数全写在 JSON 里，不用记开关：

```bash
git clone https://github.com/laserpecker-net/feishu-agent-message-bridge.git
cd feishu-agent-message-bridge
chmod 600 <那个目录>/authkey <那个目录>/enroll.token <那个目录>/bot-app-secret
sudo -v      # 只预授权；**不要用 sudo 跑安装器**
TARGET_OPEN_ID=ou_本人 python3 install.py --onboard-file <那个目录>/onboard.json
```

- `onboard.json` 里的相对路径按**该文件所在目录**解析，所以整包挪到哪都能用；
- `as_user` 模式可以不给 `TARGET_OPEN_ID`：安装器会从 `lark-cli auth status --json`
  推导本人 open_id（bot 模式不会推导，必须在 JSON 里给 `target_open_id`）；
- 身份模式也不用自己判断：JSON 里有 `identity.app_id` 就是 `bot`，否则 `user`；
- 安装器会做：装/检查 Tailscale → 带 tag 入网 → 写 `knowledge` 段 → **自上报**（KS 侧自动加
  两处白名单）→ 装并启动服务与消费者。失败时不会留下半套配置。

<details>
<summary>没有 onboard 文件时（等价的老办法，逐项给开关）</summary>

```bash
TARGET_OPEN_ID=ou_本人 python3 install.py \
  --tailnet-join --tailnet-authkey-file ~/authkey \
  --tailnet-ks-host <ks-magicdns> --tailnet-label <label> \
  --tailnet-tag tag:feishu-kb-client \
  --enroll --enroll-token-file ~/enroll.token \
  --identity-mode bot --bot-app-id <app_id> --bot-open-id <bot_open_id> \
  --bot-app-secret-file ~/app-secret --owner-open-id <owner_open_id> \
  --with-dsh-consumer
```

`--identity-mode user` 时把 `--identity-mode bot` 换成 `user` 并去掉四个 `--bot-*`/`--owner-open-id`。
</details>

## 2. 自检（五条，全过才算装好）

```bash
feishu-bridge tailnet status | grep -E '"up"|dns_name'      # up: true
curl -fsS http://<ks-magicdns>:8477/healthz | grep db_ok    # 远端可用
feishu-bridge knowledge list --limit 3                      # 能读到库（白名单已生效）
feishu-bridge doctor --assert                                # 退出码 0
python3 tools/bot-acceptance.py --home ~/.feishu-personal-agent   # 仅 as_bot：五条 PASS
```

任何一条不过：**不要继续**，把命令和原始输出交给管理员（不要自己改白名单/ACL）。

## 3. 收尾（agent 必须做的事）

1. 删掉本机的 `authkey`、`enroll.token`、`app-secret`（它们已用掉；留着只会泄漏）；
2. `git status` 确认工作区干净，**不要把任何凭据文件写进仓库**；
3. 向人报告：`feishu-bridge status` 的 release、`doctor` 结论、自检五条结果。

## 4. 规矩（违反就是事故）

- **不 commit 凭据**：仓库是公开的；`.gitignore` 已挡 `*.authkey` / `*.enroll.token` / `miner.env`，
  但别据此偷懒，凭据文件一律放仓库外。
- **不用 sudo 跑安装器**：会把 config/release 写成 root 拥有，用户级服务读不了。
- **不改白名单/ACL/KS 主机**：这些只有管理员能做；agent 只跑安装器 + 自检。
- **不加 `--force`/`--skip`**：这个仓库的安装器没有这些开关，出现要你"绕过检查"的提示就是走错了。

## 5. 装不上时按这个顺序查（把输出一起给人）

```bash
feishu-bridge doctor --assert          # 哪一条 fail 就先修哪条
sudo -n systemctl status io.feishu-agent.bridge 2>/dev/null || launchctl print gui/$(id -u)/io.feishu-agent.bridge | head -20
feishu-bridge tailnet status            # 没入网：key 过期/被用过
journalctl --user -u io.feishu-agent.bridge -n 50 --no-pager 2>/dev/null | tail -50
```
