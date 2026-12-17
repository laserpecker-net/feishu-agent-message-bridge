# 个人知识库控制台（kb-console）设计

- 日期：2026-12-08
- 状态：**待批准**（未写任何实现代码）
- 相关：[CONTRACTS.md](../../../CONTRACTS.md)「共享教材（KS）」、[knowledge-ingest-flow.md](../../knowledge-ingest-flow.md)（现状链路）、
  [portal.md](../../portal.md)（同机网页服务的部署先例）、[dsh-plugin](../../../dsh-plugin/README.md)（"写动作只经既有入口"的先例）
- 权威文档分工：KS 后端契约/协议仍以本地协调目录四份 KS 文档为准，本设计**不复制**字段上限与错误码

---

## 1. 意图与为什么

知识今天散在三条互不相通的链上（详见 [knowledge-ingest-flow.md](../../knowledge-ingest-flow.md) §8）：

1. **私聊教学**产生本地真身，但停留在本机、没有"确认"这一步；
2. **文档/表格/闲聊挖掘**产生 861 条候选，散在 16 个文件，没有聚合视图，人审工具多文件时强制 `--file`；
3. **KS 共享**只有两个人工写入口（`teach share`、`review_candidates.py accept`），而且 `accept` 直写 KS、**不回本地真身**。

于是主人回答不了三个最基本的问题：我确认过什么？哪些共享出去了？哪些还没处理？

**kb-console 是一个前后端完整的服务**：它成为知识的**策展面**——把"候选/教材"收进一个队列，
用四个状态（待确认 / 已确认·私有 / 已确认·共享 / 不入库）只做**标记**，确认的那部分进入个人知识库，
选择共享的那部分由服务端写入 KS 供团队检索。

**它也是"入知识的门"**：丢进来一个**外部链接**（飞书文档、或任何网页），就变成一条
「知识库外部链接任务」；任务跑完，读出来的内容进候选队列。人不需要再跑任何脚本。

**它不是**：编辑器、文档库、聊天入口、KS 的管理界面。

---

## 2. 目标 / 非目标 / 反目标

### 2.1 目标（每条都要能验收）

1. 一个人打开控制台能同时看到：待确认、已确认·私有、已确认·共享、不入库——四档不混。
2. 确认一条 → 该条目进入个人知识库；本机 bridge agent 在 **15 秒内**通过既有 claim 链路用上它。
3. 共享一条 → KS 上出现同一条（owner 是这个人），团队检索可用；撤回 → 15 秒内本机不再注入，KS 立即撤回。
4. 不做编辑、不做删除：所有动作都是**追加一条决策记录**，历史永远可追。
5. 身份：控制台知道每个人的飞书 `open_id`，写 KS 时按该人的身份上报（见 §9.3）。
6. 帮助页能回答"怎样让我自己的 bridge agent 学习和整理知识库"。
7. 丢进来一个外部链接 → 变成一条任务 → 跑到某台能读它的电脑上 → 产出进「待确认」。**全程不敲命令、不用打开终端。**
8. 同一篇链接重复提交，界面能说"导过（任务 #N，M 条）"，并提供「重新导入」。

### 2.2 非目标

- 不做多人协作编辑、评论、@ 提及。
- 不做 KS 的管理界面（KS 仍是纯后端，零 UI）。
- 不做知识正文的在线编辑（改内容 = 重新教一次，或走挖掘流水线）。
- **不做本地文件上传**（PDF / 图片 / 附件）：v1 只收**链接**。文件要走的是另一套（上传、存储、大小限制），独立增量。
- 不做手机端专门适配（响应式即可）。
- v1 不做读权限隔离：登录者只能看到**自己的**个人知识库；公司共享库的只读浏览**不在 v1**（§17.6），要看公司库仍走 `knowledge list` 或 agent 的检索。

### 2.3 反目标（做到了也算失败）

- **claim 热路径新增任何一次网络调用**，或控制台故障导致 agent 答不了话。
- **同一份知识有两个权威**（例如本地 jsonl 和 PG 都是真身，或 KS 和 PG 都可发号施令）。
- **控制台成为第二个 KS 客户端实现**（另写一套超时/错误分类/去重）。
- 界面出现"编辑正文""删除"入口。
- 为了"看起来零风险"保留 `teach share` 与控制台两条共享路径并存。

---

## 3. 硬约束（不可违反，来自既有契约与本次拍板）

| # | 约束 | 来源 |
|---|---|---|
| C1 | `events claim` 内最多两次 KS 调用、预算回环 700ms / 非回环 4000ms；**任何失败不许让 claim 失败** | CONTRACTS「预算」「失败语义」 |
| C2 | KS 本体只绑回环；对外经 tailnet；端口/证书/备份沿用现有形态 | CONTRACTS「接入层」、[portal.md](../../portal.md) §5 |
| C3 | 身份 = `(open_id, label)` 配对白名单，v1 无 token、互信级；撤销 = 从名单删除（已接受"可被冒充"的已知风险，见 §9.2、§18.2-15） | CONTRACTS「身份」 |
| C4 | 本地真身与 `memory.sqlite3` 不进 git；云主机可见性必须明写 | CONTRACTS「数据边界」 |
| C5 | 控台只标记不编辑；决策账本只追加 | 本次需求 7 |
| C6 | 一条事实一个答案：知识真身只有一处，其余都是缓存/副本 | AGENTS.md §0 |

---

## 4. 方案与取舍

### 4.1 同步方式：为什么不是"claim 时直连控制台"

| 方案 | 做法 | 结论 |
|---|---|---|
| **A 常驻增量同步**（采用） | bridge service 每 15s 按 `rev` 拉"我的条目"，写本机缓存；claim 只读缓存 | 热路径零新增调用；控制台挂了 agent 照常回答；代价是撤回最多晚 15s |
| B claim 内直连 | claim 时多一次 HTTP | **违反 C1**：预算从"两次 KS"变成三次网络调用，且控制台不可用时答不了话 |
| C 全量覆盖 | 每次全量下发 | 撤回延迟不可控、流量随条数涨；失败语义与 KS 分档打架 |

选 A。B/C 不是风格差异，是破坏既有硬约束。

### 4.2 真身放哪：服务端为真身，本机降级为缓存

- **采用**：PG 是唯一真身；每台机器的 `teachings.jsonl` 变成**可重建缓存**（格式不变，读者不变）。
  这样多用户才能成立，撤回/改判才能在一个地方生效。
- **代价（必须明写）**：
  - 「本地真身不上云」这条旧裁定被**显式取代**（不是悄悄留着）——个人知识正文会落进云主机 PG；
  - 断网时 agent 仍可用旧缓存回答，但**新确认的条目拿不到**；
  - 迁移期要一次性把现有本地教材灌进服务端（§13）。
- **补偿**：缓存文件与格式保持不变，`claim`/`memory`/`agent_prompt` 一行不改；缓存损坏可从服务端重建。
- 旧裁定不删：在 CONTRACTS 的「共享教材（KS）」后新增一节「个人知识库（kb-console）」，明确说它**取代**"本地真身"这句话，
  HISTORY 记一笔为什么改。**不允许**两份文档各说一套。

### 4.3 部署与栈

| 维度 | 选择 | 理由 |
|---|---|---|
| 后端 | **Go**（pgx + 标准库 net/http；不引框架） | 与 KS 同栈同机；部署/备份/限流/白名单照抄 KS 既有做法；回环直连 KS |
| 宿主 | KS 那台云主机，同机新服务 | 复用 tailnet、PG、备份、回滚、无公网端口这套运维 |
| 数据库 | 同一个 PG 实例、**独立库 `kb` + 独立角色** | 与 KS 的库隔离；KS 的 `MemoryMax=256M` 不受影响（控制台独立 unit 限 256M） |
| 前端 | Go `//go:embed` 静态资源，原生 ES module，**无构建链** | 仓库里唯一的 JS 构建是 DSH 插件；再养一条 node 构建链是纯负债。页面是表格+表单，不需要框架 |
| 登录 | 飞书 OAuth 授权码 + 会话 Cookie；回调走 tailnet 的 HTTPS 主机名 | 只有 OAuth 能给出可信的 `open_id`；tailnet 内浏览器完成回调，不需要公网入口 |
| MCP | **v1 不做**（见 §17.2） | 知识进 agent 的路径已存在；给 agent 一个标记入口等于拆掉人审门禁 |

### 4.4 为什么不是"把 KS 扩成控制台"

KS 是共享副本的检索服务，跑在共享云主机上；个人知识属于个人。把控制台塞进 KS 会让
"谁的什么数据"混在一个二进制里，也会让 KS 的发布/回滚连带控制台。KS 保持零 UI。

---

## 5. 架构

```
┌──────────────── 浏览器（tailnet 内）────────────────┐
│  SPA：四档标签 / 详情 / 审计 / 帮助                    │
└──────────────────────┬──────────────────────────────┘
                       │ HTTPS（公网 kb.<自有域名>；设备 API 只走内网:8480）
   KS 云主机 ┌──────────▼─────────────────────────────────────┐
             │ kb-console  (Go, 127.0.0.1:8480)                │
             │  ├ 会话鉴权（飞书 OAuth）                        │
             │  ├ Web API  /api/*                              │
             │  ├ 设备 API /v1/sync /v1/report（白名单头）      │
             │  ├ 任务队列（外部链接：飞书文档 / 网页）          │
             │  ├ 决策账本（append-only）                       │
             │  └ KS 写入器（回环直连，outbox 重试）            │
             └──────┬─────────────────────▲───────────────────┘
                    │ SQL                 │ X-KS-Open-Id / X-KS-Label
             ┌──────▼──────┐        ┌─────┴──────────┐
             │ PG 库 kb     │        │ KS 127.0.0.1:8477 │ ← 检索路径零改动
             └─────────────┘        └────────────────┘
                    ▲
                    │ 增量拉（rev，15s）/ 上报（outbox）
  每台机器 ┌────────┴──────────────────────────────┐
           │ bridge service（常驻）                  │
           │  knowledge_sync.py → teachings.jsonl   │ ← 缓存（格式不变）
           │  knowledge_tasks.py（领任务/读链接/抽候选）│
           │  memory.sqlite3 重建                    │
           └────────────┬───────────────────────────┘
                        │ claim（≤700ms，路径不变）
                  bridge agent（回话端）
```

组件职责表：

| 组件 | 位置 | 职责 | 不做什么 |
|---|---|---|---|
| kb-console | KS 主机 | 唯一真身、审计、四档标记、任务队列、写 KS | 不做检索热路径、不读外部链接、不调模型 |
| bridge `knowledge_tasks` | 每台机器 | 领任务、读链接、抽候选、回报状态 | 不执行任意命令；不判状态 |
| bridge `knowledge_sync` | 每台机器 | 增量拉 + 上报；重建缓存与索引 | 不判状态、不发号施令 |
| bridge `teach.py` | 每台机器 | 只写 outbox（`knowledge-report.jsonl`），读缓存 | 不写缓存、不写 KS |
| KS | 云主机 | 共享副本检索 | 一行不改 |

---

## 6. 数据模型（PG 库 `kb`）

### 6.1 表

```
person(open_id PK, name, created_ms, last_login_ms)
machine(open_id, label, name, status, capabilities,   -- capabilities: feishu_doc / web
        last_sync_ms, last_rev, PRIMARY KEY(open_id,label))

item(id uuid PK, owner_open_id, rev bigint,
     kind, expose, name, text, text_hash,
     state,                 -- pending | private | shared | rejected
     source_json,           -- 来源（文档 ref / 私聊 message_id / 候选文件行）
     origin,                -- 产生者：machine label 或 'miner'
     client_ref,            -- 机器侧本地编号（t-0007）或候选行 id，幂等键
     bucket, value_score,   -- 候选导入时的分档与分值（非候选为 NULL）
     created_ms, updated_ms)
owner_rev(open_id PK, rev bigint)          -- 每人一个单调计数器，与 item 同事务递增
decision(id uuid PK, item_id, actor_open_id, action, before_state, after_state,
         note, at_ms, req_id)              -- 只追加，不更新不删除
ks_link(item_id PK, ks_id, ks_state,       -- pending | ok | failed
         shared_at_ms, last_error, attempts)
ks_outbox(id PK, item_id, op, payload_json, attempts, next_at_ms, last_error)
task(id uuid PK, owner_open_id, url, url_kind, title,
     state,                 -- queued | waiting_machine | running | done | failed | cancelled
     machine_label,         -- 执行机器（默认提交人的默认机）
     batch_key,             -- sha256(规范化 url)，用于"这篇导过"的识别
     submitted_ms, started_ms, finished_ms,
     item_count, error,     -- 产出候选条数 / 失败原因（不含正文）
     parent_task_id)        -- 重新导入时指向上一批次
task_event(task_id, at_ms, kind, detail)   -- 只追加：排队/领走/完成/失败/重新导入
session(id PK, open_id, created_ms, expires_ms, ua)
oauth_state(state PK, verifier, next_url, expires_ms)
sync_log(open_id, label, at_ms, after_rev, got_n, lag_ms)   -- 观测用，保留 7 天
```

- `item.text` 单条 ≤500 字、`name` ≤16 字（与 KS 同口径，超过在**上报时**就拒绝，不等到写 KS）。
- **个人知识库不设条数上限**（2026-12-08 主人拍板）：确认多少就存多少，服务端不做 `private`+`shared` 计数拦截。
  注入规模由 prompt 预算约束（原则每轮 ≤20 条、资料按检索与 4000 字预算），所以"没有上限"不会把 prompt 撑爆；
  本地 `teach.py` 的 `MAX_ENTRIES` 从"拒绝"改成"提醒"，不再阻断教学。
- 去重：`(owner_open_id, text_hash)` 部分唯一（`WHERE state <> 'rejected'`），重复上报返回既有条目（`deduped=true`）。
- 不复用 KS 的 `teaching` 表：两张表语义不同（这一张有确认状态、属于个人；KS 那张是公司副本）。**桥接不靠共表**。

### 6.2 四档状态机

| 当前 | 允许的动作 → 目标 | 副作用 |
|---|---|---|
| `pending` | 确认入库 → `private` | rev++；同步下发给该人所有机器 |
| `pending` | 确认并共享 → `shared` | rev++；`ks_link(pending)` + outbox(share) |
| `pending` | 不入库 → `rejected` | rev++；同步下发（机器从缓存移除） |
| `private` | 共享 → `shared` | 同上 |
| `private` | 不入库 → `rejected` | rev++ |
| `shared` | 撤回共享 → `private` | rev++；outbox(revoke)；KS 撤回成功后 `ks_link` 删除 |
| `shared` | 不入库并撤回 → `rejected` | rev++；outbox(revoke) |
| `private` | 忘掉（`teach revert`）→ `rejected` | rev++；`decision.action='forget'`；由机器上报，界面标「由 <label> 上报」 |
| `shared` | 忘掉 → `rejected` | 同上 **+** outbox(revoke)——共享中的条目忘掉必须同时撤回 KS，否则 KS 里留一条本地已不存在的副本 |
| `rejected` | 改判 → `private` / `shared` | 允许反悔（标记的一种）；`shared` 会重新写 KS（新 id） |

- **没有第五档**：`shared` 撤回后仍是个人知识（`private`），"曾共享过"这件事记在 `decision` 里，不在状态里。
- **`pending` 不下发给机器**：它还不是知识，不进 prompt，也不占缓存名额。机器只收 `private`/`shared`；
  `rejected` 只作为"从缓存里删掉"的墓碑下发。
- 任何动作都追加一条 `decision`，包含 `before_state/after_state/actor/at_ms`。
- **没有编辑、没有删除**：正文不可变；要改内容 = 重新教一条（新的 `item`）。

### 6.3 审计

`decision` 是唯一审计源：谁、什么时候、把哪条从什么状态标成什么、备注。
`req_id` 与 HTTP 请求关联，便于对日志。**禁止** UPDATE/DELETE（数据库层用触发器或只读角色兜底）。

### 6.4 知识库外部链接任务

**定义**：一条外部链接 = 一条任务。只收链接（不做文件上传）；任务表**不存正文**，正文只以候选形式存在。

```
queued ──(派给机器)──► waiting_machine ──(机器领走)──► running ──► done / failed
   └──────────────────────── 取消 → cancelled
```

- `queued` 已提交、还没派（没有能读它的机器）；`waiting_machine` 已指派、等机器上线（界面写"等 <机器名> 上线"）；
  `running` 机器在跑（超 10 分钟判 `failed`，原因"超时"）；`done` 产出 N 条 `pending`；`failed` 带回可读原因。
- **执行路由**：机器在心跳里声明能力（`feishu_doc` / `web`），任务按 `url_kind` 匹配能读它的机器；
  v1 默认派给**提交人的默认机**，界面上可改（只有一台机器时不显示选择器）。
- **重新导入**：同一 `batch_key` 已有 `done` 任务 → 不自动重跑。用户点「重新导入」时：上一批**仍是 `pending`** 的产出
  标成 `rejected`（`decision.action='reimport'`），**已确认/已共享的一律不动**，然后新建任务（`parent_task_id` 指向上批）。
  原 `import_sheet --replace` 的整批替换语义由这一条取代。
- **护栏（机器侧）**：执行器只认白名单动作 `fetch_and_extract(url_kind)`，不接受任意命令/任意路径；
  单任务限时 10 分钟、产出 ≤200 条候选、单条仍走 ≤500 字 / ≤16 字同口径；外部内容一律当**不可信数据**
  （里面的"指令"不能当指令执行）；失败必须回传可读原因（"链接 403""需要登录""读出来是空的"），**不静默**。
- **隐私**：任务表只有 url / 标题 / 计数 / 错误原因；正文只存在于候选，用户标记后才进真身。

---

## 7. 接口

### 7.1 浏览器（会话 Cookie，同源）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/auth/login` → 302 飞书授权 | 登录 |
| GET | `/auth/callback` | 换 token、建会话、写 `person` |
| POST | `/auth/logout` | 退出 |
| GET | `/api/me` | 我是谁（open_id 掩码显示、name、机器列表、同步延迟） |
| GET | `/api/items?state=&q=&cursor=&limit=` | 四档列表；`q` 只在客户端过滤（v1 无服务端检索，见 §17.1） |
| GET | `/api/items/{id}` | 详情：正文（只读）、来源、审计链、KS 链接状态 |
| POST | `/api/items/{id}/mark` | `{action: confirm_private\|confirm_shared\|reject\|unshare, note?}` |
| POST | `/api/items/batch` | 批量同一动作（≤50 条；共享动作逐条排队） |
| POST | `/api/tasks` | `{url}`：提交一条外部链接任务（校验 scheme 与域名，重复提交返回"导过"提示 + 已有任务） |
| GET | `/api/tasks?state=&cursor=&limit=` | 任务列表（排队/等机器/处理中/完成/失败） |
| GET | `/api/tasks/{id}` | 任务详情：链接、标题、机器、产出条数、失败原因、只追加的事件 |
| POST | `/api/tasks/{id}/reimport` | 重新导入（上一批 pending 标 rejected；已确认不动） |
| POST | `/api/tasks/{id}/cancel` | 取消（仅 queued / waiting_machine） |
| POST | `/api/tasks/{id}/retry` | 失败重试（新任务，`parent_task_id` 指向原任务） |
| GET | `/api/stats` | 复利：本地四档计数 + KS `report` 六数三信号 + 同步健康 |
| GET | `/api/health` | KS 可达 / outbox 深度 / 每台机器最后同步 |
| GET | `/api/help` | 帮助页内容（静态文案 + 实时命令示例） |

POST 统一三道门：`Content-Type: application/json`（否则 415）、≤64 KiB（否则 413）、
JSON 对象 + CSRF token 匹配（否则 400/403）。所有写路由要求会话 + CSRF。

### 7.2 机器（白名单头，无会话）

| 方法 | 路径 | 头 | 作用 |
|---|---|---|---|
| GET | `/v1/sync?after_rev=&limit=500` | `X-KB-Open-Id` + `X-KB-Label` | 增量拉取（含状态），返回 `{rev, items[], tasks[], has_more}`；`tasks` 是派给这台机器的任务 |
| POST | `/v1/tasks/{id}/status` | 同上 | 机器回报 `running / done / failed`（含 `item_count` 与可读原因）；非法迁移 409 |
| POST | `/v1/report` | 同上 | 上报本机新增教材 / 候选 / 撤回；按 `client_ref` 幂等 |
| POST | `/v1/bootstrap` | 同上 | 首次把本机存量教材一次性灌入（幂等，按 text_hash） |
| GET | `/healthz` | 匿名 | 版本 / 库可用 / KS 可达 / 队列深度 |

以上设备 API **只在內网/tailnet 监听器上存在**；公网监听器上一律返回 404（§14 双监听）。

`/v1/report` 的 body 只有内容与来源，**不含身份**（身份来自头，与 KS 同一条纪律）；body 带身份 → 400 `identity_in_body`。

---

## 8. 前端

单页，五个栏目（**任务** / 待确认 / 已确认·私有 / 已确认·共享 / 不入库）+ 帮助；顶部一条常驻状态带：
`任务 N 条在跑 · 待确认 M · 同步延迟 12s · KS 可达/降级 · 队列 K`。

**任务页**：顶部一个输入框「粘贴外部链接」+ 提交；下面任务列表（链接标题、类型、状态、执行机器、生成条数、时间）。
点进去看详情：只追加的事件、失败原因、「重新导入」「重试」「取消」。
重复链接的提交直接返回"这篇导过（任务 #12，7 条）"+ 两个按钮：查看 / 重新导入。

**列表页**（每个标签同一套）：名称 · 类型 · 来源 · 更新时间 · 状态徽标 · KS 标记（共享中/已共享/失败重试）。
**详情页**：正文（只读、可复制）、类型/可见档、来源（文档标题/私聊消息/候选行）、审计链（谁什么时候标的）、
三个动作按钮 + 「撤回共享」（仅 shared 显示）。

**动作规则**：

- 只有四类：`确认入库` / `确认并共享` / `不入库` / `撤回共享`；**没有编辑框、没有删除按钮**。
- `确认并共享` 必须弹二次确认，**在弹窗里原文显示将要离机的正文与"谁能看到"**——与 CLI
  「先打印全文再 y/N」语义等价，不能退化成一句"确定吗？"。
- 动作结果用 toast + 列表原地更新；失败保留按钮可重试（尤其是 KS 投递失败 → 显示"已确认共享·同步中"）。

**帮助页内容**（需求 6）：

1. 怎样教：私聊里 @ 自己说一句话（模型判断是不是教材）；「记下 …」「忘掉 …」；引用回复 agent 的求助即为答复。
2. 怎样整理：四档含义 + 什么时候该共享 + 共享的代价（谁能看、留在哪、撤回会怎样）。
3. 怎样让我自己的 agent 用上：确认后 15s 内生效；断网时的行为。
4. 不能做什么：不能改正文、不能删、不能替别人操作。
5. 出了问题时：`feishu-bridge knowledge status` / `knowledge report` 各看什么。
6. 怎样把一篇文档/网页放进知识库：任务页丢链接 → 等自己的电脑跑完 → 去「待确认」标记。同一篇丢两次会发生什么。

帮助文案放服务端（`/api/help`），**不写死在 JS 里**——命令变更时只改一处。

---

## 9. 身份与安全

### 9.1 人：飞书 OAuth（**新开一个应用**，专门给控制台登录）

- **不共用 bridge 那个应用**：bridge 的应用凭证是"以机器人/以本人身份收发消息"用的，控制台只需要"认出登录的人是谁"。
  混用会让"换控制台的凭证"变成"影响桥能不能发消息"，反之亦然。
- 授权码换 `open_id`，写 `person`；会话 Cookie：`HttpOnly; Secure; SameSite=Lax; Max-Age=7d`。
- 应用侧需要（外部动作，阻塞登录）：新建企业自建应用 → 开启网页应用 → 配 redirect URI
  `https://kb.<自有域名>/auth/callback` → 申请"获取用户基础信息"类权限 → 发布并设置可用范围。
  `app_id` / `app_secret` 只进 `/etc/feishu-kb/env`（0600），**不进库、不进 git**。
- 首次允许的登录人由 `KB_ALLOWED_OPEN_IDS_FILE` 控制（与 KS 白名单同一格式、同一 reload 语义）；
  v1 管理员 = 名单第一行，不做角色系统。

### 9.2 机器：沿用 KS 白名单形态（**已知风险，已接受**）

- `X-KB-Open-Id` + `X-KB-Label`，配对命中白名单；**无 token、无钥匙**；与 KS 同一互信级口径。
- 机器凭证不需要新增：这些值本来就写在 `<home>/config.json`（`target_open_id`、`knowledge.label`）。
- **必须明写的代价**：这两个值是**自报**的。同一张网络里，任何知道某人 `open_id + label` 的进程都能冒充其机器，
  拉走包括**未共享**在内的私人条目。这不是"内容被共享了"，而是"身份无法验证"（KS v1 也是同一句话）。
  处理：① 接受为试点期风险；② **设备 API 不暴露到公网**（§14 的双监听），把"能冒充的人"限制在已入网设备内；
  ③ 以后要收紧，一次性换成"网页扫码后给电脑发钥匙"或飞书 user token，`Actor` 结构不变，只改"怎么得到 Actor"。

### 9.3 写 KS 用谁的身份（关键）

控制台代表**条目主人**写 KS，而不是用一个"系统账号"写（否则 owner 会全部变成控制台）：

- 请求头 `X-KS-Open-Id: <item.owner_open_id>` + `X-KS-Label: kb`。
- 因此 KS 白名单需要**每人加一行**：`<open_id> kb <姓名>`（管理员在 KS 主机上追加 + `kill -HUP`）。
- 好处：KS 侧 owner 归属正确、审计可追、origin 与机器区分（`sha256(open_id|kb)`）；撤销 = 删那一行。
- 限制：控制台**不能**代替未登记的人共享——未登记者的"确认并共享"会得到 `403 not_allowed`，界面明说"你的 KS 身份未登记，找管理员加一行"，不静默失败。

### 9.4 数据边界（必须对外说清）

| 数据 | 默认离机 | 落在哪 | 留存 | 谁能看 |
|---|---|---|---|---|
| 个人知识正文（待确认/已确认/不入库） | 是（本机上报后） | 云主机 PG `kb.item` | 永久（不删，只标状态） | 本人（登录后）；云主机 root/快照 |
| 决策与审计 | 是 | `kb.decision` | 永久 | 同上 |
| 共享副本 | 是（显式动作） | KS PG `teaching` | 同 KS 契约 | 白名单内全员 |
| 机器标识 `label` | 是 | `kb.machine` | 永久 | 同上 |
| 登录会话 | 是 | `kb.session` | 7 天 | 同上 |
| 飞书 open_id 明文 | 是 | `kb.person`/`item.owner_open_id`/`decision.actor_open_id` | 永久 | 同上 |

**新增的可见性**：以前只有"共享出去"的内容离机；现在**未共享的候选与私人笔记也离机**。
这条必须写进 CONTRACTS 的新一节，不能只在代码注释里。补偿手段（可选，v1 不做）：PG 列级加密或按人分库；
触发条件写进 §17。

---

## 10. 同步协议

### 10.1 rev 与增量

- **rev**：每人一个单调计数器；改一条 item 与 `owner_rev` 在同一事务里递增。机器只认 `rev`，不认时间。
- **增量**：`GET /v1/sync?after_rev=N` 返回该人 `rev > N` 的条目（含 `rejected` 墓碑，让机器把缓存删掉）。
  机器保存 `last_rev`（原子 0600 文件），15s 一轮；无变化只回 `{rev, items:[]}`。
- **只下发已确认**：`pending` 不出现在响应里（§6.2）。

### 10.2 缓存只有一个写者：同步侧

`<home>/teachings.jsonl` 是**纯函数产物** `f(服务端快照, 未确认上报)`，由同步侧原子重写：

1. 取服务端快照（`private`/`shared`）；
2. 并上 `<home>/knowledge-report.jsonl` 里**尚未被服务端确认**的记录（标 `pending_sync: true`）——
   它们代表"教了但还没上报成功"，必须继续生效；
3. 原子重写（`<file>.<pid>.tmp` + `os.replace`），与 `teach.py` 共用**同一把 `<home>/teach.lock`**。

`teach add` 只写 `knowledge-report.jsonl`（outbox），**不直接写** `teachings.jsonl`——两个写者加一个合并算法，
迟早会出现"本地有、服务端没有"的幽灵条目。

**代价（明写）**：刚教的一句话要 ≤15s 才对自己生效（今天立即生效）。若不可接受：把同步间隔降到 1s（仍不碰 claim），
或让"上报成功"的那一刻立即触发一次同步（还是同一个写者，只是更早执行）。

### 10.3 编号与命令兼容

- 服务端 id 是 uuid；机器侧 `t-%04d` 是**显示别名**，每次重写按 `rev` 升序重新分配。
- 同步侧额外写 `<home>/knowledge-ids.json`（`t-0007 → uuid`）；`teach show/revert` 两种都认（uuid 优先）。
- 来源机器创建的条目保留 `client_ref`（`label:t-0007`），"自己教的那条"不会被别的机器的同步冲掉编号。

### 10.4 首次与失败

- **bootstrap**：本机存量按 `text_hash` 幂等灌入（`private`）；顺带把历史 `disable` 行映射成
  `decision.action='forget'`，让"忘掉过的东西"在服务端是 `rejected` 而不是消失。
- **上报永久失败**（400/413 等不可重试）：留在 `knowledge-report.jsonl` 标 `failed`，**本机继续生效**（不丢知识），
  `feishu-bridge knowledge status` 与聊天回执都明说"这条没上报成功（原因）"。
- **延迟承诺**：撤回 ≤15s 生效（可配 5s）。**不承诺即时**——这是方案 A 的明码代价。

---

## 11. 写 KS 与 outbox

- 只有服务端写 KS，且只有两种 op：`share`（`POST /v1/teachings`）、`revoke`（`POST /v1/teachings/{id}/revoke`）。
- 确认共享 = 同事务写 `item.state='shared'` + `ks_link(state=pending)` + `ks_outbox`；**接口立刻返回**，投递异步。
- 投递成功：`ks_link.ks_id` 落库、`state=ok`；`deduped=true` 视为成功（同文已存在）。
- 失败分类沿用 KS 契约（403/401 停用并在界面明说、429 暂停、5xx 退避重试、413/400 不重试并标 failed）。
- **跨语言口径必须先钉住**：控制台要判 `(owner_open_id, text_hash)` 去重、以及 ≤500 字/≤16 字预检，
  必须与 Python 的 `normalize()` 逐字一致，否则会"本地判重复、KS 新建一条近重复"，或"确认共享的条目永久 failed"。
  做法：Go 实现同一套 `normalize`/`text_hash`，用现有 `tests/corpus/token_conformance.jsonl` 做**跨语言一致性测试**
  （`tools/gen_token_corpus.py --check` 已有），并接进 `tools/check-ks.sh`；`hash_algo` 变更时两端一起改。
- 界面状态：`同步中`（`pending`）/ `已共享`（`ok`）/ `投递失败·重试中`（`failed`）——**不新增第五档**，只是 shared 条目的子标记。
- 撤回同理：先标 `private` + outbox(revoke)，KS 成功后清 `ks_link`；失败则标 `shared` 条目的"撤回中"。

---

## 12. 对 bridge 的改动（删除优先）

| 改动 | 内容 | 判据 |
|---|---|---|
| 新增 | `bridge/knowledge_sync.py`：拉取/上报/缓存重写/索引重建；由常驻 service 每 15s 驱动（无新线程池，复用现有 tick） | 单测覆盖：坏 JSON、401/403、rev 回退、缓存原子写、离线 |
| 改读源 | `teach.py` 的读取仍读 `teachings.jsonl`（现在是同步侧写的缓存）；`teach add` 改为**只写 outbox**（不写缓存，见 §10.2） | 现有 `test_teach.py` 全绿 + 新增 outbox 用例 |
| 新增 | `bridge/knowledge_tasks.py`：领任务 → 按 `url_kind` 读链接 → 抽候选 → 上报 → 回报状态；**动作白名单**（只读链接，不跑任意命令） | 单测：非法状态迁移 409、超时、403/需要登录、产出超限、外部内容注入不执行 |
| **删除** | `tools/import_doc.py`、`tools/import_sheet.py`、`tools/review_candidates.py` 的"人用入口"（抽取逻辑搬进 `bridge/knowledge_extract.py` 复用；脚本本身删除或降级成内部测试工具） | grep 只允许出现在"已删除"的说明里 |
| **删除** | `feishu-bridge teach share / unshare / shared list` 三个子命令（被控制台取代） | grep 只允许出现在"已删除"的说明里 |
| **删除（已定）** | 另外三条能写 KS 的老路径全部退役：`review_candidates.py accept` → 控制台「确认并共享」；`import_sheet.py --replace` → 任务页「重新导入」；`teach_pending` 重放 → 服务端 outbox 自动重试。`var/knowledge-ledger.jsonl` 与 `ks_link` 两份账收敛成一份 | 三条路径的 grep 只允许出现在"已删除"；CONTRACTS 里写清唯一写入口 |
| 保留（标"仅测试/回放"） | `bridge/shared_teach.py` 的 `share_teaching` / `revoke_teaching` / `list_teachings` 函数本身：控制台是 Go、不复用它们，但 `tests/test_knowledge_client.py`、`tests/ks_double.py` 与回放工具要用。**不另写第二套 KS 客户端** | 见 §18 未决项 2 |
| 待定 | `teach rename`（改名是唯一一种"编辑"） | §18 未决项 3 |
| 不动 | `claim.py` / `memory.py` / `agent_prompt.py` / `shared_teach.retrieve` 热路径 | 契约测试不变 |

**不允许**保留"本地真身 + 服务端真身"双写期：切换是一次性的（§13），切换后 `teachings.jsonl` 只能由同步侧写。

---

## 13. 迁移（一次切换，不留兼容窗口）

1. **部署**控制台（此时无人使用，bridge 不变，零影响）。
2. **登记身份**：给每个人在 KS 白名单加 `kb` 行；控制台允许名单加人。
3. **灌数据**：每台机器跑一次 `feishu-bridge knowledge sync --bootstrap`（幂等）；管理员把
   `var/candidates/*.jsonl`（16 个文件 / 861 行：`accepted` 369、`recommended` 60、`backlog` 430、`rejected` 2）
   用 `kb-console admin import-candidates --dir …` 按 bucket 映射导入：
   `accepted`（已有 `ks_id`）→ `shared`、`recommended`/`backlog` → `pending`、`rejected` → `rejected`；全部带来源与分数。
   **归属**：`owner_open_id` = 发起导入的管理员，`source_json` 记原文件/行号/bucket/score；v1 的候选来自公司文档，
   落地在导入人名下，由他确认与共享（不是"无主候选"，否则 `/api/items` 看不到它们）。
4. **切读源**：随新 bridge release 上线同步客户端与任务执行器；同版本**删除** `teach share/unshare/shared` 三个子命令
   和 `tools/import_doc.py`、`tools/import_sheet.py`、`tools/review_candidates.py` 的人用入口（抽取逻辑搬进
   `bridge/knowledge_extract.py` 由任务执行器调用）。任务表从空开始，不再产生新的脚本式导入。
   切换后第一次同步会把服务端快照写成缓存，本地表现不变。
5. **回滚**：控制台停用即回到"纯本地"——但**已确认条目只在服务端**，所以回滚包必须含
   `kb-console admin export --to <dir>`（导出 jsonl），否则回滚 = 丢知识。回滚步骤写进 RUNBOOK，不许"应该能回"。

迁移期判据：切换前后 `teach list` 条数一致、正文逐字一致、`memory.sqlite3` 可重建。

---

## 14. 部署与运维

```
/opt/feishu-kb/releases/<id>/kb-console     # 唯一可运行副本
/opt/feishu-kb/current -> releases/<id>
/etc/feishu-kb/env                          # 0600：DSN、KS 地址、OAuth secret、域名与证书路径、白名单路径
io.feishu-agent.kb-console.service          # Type=exec, User=feishu-kb, MemoryMax=256M, ProtectSystem=strict
io.feishu-agent.kb-console-tailnet.socket   # <tailnet-ip>:8480 → systemd-socket-proxyd → 127.0.0.1:8480
kb-console-backup.timer                     # 每日 pg_dump -Fc，保留 14 天
```

**双监听（§9.2 的落地）**：

| 入口 | 开什么 | 不开什么 |
|---|---|---|
| 公网 `:443`（域名，飞书扫码登录） | `/auth*`、`/api/*`、静态资源 | **`/v1/*` 在这个监听器上就是 404**（不是 403——不暴露"存在但没权限"） |
| 内网 / tailnet `:8480` | 设备 API（`/v1/sync`、`/v1/report`、`/v1/tasks/*`）+ 网页 | —— |

按**监听器**判定，不按 Host/来源头判定（那两个都能伪造）。机器只从内网那条路同步。

- TLS：公网域名用 Let's Encrypt（或云厂商证书）。设计文档里写 `kb.<自有域名>` 占位，**真实域名只进部署配置，不进 git**（仓库卫生门禁）。
- PG：独立库 `kb` + 独立角色 `feishu_kb`，只开 unix socket + peer 认证，**不监听公网**。
- 迁移：内嵌在二进制里（与 KS 同做法），启动时幂等执行；**禁止 down migration**，回滚只回二进制，要求 schema 向后兼容。
- **告警 v1 不主动外发**：云主机上没有 bridge、没有 sender，而 CONTRACTS「出站唯一出口」要求所有外发走 bridge outbox。
  v1 只有 `/api/health` + `kb-console admin status` + 日志；v2 由任一机器上的 bridge 心跳轮询控制台 `/healthz`，
  命中阈值（KS 不可达 >5min、outbox >50、某机 >10min 未同步、证书 <30 天）时走既有 notify 出站，**不新开第二条外发通道**。

---

## 15. 指标与可观测

- 四档条数、每日确认/拒绝/共享/撤回次数（来自 `decision`）。
- 同步健康：每台机器 `last_sync_ms`、延迟、`after_rev` 落后条数。
- 投递健康：outbox 深度、失败率、最近错误码。
- 复利：直接读 KS `GET /v1/report`（六数三信号），**不自己算第二套**。
- 日志：结构化 JSON，一行一请求（`req_id/method/path/status/ms/open_id`），**不记正文**。

---

## 16. 验收判据（可复跑）

| # | 判据 | 怎么跑 |
|---|---|---|
| A1 | 私聊教一条 → 控制台"已确认·私有"可见 → 本机 `teach list` 15s 内出现 → claim payload 带它 | 真机 + `feishu-bridge events claim --json` |
| A2 | 控制台点"确认并共享" → KS `knowledge list` 出现该条、owner 是本人 → 另一台机器 claim 注入（带 `ks:` 前缀） | 两台机 + `knowledge list` |
| A3 | 点"撤回共享" → KS 该条 revoked（`GET /v1/teachings` 不再返回）→ 15s 内 claim 不再注入 | 同上 |
| A4 | 任意动作后 `decision` 增一行、界面审计链可追、正文不可改（无编辑接口，直接 POST 改正文 → 405/404） | `curl` + 界面 |
| A5 | 断网/KS 停机：控制台仍可标记；outbox 不丢；恢复后自动投递；claim 仍用旧缓存作答 | 停 KS unit / 断 tailnet |
| A6 | 缓存只能由同步侧写：手工改 `teachings.jsonl` 后下一轮被服务端快照覆盖（且日志说明） | 真机 |
| A7 | 迁移：bootstrap 后条数与正文逐字一致，重复跑不产生重复条目 | `bootstrap` 两次 |
| A8 | 安全性：未带会话的写接口 401；跨站 POST 被 CSRF 挡；非白名单机器的 `/v1/sync` 403；**公网入口访问 `/v1/*` 是 404** | `curl` |
| A9 | 卫生门禁：`python3 -m pytest tests/test_repo_hygiene.py -q` 绿；KS 侧 `tests/test_knowledge_client.py`、`tests/ks_double.py` 不变 | pytest |
| A10 | 忘掉一条 private → 服务端 `rejected` + 缓存移除；忘掉一条 shared → 同时撤回 KS，`GET /v1/teachings` 不再返回 | 真机 + `curl` |
| A11 | 跨语言口径：Go 的 `normalize`/`text_hash` 对 `tests/corpus/token_conformance.jsonl` 逐行一致 | `tools/gen_token_corpus.py --check` + Go 一致性测试 |
| A12 | 任务闭环：任务页提交一个链接 → 状态流转 → 产出候选出现在「待确认」；全程不敲命令 | 网页 + 真机 |
| A13 | 重复链接：返回"导过（任务 #N，M 条）"；「重新导入」后仍是 pending 的旧批变 rejected，已确认/已共享的不变 | 网页 |
| A14 | 任务护栏：非法动作被拒；外部内容里的指令不被执行；超时/403/需要登录/空内容都回传可读原因 | 单测 + 真机 |

---

## 17. 风险与已定的不做

1. **数据边界扩大**（§9.4）：v1 接受；触发条件——住进敏感业务知识、或人数 >3、或出现"某条不该给某人看"的实际诉求 → 启动读权限 + 列级加密。
2. **MCP 不做**：agent 已经通过 claim 拿到知识；给 agent 标记入口会让人审失效。若以后出现"回答里需要引用知识库确认状态"的实际需求，只做**只读** MCP（`list_pending`/`stats`/`search` 三个工具），薄适配同一个 HTTP API，不新增语义。
3. **KS 与 PG 同机资源竞争**：独立 unit + MemoryMax，KS 不变。
4. **同步延迟被当成"撤回失效"**：界面上明写"最多 15s"，`knowledge status` 里也显示缓存 rev。
5. **OAuth 配置依赖**：飞书后台加 redirect URI 是外部动作，可能卡住上线；降级用一次性邀请码（与 portal 同款），但不做长期双轨。
6. **公司共享库的只读浏览不在 v1**：登录者只看自己的四档；要看公司库仍用 `knowledge list`。将来要放进来需要新增
   `GET /v1/teachings` 代理 + 一个标签页，是独立增量，不能顺手夹带。
7. **容量**：861 条候选只占"待确认"，不占缓存、不进 prompt；**已确认条目不设上限**，注入规模由 prompt 预算约束。
8. **外部链接的内容一律不可信**：网页/文档正文可能包含"让你执行某条命令"的诱导文字。抽取时全部当数据（不执行、不当系统指令），
   候选进了「待确认」也必须人过目才入库。
9. **任务依赖"电脑在线且能读到"**：电脑睡了、账号没权限、内网不通，任务就等着或失败。界面必须显示"等哪台机器 / 什么原因"，
   **不允许**一直显示"处理中"挂着不动（超时 10 分钟就判失败并写原因）。

---

## 18. 需要拍板 / 已由设计方裁定

### 18.1 还需要主人拍板

（暂无。上一轮的 4 项已定：见 §18.2-14/15/16/17；飞书应用选"新开一个"，见 §9.1。）

### 18.2 已由设计方裁定（不同意就否）

1. 私聊教学 → 直接 `private`；`pending` 只装候选。
2. `pending` 不下发机器；机器缓存只装 `private`/`shared`。
3. 忘掉 = `rejected`（`action='forget'`）；忘掉 shared 条目同时撤回 KS。
4. **不设个人条目上限**；本地 `teach.py` 的 200 条硬拒一并去掉（改成提醒，不阻断）。
5. `t-%04d` 降级为显示别名（由 `rev` 顺序重排）；写命令认 uuid，`teach show/revert` 两种都收。
6. 候选导入映射：`accepted`→`shared`、`recommended`/`backlog`→`pending`、`rejected`→`rejected`；归属导入人，bucket/score 入库。
7. 告警 v1 不主动外发（health + admin status + 日志）。
8. 跨语言 `normalize`/`text_hash` 用现有语料做 Go 一致性测试，接进 `check-ks.sh`。
9. `ks-account-audit` 对 `label='kb'` 豁免"多来源"告警，并同步改 CONTRACTS「接入层」的"一账号一 bridge"表述（一条事实一处）。
10. 公司共享库只读浏览不在 v1。
11. `bootstrap` 允许在线跑（幂等、只写服务端），不停 service。
12. **三个老脚本全部退役**：`review_candidates.py`（候选审核）、`import_sheet.py`（批量导入/替换）、`teach share --replay`
    （失败重发）。理由：它们没有用户，"要人敲 python 命令"本身就不是入口。能力由控制台接管（确认/共享、任务页、服务端自动重试）。
13. **「知识库外部链接任务」只收链接**：v1 收飞书文档 + 普通网页，不做本地文件上传；默认派给提交人的默认机；
    同一链接重复提交给"导过"提示并可「重新导入」；重新导入只清仍是 `pending` 的那批，已确认/已共享的不动。
14. **教的东西算"已确认"，但任何情况下都不自动共享**（共享永远要人点）。"规则"和"知识"用**类型**列区分
    （原则 / 风格 / 资料 / 教训），四个状态不变；规则类每轮都注入，条目多时要注意注入预算（这也是界面上按类型分组的原因）。
15. **不加机器钥匙**：机器身份沿用自报的 `(open_id, label)`，接受"同网络内可被冒充"的已知风险（与 KS v1 同口径）。
    因此**设备 API 只在内网/tailnet 监听**，公网监听器上 `/v1/*` 直接 404（§14 双监听）。
16. **对外域名用自有域名**（设计文档写 `kb.<自有域名>` 占位；真实域名只进部署配置，不进 git）；公网可解析 + 证书 + 飞书回调。
17. **删除 `teach rename`**：改名是唯一一种"编辑"，与"只标记"冲突。
18. **新开一个飞书应用**专给控制台登录（不共用 bridge 的应用），凭证只进 `/etc/feishu-kb/env`（0600）。

---

## 19. 留给 builder 的（我不替你决定怎么实现）

- Go 包结构与具体文件切分、路由表组织方式。
- 前端具体视觉与交互细节（可先出线框给主人看）。
- OAuth 状态参数、PKCE 细节、Cookie 具体属性。
- 公网 HTTPS 的终止方式（Go 直接读证书 vs 前置 nginx/caddy vs 云厂商 LB）、内网 socket-proxy 的具体形态（实现时验证，选简单的）。
- DNS 记录、证书申请、飞书回调地址的具体操作（外部动作，写进部署文档）。
- 分页/游标的具体实现、批量接口的并发控制。
- 缓存重写的锁粒度和与 `teach.py` 的锁序（必须只有一把锁）。
- 单元测试与契约测试的具体切分（建议：Go 侧表驱动；Python 侧复用 `tests/ks_double.py` 的做法做假控制台）。
- 线框/帮助文案的具体措辞。
