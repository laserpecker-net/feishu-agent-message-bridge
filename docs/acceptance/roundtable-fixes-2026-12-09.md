# 圆桌复审修复验收 · 2026-12-09（第三轮）

三轮评审：回归缺陷（deepseek）、安全红队（qwen4）、产品运维（deepseek）。以下逐条钉住。

| # | 问题 | 修复 | 验收 |
|---|---|---|---|
| R1 | 插件 schema 常量停在 12（v13 后面板静默退化） | 常量改 13，导出为 `EXPECTED_BRIDGE_SCHEMA` | `dsh-plugin/test/schema-constant.test.js`：与 `bridge/store.py` 常量逐字比对 |
| R2 | 复制包回填命令是死路（work 事件不能 `reply`） | 改为 claim → say --chat → task finish → events ack 四步 | 同测试文件第二例：`client.js` 不得出现 `events reply` |
| R3 | 未知能力标签 fail-open（`['docs','magic']` → worker） | 先看原始标签，未知一律 owner | `test_mixed_unknown_tag_is_outside_boundary` |
| R4 | 事件定位只认 attempt=1（重试后 decline 关错、release 复活） | 改"取最新 work 事件" | `test_decline_closes_latest_event_after_redispatch` |
| R5 | 重派绕过边界、留下两条活 | 重派前收口遗留事件；`_enqueue_work` 缺省按 needs 现算 scope | `test_redispatch_recomputes_scope_and_closes_leftovers` |
| R6 | release 丢原有 needs、允许非 running 退回 | json 解析后合并；只允许 running | `test_release_keeps_existing_needs_and_only_runs_on_running` |
| R7 | 迁移遗留 work 事件 `scope=''` 两端语义相反 | 列默认改 owner；迁移回填 pending/leased → owner；v12 进下界门禁 | `MigrationBackfillCases` + `tools/migrate-tasks-v13.py` |
| R8 | 拒绝话术/回执不真、批准回执说"推到开始干了" | 取消话术改"这条我先不办了"；面板按 `message_queued` 分文案；回执去掉假承诺 | 面板 50 测 + 人工检查 |
| R9 | 边界记忆是提示词注入面（自由文本 reason） | 只喂 needs 类别枚举，不喂 reason | `tests/test_boundary_memory.py` |
| R10 | 真机部署 | release `b472a855132b713d`，errors={}；面板重载 | `feishu-bridge status` |

## 未覆盖（如实说）

- 红队提出的"worker 读/网/进程无隔离、网关 approve 无 owner 校验、设备 API 自报 header"是**既有架构问题**，本轮只修了新引入的边界/面板逻辑，没有动执行侧隔离与鉴权；已列入下一步。
- owner 组任务在 30 分钟后被 `recover_tasks` 翻回 open / 卡片过点的语义，本轮未改（需与"留给人的活"状态机一起设计）。
- 复制→外部会话 claim→回填的真机全链路仍未跑（命令已改对，单测只保证文本形状）。

## 高优先级二批（同日）

| # | 问题 | 修复 | 验收 |
|---|---|---|---|
| H1 | 批过、准备自己做的活 30 分钟后被回收/卡片作废 | `recover_tasks` 跳过 owner 组 | `test_recover_skips_owner_work_but_recovers_worker_work` |
| H2 | worker 挂了时事件永远 pending，面板看不到 | 服务心跳 `escalate_stale_work`（30 分钟）改成 owner + 回话 + 记步骤 | `test_escalate_stale_worker_work_to_owner` |
| H3 | 网关共享 token 可替主人批卡 | approve/reject 要求 mid 是本人真实消息 | `test_gateway_approve_rejects_a_mid_that_is_not_the_owners` 等 2 条 |
| H4 | panel 角色领活不受 scope 约束 | 过滤扩到 `worker`/`panel` 角色；精确领取仍放开 | `test_panel_role_cannot_claim_owner_work` |
| H5 | 队列积压无可观测 | doctor 增 `worker_work_backlog` / `owner_work_backlog` | `feishu-bridge doctor` 输出 |

## 仍未覆盖

- 红队最重的三条（worker OS 级读/网/进程隔离、设备 API 自报 header、边界标签仍是模型自报）需要独立方案与停机窗口，本轮未动。
