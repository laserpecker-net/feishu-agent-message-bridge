# KS 性能冒烟（I-03）——本地临时实例实测

> **这不是线上实测。** 线上 KS 现在只有白名单占位身份、`company_entries=0`（生产库不该被灌测试数据）。
> 本文的数字来自**本机自己起的临时实例**：`docker run postgres:16-alpine`（随机端口）+ 现场
> `go build` 的 `knowledge-server`（随机回环端口）。测完即毁，全程只访问 `127.0.0.1`。
>
> 脚本：[`tools/bench_ks.py`](../../tools/bench_ks.py)，复跑一条命令（约 2–3 分钟；**别和全量 pytest 同时跑**，AGENTS §7）：
>
> ```bash
> /usr/bin/python3 tools/bench_ks.py                 # 2k + 10k
> /usr/bin/python3 tools/bench_ks.py --sizes 2000    # 只跑 2k
> ```
>
> 原始样本（含每次迭代的耗时）在 `var/bench/ks-<n>.json` 与 `var/bench/summary.json`——`var/` 不进 git。

## 环境

| 项 | 值 |
|---|---|
| 日期 | 2026-11-27 |
| commit | `5b2f6c9`（工作树含本轮的 KS 代码与工具） |
| 机器 | macOS 26.5.1 / arm64 / 10 cores |
| Go / Python / Docker | go1.26.8 darwin/arm64 / 3.9.6 / 29.2.1 |
| PG | 容器 `postgres:16-alpine`，`-c synchronous_commit=off -c fsync=off`（只影响**写入**耐久性，不影响读路径） |
| 链路 | 客户端 → Go HTTP（回环）→ PG（容器 TCP）；比线上多一跳 TCP，属**偏悲观** |

## 方法（可复跑）

1. `docker run` 临时 PG（随机端口、名字带 pid），`CREATE DATABASE ksbench_<n>`；
2. `go build ./cmd/knowledge-server` → 用临时白名单（合成身份 `ou_benchopenid…` / `bench-client`）+ 随机回环端口起服务；
3. **走真实写端点** `POST /v1/teachings` 灌 `<n>` 条合成教材（3 个主题词 + 唯一编号，40~70 字；
   `tokens`/`text_hash` 由服务端自己算——脚本不复制分词算法）；
4. 测四段：单条 `POST /v1/retrieve`、12 条一批 `retrieve`、claim 附加延迟（**真实客户端**
   `bridge/shared_teach.fetch_remote` + 本地 merge + `report_usage`）、`GET /v1/report?days=30`、
   100 并发 `retrieve`；
5. 分位数用 **nearest-rank**（`sorted[ceil(p*n)-1]`），与 Go bench 常见口径一致；retrieve 预热 5 次后采样 60 次。

数据规模与形态：条目的 `kind` 按 principle（每 20 条）/pointer（每 3 条）/fact 混排，
查询取 12 条"关于 X 和 Y 的约定是什么"（每批命中约 96 条 = 12 × 8）。

## 结果

| 规模 | 单条 retrieve p50 | 单条 p95 | 12 条批 p50 | 12 批 p95 | claim 附加 p50 | p95 | report p50 | 100 并发 p99 | errors |
|---|---|---|---|---|---|---|---|---|---|
| **2,000 条** | 20.04 ms | **24.03 ms** | 235.38 ms | 261.78 ms | 269.25 ms | **298.02 ms** | 7.53 ms | 366.51 ms | 0 |
| **10,000 条** | 25.16 ms | **39.42 ms** | 301.55 ms | 323.94 ms | 332.23 ms | **350.72 ms** | 11.91 ms | 369.93 ms | 0 |

灌数据走写端点：2,000 条约 6.5 s（310 条/s），10,000 条约 35.9 s（279 条/s）——写路径不是瓶颈。

## 判据对照（TASKS-KS-V1.md I-03）

| 判据 | 2,000 条 | 10,000 条 | 结论 |
|---|---|---|---|
| 单条 `retrieve` p95 ≤ **50 ms**（与 `SEARCH-ENGINE-EVAL.md` 同口径） | 24.03 ms | 39.42 ms | **PASS** |
| `claim` 附加 p95 ≤ **700 ms**（`KS-PROTOCOL.md` §0） | 298.02 ms | 350.72 ms | **PASS**（余量 ~2×） |
| `report` p95 ≤ **300 ms** | 7.82 ms | 12.72 ms | **PASS**（差两个数量级） |
| 100 并发：错误 0、p99 劣化 ≤ 3× 单线程 | 0 err / 1.31× | 0 err / 1.13× | **PASS** |
| 12 条批不撞 `budget_ms=320` 的保险丝 | 0 次 | **4 次**（p95 323.9 ms） | 10k **边缘告警** |

**读法**：I-03 的 50 ms 目标按 `SEARCH-ENGINE-EVAL.md` 的**单条查询**口径是过的；
12 条一批是 claim 的真实用法，2k 时 262 ms 离 320 ms 的预算还有余量，
**10k 时批 p95 324 ms 已经贴住预算，60 批里有 4 次出现 `budget_exhausted`**（个别 query 被 fuse 掉、
退化为空结果）。`claim` 总预算 700 ms 仍安全（350 ms）。

## 发现（按影响排序）

### 1. `candidateHits` 的通用计划退化成嵌套循环，单条 query 多为它多付 ~8 ms

- 单条命中查询 → `pg_stat_statements` 均值：`candidateHits` **8.95 ms**、`fetchCandidates` 0.70 ms、
  `df` 0.57 ms、`countActive` 0.22 ms；
- 同一 SQL 在 `psql` 里 `PREPARE`+`EXECUTE`（自定义计划）只要 **1.2 ms**——说明"好计划存在"，缺的是**让服务端用它**；
- `auto_explain` 抓到的坏计划是 `teaching` 外层 2000 循环 × `teaching_token` 索引探测（`loops=2000`）；
- **验证过**：库级 `ALTER DATABASE … SET plan_cache_mode='force_custom_plan'` 后，单条 p50 **26.7 ms → 18.6 ms（−30%）**。
- **建议（BE 一行改动，不改 SQL）**：`internal/db/db.go` 的 `RuntimeParams` 里加
  `plan_cache_mode = force_custom_plan`（和 `statement_timeout` 并列），并把上面这条数字写进
  `knowledge/internal/db/db_test.go` 或 B-08 的检索测试注释，防止有人为了"通用计划更快"再改回去。
  这条不是正确性问题（结果一致），是 2k 时 ~20 ms、10k 时 ~25 ms 的**固定税**。

### 2. 10k 条时 12 条一批已经贴住 `budget_ms=320`

不是 bug，是设计余量被吃掉了：单条 ~25 ms × 12 ≈ 300 ms，恰好等于预算。
触发条件是"一次 claim 领到 ≥9 条可查事件"（`KS-PROTOCOL.md` §7：9–12 条 → `budget_ms=320`）。
按现状**试点（2 人、≤2000 条）没有风险**；要往 10k 走，先做发现 1（每 query 省 8 ms，12 条批约省 100 ms）。
**建议把"10k + 12 query → `budget_exhausted_total` 应为 0"加进 B-08/B-11 的验收**，别再靠人工冒烟发现。

### 3. 并发与 report 都不是瓶颈

100 并发 retrieve 0 错误、p99 只有单线程的 1.13–1.31 倍（`ratelimit` 在 `KS_RATE_LIMIT=1000` 下没挡流量；
线上默认 20 req/s × burst 40 才是真正的入口约束，那是**故意的**）。
`report` 7.5–11.9 ms，离 300 ms 很远——可以放心给人手动敲。

## 局限（必须一起读）

- **只测了本机**：同一台机器上的 Docker PG 与 Go 服务，比"云主机 + unix socket"多一跳 TCP；
  线上云主机是 4 vCPU / 3.5 GB，核数与这台的 10 核不同——**绝对 ms 不能直接搬到线上**，
  结论只用于"量级判断 + 找瓶颈"，不用于承诺线上 SLA。
- **数据是合成的**：3 个主题词的短条目，查询词与条目词高度重合（命中 13 条/次）。
  真实教材更长、主题更散，候选集会更大，`candidateHits` 会更慢——这条对发现 1 是**放大器**，不是安慰。
- **PG 参数**：容器开了 `synchronous_commit=off` / `fsync=off` 让灌数据快；读路径未调优
  （`shared_buffers` 默认 128 MB，数据集 ~2–15 MB 全在缓存里）。线上 PG 若用小内存实例，
  数字会更差，不会更好。
- **没有跑线上库**：这是硬约束（见文首）。上线闸门的真机数字仍要按 `KS-RUNBOOK.md` §4 在云主机上单独取证。
