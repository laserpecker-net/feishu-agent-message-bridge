# 能力边界（schema v13）验收记录 · 2026-12-09

目标：worker 只干边界内的活，**能力不明确 = 边界外（留给人）**；超纲可退回并留边界记忆。

| # | 判据 | 结果 | 证据 |
|---|---|---|---|
| B1 | 老库 v12 就地迁到 v13（加 2 列，不丢数据） | 通过 | `tools/migrate-tasks-v13.py`：33 任务 / 459 事件不变；`foreign_key_check=[]`、`integrity_check=ok` |
| B2 | 迁移可回滚 | 通过 | `--inject-fault` 退出码 1，库版本仍是 12、无新列 |
| B3 | 空 needs → owner（默认留给人） | 通过（单测） | `test_no_needs_goes_to_owner` |
| B4 | 边界内标签 → worker | 通过（单测） | `test_inside_needs_goes_to_worker` |
| B5 | 边界外/未知标签 → owner | 通过（单测） | `test_unknown_or_outside_needs_goes_to_owner` |
| B6 | 能力清单可缩（配置覆盖） | 通过（单测） | `test_capabilities_override_shrinks_boundary` |
| B7 | worker 领不到 owner 组；人工精确领取可以 | 通过（单测） | `test_worker_cannot_claim_owner_scope` / `test_exact_claim_can_take_owner_scope` |
| B8 | 退回必须自证、退回后回面板并写边界记忆 | 通过（单测） | `test_release_returns_task_to_owner_and_records_memory` |
| B9 | 真机：库已 v13、服务正常、新命令可用 | 通过 | `state.sqlite3 user_version=13`；`feishu-bridge status` errors={}；`task release`/`task decline`/`claim --event` 均可用 |
| B10 | 旧 pending work 事件处理 | 通过 | 迁移后无 pending work 事件（历史均已收口）；遗留 `scope=''` 按兼容规则视同 worker 可领 |

## 未覆盖

- 真机没有跑"批准一张带 needs 的卡 → worker 领走 → 交结果"全链路（需要一条真实任务卡；单测覆盖路由与领取）；
- `worker.capabilities` 配置覆盖只在单测里验证，真机仍用默认五标签；
- 面板 lite 只显示 owner 组：改动在插件代码，未做真机截图（下一个 worker 自检任务时验证）。

| B11 | 边界记忆喂回起草提示词（只带类别+原因，不带标题/任务 id；缺失/坏行不抛错） | 通过（单测 6 条） | `tests/test_boundary_memory.py` |
