# 知识从 feishu-bridge-agent 到 KS：现状链路

> **2026-12-08 更新**：这份"现状链路"已经被 [kb-console](ops-kb-console.md) 取代——
> 本地教材不再是真身（是缓存）、写 KS 只剩控制台服务端一条路、文档/表格/闲聊候选统一走「链接任务」。
> 本文只作为**历史链路说明**保留：`tools/import_doc.py`、`tools/import_sheet.py`、`tools/review_candidates.py`
> 的**人用命令入口已删除**（模块函数保留给测试与执行器复用），`teach share/unshare/shared` 也已删除。



> **2026-12-18 更新**：历史问答的自动挖掘已接上——bridge 每 24h 在 service tick 里跑
> `knowledge_mining.tick`，`value_score>=min_score` 的候选以 `state=pending` 上报控制台「待确认」
> （独立 `knowledge-mine-outbox.jsonl`，不进 `teachings.jsonl`/prompt）；配置与排障见
> [CONTRACTS.md](../CONTRACTS.md)「个人知识库」与 [ops-kb-console.md](ops-kb-console.md) §5.6。
> 下面 §8 的"挖掘没有定时器"是 2026-12-08 的历史状态，已不再成立。

> 本文只写**顺序与判定点**：一条知识在哪个进程、由谁判定、落到哪个文件/表、失败时去哪。
> 字段上限、错误码、预算、身份契约的**权威定义**不在这里复制——见
> [CONTRACTS.md](../CONTRACTS.md)「共享教材（KS）」一节；KS 后端契约与协议细节在本地协调目录
> `coordination/feishu-kb-20261125/` 的四份文档（`KS-SPEC` / `KS-PROTOCOL` / `KS-IMPLEMENTATION` / `KS-RUNBOOK`）。
> 本文的用途：给「个人知识库控制台」的设计做现状基线（§6 是动机清单）。

一句话：**今天只有一条路径会产生"本地真身"（私聊教学），只有一条路径会写 KS（人审 accept / teach share），
两条路径在"人"这一层是断开的**——私聊教的不会自动成为候选，候选 accept 了也不会回到本地真身。

---

## 1. 全景

```
   飞书私聊（本人 @ 自己）
        │  ① 正常采集管道（不是特例入口）
        ▼
   bridge service ── route_self_chat 准入 5 条 ──► 事件（self_intent=infer）
        │                                              │
        │                                    bridge agent（回话端，一次性进程）
        │                                              │ 判"这是教材"→ 答复 JSON 的 teach
        │                                              ▼
        │                                    consumer_runtime.add_teaching
        │                                              │  feishu-bridge teach add --message-id
        │                                              ▼
        │                                    teach.py（append-only + flock + 幂等）
        │                                              ▼
        │                              <home>/teachings.jsonl   ★ 本地真身
        │                                              │
        │                         （人显式）feishu-bridge teach share <名称|t-id>
        │                                              ▼
        │                              shared_teach.share_teaching
        │                                              │ POST /v1/teachings（身份只在请求头）
        │                                              ▼
        └───────────────────────────────────────►  KS（PG）  ★ 共享副本

   飞书文档 / 表格 / 历史问答
        │  import_doc / import_sheet / knowledge mine --apply
        ▼
   var/candidates/*.jsonl（候选，人审前不落 KS、不落真身）
        │  tools/review_candidates.py accept（唯一人工出口）
        └──────────────────────────────►  KS（PG）   ← 注意：不写 teachings.jsonl
```

---

## 2. 路径 P1：私聊教学 → 本地真身

| 环节 | 事实 |
|---|---|
| 入口 | **没有专用入口**。教材私聊走正常采集管道（`bridge/service.py:284-286`），在 `details` 生成事件之前由 `route_self_chat`（`bridge/service.py:729`）做唯一一次分流 |
| 准入（账本判断，非语言判断） | 会话 = 已启用的教材私聊；发送者 = 本人；@ 本人；`create_time` 晚于启用时刻；`message_id` 未被处理过（`bridge/service.py:746-767`） |
| 语义判断 | 交给模型（`self_intent=infer`）。模型判"这是教材"就在答复 JSON 里给 `teach` 对象；判"作废某条"给 `teach_revert`（prompt 见 `agent_prompt.py:593-608`） |
| 落盘 | 消费者 `add_teaching`（`consumer_runtime.py:487`）→ `feishu-bridge teach add --kind … --text … --message-id …` → `teach.py:add_from_model`（`bridge/teach.py:383`） |
| 幂等键 | `message_id`（同一条消息重复处理不会记两条，`bridge/teach.py:351`） |
| 文件 | `<home>/teachings.jsonl`，0600，只追加，`flock`（`bridge/teach.py:101,197`）；单条 ≤500 字、上限 200 条（`:23-24`） |
| 记录 | `v,op,kind,expose,text,name,at_ms,message_id,reply_to,ref,by,id,rev`；`op ∈ add/rename/disable/supersede`，状态由重放得出（`:209-291`） |
| 撤回 | `teach revert` 只是**追加一条 disable**，历史永远留着——没有删除入口 |
| 派生索引 | `<home>/memory.sqlite3`：只存 `id/kind/分词`，**不含正文**（`bridge/memory.py:119-125`），删了可重建 |

## 3. 路径 P2：本地真身 → KS 共享副本（显式动作）

`feishu-bridge teach share <名称|t-id> [--i-know|--make-say] [--source …] [--yes]`（`bridge/cli.py:1456`）

1. **定位**：`live_entry_id` 只认仍生效的条目；已撤回的拒绝。
2. **可见档校验**：本地 `expose=know`（只能自己知道）要按 `say` 共享，必须显式 `--make-say`（`cli.py:1483-1487`）。
3. **本地校验**：`shared_teach.validate_share_request`（`bridge/shared_teach.py:949`）——正文归一化后 ≤500、name ≤16、scope 只 `company`。**不合法 → exit 2，一个字节都不发，也不进重放队列**（同 payload 重放永远 400）。
4. **人工确认**：先把正文、类型、可见档、scope、来源打印出来，再 `y/N`；**非 TTY 必须 `--yes`**（"分享会让内容离机，不能靠默认动作发生"，`cli.py:1510-1516`）。
5. **发送**：`shared_teach.share_teaching`（`bridge/shared_teach.py:1090`）→ `POST /v1/teachings`。请求体**不带任何身份字段**（`owner_open_id` 由 KS 从请求头取；带了只会多一个来源）。新建 `201`；同 scope 同 `text_hash` 已存在 → `200 deduped=true`。
6. **失败语义**：
   - KS 不可达 / 5xx / 429 → 写 `<home>/teach_pending.jsonl` 并 **exit 4**；恢复后 `teach share --replay` 重放（成功删行、失败留行并累计 `attempts`）；
   - 参数问题 → **exit 2**，不进队列（毒行不养）。
7. **不改本地**：分享不改 `teachings.jsonl` 一个字。

撤回：`teach unshare k-…`（`cli.py:1564`）→ `POST /v1/teachings/{id}/revoke`，任一人可撤、即时生效；`not_found` 说明已被别人撤过（exit 4）。

## 4. 路径 P3–P5：文档 / 表格 / 闲聊 → 候选 → KS

| 来源 | 生成器 | 产物 | 是否调模型 | 是否写 KS |
|---|---|---|---|---|
| 飞书文档 | `tools/import_doc.py` | `var/candidates/ks-doc-<slug>-<date>.jsonl` | 是（分块 1200 字 / 重叠 100） | **否**（只读文档） |
| 飞书表格 | `tools/import_sheet.py` | `var/candidates/ks-sheet-*.jsonl` | 否（纯规则，一行一条） | **否** |
| 历史问答 | `feishu-bridge knowledge mine --apply`（`cli.py:1649`） | `var/candidates/ks-mine-<date>.jsonl` | 是（每 20 问一次） | **否** |

三条纪律（写在各生成器 docstring 里，逐条可查）：

1. 生成器只读源，**写 KS 只有一个人工出口**；
2. 机密/PII/敏感业务三重过滤（整篇 → 分块 → 候选层），命中就拒绝且不回显正文；
3. 统计里只有计数/长度/ref，**没有正文**。

**人审出口**：`tools/review_candidates.py`（`list / show / accept / reject / reconcile`）

- `accept` 前把过滤器再跑一遍（候选文件可能被人手改过）；
- 写库复用 `bridge/shared_teach.share_teaching`（`tools/review_candidates.py:477`），**不新写第二套 HTTP**；
- **它只写 KS**：候选行被标成 `status=accepted` + `ks_id`，但 `teachings.jsonl` 里不会出现这条（`tools/review_candidates.py:5-9,438-490`）。
- 候选分档：`recommended / backlog / blocked / duplicate / near_duplicate / accepted`，条目级质量分 K（`bridge/knowledge_quality.py`）与源级 ROI（`var/roi/*.json`）是两把尺子，不混用。

## 5. 反向：KS → agent（claim 时注入）

`events claim` 是**唯一热路径调用者**（`feishu-bridge events claim` 一次一个短命进程）：

1. 本地：`teach.py` 重放 → active 条目 → `memory.retrieve`（准则必给，资料检索，预算内截断）；本地条目的 `localHash` 随请求上行，避免远端重复注入。
2. 远端：`shared_teach.gate` 判这一轮发不发（熔断/半开/节流）；`POST /v1/retrieve`，**一次最多 12 条 query**（`claim.py:39`），`budget_ms = 300/320`，read 400ms；claim 内 KS 总预算回环 700ms / 非回环 4000ms（`shared_teach.claim_budget_ms`）。
3. 合并：远端条目 id 加 `ks:` 前缀混进 `charter`（原则/风格）与 `notes`（资料），渲染层按前缀拆段（`claim.py:14,250-271`）。
4. 计量：把**真正注入的远端条目**按 `event_ref → teaching_ids` 先写 `<home>/knowledge-pending.jsonl` 再 `POST /v1/usage`；HTTP 200 即删行，失败留行下一轮重放（`claim.py:480-517`）。当前只在 `phase=injected` 上报。
5. 任何一步失败都**不许让 claim 失败**：远端拿不到就纯本地（"回答不受影响"是这条链最硬的一条）。

## 6. 身份与数据边界

- 身份三处来源：`<home>/config.json` 的 `target_open_id`（谁是 master）、`status.json` 的 `identity.openId`（当前登录身份）、`config.json` 的 `knowledge.label`（机器标识）。
- 上报 KS 只靠两个请求头：`X-KS-Open-Id` + `X-KS-Label`，服务端要求**配对命中白名单**（按机器授权，不是按人）；无 token、无口令，v1 认证实际由 tailnet/SSH 通道承担。
- KS 侧 owner 强制 = 请求头身份；body 里带身份 → `400 identity_in_body`。
- 去重：`(scope, text_hash) WHERE status='active'` 部分唯一索引（`knowledge/internal/schema/schema.go:76`）。
- 数据边界：正文离机、落云主机 PG；**能登那台机器（root / 快照 / 云控制台）就能读**。本地真身与 `memory.sqlite3` 都不进 git。

## 7. 失败矩阵（摘要，权威在 CONTRACTS）

| 情况 | 客户端动作 | 计熔断 |
|---|---|---|
| read 超时 / RST / 连接被拒 | 丢远端，纯本地 | 是 |
| 坏 JSON / 顶层非对象 | `bad_response`，不重试 | 是 |
| 单条缺字段/类型错 | 单条丢弃，不整批丢 | 否 |
| `400`（bad_request / identity_in_body 等） | 不重试，notify 一次 | 否 |
| `401` / `403` | 401 停用 24h，403 停用 15min 并探 `you_allowed` | 否 |
| `413` / `429` | 不重发 / 停 1s | 否 |
| `500` / `503` | 纯本地，等恢复 | 是 |
| `norm_impl_hash` 不符 | 继续检索、停报 usage，报告标 `stale` | 否 |

## 8. 现状的五个断点（控制台要解决的正是这些）

1. **accept 直写 KS、不写本地真身** —— 共享副本存在，本地却没有这条；与"本地真身 + KS 副本"相反。
2. **候选没有聚合视图** —— 861 行散在 16 个文件；`review_candidates.py` 超过一个候选文件就强制 `--file`，今天基本没法逐条过。
3. **挖掘没有定时器** —— `mine_incremental` 有水位与 24h 节流，但 `service.py` 里没有 `tick`；全仓唯一调用点是手动 CLI。
4. **没有"确认"这个状态** —— 教材一写就 active；候选只有文件里的 `status` 字段，且与 KS 的 active/revoked 是两套词。
5. **没有任何界面** —— KS 服务端零 UI，bridge 只有 CLI，DSH 插件只有一条收件箱 dock；"我有什么 / 别人有什么 / 我确认过什么"只能靠四条命令拼。

## 9. 判据（可复跑）

```bash
feishu-bridge teach status                      # 本地真身：rev / 条数 / memory 索引状态
feishu-bridge knowledge whoami                  # 上报身份：open_id / label / endpoint
feishu-bridge knowledge status --json           # 远端可用性 / 本轮注入了什么 / 下一步
feishu-bridge knowledge report --json           # 六数三信号
python3 -m pytest tests/test_teach.py tests/test_knowledge_client.py -q
bash tools/check-ks.sh                          # PENDING/SKIP ≠ 绿，退出码 3
```
