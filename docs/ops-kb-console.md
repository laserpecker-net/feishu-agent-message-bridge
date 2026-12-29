# kb-console 运维（部署 / 回滚 / 证书 / 排障）

> 服务：个人知识库控制台（Go，单二进制）。部署在 KS 那台云主机上，和 KS 同机。
> 设计见 [superpowers/specs/2026-12-08-personal-knowledge-console-design.md](superpowers/specs/2026-12-08-personal-knowledge-console-design.md)。

## 1. 拓扑

```
公网 :443  ──► kb-console（HTML/接口，飞书扫码登录）     ← /v1/* 在公网上一律 404
内网 :8480 ──► kb-console（设备 API：/v1/sync|report|bootstrap）
tailnet <tailnet-ip>:8480 ──socket-proxyd──► 127.0.0.1:8480   # 真实地址见 tailscale status，不进 git
PG（本机 unix socket + peer 认证，库 kb，角色 feishu-kb）
KS 127.0.0.1:8477（回环直连，只用于共享/撤回/报告）
```

## 2. 文件与单元

| 路径 | 作用 |
|---|---|
| `/opt/feishu-kb/releases/<id>/kb-console` | 服务二进制 |
| `/opt/feishu-kb/releases/<id>/kb-console-admin` | 运维命令（迁移/导入/导出/体检） |
| `/opt/feishu-kb/current` | 指向当前 release（唯一切换点） |
| `/etc/feishu-kb/env` | 环境变量（0600 root:feishu-kb）：DSN、飞书应用凭证、回调地址、名单路径、证书路径 |
| `/etc/feishu-kb/allowed-people` | 允许登录的人：`<open_id> [姓名]` |
| `/etc/feishu-kb/machines` | 允许同步的机器：`<open_id> <label> [姓名]` |
| `/etc/feishu-kb/certs/ks.crt`、`ks.key` | 域名证书（acme.sh 续期后自动重装并重启服务） |
| `kb-console.service` | 服务单元（User=feishu-kb，只读文件系统，256M 上限） |
| `kb-console-tailnet.socket/.service` | 内网入口（socket-proxyd → 127.0.0.1:8480） |

这两组 unit 的副本在仓库 `deploy/console/`（地址已脱敏成 `<tailnet-ip>`），换机器时照着改。

## 3. 发布与回滚

```bash
# 发布（在本机交叉编译）
GOOS=linux GOARCH=amd64 go build -o /tmp/kb-console ./cmd/kb-console
GOOS=linux GOARCH=amd64 go build -o /tmp/kb-console-admin ./cmd/kb-console-admin
R=$(date +%Y%m%d%H%M%S)
ssh root@<host> "mkdir -p /opt/feishu-kb/releases/$R"
scp /tmp/kb-console /tmp/kb-console-admin root@<host>:/opt/feishu-kb/releases/$R/
ssh root@<host> "ln -sfn /opt/feishu-kb/releases/$R /opt/feishu-kb/current && systemctl restart kb-console"

# 回滚（换回上一个 release，进程重启才换代码）
ssh root@<host> "ln -sfn /opt/feishu-kb/releases/<旧id> /opt/feishu-kb/current && systemctl restart kb-console"
```

投递状态升级至 schema v2。先暂停旧投递进程并备份完整数据库，再升级控制台，最后升级设备。v1 二进制拒绝 v2 数据库。若要跨版本回退，先保存新增决定和投递记录，恢复匹配的升级前快照，再按远端实际状态核对差异。不要直接重放发送结果未知的请求。

## 4. 证书

- acme.sh 装在 `/opt/feishu-kb/acme`，cron 自动续期；续期成功会重装证书并 `systemctl restart kb-console`。
- 手工强制续期：`/opt/feishu-kb/acme/acme.sh --home /opt/feishu-kb/acme --renew -d ks.hingin.com --ecc --force`
- HTTP-01 校验走 80 端口，**由控制台自己提供**（`KB_ACME_ADDR`、`KB_ACME_DIR`，默认 `0.0.0.0:80` 与 `/var/www/acme`，
  与 acme.sh 的 `--webroot /var/www/acme` 一致）。80 上的其它路径 301 到 https。
  所以：**不要再装别的 web 服务器占 80**，否则续期会失败。

## 4.5 共享库那边的两行配置（容易被忘）

控制台代表**条目主人**写 KS，所以 KS 白名单里每人需要一行 `kb` 身份：

```
<open_id> kb <姓名>     # 控制台以这个 label 直连 8477
<open_id> <机器名> <姓名>  # 桥自己那台机器
```

改完 `systemctl reload io.feishu-agent.knowledge` 热载。**少了 `kb` 那行，网页上点「确认并共享」会在后台一直失败**
（界面显示"投递失败·重试中"，KS 返回 `403 not_allowed`）。

## 5. 体检命令

```bash
curl -s https://<域名>/healthz          # {"ok":true,"db_ok":true,"ks_ok":true}
# 登录后：GET /api/health 看投递队列深度、失败投递数、各机器最后同步时间
systemctl status kb-console kb-console-tailnet.socket
journalctl -u kb-console -n 50 --no-pager
sudo -u feishu-kb bash -c 'set -a; . /etc/feishu-kb/env; set +a; /opt/feishu-kb/current/kb-console-admin status'
```

## 5.5 运维清理测试数据的注意点

产品语义里**没有删除**（只有标记 `rejected`，且会作为墓碑同步给机器）。如果有人用 SQL 硬删条目，
机器的 `knowledge-sync-state.json` 里 `snapshot` 还留着它 → 会一直是本机缓存里的孤儿。
清法：删库后把该文件的 `snapshot` 里对应条目去掉（或整个 `snapshot` 置空、`last_rev` 置 0 让它全量重拉）。

## 5.6 自动挖掘（bridge 侧，2026-12-18）

自动挖掘在**桥所在机器**跑（聊天记录只在本地），每天最多一轮，候选以 `pending` 进控制台「待确认」；
确认前不写 KS、不下发、不进 prompt。24h 节流/水位/单实例锁复用 `bridge/knowledge_miner.py`。

配置（`<bridge home>/config.json` 的 `knowledge.mining`，默认关闭）：

```json
"mining": {"enabled": true, "include_group": false, "min_score": 0.7, "max_questions": 60}
```

- `include_group:false`：只挖本人私聊里"主人提问 + 已有回答"的 pair；群聊默认不挖。
- `min_score:0.7`：只把 `value_score >= 0.7`（recommended）的候选送待确认；要全部候选改 `0.0`。
- `max_questions`：单轮最多取多少个提问（默认 60）；`MAX_CANDIDATES_PER_CALL=10` 在 miner 内。
- 数据边界：经本人明确授权后，筛选过的近期私聊问答会送公司模型提炼；候选文本落到控制台 PG（pending，确认前不给任何人用）。
  不接受这个边界就把 `enabled` 设回 `false`。

查看/验证：

```bash
feishu-bridge knowledge status --json    # mining.enabled / min_score / pending_uploads / last_error
feishu-bridge knowledge mine             # dry-run：只统计 scanned / eligible_pairs，不调模型、不写
feishu-bridge knowledge mine --apply     # 手动一轮：写 var/candidates/ 并入队上报 pending
```

- 队列文件：`<bridge home>/knowledge-mine-outbox.jsonl`（0600）；发送失败保留、60 秒退避；下一拍自动重试。
- 控制台失败/不可达时队列不丢；`knowledge-mining-state.json` 记录 `last_error/last_attempt_ms/last_sent`。
- 已 rejected 的文本：`pending` 上报默认被控制台按 `text_hash` 拒绝（不会每天重复冒出来）；
  链接任务「重新导入」带 `allow_rejected`（或 `source.task_id`）才允许重新提出。
- 24h 节流在 `state.sqlite3` meta：`miner_last_run_ms`；水位 `miner_watermark_ms`。要立刻重跑：
  `feishu-bridge knowledge mine --apply --force`（会重新入队上报；控制台按 text_hash 幂等）。
- 控制台「任务」页只显示外部链接任务；自动挖掘的候选直接出现在「待确认」，详情 `source.origin=miner`。

## 6. 已知依赖与约束

- **tailnet ACL 必须放行 8480**（2026-12-08 已放行），否则桥的机器同步进不来。
- 公网开 443（页面/接口）与 80（只供证书校验）；`/v1/*` 在公网监听器上不存在（404），设备 API 只能从内网/tailnet 访问。
- 数据库角色 `feishu-kb` 与系统用户同名，靠 peer 认证；改用户名要同时改 `KB_DSN` 与单元里的 `User=`。
- 登录名单 `allowed-people` 改动后 `systemctl reload kb-console`（SIGHUP）即时生效，不用重启。
