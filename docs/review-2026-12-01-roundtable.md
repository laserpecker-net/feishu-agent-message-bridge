# 圆桌评审（2026-12-01）：bridge agent 全系统（Windows / mac / KS 前后端 / 安装 / tailnet）

> 方式：**6 个只读审查者并行**（4 个 deepseek-v4 + 2 个 qwen4-max 做跨模型交叉），各覆盖一个子域，
> 产出「P0/P1/P2 + 文件:行号 + 触发 + 后果 + 修法」；主会话汇总、按严重度修，其余进本文 §3 待办。
> 基线：`b5dc94d`（12-01 早）；本轮改动后：见文末提交列表。

## 0. 总评

**单机内的不变量仍然成立**（一条出站出口、事件至少一次 + claim_token 围栏、四档审批、身份一机一种、
能力快照不乐观、失败必留痕），且新增机制（延迟交付 / 进度回执 / 能力证据探测 / tailnet 接入 / 自上报）
单看都对。

**被悄悄破坏的是"跨机/跨层"的不变量**，最常见的一条事故链是：

```
sudo 安装 → enroll 失败但退出码 0 → KS 空状态 derive 出 ok → doctor 全绿
→ 同事机永远读不到共享教材，且没有任何告警
```

本轮把这条链上的每一环都掐掉了（见 §1），并把"看起来绿、其实坏"的判据改成"没成功过就 warn"。

## 1. 本轮修掉（按严重度；每条都有判据）

### P0（安全边界 / 数据正确性 / 进程存活）

| # | 问题 | 修法 | 判据 |
|---|---|---|---|
| 1 | **enroll 的 `name` 可换行注入**两份 root 白名单（`ks-enroll-service.py`）：`name="x\n100.64.0.99 #"` 能往 nft 来源白名单插任意 IP，等于一个令牌可放行多台机 | 姓名/标签/open_id 全部按白名单字符校验（`bad_name`/`bad_label`/`bad_open_id`），非法即 400 不落盘 | `test_enroll.py::InjectionAndRecoveryTests` |
| 2 | **令牌不绑 open_id**：拿到令牌即可用别人的 open_id 登记（冒名写教材/读全量） | `ks-enroll-admin.py issue --open-id`；服务端记录并比对，不一致 403 `open_id_mismatch` | `TokenBindingTests`（正向 + 负向真机各一次） |
| 3 | **单次令牌在并发/重试下不单次**：两个并发请求都通过；apply 失败后第二次静默 200 且不消费/不生效 | `O_CREAT\|O_EXCL` 认领文件（带 120s TTL 回收）+ 应用后**回读 nft set 核验** + 成功才 consume；失败不消费、可重跑 | `InjectionAndRecoveryTests`（并发/失败重试/回读不符各一条）+ 真机 409 复验 |
| 4 | **guard 应用非原子、失败 fail-open**：先 `nft delete table` 再加载，加载失败就"没有任何 drop 规则"+policy accept | 单事务加载（`{delete; table定义} \| nft -f -`），失败整份回滚、旧规则保留 | 真机 `ks-tailnet-guard-apply` 重放 + `nft list set` 元素核对 |
| 5 | **消费者崩溃重启循环**：事件已 `done`、`lease_until=NULL` 时 `float(None)` 抛 TypeError 逃出主循环，重启后同一条 journal 又炸 | `remaining_seconds` 对非数值租约返回 0；`state=='done'` 单独收尾（幂等补提交一次拿回执）；失败缓存不写入 | `CrashRecoveryTests::test_a_done_event_with_no_lease_does_not_crash` |
| 6 | **`recover_tasks` 恢复的任务被 `approval_queue` 的 approval_mid 过滤藏死**（活静默卡死，只剩 shell 能救） | 回 open 时同时清 `approval_mid/approval_kind`；恢复数量至少进日志 | 圆桌回归 + 既有 task 测试 |
| 7 | **KS probe 不发 `X-KS-Label`** → `you_allowed` 永远 false → 403 后"是否已回白名单"判不出来，自动恢复失效 | probe 改走 `identity_headers(open_id,label)`；测试替身也要求双头命中 | `TimeoutScalingTests` + `test_knowledge_client` 全套 |
| 8 | **闸门把 `status` 永久改写**：`--deny-candidate-regex` / 跨文件去重把 status 写成 blocked/duplicate，之后永不重判 | 闸门只写 `bucket/blocked_reason`（派生视图）；重算时把旧 status=blocked/duplicate 复位 pending | `test_candidate_score`/`test_mining` 更新断言 |
| 9 | **`install.py` 无 root 守卫**，而文档让人 `sudo python3 install.py` → root 拥有的 config/release/单元，用户级服务读不了（或装进 /root 形成第二份 bridge） | `main()` 开头拒绝 euid=0（显式 `--home` 例外）；文档统一改成 `sudo -v && python3 install.py` | `_refuse_root_install`（另有 install 全套回归） |

### P1（可靠性 / 一致性 / 可恢复）

| # | 问题 | 修法 |
|---|---|---|
| 10 | **`ensure()` 先装包/入网、后校验参数**：忘了 `--tailnet-ks-host` 或 label 非法就会烧掉一次性 key | 先做纯校验（ks_host/label/authkey 形状），再动系统 |
| 11 | **tailnet key 进 argv**（ps + sudo auth.log 可见） | 探测 `up --help` 支持 `--auth-key=file:` 时写 0600 临时文件传路径（真机 1.104 支持），否则回退并显式告警 |
| 12 | **同一台机在两张 tailnet 的静默错配** | 已在别的 tailnet（dns 后缀不符）直接拒绝并给 `tailnet logout` 指引 |
| 13 | **`install()` 收了 enroll/tailnet 形参却从不使用**（enroll 只在 main 里，且不落盘） | enroll 下沉到 `install()` 尾部：与 CLI 同一条路、回执落 `installation.json`；身份解析改走 `shared_teach.config()` |
| 14 | **`_llm_env` 两个定义互相遮蔽**（新加的 miner.env 加载被旧函数盖掉） | 删旧定义，保留唯一实现 `_llm_env(home)` + 三元组薄封装 |
| 15 | **miner.env 在文档写法下永不加载**：传 `args.home`（可能是 None 或 `~/x`，未 expanduser） | 解析成真实目录；缺失时明确打印"按环境变量走" |
| 16 | **NFKC 膨胀绕过长度校验**：原文 ≤500、归一化 >500 时客户端 `normalize()` 静默截断后发送，云端存半截 | 新增 `normalize_untruncated()`；本地按"归一化后、截断前"判，超长**拒绝** |
| 17 | **混合币种格写错价**：`日常$1599 大促£1229` 会把 1229 写成 `$` | 一格多币种/单数自带币种不符 → 整格作废（不改写数字），测试覆盖 |
| 18 | **submit 失败无上限 + skip 失败被缓存** → 一条卡住的 journal 饿死整台消费者 | `MAX_SUBMIT_FAILURES=3` 后放弃并通知；skip 只缓存成功，失败即 abandoned |
| 19 | **`MAX_TIMEOUT_RETRIES` 不可达**：journal 目录带 claim_token，重试换目录，计数永远 0→1 | 超时计数改按 **event id** 存 `state/timeouts/<id>.json` |
| 20 | **verify 重试用尽覆盖原 reason**，`outbox reverify` 再也捞不回 | 改成 `原 reason; verification retries exhausted` |
| 21 | **Windows interop 的 patch 层顺序反了**（机器层在后，能把沙箱重新打开） | interop 也改"机器层在前、冻结 overlay 在后" |
| 22 | **租约丢失无人消费**（两个进程写同一 space，零报错） | `_conclude` 先查 `lease.lost`：不再投递/落账，留 result.json 给接管方 |
| 23 | **ROI 在 `send_query_text=false` 下必失败**（服务端 too_short → 全 unknown → 误诊"链路坏了"） | 预检直接给可行动错误（临时打开或 `--questions`） |
| 24 | **`--replace` 后旧候选文件"已 accept"早退**，墓碑被无视 → 云端条目永久缺 | 早退分支查账本最新一条；墓碑存在则复位 pending 重建 |
| 25 | **`knowledge_pending.expire` 无锁读改写**（与 append 交错丢 usage 行） | 持同一把 `file_lock`，加 `_expire_locked` |
| 26 | **doctor 把"从未成功"报成 ok**；`bot-acceptance` 自称只读却写库（WAL/迁移） | 空历史 → warn；验收工具改 `mode=ro` |
| 27 | **`answer_of` 把 `[` 开头的纯人话当 JSON**（`[备忘] …` → AgentFailed） | 只按 `{` 判 |
| 28 | **进度回执只覆盖前 12 分钟**（3×240s） | 间隔递增 4/12/24/39 分钟（覆盖 30 分钟的活） |
| 29 | **claim 的 KS 总预算写死 700ms**（tailnet 下 replay 永远"超预算"） | `claim_budget_ms(host)`：回环 700 / 非回环 4000，claim 与 replay 共用 |
| 30 | **文档/契约与实装不一致**（17 处：sudo、KS 只经隧道、8477 只绑回环、host 必须回环、`knowledge status` 两种说法、INSTALL-WINDOWS §14 缺 tailnet 横幅…） | 全部按实装改写；`CONTRACTS.md` 新增「接入层（tailnet）」唯一事实段（三层收敛 + 8478 门禁 + 令牌纪律 + 超时分档）；`docs/ks-tailnet-guard.md` 补齐 socket/转发器/单事务 guard 正文；`INSTALL-MACOS §12.5` 标历史方案；`INSTALL-WINDOWS §14` 加 tailnet 首选横幅 |

### 真机复验（本轮）

- KS 主机：新 enroll 服务 `active`、`healthz 200`；`guard` 单事务重放后 nft set 仍是两台机；
  **正向幂等登记 200**、**同令牌复用 409**、**令牌绑定他人 open_id → 403**。
- 两台客户机：`feishu-bridge tailnet status` 正常；mac `list_teachings: ok`。

## 2. 已确认成立、不需要动的（抽查）

- 出站唯一出口与 `reply` 幂等（同消息同文 → `duplicate:true`，不重复发）；`claim_token` 围栏/租约续租
  （`renew_event` CAS）正确；`MAX_SEND_ATTEMPTS` 到顶进 `needs_attention`（放行集），不饿死后续行。
- 三线程（任务心跳 60s / 进度 / 租约续租 300s）与 `recover_tasks(1800s)`、`DEFAULT_LEASE_SECONDS(2100)`
  配合下，正常长活不会被误回收。
- 多轮 NDJSON（turn_start 复位/turn_end 刷新/final 单次）语义正确；`truncated` tool_call 失败关闭；
  overlay 行 id 逐字存在（`sandbox-policy/approval/permission/credentials` + 5 个禁用工具）。
- bot 能力证据探测"只认证据、判不了就说不知道"；身份一致性闸门 10 条 `is` 断言成立；业务层身份分支
  只有 2 处且都带 `identity-branch:` 标记。
- KS 云端写入主链路（部分唯一索引去重、revoke 幂等、usage LWW 事务）契约对齐；归一化/分词跨语言
  语料 257 行零偏差；白名单热载坏文件保留旧名单。

## 3. 按价值排序的第二批：已全部处理（2026-12-01 晚）

上一轮把下面 10 条定性为"待办"；本轮按价值排序逐条修完，每条都有判据。仍剩下的见 §3.2。

| # | 问题 | 处理 | 判据 |
|---|---|---|---|
| 1 | 列表无 `next_after`，视野封顶 200 条（同文去重/新颖度失真） | 服务端返回 `<ms>:<id>` 游标 + `has_more`（多取一条判断）；客户端 `list_all_teachings()` 翻页读全；`candidate_score --check-ks` 与 `ingest_roi` 新颖度对照集改用翻页；**第一页失败抛错**（不许伪装成"库是空的"） | 真机：两台机都读到 **812 条 / 9 页**（以前只看得到 200 条）；KS 服务已换新二进制并验证 `has_more/next_after` |
| 2 | Windows 入口不透传 `--tailnet-*`/`--enroll`（平台不同答案） | `setup.sh` 解析并真的传给 `install.py`（`set -e` 下用 if）；`upgrade.sh` 认 `INSTALL_EXTRA_ARGS`；`install-windows.ps1` 加 4 个参数、首装/升级两条路都透传；`verify.sh` 加 knowledge 判据（没开=not-enabled，开了必须真查得通） | `tests/test_windows_tailnet_parity.py` 7 条静态判据（PowerShell 逻辑无法在 mac 真跑，已在文档写明） |
| 3 | 同日候选整文件覆盖丢 accepted 回填；`--replace` 把墓碑当活条目 | `_write_candidates` 写前与旧文件 merge（审核结论以旧为准、派生视图以新为准）；`old_batch_entries` 过滤 `revoked_at_ms` | `CandidateMergeTests` 2 条 + import/ingest 全套 |
| 4 | 增量挖掘水位失效（第二次 `load_events` 丢 `since_ms`）+ `mine_incremental` 死代码 | 补 `since_ms`；把 `mine_incremental` 接到 `feishu-bridge knowledge mine`（默认 dry-run，`--apply` 才调模型） | 真机 `knowledge mine` dry-run 输出 scanned/eligible；水位参数不再被丢 |
| 5 | 8478 不在来源白名单 / `--peer-ip-header` 可伪造 / label 撞车 | `--peer-ip-header` 只在 TCP 对端是回环时采信；enroll 遇到同一 label 属于另一个 open_id → 409 `label_conflict`；文档写明 8478 的门禁只有"tailnet + 令牌"与 IPv4-only | `LabelConflictTests` 2 条；真机 enroll 服务已更新并 active |
| 6 | bot 探测每 300s 真下载一次历史附件 | `im:resource` 证据 1 小时内复用，不再重复下载；死字段清理进待办 | `test_verified_attachment_evidence_is_cached_for_an_hour` |
| 7 | ROI 公式内联三份、`--explain` 不读落盘快照 | 统一走 `roi_of()`；`--explain` 优先读 `var/roi/latest.json` 并核对重算值（偏差 >0.01 提示） | `tests/test_ingest_roi.py` 19 条 |
| 8 | 契约/口径小漂移 | 客户端 report days 上限 365 与服务端一致；metrics 字段名注释写清"窗口随 days 变" | 相关测试全绿 |
| 9 | 回话端静默看门狗 180s < 预算上限 420s | 默认 300s（仍能在 420s 预算内发现 stalled） | `test_workbench`/`test_dsh_consumer` 全绿 |
| 10 | `test_identity_contract` 里两个不存在的名字被静默跳过 | 去掉不存在的名字，缺了直接红（12 条判据里 10 条真实生效 → 现在缺一个就失败） | `test_identity_contract` 12 条 |

### 3.1 第二批真机验证

- KS 服务换新二进制（release `5b2f6c9-d2f69722`），`healthz` 200，`/v1/teachings?limit=2` 返回
  `has_more: true`、`next_after: '<ms>:<id>'`。
- 两台机器（mac / 研发机）`list_all_teachings()`：**812 条 / 9 页 / truncated=False**；
  研发机（WSL2 NAT）单页 100 条约 6–8s，Bulk 预算 read 25s / hard 30s（200 条/页实测 12–20s，贴着旧上限）。
- 两台 `doctor --assert` verdict ok；release 都升到 `087caf60e6487642`。
- enroll 服务已更新（label_conflict/peer-ip-header），`active` + `healthz 200`。

### 3.2 真机运维观察（不是代码 bug，需要主人决定）

研发机（as_bot）`doctor` 目前 verdict ok，但有三条 warn，都是**身份与历史数据**导致的：

| warn | 现状 | 说明 / 建议 |
|---|---|---|
| `attention_clear` | `inbox needs_attention=26`、`events dead=27` | 8 天前 AgentFailed 的残留死信；`attention-sweep` 只清 `attention` 表（这次清了 3 条），不碰 `inbox` 死信。要清需要扩展 sweep 或人工 `close`，建议作为单独运维项 |
| `teach_scan` | 教学开着但私聊扫描落后 ~10 天 | **bot 身份读不了私聊正文**（`read_p2p` 平台不支持）：这台机开 teaching 没有输入源。建议 bot 机把 `teaching` 关掉或只保留群里来源 |
| `capabilities` | verified 9 / degraded 1 / unavailable 5 | 平台限制（`read_p2p`/`recall` 等），预期 |

另外：`install.py` 之后**立刻**跑 `doctor --assert` 可能报一次 `service_running fail`（bridge 正在重启、
心跳还是旧 pid）；等 5–10 秒再跑即可，重跑确认 ok。

### 3.3 仍未做（明确保留，不是遗漏）

| 优先级 | 问题 | 为什么暂不做 |
|---|---|---|
| 1 | 同账号多 as_user bridge 无跨机闸门；label 由安装器派生（已统一实现，但唯一性靠 enroll 侧拒冲突） | 需要先定"一账号一 bridge"是否强约束，再加 doctor 判据 |
| 2 | 8478 的网络层收紧（ACL/反代）、IPv6 tailnet | 需要管理台权限或架构决策；当前靠"tailnet + 绑定 open_id 的单次令牌" |
| 3 | ROI 跨源类型（doc/sheet/candidates/queue）的可比性 | 属算法口径调整，需 owner 拍板；`units` 已标注单位 |
| 4 | `--replace` 的窗口期（先撤后建，窗口内云端为空） | 属数据迁移语义变更，需与 KS owner 对齐 |
| 5 | 翻页的**性能**（812 条 9 页 ~1 分钟） | 功能正确性已修；优化方向是服务端加"按 hash 去重"接口，属新特性 |
| 6 | Windows 真机跑一遍新参数 | 本轮只在 mac 上做了静态判据；需 Windows 机器实跑（见 §4 判据命令） |

## 4. 判据

```bash
python3 -m pytest -q                     # 全量
python3 -m pytest -q tests/test_enroll.py tests/test_tailnet.py tests/test_late_delivery.py
python3 -m pytest -q tests/test_mining.py tests/test_candidate_score.py tests/test_ingest_roi.py
python3 -m pytest -q tests/test_capabilities.py tests/test_cli.py tests/test_install.py
bash tools/check-ks.sh --fast            # KS 相关门禁（PENDING/SKIP ≠ 绿）
(cd knowledge && go test ./...)         # KS 服务端（含 next_after/has_more）
python3 -m pytest -q tests/test_windows_tailnet_parity.py   # 两平台参数一致（静态）
```
