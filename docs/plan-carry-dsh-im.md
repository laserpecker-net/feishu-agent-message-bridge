# 从 dsh-im 榨取价值：机制清点与取舍台账

> 对象：[`xmanrui/dsh-im`](https://github.com/xmanrui/dsh-im) v5.11.0（HEAD `6d49cfe`，MIT），
> 只读研读，代码在 `/tmp/dsh-im`（临时克隆，不进仓库；研读笔记 `research/facts-dsh-im.md` 也在本机）。
> 本文件是**活台账**：每搬一项就在表里改状态并写上判据；不搬的写上理由和"什么条件下才该搬"。
>
> 判定原则：**只搬"我们真缺、且搬过来不伤本仓边界"的机制**。dsh-im 是机器人身份的通用网关，
> 我们是个人账号的私人助手——身份模型不同，凡是依赖"应用凭据 / 事件订阅 / Session 绑定"的能力
> 都得先证明它在本地成立。

## 0. 两种债，别混

| 类别 | 意思 | 例子 | 处理方式 |
|---|---|---|---|
| **平台能做、我们没做** | 有明确命令/接口，只是本仓还没写 | 卡片流式（`im.v1.message.patch`，lark-cli 无命令）、语音（`--audio` 需 Opus） | 进 `capabilities.UNIMPLEMENTED` 并写 `fallback`，按优先级排队 |
| **平台就不行** | 身份模型或平台限制，永远做不到 | 消息原地编辑（`+messages-edit` 明确 bot only）、卡片回调（个人账号收不到） | 写进 `capabilities.platform` 当**永久事实**，并给出替代体验 |

混在一起就会出现"看着永远没做、其实永远做不了"的僵尸愿望。

## 1. 台账

状态：**已搬**（代码在仓库里、有测试）/ **待搬**（设计想清楚，等排期）/ **不搬**（写明理由）。

| # | 机制（dsh-im 的叫法） | 我们的现状 | 状态 | 判据 / 落点 |
|---|---|---|---|---|
| 1 | 能力快照（`ChannelCapabilitySnapshot` 四态 + 原因） | 原无；能力判断散在三处 | **已搬**（2026-11-30） | `bridge/capabilities.py`；`pytest tests/test_capabilities.py -q` |
| 2 | 明确降级（`platform` + `fallback` 写进能力表） | 只有"失败必交接" | **已搬**（2026-11-30） | 同上；未实现的每一项都带替代方案 |
| 3 | 静默心跳（silence → refresh → cap） | 15s 一声 + 180s 一声，之后一直沉默 | **已搬**（2026-11-30 第一波） | `consumer_runtime.SlowNotice`；`pytest tests/test_ack_progress.py -q` |
| 4 | 绑定闸门（Binding Gate，投递那一刻再判归属） | 活被作废后仍往群里报"跑完了" | **已搬**（2026-11-30 第一波） | `Worker._binding_gap`；`pytest tests/test_worker.py -q` |
| 5 | 产物 provenance（不跟符号链接 + 内容摘要） | 清单只有路径与大小 | **已搬**（2026-11-30 第一波） | `workbench._artifacts`；`pytest tests/test_workbench.py -q` |
| 6 | 静默窗口超时（有进展就继续，静默才判卡死） | 只有总时长 deadline，卡死也烧满预算 | **已搬**（2026-11-30 第二波，干活端） | `workbench.idle_seconds` + `kind='stalled'`；同上 |
| 7 | 契约测试"循环跑遍所有实现" | 两个身份各写各的测试，分叉没人知道 | **已搬**（2026-11-30 第二波） | `tests/test_identity_contract.py` |
| 8 | 入站附件（图片/文件 → 给模型看） | 带附件的消息只看到占位文字 | **已搬**（2026-11-30 第四波） | `bridge/inbound.py` + `Identity.download_resource`；`pytest tests/test_inbound.py -q` |
| 9 | 产物真回传（受信工具登记 → 原生附件） | 群里只有路径，文件留在本机 | **已搬**（2026-11-30 第四波，schema v12） | outbox `kind='file'` + `Identity.send_file`；`pytest tests/test_artifact_upload.py tests/test_outbox_v12_migration.py -q` |
| 10 | 回话预算自适应（预算跟着剩余窗口 · 静默看门狗 · adapter 可选超时参数） | 240 秒写死：宽裕时砍活、紧张时撑破窗口 | **已搬**（2026-11-30 第三波） | `consumer_runtime.answer_budget` + `ANSWER_IDLE_SECONDS`；`tests/test_consumer_escalation.py::AdaptiveBudgetTests` |
| 10b | 超时后仍补发最终答案（deferred delivery） | 超时 = 丢答案 | **待搬**（§2.3 后半） | 先要解决"事件已 dead，消息怎么落终态"；预算放宽后优先级下降 |
| 11 | 会话续跑（`--session-id` 采纳既有 Session） | 交接单里那条命令**已经能跑**（0.2.2-rc.4 实测） | **待定**（§2.4，是产品决定不是技术缺口） | `docs/AGENTKIT.md` §7.2 已更正 |
| 12 | 提交幂等回查（`promptRpcId` → 历史回查） | outbox 已有回读校验 + `outcome_unknown` | **不搬**（等价能力已存在，不必再造一套） | `tests/test_outbox_v8.py`、`tests/test_outbox_reverify.py` |
| 13 | 四层去重（持久/内存/卡片 TTL/rpcId） | 有消息级 dedupe + outbox uuid 幂等 | **不搬**（我们只有一条入站通道，没有卡片回调那两层） | `dedupe message:<mid>` |
| 14 | 会话 ↔ Harness Session 绑定、先写后建 | 每条消息一个新会话（设计如此） | **不搬**（改它等于换产品语义，见 §3） | — |
| 15 | 审批/提问双端竞速（`Promise.race` + 独立 AbortController） | 回话端 `approval-policy=never`，没有交互面 | **不搬**（前提不存在；将来要开交互再读它） | `bridge/workbench.py` overlay |
| 16 | 14 渠道适配器 / 客户端设置页 / i18n / bundle 门禁 | 单渠道 CLI | **不搬**（我们的价值在个人账号与派活，不在渠道数量） | §3 |

## 2. 待搬的三项：设计已经定，缺的是排期

### 2.1 产物真回传（`upload_file`）——**已于 2026-11-30 第四波落地（schema v12）**

实现要点与判据见 `CONTRACTS.md`「产物回传」一节与 `tests/test_artifact_upload.py`。
下面保留原来的设计推演，作为"为什么当时说必须先想清楚"的记录：



**平台事实**（已核）：`lark-cli 1.0.98` 的 `im +messages-send` / `+messages-reply` 支持
`--file` / `--image` / `--attachment`，**user 身份可用**；限制是路径必须是 **cwd 相对路径**
（不接受绝对路径、不接受 `..`）。

**为什么现在不能直接塞进去**：出站唯一出口是 outbox，而 `outbox.kind` 有
`CHECK (kind IN ('reply','say','retract'))`，加 `file` 必然动 schema（v11 → v12），
按本仓规矩要配迁移工具 + 迁移测试 + **回滚说明**（旧 release 读到 `user_version=12`
会直接拒绝启动，所以升级后不能简单 rollback）。

**建议做法**（一次做完，不要拆成半吊子）：
1. `outbox` 增列 `attach TEXT`（JSON：`[{path, name, kind}]`，路径必须是 `work/<task_id>/space/` 下的相对路径）；
2. v12 迁移工具 `tools/migrate-outbox-v12.py`（模式照抄 v8 那个），测试照 `tests/test_tasks_v11_migration.py` 写；
3. sender 在发完 `say`/`reply` 后逐附件调用 `identity.send_file(chat_id, relpath)`，
   每个附件单独记回执（`outbox.attach_result`），**一项失败不伪装成整体成功**；
4. worker 在 `done` 时按能力表判断：`upload_file` 不是 `verified` → 不发、群消息走现有 fallback 文案；
5. 判据：`pytest tests/test_worker.py tests/test_outbox_v8.py tests/test_outbox_v12_migration.py -q` +
   真机发一个 CSV 到群里（`ls` 对不上就回滚）。

### 2.2 入站附件（`inbound_attachment`）——**已于 2026-11-30 第四波落地**

实现要点与判据见 `CONTRACTS.md`「入站附件」一节与 `tests/test_inbound.py`。
原设计推演保留如下：



**平台事实**（已核）：`lark-cli im +messages-resources-download`（user/bot）能按
`message_id + file_key/image_key` 下到本机。

**缺的两段**：① 采集侧要把附件元数据写进事件 payload（现在 payload 只有 text/context，附件信息在
`raw_json` 里但没进事件）；② 消费者要把文件存进**工作目录**再把相对路径塞进提示词
（dsh-im 的做法：中性文件清单，不解析不转码）。

**注意边界**：下载的字节是**不可信输入**。落到 `space/` 之前必须限定在会话目录内、拒绝
`..`/符号链接、按能力表判断；插件不解析、不解压、不转码（dsh-im 同款纪律）。
判据：契约测试锁"零字节/带 `..` 的文件名/超量"三种拒法，以及"下载失败要说出来，不静默丢附件"。

### 2.3 回话预算自适应（**已被 2026-11-30 第三波替代**，见 §1 第 10 项）

已做：`generate(payload, event, stop_event, *, timeout=None, idle_timeout=None)`（签名探测，
旧三参数适配器照旧可用）、`answer_budget(remaining)` 夹在 120..420 秒、回话端静默看门狗 180 秒、
心跳条数上限改成"覆盖整个预算"的不等式（`SLOW_MAX_NOTICES = 7`）。

**仍待搬的是后半段（deferred delivery）**：超时之后仍把最终答案补发回来。障碍不在预算，
而在状态机——超时会把事件标 `dead`/`needs_attention`，此时"答案到达"没有合法落点。
要做得先决定：把超时改成"前台放弃、后台继续跟"并在 `inbox` 上留一个 `answer_pending` 终态。
**结论：等真机上再出现"预算放宽了还不够"的实例再做**，不要先造机制。

### 2.4 要不要让同一聊天续跑同一会话（`--session-id`）

技术上已经可行（0.2.2-rc.4 实测）。但这是**产品语义变更**，不是补缺口：
今天"每条消息一个新会话"保证了每次回答都干净、可复算；改成续跑就要回答
"上下文多长、怎么 /new、串味了算谁的、token 成本"。船到桥头再论——
现在只需保证**人接手时能续上**（交接单里已经有那条命令）。

## 3. 明确不搬的（以及什么条件下才该重新考虑）

| 机制 | 为什么不搬 | 什么条件下再看 |
|---|---|---|
| 会话 ↔ Session 绑定、托管话题、`/session` 系列命令 | 它的核心价值是"在 IM 里操作一个长期会话"；我们的核心是"在 IM 里派活给独立沙箱"，会话绑上去会把两种沙箱的分工搅在一起 | 如果产品转向"跟一个长期助理聊天"而不是"派活"，那是换产品而不是加功能 |
| 审批/提问双端竞速 | 前提是 DSH 会主动来问；我们固定 `approval-policy=never` | 回话端要开交互式审批时，**先读** `plugin-src/host/modern-harness-api.mjs` 的 `#requestApproval` |
| 卡片/流式回答 | 个人账号改不了消息（`+messages-edit` bot only） | 换成机器人身份那天（那时 dsh-im 本身就该直接用） |
| 14 渠道、客户端设置页、三语 i18n | 是它的产品形态，不是我们要的形态 | 不要 |
| 把 `lib/` 产物提交进 git + bundle 门禁 | 我们是 Python，release digest 已经覆盖同一件事（`release.runtime_files`） | 不要 |

## 4. 每次"再榨一点"的标准动作

1. 在 §1 表里挑一项，先把状态写成 **待搬**，并把 §0 的两种债分清（平台能做 vs 平台不行）；
2. 先写**行为基线**：这项改动会碰到的既有能力逐条列"保留 / 改善 / 新增"（照抄 dsh-im 的做法）；
3. 能力表里加/改条目（`implemented` / `scopes` / `platform` / `fallback`）——**先声明，再实现**；
4. 实现 + 测试（含失败语义与顺序，不只是 happy path），跑 `python3 -m pytest -q` **不许管道吃退出码**；
5. 更新 `CONTRACTS.md`（唯一事实源）+ `docs/HISTORY.md`（为什么这么定）+ 本表状态与判据；
6. 真机跑一次并把输出贴进 HISTORY；没跑过的写"未验证"，不许写"已验证"。

## 5. 本轮（2026-11-30）的判据

```bash
python3 -m pytest -q                                  # 全量
python3 -m pytest -q tests/test_capabilities.py       # 能力快照（四态/不许乐观/平台事实/替代方案）
python3 -m pytest -q tests/test_identity_contract.py  # 两个身份跑同一份契约
python3 -m pytest -q tests/test_workbench.py          # 静默看门狗 + 产物摘要
python3 -m pytest -q tests/test_ack_progress.py       # 静默心跳
python3 -m pytest -q tests/test_worker.py             # 绑定闸门 + 符号链接告知
```

## 4. 还能榨的（2026-12-01 复查后的判断）

已完成（9 项，见 §2 台账）：能力快照 / 静默心跳 / 绑定闸门 / 产物溯源（不跟符号链接+sha256）/
停滞看门狗 / 身份契约测试 / 入站附件 / 产物真回传 / 自适应回话预算。**这一轮又加三项**：

| 新榨到的 | 从 dsh-im 的哪一层来 | 我们的落点 |
|---|---|---|
| 干活端进度回执 | "进度可见"（卡片思维） | `worker._ProgressNotice`：长活每 4 分钟在原会话一条 `say`，最多 3 条；`say` 不碰 inbox 状态、uuid 带 attempt+序号，重派幂等 |
| 陈旧待人工项清账 | "前端只负责呈现、系统必须收敛" | `tools/attention-sweep.py`：按年龄走既有 `attention.close` 出口，默认 dry-run，`--apply` 先备份 |
| 回读不一致的可重试分类 | "失败要有语义，不能一律判死" | 正文/@/线程不一致按可重试（1s×8 次 ≈ 8s 收敛）；撤回/错会话/身份不符仍判死 |

**剩下还值得动的（按性价比排序）**：

1. ~~**延迟交付（deferred delivery）**~~ —— **2026-12-01 已落地（v1，走重试而不是续跑）**：
   超时改为可重试（`AgentTimeout`，最多 2 次新窗口），重试时用新租约算预算，答案仍走 `reply`
   通道（回读/幂等/顺序都不变），只有重试用尽才判死。没有走 dsh-im 的"同一进程续跑"路线：
   那需要读会话历史取最终答案，而我们的 headless 一次性运行没有这个接口。
   **还没做的**：重试是"重新想一遍"（成本 ×(1+重试次数)），如果以后成本敏感，可以考虑
   "同一进程软超时 + 后台继续 + `say` 补发"——但那会引入"重复回答"风险，需要单独设计。
2. **群消息历史落库 + 查询** —— dsh-im 会存群消息供之后追问。我们的替代方案是平台检索
   （`search:message`），已经够用；只有"检索不到但刚刚说过"的场景才需要落库。性价比中等。
3. **主动投递入口（delivery target）** —— dsh-im 的"任何任务都能按稳定地址推一条"。我们有
   `notify`/`remind`/`say`，但没有"外部定时任务推一条到指定会话"的统一入口。性价比中等。
4. **明确不做的**（记录，免得反复掂量）：卡片流式/原地刷新（as_user 没有卡片编辑能力）、
   斜杠命令注册（平台侧只有机器人能注册）、会话同步（我们没有 Web 端）、多通道/多租户（单账号）。
