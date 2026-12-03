# 这个仓库是公开的：什么能公开，什么永远不进 git

> 结论：**公开**（同事把 `https://github.com/laserpecker-net/feishu-agent-message-bridge`
> 交给自己的 agent 就能装）。代价是"仓库里任何东西都等于公开"，所以下面三条是硬纪律。

## 1. 永远不进 git（真值只在本机 0600 文件里）

| 凭证 | 本机位置（示例） | 谁发 |
|---|---|---|
| Tailscale API token | `~/Documents/dsh-ops/tailscale-api-token` | 管理员在管理台生成 |
| Tailscale 预授权 key | `~/<label>.authkey` | `tools/tailnet-new-host.py` |
| KS 登记令牌 | 一次性文件（单次、15 分钟） | `ks-enroll-admin.py issue`（KS 主机） |
| 应用 secret | `~/.feishu-app-secret` | 飞书开放平台 |
| miner LLM key | `<bridge home>/miner.env` | 管理员 |

`.gitignore` 已挡：`*.authkey`、`*.enroll.token`、`*apikey*.env`、`miner.env`、
`feishu-onboard-*.zip`、`onboard.json`、`config.json`、`docs/windows-hosts.csv` 等；
`tools/make-onboard-bundle.py` 还会**拒绝**把包或密钥文件放在仓库目录里。

## 2. 门禁（进 git 前自动扫）

```bash
python3 -m pytest -q tests/test_repo_hygiene.py
```

它扫**所有被跟踪文件**：

- 真密钥形状：`tskey-auth-<16+>` / `ksenroll-<20+ hex>` / `sk-<20+>`（占位符 `-DEMO/-TEST` 不算）；
- 个人信息：真名、`open_id`、`chat_id`、`app_id`、机名、tailnet 名、`100.64/10` 或内网 IP、
  某人家目录、真 key、飞书文档/知识库 token、租户自有域名。

## 3. 公开仓库是"干净快照"，不是本机完整历史

本机仓库有 522 条完整历史（早期提交里有旧标识）；**公开仓库只有一条干净的初始提交**
（`飞书个人助手：公开初始版本`），两者历史无关——这是刻意的。

以后把本机改动发布到公开仓库，**不要** `git push origin main`（会被拒绝），更不要 `--force`；
用：

```bash
bash tools/sync-public.sh "sync: <这次改了什么>" --push
```

它先跑脱敏门禁，再用 plumbing 造一个"父提交 = 公开 tip、树 = 当前 HEAD 树"的提交并推送：
不留本地历史、快速前进、不破坏别人的克隆。

## 4. 历史里有旧标识（本机历史；公开仓库没有）

仓库改成公开之前，历史提交里曾经出现过 tailnet 名、tailnet IP、内网 IP、WSL 用户名、
机名、同事名字前缀、真实 app_id。**这些不是密钥**（不能直接登录/连库），但属于内网拓扑
与个人信息。当前 HEAD 已被门禁清干净；若要把公开面也做到"历史零残留"，有两种做法：

```bash
# A. 重写历史（一次性；所有克隆必须重新 clone，PR/issue 引用会断，GitHub 缓存可能仍留旧 commit）
git filter-repo --replace-text replacements.txt     # replacements.txt：旧串 → 占位符
git push --force --all && git push --force --tags

# B. 另建一个"干净快照"公开仓库（推荐给公开使用）
git archive --format=tar HEAD | tar -x -C /tmp/public-snapshot
cd /tmp/public-snapshot && git init && git add -A && git commit -m "public snapshot"
git remote add origin git@github.com:<org>/<new-repo>.git && git push -u origin main
```

无论走哪条，**密钥都不需要轮换**（从未进过 git）；只需注意：给同事的凭据仍然单独发，
不要图省事贴进仓库 issue/wiki。
