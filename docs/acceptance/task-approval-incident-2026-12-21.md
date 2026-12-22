# 2026-12-21 任务卡「做」未批准/过期 · 修复验收（2026-12-22）

事故对象：`tsk_ee21e09daaff`（卡号 #38，2026-12-21 19:08:27 起草，20:08:31 `cancelled`）。
生产任务保持 `cancelled`；未擅自重开/批准；验收用只读账本 + 隔离测试。

| # | 判据 | 结果 | 证据 |
|---|---|---|---|
| I1 | 来源消息已映射到新卡时，消费者回填**旧任务 id** 的更新整条丢弃，不污染新卡 | 通过 | `test_origin_reply_targeting_old_task_does_not_corrupt_new_card`：旧任务 `running`、新卡 `open`、steps 为空、approval_queue 含新卡；`bridge.log` 记 `task step dropped: … mapped=… explicit=…` |
| I2 | `open` 卡不能被回话/失败/超时改成 `running/done/blocked/failed` | 通过 | `test_a_reply_that_reports_running_keeps_an_unapproved_task_open`、`test_open_card_cannot_be_closed_as_done_by_consumer_reply`、`test_failed_origin_reply_does_not_fail_an_unapproved_card`；`test_tasks.py` 失败/超时用例改为先批准 |
| I3 | 事故路径复现后，主人回「做」仍由桥的结构化审批接住并派 work | 通过 | `test_origin_reply_targeting_old_task_does_not_corrupt_new_card`：`try_task_approval` 返回 True；`approval_mid=om_do`、`approval_kind=unique_pending`、hints 含「做」；work 事件 `work:<task_id>` 存在，scope 按 needs 判为 owner |
| I4 | 终态任务不吃迟到回填 | 通过 | `test_terminal_task_ignores_late_task_step`：`record_task_step` 返回 None，state/steps 不变 |
| I5 | 已批准任务的多步回填仍正常 | 通过 | `test_reply_running_on_approved_task_still_works` |
| I6 | 批准回执区分 worker / owner，不再对 owner 说“我按卡上的步骤去办” | 通过 | `test_approval_announcement_distinguishes_worker_from_owner_scope`；`bridge/service.py::_announce_card` 用 `scope_for_needs` 分档 |
| I7 | 提示词阻止模型在没有落账时宣称“已批准/已直派”，并说明 owner 边界 | 通过 | `test_prompt_has_approval_guardrail`；`agent_prompt.TASK_PROTOCOL`「审批护栏」 |
| I8 | 回归 | 通过 | 全量 `/usr/bin/python3 -m pytest -q`：**2507 passed, 1 skipped in 337.42s**；定向 240 passed；首轮唯一失败是旧 `test_cli` 用例（假设 open 可回填 running），已改为先批准 |
| I9 | 生产发布/健康 | 通过 | 桥 `c6842e7d1f6e2bf0`，pid 25931（10:11:09）；consumer 26057、worker 26066；`running_release==installed_release`、`update_pending=false`、`authenticated=true`；`doctor --assert` verdict=ok |
| I10 | 事故现场未被二次改动 | 通过 | `tsk_ee21e09daaff` 仍 `cancelled`；0 work 事件；`needs=[external-system,production,report]`；备份 `state-pre-task-approval-fix-1797905098.sqlite3` |

## 现场证据（只读）

- 事件 551（19:05:27）→ 任务 19:08:27 建账；`consumer-state/dsh-main/551/…/attempt.json` 的
  `task.id=tsk_27435a4bd70b`、`state=running`、`note=收到广告同事反馈…`。
- 19:08:33 后 `tsk_ee21e09daaff` 的 `state=running`、`attempts=0`、`approval_mid/approved_at/started_at=NULL`；
  `steps[0].note` 为该 note、`steps[0].outcome=sent`；无 work 事件。
- 事件 552（19:10:14，私聊「做」）→ `self_intent=infer`；`attempt.json` 的 `task=null`、`task_card=null`；
  outbox 580（19:10:37）正文“收到，批准 #38，我把任务直派给干活端…”。
- 19:38:31 `recover_tasks: 1 个停滞任务已重新排队（已清 approval_mid）`；`attempts` 0→1。
- 20:08:31 `expired 1 task card(s)`；`steps[1]` 为 `note:card_expired`；outbox 581（20:08:45）
  “这张卡过了 30 分钟没人点头，我作废了…”。
- 卡片 `needs` 含 `external-system/production` → 即使正确批准，work scope=owner，`dsh-worker` 不领。

## 边界

- 原任务未补做（无 Meta 查询、无产物）；需重新 @ 或明确重开。owner 边界意味着它仍要本人/面板接手。
- 私聊 `context` 卡片未进 raw `parent_id` 时，多张待批下「做」仍 ambiguous；`批准 N` 可指定。
- owner 任务无额外私聊提醒/后台告警；`doctor` 仅 `owner_work_backlog` warn。
- `recover_tasks` 重开仍无 step note / 任务 id 日志；误 running 后仍可能在重开 30 分钟后过期。
