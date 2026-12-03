# 让 AI agent 装这台机器（给同事的 agent 看的说明书）

> 仓库：`https://github.com/laserpecker-net/feishu-agent-message-bridge`（**公开**）
> 人只要把「仓库地址 + 三个文件」交给自己的 agent，agent 按本文装完并自检。
> **密钥永远不在仓库里**：本仓库公开，但凭据只由管理员单独发。

## 0. agent 开工前先确认这三样（缺一样就停下来问人，不要猜）

| 需要 | 从哪来 | 注意 |
|---|---|---|
| `authkey`（Tailscale 预授权 key） | 管理员单独发（`~/*.authkey`，0600） | 一次性；不要 commit、不要打印 |
| `enroll.token`（KS 登记令牌） | 管理员单独发（单次、15 分钟有效） | 一次性；用完即删 |
| 身份参数 | 管理员给的 `onboard.json` 或口述 | `--identity-mode bot` 还需要 app_id / bot open id / app secret 文件 / owner open id |

> 有的机器是 `--identity-mode user`（用本人飞书账号），那就不需要 app secret，
> 但仍需要 `--tailnet-*` 三个参数和 `--enroll`。

## 1. 装（macOS / WSL2 / Linux，一条命令）

```bash
git clone https://github.com/laserpecker-net/feishu-agent-message-bridge.git
cd feishu-agent-message-bridge

# 凭据先落到 0600（如果人给的是 zip 里的文件，先 chmod 600）
chmod 600 ~/authkey ~/enroll.token 2>/dev/null || true

sudo -v      # 只预授权；**不要用 sudo 跑安装器**
python3 install.py \
  --tailnet-join \
  --tailnet-authkey-file ~/authkey \
  --tailnet-ks-host <ks-magicdns> \
  --tailnet-label <label> \
  --tailnet-tag tag:feishu-kb-client \
  --enroll --enroll-token-file ~/enroll.token \
  --identity-mode bot \
  --bot-app-id <app_id> \
  --bot-open-id <bot_open_id> \
  --bot-app-secret-file ~/app-secret \
  --owner-open-id <owner_open_id>
```

`--identity-mode user` 时去掉 `--bot-*` 那四行，其余不变。

安装器会做：装/检查 Tailscale → 带 tag 入网 → 写 `knowledge` 段 → **自上报**（KS 侧自动加
两处白名单）→ 安装并启动服务与消费者。失败时它不会留下半套配置。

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
