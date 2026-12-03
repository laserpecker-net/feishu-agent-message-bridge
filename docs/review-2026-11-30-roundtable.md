# 圆桌评审（2026-11-30）：全系统逻辑 / 流程 / 实现审查

> 方式：5 个**只读**审查者并行（各自一个子系统，互不重叠），产出「P0/P1/P2 + 文件:行号 + 触发条件 +
> 后果 + 修法」；主会话汇总、挑最要命的当批修掉，其余进本文件的"待办"清单（带判据）。
> 范围：核心状态机与持久层 / 消费者运行时与沙箱 / 业务流与文案 / 安装部署与平台一致性 /
> **KS 与 ROI 子系统（含另一会话的性价比算法）**。
> 本轮同时交付：入站附件 + 产物真回传（schema v12）的真机验收，以及真机暴露的三处修正。

## 0. 一句话结论

**架构是对的（一条出站出口、角色分离、账本+幂等、契约唯一事实源），问题集中在"边界情况的出口"**：
状态机能进不能出（`outcome_unknown` 关不掉）、失败语义会互相污染（模板门禁套在模型文本上）、
以及几处"两个口径"（待批卡片、结局种类、去重闸门）。没有发现会**立即**损坏数据或绕过沙箱的漏洞，
但发现两条**升级/回滚方向**能把机器打成崩溃循环的路，以及一条**注入可写教材/提醒/台账**的路——都已修。

## 1. 本轮修掉（已在代码里，带判据）

| # | 严重度 | 问题 | 修法 | 判据 |
|---|---|---|---|---|
| 1 | P0 | 长活（>10 分钟）跑着时 `updated_at` 没人刷，心跳把 `running` 判死翻回 `open` → 跑完的结论**没地方落**（群里一句不发），再被"执行"重派一遍 | 干活端每 60s 刷任务心跳（`worker._TaskHeartbeat`）+ 服务端停滞窗口不再借用"回话超时"（≥1800s） | `tests/test_worker.py` |
| 2 | P0 | 模型可回填 `state:"open"`，把已批准的 running 活变回"待批"→ 再批一次、派第二遍 | 模型可写状态收窄成 `running/blocked/done/failed`（`TASK_UPDATE_STATES`），提示词同步 | `test_consumer_safety` / `test_agent_prompt` |
| 3 | P0 | "待批"两个口径：`pending_cards`（updated_at DESC + 过滤）与 `approval_queue`（created_at ASC + 不过滤）→ `状态` 的第 N 张 ≠ `执行 N` 的第 N 张 | 只保留 `store.approval_queue`（并在 SQL 里只取"还没批的卡"），`pending_cards` 变成它的别名 | `test_task_approval` |
| 4 | P0 | 群消息里塞 `{"answer":…,"teach":…}` 被模型回显即可**写教材/设提醒/改台账**（冲突检查只看 `answer`） | 多候选对象在副作用键上不一致 → 失败关闭；教材只从本人私聊（`self_intent=infer`）学 | `test_consumer_safety`（新增注入用例） |
| 5 | P1 | `outcome_unknown` 是"终态"却关不掉：心跳每拍把已关的 inbox 打回 `needs_attention`，`attention list` 不列、`close_outbox` 不收 | 只升级"还在等回复"的消息；`attention_items`/`close_outbox` 把 `outcome_unknown` 与 `needs_attention` 同等对待 | `test_store.py` |
| 6 | P1 | 发送失败无尝试上限：一句 `say` 的持续失败永久饿死同消息的**终回复** | `MAX_SEND_ATTEMPTS=8`，到顶升 `needs_attention`（放行状态） | `test_store.py` |
| 7 | P1 | 线程 `except` 块里再写库，二次失败就逃出 `while` → sender/details **静默死亡**、没人重启 | 二次写库包一层、降级成日志 | `test_service.py` |
| 8 | P1 | 模板禁词表（`speakable`）套在**模型自由文本**上：结论里出现"迁移/schema"→ 抛错 → 成功的活被记 `failed`、群里永远发不出去 | 模型文本只摘拉丁标识符（`strip_identifiers`），模板门禁保留 | `test_report_back` |
| 9 | P1 | 多轮运行被判死：DSH 的 goal / goal-round-driver 会在同一会话续轮，解析器把第二轮当非法 | `turn_start` 重置、`turn_end` 刷新，`final` 只要求"最后一轮完成"；进度改从 `phase/turn/step` 取 | `test_workbench.py` |
| 10 | P1 | 被 DSH 截断（`truncated`）的 `tool_call` 仍按"看得见的半截"扫描 → 尾部 `; rm -rf` / `cat ~/.ssh` 漏检 | 截断即失败关闭（`TruncatedToolCall`） | `test_workbench.py` |
| 11 | P1 | 回话端 `answer_of` 无条件要 JSON，`finalize_reply` 的 prose 兜底**对 DSH 入口不可达**（模型回人话就 AgentFailed） | 只有文本含 `"answer"` 才做结构校验 | `test_workbench.py` |
| 12 | P1 | 凭证路径漏了本仓自己的 `$DSH_HOME/.credentials.yaml` / `auth.json`（前导点导致正则失配） | 正则允许前导点 + 补 `auth.json`/`*.yaml.credentials` | `test_consumer_safety` |
| 13 | P1 | 硬崩残留的 `consumer-overlay.yml` 不在 `_rotate` 名单里 → 同一件活**重派永久失败**（`O_EXCL`） | 名单改用 `OVERLAY_NAME`，写前先清残留 | `test_workbench.py` |
| 14 | P1 | 结局种类两份答案：`RESULT_KINDS` 少 `workdir`、`KIND_LINES` 少 `done`；测试遍历的还是旧词 `worktree` | 两边补齐并加 `set(KIND_LINES)==set(RESULT_KINDS)` 断言 | `test_report_back` |
| 15 | P1 | `install.py` 守门只挡一个方向：旧发行包装到 v12 库上 → 上界门禁抛错 → 崩溃循环 | `version != wanted` 两个方向都拒绝（v1..v6 交给 Store 就地升级） | `test_install.py::SchemaGuardTests` |
| 16 | P1 | `rollback --to` 只校验 digest，不校验 schema → 文档里的标准回滚步骤会做出崩溃循环 | 回滚前读库版本 + 目标 release 的 `SCHEMA_VERSION`，不一致拒绝并指向"连库一起退" | `test_cli.py` |
| 17 | P1 | 迁移脚本自称"先停服"但没有判据 | `preflight` 读 `status.json` 心跳，<120s 即拒绝 | `test_outbox_v12_migration.py` |

## 2. 待办（按严重度）—— **§2.1 已全部修复（2026-11-30 第二轮）**

第二轮把 §2.1 的 14 项全部落地，判据在 `tests/test_roundtable_followup_2026_11_30.py`：

| 项 | 修法 | 判据 |
|---|---|---|
| `执行` 二义性 | 新增作用域写法 `执行 待批 N` / `执行 卡住 N`；两个队列都有货时裸 `执行` 只列两段并给精确写法（老写法向后兼容） | `test_roundtable_followup...::ExecuteScopeTests` |
| 「取消」双重语义 | 决定词（取消/等等/算了/不要…）从 `NEAR_MISS` 移除——它们只走审批那条路 | `DecisionWordTests` |
| 提交阶段预算不足 / 回复失败静默 | 可选动作（教材/提醒/卡片/派活）在窗口不够时**跳过并在回执里说明**；回复提交失败走 notify 并保留答案等重试（不标 abandoned） | `SubmitBudgetTests` + `test_consumer_escalation` |
| `current_event` 只扫 200 条 | `events list --event` 精确定位（老 CLI 不认该参数时退回窗口行为） | `CurrentEventTests` |
| 提醒彻底失败静默 | 连发 3 次失败 → 私聊本人兜底（走 notify 去重与小时上限） | `ReminderFailureTests` |
| KS `--replace` 撤批后 accept 幂等跳过（P0） | 撤批写**墓碑**（`append_ledger_tombstone`）；accept 按账本**最新一条**判断，墓碑存在就重建 | `KSLedgerTests` |
| 去重闸门参数语义错 | `_as_hash` 同时认 hash 与原文；跨文件改为"先出现的文件赢"（顺带修掉"含自己 hash 导致全判重复"的第二个 bug） | `test_candidate_score.py`（新增跨文件用例） |
| ROI 假缺口 | 三分类：命中 / 真缺口 / **不知道**（`budget_exhausted` 与 `too_short` 等 reason）；不知道过半直接报错 | `RoiHonestyTests` |
| ROI 不可解释/不可复算 | 产物落 `factors` + `params`（窗口/批量/KS 条目数 + `ks_entries_hash`）+ `units` 单位表；`explain` 不再硬编码权重 | `RoiHonestyTests` |
| 题干原文未过 PII/密钥 | `load_questions` 走同一套 `filter_hits`，拦下的只计数不回显 | `RoiHonestyTests` |
| `Review` 因子单位 | candidate 源改为"待人审条数"（原来用推荐数，低估人审成本 10×） | `test_ingest_roi.py` |
| `verify.sh` 的 `release_match` 空断言 | 改读 `installation.json` 的 `release_id`（status.json 里从来没有这个字段） | `VerifyScriptTests` |
| 回滚不重载消费者 | `rollback --to` 后重载已加载的消费者单元（launchd kickstart / systemctl restart），结果写进回执 | `test_cli.py` |
| 迁移备份落点两处说法 | `docs/ops-remote-manage.md` 明确两种备份各自的位置与用途 | 文档 |

## 2.1 原始待办清单（保留作背景，均已修复）

### 2.1 值得尽快排（P1）

| 问题 | 位置 | 建议 |
|---|---|---|
| `执行` 命令在"有卡没批 + 有活卡住"时只批卡，而六条失败文案都在承诺"回我执行再试一次" | `service._run_execute` / `report.QUESTIONS` | 显式分流（`执行 待批 N` / `执行 卡住 N`）或统一编号；文案必须与唯一可达路径一致 |
| 「取消」同时是拒绝词（`approval.REJECT_WORDS`）和近似命令（`commands.NEAR_MISS`），结局取决于 5 分钟节流窗口 | `approval.py:52` / `commands.py:91` | 近似命令表里删掉全部决定词，或把审批判定提到 guide 之前 |
| 提交阶段只按 3 条命令预算，实际最多 9 条；`reply` 失败不通知 | `consumer_runtime._process` | 按实际待执行动作数预留；`reply` 失败必须 `notice_failure` |
| `current_event` 只扫最近 200 条，积压时把有效 claim 判死 | `consumer_runtime.current_event` | 用 `--event <id>` 精确定位 |
| 提醒连发 3 次失败后静默落 `failed`；命令执行异常时用户一个字收不到 | `service.fire_reminders` / `run_command` | 失败要有一条"没能提醒你"的出口 |
| 同一 `(source_ref,text_hash)` 在 `--replace` 撤旧批后仍按幂等跳过 → 云端条目被删而本地记 accepted | `tools/import_sheet.py` + `review_candidates.py` | 撤批写 tombstone；accept 遇已撤 id 必须重建；更稳的顺序是"先建新批再撤旧批" |
| 去重闸门参数语义错（传 hash 又被 `text_hash` 一次）→ 跨文件去重空转 | `knowledge_miner.py:648` | 参数改名 `known_texts` 或调用方传原文 + 补跨文件断言 |
| 零命中缺口把"没查到/被截断/too_short"当缺口 → ROI 整张表基于假缺口 | `tools/ingest_roi.py:173-188` | 按 `budget_exhausted/reason` 排除并单独计 `retrieve_unknown` |
| ROI 产物不含 `factors`/窗口参数/KS 对照集身份 → 事后不可解释、不可复算 | `tools/ingest_roi.py:573-589` | 落 `factors` + 参数 + `ks_entries_hash` |
| 缺口画像把主人真实提问原文（最多 60 条/90 天）发到远端，未过 `filter_hits` | `tools/ingest_roi.py:121-154` | 走同一套 PII/密钥过滤；`send_query_text=false` 时拒绝算 ROI |
| `Review` 因子三套口径（推荐数/ chunks / 全量） | `tools/ingest_roi.py:257,316,346,440` | 统一成"人审单位"（待审条数）并固定命名 |
| `dist/wsl2/wsl/verify.sh` 的 `release_match` 是空断言（`installed_release` 只在 CLI 合成，status.json 里没有） | `verify.sh:100,139` | 从 `installation.json` 读并与 `running_release` 比 |
| 回滚不重载"import 时定死 release"的消费者 | `cli._rollback` | 复用 `reload-consumer.sh` 或在回执里明确要求 |
| 迁移脚本备份落点与运维文档"统一放 backups/"冲突 | `tools/migrate-outbox-v12.py:82` | 统一到 `backups/` 或文档承认例外 |

### 2.2 记录在案（P2）—— **已完成第一批 + 第二批（2026-12-01）**

已修：机器级 patch 层顺序（冻结层最后）、禁用工具名单（补 `tool-agent-team`、删不存在的
`tool-subagent-list-agents`）、删掉 `DSH_PERMISSION_MODE` 死代码（保留为 env 过滤器）、
事件租约续租（`store.renew_event` + `worker._LeaseHeartbeat`）、`attention_watch` 默认 home
走 `host.default_home()`、WSL2 unit 补 `PYTHONDONTWRITEBYTECODE`、`install.py` 的 `LABEL`
引用 `host.LABEL`、`bridge-remote upgrade` 先解到暂存目录再替换、`dsh-worker --check` 的
错误路径、`consumer-agent-runs` 定期清理、`migrate-legacy-units.sh` 的 sudo home、
`workbench.run(session_id=…)` 假承诺、`OUTBOX_RELEASING_STATES` 死常量、CONTRACTS 三处事实
（`user_version`、迁移链、outbox 行号）。

**还没做**（都记在这里，别再靠记忆）：
- `install.py` 没有 `--home`：对非默认 home 的远端机器执行 upgrade 时该选项被忽略。
- `dist/wsl2/install-windows.ps1` 把 `install.py` 的所有非 0（含"已提交未激活=3"）折成 exit 6。
- `_scan_artifacts` 用 `rglob` 先物化整棵树再截 200 条（大 workspace 上每个失败都白扫）。
- `max_concurrency` 解析后未使用（`worker.tick()` 一次只领一件）。
- `inbox.claim_version` 只写不读（要删得走 schema 迁移，暂留）。
- 入站附件没有总量配额（每消息 60 MiB + 7 天清理已够，真超了再说）。

### 2.2.0 原始 P2 清单（保留作背景）

- `workbench` 里 `DSH_PERMISSION_MODE` 是死代码（角色分离**只靠 overlay 文本**）；机器级 patch 层排在消费者 overlay **之后**，与"overlay 冻结"声明相反。
- 禁用工具名单漏 `tool-agent-team`、`tool-subagent-list-agents` 这个 id 在 base 里不存在（静默失效）。
- `worker` 的任务租约 2100s 不续租，机器睡眠/时钟跳变即被重领（同一 `space` 双跑）；`max_concurrency` 解析后从未使用。
- `attention_watch.py` 的 `DEFAULT_HOME` 硬编码 macOS 路径（WSL2 上会新建空库）；自称"不写 bridge 目录"但写了自己的 state 文件。
- `install.py` 与 `bridge/host.py` 各写一份 `LABEL`；`install.py` 没有 `--home`（远端非默认 home 时静默忽略）。
- WSL2 的 unit 模板缺 `PYTHONDONTWRITEBYTECODE=1`（会把 `__pycache__` 写进 release）。
- 提醒幂等键按来源消息 id：同一条消息第二次带**不同时间**会静默返回旧行。
- 契约漂移：`CONTRACTS.md` 仍有 `user_version=11` 残留；`docs/plan-s3b-windows-worker.md` 已改但 `docs/ops-remote-manage.md` 的"摘表退版本号"捷径没排除 v8/v12（已在 §4 补一句）。

## 3. KS / ROI 算法口径速查（从代码读出，供人对账）

`ROI = Value / max(0.05, Cost)`；`Value = 0.40·Gap + 0.25·Demand + 0.20·Novelty + 0.15·Quality`；
`Cost = 0.50·LLM + 0.30·Review + 0.20·Risk`；A ≥ 2.0 / B ≥ 1.0 / C < 1.0。
`K`（条目知识性）= 0.35·命题 + 0.30·具体 + 0.20·可复用 + 0.15·非琐碎；
`S′`（候选得分）= 0.45·exec + 0.35·spec + 0.20·recency。tier：`high`(K≥0.70 且 S′≥0.60) / `normal` / `borderline` / `low`。

**已核没问题**：因子构造都在 [0,1]、有除零下限、全 0/缺失/负值不产生负分或异常；`profile_hash` 不含问题原文；
`--dry-run/--no-write` 零写盘；`share_teaching` 幂等链（本地账本 + 服务端 text_hash）完整；
PII 打码覆盖邮箱/手机/身份证/卡号/飞书四类 ID 且密钥整篇拒绝；Go 侧 N+1 修复未改变口径。

**待修口径**：`Review` 三套单位；`LLM` 把条数/字符块/表格估算混算；`Quality` 对 doc/sheet 源退化（大文档恒 0.7）；
`Cost` 下限 0.05 让"源够小"就等于"性价比高"（A 档 2.90 就是这个机制）；`explain_source` 硬编码权重与
`VALUE_WEIGHTS/COST_WEIGHTS` 两份真值；`mine_incremental` 的通知阈值（S′≥0.7）自称已废弃仍在用。

## 3.5 Windows 真机验收（2026-11-30，WSL2 开发机）

那台机器的库停在 **v7**、release 是 `a24c76ab53ebb285`，仓库树是旧快照。整条升级链真机跑通：

| 步骤 | 结果 |
|---|---|
| 上传新代码（`git archive` → scp → `/tmp/bridge-new`） | 5 个迁移工具齐、`SCHEMA_VERSION = 12` |
| 停 `bridge` + `dsh-consumer` | 两个 unit 均 inactive，无在途 outbox |
| 备份 | `backups/state.sqlite3*.pre-v12-*` + 每个迁移脚本各自的 `VACUUM INTO` |
| 迁移链 v7→v8→v9→v10→v11→v12 | 每步自检 `integrity_check=ok`、外键干净；v12 后 147 行、状态分布不变、`attach` 列在 |
| 装新 release + 重启 | `running == installed == 73f1971b14cfa335`，`receiving_healthy: true` |
| `doctor --assert` | **rc 0 / verdict ok**；`capabilities: verified 11 / unavailable 4（source=probe）` |
| 产物回传（真机） | 用 `publish_file` 发 1 个 CSV 到该机教材私聊 → outbox `sent`、`reply_id` 有值；飞书侧 `msg_type: file` ✅ |
| 入站附件（真机） | 往教材私聊发 1 张 70B PNG → `attachments_of` 解析出 `image_key` → `download_all` 落地 → **字节完全一致** ✅ |
| 单测（unittest，该机无 pytest） | `test_inbound` 24 / `test_attachment_cli_contract` 6 / `test_outbox_v12_migration` 10 / `test_capabilities` 24 / `test_identity_contract` 9 —— 全 OK |

**过程中抓到并修掉的一个真 bug**：迁移脚本的"服务还在跑"闸门原本只看 `status.json` 心跳年龄
（<120s 就算在跑）。真机上"刚停服 3 秒"被自己的闸门拦住 → 改成**先看 pid 是否还活着**
（`os.kill(pid, 0)`），心跳只作旧版 status.json 的兜底。

**该机的历史积压**（不是这次引入的）：`inbox_needs_attention=67 / outbox_needs_attention=57 /
events_dead=30`，最老积压 340 小时；`dsh-worker` unit 是 inactive（那台机器没跑干活端）。
这两点只影响"待人工项清账"和"任务派发"，与附件两项无关，留给该机 owner 处置。

## 4. 判据（本轮）

```bash
python3 -m pytest -q                       # 全量
python3 -m pytest -q tests/test_workbench.py tests/test_report_back.py tests/test_consumer_safety.py
python3 -m pytest -q tests/test_store.py tests/test_service.py tests/test_task_approval.py
python3 -m pytest -q tests/test_install.py::SchemaGuardTests
python3 -m pytest -q tests/test_outbox_v12_migration.py
```
