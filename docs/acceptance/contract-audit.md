# C-01 跨车道契约审计（服务端 ↔ 客户端）

> 审计方：BE（服务端 owner）；范围：**只读代码** + `KS-SPEC.md`/`KS-PROTOCOL.md` 对照，不改产品代码。
> 基线：commit `5b2f6c9`（工作树含未提交改动），2026-11-27；本地 PostgreSQL 16（docker，端口 55440）。
> 客户端 = `bridge/shared_teach.py`、`bridge/claim.py`、`bridge/knowledge_pending.py`、`bridge/cli.py`（FE）；
> 服务端 = `knowledge/**`（BE）。复跑：`cd knowledge && go test ./... -count=1`；
> `/usr/bin/python3 -m pytest tests/test_knowledge_client.py tests/test_claim_teachings.py -q`。

## 结论表

| # | 项 | 文档口径 | 客户端实现（证据） | 服务端实现（证据） | 结论 |
|---|---|---|---|---|---|
| 1 | 身份头与格式 | SPEC §4.1；PROTOCOL §0 | `shared_teach.py:288-297` 头名 `X-KS-Open-Id/Label/Client-Req-Id`；正则 `:105-106` 与 PROTOCOL 一致；`:309-322` req-id 清洗 ≤64 | `config/whitelist.go:17-18` 同两条正则；`auth/auth.go:50` 401/403/400 映射；`auth.go:247` body 身份字段黑名单 | **符合** |
| 2 | retrieve 预算与 12 条截断 | SPEC §5.2；PROTOCOL §1/§7 | `shared_teach.py:83-86` ≤8→300、9–12→320、上限 320；`:563-592` 截断到 12 条；`:555-561` 客户端 too_short 预筛 | `httpapi/retrieve.go:20-23` 12 条/`budget≤400`/默认 300；`search/search.go:27` MAX_QUERIES=12；`:607` too_short（indexTokens 全单字符） | **符合**（见 D3） |
| 3 | `local_hashes` 请求级 ≤500/32hex | SPEC §5.2 | `shared_teach.py:68,542-552` 保序去重+上限 500+仅 32 小写 hex；`claim.py:446` 请求级只发一份 | `httpapi/retrieve.go:21` 上限 500；`search/search.go` 用 `text_hash[:32]` 前缀比对 | **符合** |
| 4 | retrieve 响应字段与 `text_hash` 二次去重 | SPEC §5.2/§6.4 | `shared_teach.py:620-652` 解析 `results/charter/notes/reason/budget_exhausted`；`:711` 读 `rev`；`:530-536` 读 `norm_impl_hash`；`claim.py:218-219` 按 `text_hash[:32]` 二次去重 | `httpapi/retrieve.go:52-58,126-133` 输出 `ok/api/rev/hash_algo/norm_impl_hash/results/budget_exhausted`；每条 item 带 `text_hash` | **符合** |
| 5 | usage 集合语义/`phase`/`applied` | SPEC §5.3 | `shared_teach.py:729-748` 集合规整（保序去重）；`:750-786` 发 `{phase,events}`、HTTP 200 即成功；`claim.py:482-511` 先 pending 后发送、200 即删；`knowledge_pending.py:216` **`applied=0` 也删** | `usage/usage.go:30` 仅 `injected`；`:81` 每 event 一事务 DELETE+INSERT ON CONFLICT；响应 `ok/applied/rejected` | **符合**（见 D1） |
| 6 | 错误码枚举 | SPEC §5.0；PROTOCOL §3 | `shared_teach.py:419-444` 状态表+分类：400/401/403/404/409/413/429/500/503；400+`hash_algo_mismatch` 单独归 `hash_mismatch` | 实际返回：400（`bad_request/identity_in_body/hash_algo_mismatch/invalid_field`）、401、403、404、413、429、500、503（`httpapi/httpapi.go` 错误常量 + `auth.StatusOf`） | **符合**（见 D5/D7） |
| 7 | create/revoke 幂等与 404 | SPEC §5.4/§5.5 | `shared_teach.py:945-1012` create 接受 200/201、revoke 读 `revoked_at_ms`；`cli.py:1230-1355` 原文确认/`--yes`/退出码 0/2/4；`name` 本地兜底 ≤16 | `teaching/teaching.go:111` create（201/200 deduped，冲突回查 miss→500）；`:209` revoke（200 幂等同时间戳、缺失 404）；`httpapi/teachings.go` 201/200/404 | **符合**（见 D4） |
| 8 | 时间与计数口径 | SPEC §5.8/§10 | 客户端只上报 `event_ref`+`teaching_ids`（`shared_teach.py:729-748`），**不上报任何时间戳** | `usage.Replace` 用服务端时钟写 `used_at_ms`；`metrics/metrics.go:89` `reuse_rounds` 按「人-教材-天」（`used_at_ms/86400000`，UTC）；`:23` 窗口上限 365 | **符合**（见 D6） |

## 偏差清单（阻断：**无**）

| ID | 判定 | 偏差 | 证据 | owner / 建议 |
|---|---|---|---|---|
| D1 | 非阻断 | `/v1/usage` 响应没有 `api` 字段 → 客户端每次 usage 记 1 次 `contract_violations`（不失败）。**服务端符合 SPEC §5.3**（只定义 `ok/applied/rejected`） | 客户端 `shared_teach.py:479-512` 的 `_check_envelope` 要求 `api`；服务端 `httpapi/usage.go:57-62` 只回三个字段 | FE：usage 不要求 `api`（或 SPEC 补字段） |
| D2 | 非阻断 | `GET /v1/teachings` 不返回 `next_after`：客户端读不到（`None` 不报错），CLI `--json` 显示 `null`，无自动翻页 | 客户端 `shared_teach.py:1010`、`cli.py:1372`；服务端 `httpapi/teachings.go` 只回 `ok/teachings`（SPEC §5.6 未定义该字段） | FE 用入参 `after` 自行翻页；若需自动翻页则 DOC 在 SPEC 增字段 |
| D3 | 非阻断 | 客户端 `too_short` 用 `tokens()` 预筛，服务端用 `indexTokens()`+全单字符规则：`"1个"`、`"a b"` 这类客户端会发、服务端回 `reason=too_short`，白占 12 条配额中的一格 | 客户端 `shared_teach.py:555-561`；服务端 `search/search.go:607` | FE（低优先）：客户端预筛对齐 indexTokens 规则 |
| D4 | 非阻断（建议修） | 客户端不校验 `source.title ≤40` 字：超长文档标题被服务端 400 `invalid_field`，CLI 写 `teach_pending.jsonl` 退出 4，**重放同 payload 会永久 400** | 客户端 `cli.py:1168-1187` 原样透传；服务端 `teaching/teaching.go` `validateSource`（title>40 → ErrInvalid） | FE：发送前截断/校验 title ≤40、url ≤512 且 http(s) |
| D5 | 非阻断 | 客户端状态表无 405/501：405 归 `http_405`（4xx 降级不计数）、501 归 5xx 计失败；生产已无 501（7 端点全接线） | 客户端 `shared_teach.py:419-421`（状态表）；服务端 405/501 见 `httpapi/routes.go` | FE（可选）：补 405 表项 |
| D6 | 非阻断 | `days` 上限不一致：客户端允许到 3650，服务端夹到 365；客户端展示服务端返回值，无功能影响 | 客户端 `shared_teach.py:1022`；服务端 `metrics/metrics.go:23` | DOC：SPEC §5.8 写明上限（或 BE 按运营需要放宽） |
| D7 | 非阻断 | SPEC §5.0 列了 409 `conflict`，本实现用"整体替换+幂等"消除并发冲突，**不产生 409**；客户端表项保留无副作用 | SPEC §5.0；服务端 `usage/usage.go:81`、`teaching/teaching.go:111,209` | DOC：SPEC 注明 409 为 v1 保留码 |

## 备注（不是偏差）

- 客户端 `knowledge.send_query_text=false`（隐私开关，`shared_teach.py:258-260`）会让 query 不带正文 → 服务端按 SPEC §5.2-8 回 `too_short`：这是"不发正文"的预期代价，非契约冲突。
- 服务端 `text` CHECK 已由裁定改为 `BETWEEN 0 AND 500`（撤回 90 天清正文留 `text_hash`），客户端不感知。
- 真机网络层（SSH 隧道 8477、超时抖动、`X-KS-Req-Id` 对齐）不在本次静态审计范围，由 I-01/I-02 覆盖。

## 未修改任何产品代码

本审计仅新增本文件；`git status` 里 `knowledge/**`、`bridge/**` 的改动均来自各自车道，未由本次审计触碰。
