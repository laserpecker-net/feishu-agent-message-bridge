# 自动挖掘 → 待确认 · 方案 A 验收（2026-12-18）

范围：`bridge/knowledge_mining.py`、`bridge/knowledge_miner.py`、`bridge/service.py`、`bridge/cli.py`、
`bridge/knowledge_tasks.py`、`console/internal/{store,httpapi}`。生产库/控制台只读核对；探针后已清理。

| # | 判据 | 结果 | 证据 |
|---|---|---|---|
| A1 | 配置默认关闭；本机显式开启；阈值/群聊/上限可配 | 通过 | `test_knowledge_mining.py::test_read_config_defaults_off_and_clamps`；live `knowledge.mining = {enabled:true, include_group:false, min_score:0.7, max_questions:60}` |
| A2 | 候选只按 `value_score>=min_score` 进 pending 队列；client_ref 稳定；重复入队幂等 | 通过 | `test_candidate_maps...`、`test_enqueue_is_idempotent...` |
| A3 | pending 独立队列，不写 `teachings.jsonl`/prompt | 通过 | `test_flush_sends_pending_without_touching_teachings_cache`；live `teachings.jsonl=836` 无 26 条 pending |
| A4 | 控制台失败保留队列并退避，恢复后重试 | 通过 | `test_flush_failure_keeps_queue_then_retries_after_backoff` |
| A5 | miner 24h 调度接入 service，回调/参数透传 | 通过 | `test_tick_runs_miner_and_uploads_candidates`、`test_miner_tick_passes_scope...`、`test_mine_incremental_forwards_include_group...`；live 10:28 自动 tick 写入 `miner_last_run_ms` |
| A6 | 已 rejected 文本不被自动挖掘复活；链接任务重导可重新提出 | 通过 | `test_tick...`/Go `TestDeviceReportAllowRejectedAndLinkTaskFallback`；真机合成候选：mining 重报 pending 26→26，链接任务 allow_rejected pending→27 |
| A7 | 真机 pending 上传（source.origin=miner） | 通过 | 合成候选 enqueue+flush 后控制台 26→27，item `mine:probe-auto-...` pending；已清理 |
| A8 | 控制台/桥新 release 健康 | 通过 | 控制台 `202612181028` active、healthz 三真；桥 `1d3a1ddfc363c6fd`、`update_pending=false`、consumer/worker live |
| A9 | 回归 | 通过 | 全量 Python 2500 passed, 1 skipped；Go `go test ./...` 全绿；定向 knowledge 138 passed / 1 skipped |

## 现场数据

- 控制台（部署时）：`pending 26 / shared 836 / rejected 9`；桥同步 `last_rev=977 / cached=836`。
- 首次自动 tick：10:28；`miner_watermark_ms=1797558932833`（09:55）、`miner_last_run_ms=1797560926607`；
  dry-run `scanned=1 / eligible_pairs=0 / candidates=0`，无候选产生（清账后旧问答已删）。
- 探针清理后控制台回到 `26/836/9`；本地 `knowledge-mining-state.json`、探针 outbox 已清。
- 备份：`<bridge home>/backups/state-pre-mining-1797560888453.sqlite3`；
  `/opt/feishu-kb/backups/kb-pre-automining-20261218.dump`。

## 边界

- 只挖私聊（`include_group=false`）且只送 recommended（`min_score=0.7`）；改配置可放宽。
- 不发飞书通知，只进控制台待确认。
- 清账历史不回填；需新的私聊问答 pair 才会产出候选。
- LLM 失败按既有 24h 节流重试（不是短退避）。
