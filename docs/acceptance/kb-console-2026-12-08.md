# kb-console 验收记录（2026-12-08）

> 脱敏后的真机判据：只有命令、数字与结果，没有地址/账号/正文。
> 设计见 [specs/2026-12-08-personal-knowledge-console-design.md](../superpowers/specs/2026-12-08-personal-knowledge-console-design.md)，
> 部署见 [ops-kb-console.md](../ops-kb-console.md)。

## 已通过（真机，2026-12-08）

| # | 判据 | 结果 |
|---|---|---|
| D1 | 公网 `GET /healthz` | `{ok:true, db_ok:true, ks_ok:true, mode:"prod"}` |
| D2 | 证书校验（`curl` 的 `ssl_verify_result`） | 0（受信） |
| D3 | 公网 `GET /v1/sync` | 404（设备 API 不在公网监听器上） |
| D4 | 未登录 `GET /api/me` | 401 |
| D5 | `GET /auth/login` | 302 到飞书授权页，带 PKCE challenge |
| D6 | 80 端口 | 只回 ACME 校验文件；其余 301 到 https |
| A2 | 网页接口「确认共享」→ 后台投递 → KS 可检索 | 条目落库 `shared`，`ks_link` 为 `ok` 并带 KS id，KS `GET /v1/teachings` 列表里有它，outbox 清空 |
| A3 | 「撤回共享」→ KS 撤回 | 状态回 `private`，`ks_link` 删除，KS 列表不再返回该条 |
| A4 | 审计链 | `confirm_shared: pending→shared`、`unshare: shared→private` 两条，顺序正确 |
| A9 | 卫生门禁 | `pytest tests/test_repo_hygiene.py` 绿 |
| A11 | 跨语言口径 | Go 对 257 行语料逐行一致 |
| — | 同步客户端（经隧道对真控制台） | bootstrap 2 条被接受；拉取 359 条写入缓存；outbox 上报 2 条后清空 |
| A1 | 本机 `teach add` → 控制台 `private` 可见（`client_ref=local:t-xxxx`）→ 下一次同步写回本机缓存 | 通过（经隧道；真机桥 `feishu-bridge knowledge sync --bootstrap` 361 条被接受） |
| A7 | bootstrap 幂等 | 通过（重复执行不新增重复条目，按 `text_hash` 去重） |
| A10 | 忘掉一条 shared → 状态 `rejected`、`ks_link` 删除、KS 该条 `revoked`、本机缓存被墓碑清掉 | 通过 |
| — | 任务执行器（对真控制台） | 建任务 → 领到 → 抓网页 → 上报 1 条候选 → 任务 `done/item_count=1` |

| A5 | KS 停机期间标记仍可用、恢复后补投 | 通过：停 KS → 点共享仍 200，出队队列 1 条、`ks_link=pending`；起 KS 后自动投递，`ks_link=ok`、队列清空 |
| A6 | 缓存只能由同步侧写 | 通过：手工往 `teachings.jsonl` 塞一行 → 下一轮被服务端快照覆盖（行数回到 359） |
| A12 | 链接任务闭环（真执行器） | 通过：建任务 201 → 本机执行器抓取 → 任务 `done`，候选进待确认。**真实飞书文档复跑**：修掉三个 bug 后，同一篇 wiki 文档生成 8 条**通读提炼**的结论（每条带原文链接），任务 `done` |
| A13 | 重复链接与重新导入 | 通过：同链接再提交 → 409 `already_imported`；重新导入 → 201 且 `rejected_old=1`（只清未确认的旧候选） |
| A14 | 任务护栏 | 通过（单测）：非法动作/外部指令当文本/超限截断/失败带可读原因 |
| — | 忘掉传播（本轮修复） | 通过：本机 `teach revert` → 控制台该条变 `rejected`（决策随上报队列发出） |

## 未覆盖（如实记录）

- **A8 的"跨站 POST 被 CSRF 挡"**：单测覆盖；真机没做跨站伪造演练。
- **服务端硬删条目不进同步**：产品里"没有删除"（只标 rejected），所以同步没有墓碑；运维若用 SQL 硬删，
  需要同时清本机 `knowledge-sync-state.json` 的 `snapshot`（本次验收清理就是这么做的）。已写进 ops 文档。

## 附：外部依赖清单

1. tailnet ACL 放行 `tcp:8480`（到 KS 主机）。
2. 放行后在本机 `config.json` 的 `knowledge.console` 段打开同步（本次验收是临时开、验完已恢复关闭）：
   `{"enabled": true, "host": "<KS 主机 tailnet 地址>", "port": 8480}`（文件 0600）。
3. 飞书应用保持「网页应用」能力、回调地址指向控制台域名。


## 2026-12-17 补丁验收：候选导入 ID 撞车

| # | 判据 | 结果 |
|---|---|---|
| P1 | 跨文件同 `candidate.ID` 不再互相顶掉 | 通过：`go test ./internal/admin` 新增 `TestSameCandidateIDInDifferentFilesIsNotDropped`；`client_ref=cand:<file>#<id>` |
| P2 | 导入幂等，且不复活已 rejected 文本 | 通过：`go test ./...`；`ImportItem` text_hash 判重覆盖全部状态 |
| P3 | 重新导入本地 861 条候选 | 通过：`total 861 / created 492 / existing 369 / invalid 0`；控制台 `pending 27 / shared 835 / rejected 9` |
| P4 | 链接任务链（任务→bridge 领取→执行→上报 pending） | 通过：探针任务 `claimed→running→done (2 items)`，产生 2 条 pending；探针已清理 |
| P5 | 同步追上且 pending 不下发 | 通过：`last_rev=973`、`cached=835`、`teachings.jsonl=835`；27 条 pending 不在缓存 |
| P6 | 控制台新 release 健康 | 通过：`202612171217` active，`/healthz` 三真；PG 备份已留 |

已知边界：`knowledge mine` 仍只有手动入口、产物只落本机 `var/candidates`，不会自动进控制台；「待确认」只来自链接任务或 `kb-console-admin import-candidates`。
