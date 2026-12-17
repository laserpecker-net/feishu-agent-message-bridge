# 只在本机、不进 git 的东西（真值放这里，仓库只放占位）

> 规则一句话：**仓库里可以是占位符，真值必须在本机且被 `.gitignore` 挡住。**
> 这条规则由测试守：`python3 -m pytest tests/test_repo_hygiene.py -q`
> （扫描**所有被 git 跟踪的文件**，出现真实姓名 / open_id / chat_id / app_id / tailnet 名 /
> 机名 / Tailscale 或私网地址 / 某人家目录 / 真 key / 飞书文档与知识库 token /
> 租户自有域名（`<tenant>.feishu.cn`）/ `tenant_key` 值，就失败）。

## 为什么需要这份文档

本机确实需要一些"真值"：同事叫什么、她那台机器的 MagicDNS 名、她账号的 open_id、
某台机器上一次性 auth key 的记录……这些**不能进版本库**（会随 clone、zip、镜像扩散），
但也不能"靠记忆"——记错机名就会把命令发到别人机器上。所以：

- **真值**：放本机的 CSV / 环境变量 / 配置里，路径写在下面的表里；
- **仓库**：只放模板（`*.example.*`）与"怎么填"的说明；
- 文档里需要举例时，一律用占位符：`<名字>`、`<机名>`、`<tailnet>`、`ou_example…`、`100.64.0.1`。

## 本机专用文件一览

| 路径 | 里面是什么真值 | 为什么不能进 git | 怎么建 / 怎么恢复 |
|---|---|---|---|
| `docs/windows-hosts.csv` | 同事称呼、飞书 open_id、机名/MagicDNS、Tailscale IP、SSH 用户 | 姓名 + 账号 ID + 内网地址 | `cp docs/windows-hosts.example.csv docs/windows-hosts.csv` 后照 [windows-hosts.md](windows-hosts.md) §3 登记 |
| `dist/windows/` | 离线 SSH 一键包产物（内含真实公钥注释、微软 MSI 二进制） | 公钥注释含「用户@主机名」，MSI 是 6.9 MB 二进制 | `bash tools/windows/ssh-bootstrap/build-package.sh`（见该目录 NOTES.md） |
| `research/` | 平台事实快照（真实 app_id / chat_id / 抓包结论） | 真实应用与群 ID | 需要时按 [../AGENTS.md](../AGENTS.md) 的取证方式重跑，结论再写进正文 |
| `coordination/` | 多 agent 协作的中间产物、审查快照 | 常含真值与半成品结论 | 用完即删；不进仓库避免被当现行文档 |
| `reviews/` | 本地评审报告 | 同上 | 同上 |
| `acceptance/` | 真机验收记录（含真实地址与输出） | 含内网地址/账号 | 需要长期留的证据转写进 `docs/HISTORY.md`（脱敏后） |
| `var/` | bridge 运行期状态（队列、锁、临时文件） | 运行数据 | 由程序自己创建，删掉会自动重建 |
| `var/candidates/` | 知识挖掘候选（`tools/mine_teachings.py` 产出：从本机聊天提炼的候选教材正文 + 证据 event id） | 含聊天内容提炼物与事件 id，属本机私有数据 | 随时可删；重跑 `python3 tools/mine_teachings.py` 重新产出（**accept 才写 KS**，删本机文件不影响已上云条目） |
| `.env` / `.env.*` / `*.env` | 本机凭据（token） | 凭据 | 参照 `.env.example`（若有）或文档里的环境变量说明 |
| `ks-hingin-com.env` | 知识库控制台用的飞书应用凭证（`id` / `secret`） | 真 key；拿到就能冒充应用 | 0600，**只在本机**；部署时只写进服务器的 `/etc/feishu-kb/env`，换应用/换 key 时两边一起换。已由 `.gitignore` 的 `*.env` 兜住 |
| `config.json` | 本机 bridge 配置（`target_open_id`、署名等） | 含账号 open_id | `python3 install.py` 生成；**它属于安装产物，不属于源码** |
| `*.dump` | KS 库全量备份（`pg_dump -Fc`：共享教材正文 + `owner_open_id`） | 大文件，且含正文与账号 ID | 按 `KS-RUNBOOK.md` §5.1 的备份脚本生成；恢复演练见 §8.2，验证完删掉 |
| `knowledge-state.json` | 共享教材客户端降级状态（`consecutive_failures` / `until_ms` / `usage_lost_total`） | 本机运行历史（跑过哪些 claim、什么时候降级） | 客户端自动创建；删掉即重置（下次 claim 重新探一次 KS） |
| `<bridge home>/miner.env` | 本地挖掘用的 LLM 凭证（`MINER_LLM_BASE/MODEL/KEY`，0600） | 真 key；两台机当前复用同一把，换 key 要一起换 | `install` 后手工建（`chmod 600`）；`tools/mine_teachings.py` 启动自动加载，已有环境变量优先。**不要放进仓库目录** |
| `knowledge-pending.jsonl` | 待重放的 usage 计量（`event_ref` + `teaching_ids`） | 含本机事件 id 与教材 id，属于运行数据 | 同上；TTL 24 小时后客户端自己清（`usage_lost_total` 记丢失） |
| `ks.sqlite3` | 历史占位：KS v1 从第一天就用 PG，从未写 SQLite | 一旦出现就是旧快照/误拷，里面有什么说不清 | **不要建**；见到就删（`.gitignore` 的 `*.sqlite3` 已经兜住） |

> `docs/windows-hosts.csv` 是这张表里最关键的一项：`AGENTS.md` §5 要求"动某位同事的机器前先
> `python3 tools/windows_host.py <名字>` 定位"，那条命令读的就是这个文件。**它丢了**就照 example
> 重建一遍（不确定的字段留空，工具会标"未知"而不是瞎猜）。

## 提交前的两条自检

```bash
python3 -m pytest tests/test_repo_hygiene.py -q     # 门禁：跟踪文件里有没有真值
git status --porcelain                              # 别把上面表里的路径 add 进去
```

`.gitignore` 里每一项都对应上表的一行；如果新增了"只在本机"的文件，**先加 ignore，再写文档**，
最后把路径补进 `tests/test_repo_hygiene.py` 的 `LOCAL_ONLY_MUST_BE_IGNORED`——三处一起改，
否则下一次有人 `git add -A` 就会把真值带进提交。
