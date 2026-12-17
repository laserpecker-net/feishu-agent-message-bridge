# 任务调度全链路走查与修复验收 · 2026-12-17

范围：飞书 bridge 任务调度「识别 → 分发 → 领取 → 执行/收尾」+ DSH 面板 lite 接手链路。
代码在 `bridge/{store,cli,approval,gateway,service,worker,boundary}.py`、`consumer_safety.py`、
`agent_prompt.py`、`dsh-plugin/{index,client}.js`。生产库只读，未重启、未发版。

| # | 判据 | 结果 | 证据 |
|---|---|---|---|
| A1 | `task_card`/`direct_work` 的 `needs` 完整到达 `task draft|direct` 并落库 | 通过 | `test_consumer_task.py::CardDraftTests::test_card_needs_reach_task_draft`、`test_owner_direct.py::OwnerDirectParsingTests::test_direct_work_needs_survive_and_outside_tags_stay_visible` |
| A2 | `['docs','magic']` 不再被剥成 `['docs']` 误派 worker；`owner_direct` 未知/边界外标签留 owner | 通过 | `test_capability_boundary.py::test_mixed_known_and_unknown_needs_is_not_stripped_at_storage`、`test_owner_direct.py::test_direct_work_with_outside_needs_is_kept_for_owner` |
| A3 | 网关批准、blocked 重派使用同一份 `worker.capabilities` | 通过 | `test_gateway.py::test_gateway_approval_honors_configured_worker_capabilities`、`test_capability_boundary.py::test_redispatch_honors_configured_capabilities` |
| A4 | recover 收口旧 leased 事件；重批后只有一条可领事件 | 通过 | `test_task_scheduling_audit.py::RecoveryAndExpiryCases::test_recovery_closes_old_event_and_reapproval_has_one_claimable` |
| A5 | worker 离线（pending）不被 recover 抢走；服务顺序 recover→escalate→expire 不把已批准任务作废 | 通过 | `test_task_scheduling_audit.py::test_offline_worker_order_escalates_to_human_not_cancel` |
| A6 | 已取消/已完成任务遗留的 pending 事件不再被 escalate 升级/发群消息 | 通过 | `test_task_scheduling_audit.py::test_escalate_ignores_terminal_task_and_closes_its_event` |
| A7 | recover 回 open 的卡按重开时间算 30 分钟 TTL，不在同一拍过期 | 通过 | `test_task_approval.py::test_recovered_card_ttl_starts_at_reopen_not_original_creation` |
| A8 | 引用 done 任务重开清旧批准字段、可再进待批队列；引用 cancelled 不复活 | 通过 | `test_task_scheduling_audit.py::TaskContextReopenCases`（2 条） |
| A9 | `task finish` 接受 `blocked` 并关事件；`--keep-event` 留给 ack；`task cancel` 关事件且拒绝 done/failed | 通过 | `test_task_finish.py`（4 条新增） |
| A10 | 多步回复不累加 `attempts`；draft 同源消息只建一张卡 | 通过 | `test_tasks.py::test_continuation_steps_do_not_burn_dispatch_attempts`、`test_task_scheduling_audit.py::DraftDuplicateCases` |
| A11 | worker 投递失败保持 running，重领用 `result.json` 补发；不重跑模型 | 通过 | `test_worker.py::test_report_failure_keeps_task_running_and_retries_result_delivery` |
| A12 | `doctor` 能看见 running 但无 pending/leased work 的"隐形在办" | 通过 | `test_task_scheduling_audit.py::test_doctor_sees_running_task_without_pending_work` |
| A13 | lite 面板不注册/不心跳；`claimableIds` 跳过 owner；`take` 短租约/失败退回；复制文案补齐 register/keep-event | 通过 | 插件 68 tests：`pure.test.js` scope、`report-order.test.js` lite 不注册 + old-bridge 回退、`schema-constant.test.js` 文案 |
| A14 | 全量回归 | 通过 | `/usr/bin/python3 -m pytest -q` → **2491 passed, 1 skipped**（含 `test_clean_history.py` 3 条）；`node --test "test/*.test.js"` → 68 pass |

## 现场只读复核（2026-12-17 10:07–10:18，未写生产库）

- `tasks`：唯一非终态 `tsk_27435a4bd70b`（running，自 12-16 11:21）；无 open/blocked。
- `events`：22 条 work 全 done；0 pending/leased；message 1 dead（526）；attention 1 pending（527）。
- `consumers`：`dsh-panel` 14 claims / 7 acks / 7 fails（历史 panel 先领后退）；`dsh-worker` 16/16/0。
- `_work_backlog`：修复后返回 `orphan_running={count:1, ...}`，`doctor` 会出 `orphan_running_tasks` warn；
  该任务事件 531 已 done、scope=owner，属于"人工接手未 finish"，不是队列漏领。
- 526/527 与 inbox `needs_attention` 是 12-15 一次回复失败的三条记录，面板归并成 1 行。

## 发布与清账（2026-12-17 11:13–11:16）

| # | 判据 | 结果 | 证据 |
|---|---|---|---|
| A15 | 发布新 release 并重启桥/consumer/worker；面板热重载 | 通过 | release `19ad762439462c4b`；`running_release==installed_release`、`update_pending=false`；部署回执 consumer/worker `reloaded:true, live:true`；11:17–11:20 又经历 3 次重启（同一 release），最终桥 pid 94080、consumer 92432、worker 92435；`web-stdout.log` 第 68 次 `host half ready plugin=0.5.0` |
| A16 | lite 面板新版不再常驻心跳 | 通过 | `dsh-panel` 最后心跳 11:13:44；11:16:02 `last_seen_age=137.8s`、`live:false`；claims/acks/fails 仍 14/7/7 |
| A17 | 清账：终态任务/旧消息清掉，在办任务与最近 24h 保留，触发器还在 | 通过 | `tools/clean-history.py --older-than-days 1 --apply`：tasks 35→1、task_messages 41→6、cards 38→1、inbox 610→16、outbox 550→32、events 479→10；备份 `backups/state-pre-clean-1797477259483.sqlite3`；`inbox_keep_ids`/`outbox_keep_rows`/`outbox_immutable` 均在；`tests/test_clean_history.py` 3 条 |
| A18 | 清账后服务健康 | 通过 | `doctor --assert` verdict ok；`attention_clear` ok；`worker_work_backlog`/`owner_work_backlog` ok；仅 `orphan_running_tasks` warn（保留的 `tsk_27435a4bd70b`） |

清账口径：**终态任务全删；`open/running/blocked` 保留；早于 1 天的 inbox/outbox/events 删；最近 24h
消息保留（24h 回填会重新捞回，删了会重复回复）**；在办任务关联的消息/卡片/work 事件无条件保留；
inbox/outbox 的 BEFORE DELETE 触发器在单事务内临时摘除、删完按原 SQL 重建。`work/` 产物目录、
`groups/scans/meta/reminders/consumers` 与 config 未动。

部署前备份：`backups/state-pre-deploy-1797477209197.sqlite3`；清账前备份：
`backups/state-pre-clean-1797477259483.sqlite3`。回滚桥：`feishu-bridge rollback --to ed043de3b21e6275`
+ `restart`；回滚清账：停桥后把 clean 备份拷回 `state.sqlite3`。

## 发布后仍存在

- 保留的唯一在办任务 `tsk_27435a4bd70b`（running，真实未收尾；`doctor` 的 `orphan_running_tasks`
  warn 指它）。未替主人判完成/取消；需要清掉可 `task finish`（或 `task cancel`）后再跑一次
  `tools/clean-history.py --apply`。
- attention 每来源仅加载 5 条，超限时 `total`/ref 只覆盖已加载行（权威：`attention list`）。
- `sessionWork:true` 旧模式只领 worker scope；owner 任务走 lite「复制=接手」。
- clipboard 被拦时 `take` 已收口事件，当前仅界面报错，未做自动重试复制。
