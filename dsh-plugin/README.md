# dsh-plugin —— 飞书 Bridge 的 DSH 面板插件

把 bridge 派来的活显示在 DSH 网页的输入框上方：**人在环**时由人领走、在 DSH 会话里干、干完回填飞书；
**人不在（或 bridge 下班）**时由 headless `dsh-worker` 接手。插件只通过 bridge 的 CLI 和只读账本工作，
**不写 bridge 的状态库**。

面板上有**三条队列**，别混：

| 队列 | 从哪来 | 面板能做什么 |
|---|---|---|
| **待批**（等主人点头的卡） | `tasks.state='open'` 且还没 `approval_mid` | 看卡片标题/卡号/等了多久，**「批准」「不做」两个按钮**（0.4.0 起） |
| **在办**（可领/已领的活） | `events.kind='work'` 且 `pending/leased` | 开工、退回、回填、收尾 |
| **没回上**（待人工项） | `needs_attention` 的 inbox / `needs_attention\|outcome_unknown` 的 outbox / `dead` 事件（任何 kind）+ `pending` 的 `attention` 事件 | **只读展示**：会话、时间、原因、正文摘要。这批属于回话端（`replier`），`panel` 角色领不到，所以不给按钮——要处理走 `feishu-bridge attention list` |

同一次失败在账本里通常是**三条**记录（消息行 + `dead` 的 message 事件 + 桥派生的 `attention` 待办）。
面板按**来源消息**把它们归并成一行（`另有 N 条：event:526 dead、event:527 pending`），
在**每来源最多取 5 条**的展示上限内 ref 不丢；标题里的数字数的是「几件事」，括号里的「账本 N 条」是记录数。
上限之外的行目前不加载、也不显示（已知缺口：`total` 只按已加载行归并，超限时偏小；`Store.attention_items`
本身没有 LIMIT，以 `feishu-bridge attention list` 为准）。

「没回上」的口径是 `bridge/store.py:Store.attention_items` 的镜像（与「待批」对 `approval_queue`
的做法一致）：那边是权威，桥改了判据，`dsh-plugin/index.js` 的 `summarizeAttention` 必须跟着改，
`test/attention-list.test.js` 钉住三类来源、上限与降级。为什么要有这一栏：`message`/`attention`
事件过去不在面板的订阅范围里，一条消息在回话端连挂 5 次变 `dead`、桥又派生一条待办，
面板仍然写着"待办 0 条"（2026-12-15 真机）。

批准是**结构化信号**：面板调 `task approve --kind panel`（不过自然语言三态判定、`hints` 为空），
bridge 在同一个事务里派 `work` 事件。默认 lite 面板只批准、不执行，所以**不写 `executor`**
（2026-12-17 起）；`owner` 组的活在面板上等「复制=接手」，`worker` 组由 headless 干活端领。
只有旧的 `lite:false + sessionWork:true` 模式才在批准时写 `dsh-panel@host`。

**lite 不再常驻注册成 panel**：它不领新活，注册只会让 headless worker 每次白让路 120 秒；
`take` 那一刻才按需注册（`events register --role panel`），事件用 60–120 秒短租约，
`ack` 失败会立刻 `events fail --retry-delay 0` 退回队列。

## 依赖的 bridge 能力

| 能力 | 用途 |
|---|---|
| `events register --role panel` | lite 在 `take` 时按需注册；非 lite 面板在线时 headless 干活端为它让路（`bridge/store.py` 的 P2） |
| `events list / claim / fail / say / ack` | 发现待办、领活、退回、回填、收尾 |
| `task finish <id> --artifacts-dir DIR [--keep-event]` | 交付后把账本从 `running`/`blocked` 收尾成 `done`，并扫任务目录登记产物；`report` 用 `--keep-event` 留给随后的 ack |
| `task note <id>` | 开工留痕 + 在办保活（刷新 `tasks.updated_at`，防被 `recover_tasks` 判死） |
| `task approve <id> --kind panel` / `task reject <id>` | 在面板上批卡（`--kind panel` 是 2026-12-07 那版 bridge 新增的一档，审计用它区分"飞书里发话"与"面板上点击"） |
| `state.sqlite3` 只读 | 发现待办、拿任务标题（`user_version` 必须 = 13；插件常量与 `bridge/store.py` 由测试盯住） |
| `hold.json` 只读 | bridge「下班」期间面板不领活（与 `bridge/hold.py` 同一 fail-open 语义） |

需要含 **panel 角色 + `task finish`** 的那版 bridge release（2026-12-05）。更旧的 bridge 上：

- 没有 `--role panel` → 面板**能看不能领**，界面上直接写原因（不再"显示待办却永远不领"）；
- 没有 `task finish` → 回填仍会入队飞书并收尾事件，但账本收尾/产物登记做不了，界面显示 `finishUnsupported` 提示升级；
- 没有 `--kind panel` → 面板**能看卡、不能点**，按钮报 `old-bridge` 并让人去飞书回「做」/「批准 N」
  （不给一句"失败"就完事）。

## 安装

```bash
# 1) bridge 侧先装好上面那版 release
# 2) 装进 DSH 的 web profile（本地开发用 link 即可）
dsh plugin --profile web add /path/to/feishu-personal-agent/dsh-plugin
#    或在 DSH 里说：把 <该目录绝对路径> 装成插件（plugin_manager install_bundle）
# 3) 刷新 DSH 页面：输入框上方出现「飞书桥 · 待办 N 条」
```

面板要**有页面在轮询**才算「在线」：没人看的时候它不领活、不发心跳，活还是机器的。

## 停用 / 卸载

- **停用（保留安装）**：DSH Plugins 页面关掉该插件；或把 [cordis.patch.yml](cordis.patch.yml) 里这一行的
  `disabled: true` 加上（bundle 层里的那一行，不是某个人的 profile patch）。
- **卸载**：`dsh plugin --profile web remove @local/dsh-feishu-bridge`
  —— 依赖与 bundle 层会被一起删掉，不用再手改 `dsh.profile.bundles`。

## 更新（不重启 DSH）

插件用 `link:` 装进 profile，且 web profile 是 `patchReload: live`：**改完插件代码后，改一下
`<DSH_HOME>/profiles/web/cordis.patch.yml`（哪怕只加一行注释）**，就会触发一次 profile 重载，
被改过的模块会从磁盘重新导入就地生效——不需要重启 `dsh-web`，也不影响正在跑的会话。

判据：`<DSH_HOME>/logs/web-stdout.log` 里出现新的一行
`[feishu-bridge] host half ready plugin=<新版本> …`，且 `web-stderr.log` 没有这一行的报错。
只改插件代码本身不会自动触发（profile 没开 `hmr.root` 的源码监听）。

## 配置

**只有一处定义**：[cordis.patch.yml](cordis.patch.yml) 的注释；代码里的 `normalizeConfig()` 是最终裁决。
本 README 不再复制第二张配置表（复制过，就一定会有一天两边不一样）。

`bridgeHome` / `bridgeBin` / `bridgeCommand` / `consumer` / `pollMs` / `presenceMs` / `reserveLimit` /
`reserveSeconds` / `workLeaseSeconds` / `keepAliveSeconds` / `workRoot` / `workRootMode` / `taskSubdir` /
`cwdMode`，逐项含义见上面那个文件。

## 和 DSH 的耦合：只有一层

面板**只在一个文件里碰 DSH**：`compat.js`（会话注入、工作目录、Agent 查找、将来的工作区注册）。
其它逻辑（账本、卡片、回填、状态机）不 import 任何 DSH 东西。规矩：

- 每个能力**先探测再用**，拿不到就返回 `unsupported`，不抛、不猜；
- 版本探测不出来时显示**「宿主版本未知」**，**不算已适配**（以前 unknown 被当成通过，是 bug）；
- 升级 DSH 前先跑一次隔离冒烟：`tools/dsh-compat-smoke.sh <目标版本>`——
  它会在独立 prefix/home/端口里装目标版本、link 本插件、起一次 web，确认面板还能加载、依赖的服务名还在。

## 2026-12-09 起：面板只做"三动作"（lite 模式，默认开）

面板**不领活、不注入会话、不写宿主存储**。每个待处理任务一行，三个动作：

| 动作 | 行为 |
|---|---|
| **复制任务信息（= 接手）** | 先按需注册 `dsh-panel`，把派发事件在账本上**收口**（`POST /feishu-bridge/take` → `events claim --event <id> --lease 120` → `task note` → `events ack`；ack 失败立刻退回队列），再复制一段可直接粘贴的文本：任务 id、事件 id、来源会话、原始消息、任务要求全文，外加干完回填的命令（`events register` → `events say --chat` → `task finish`）。接手之后**其它会话的面板不会再提示这条活**；如果这条已被别处接走（事件仍 leased），面板只提示持有人、不再重复领取，也不会给出"已收口、去 finish"的误导文案。 |
| **拒绝执行** | 一条命令闭环：`feishu-bridge task decline <task_id>` 完成"取消任务 + 回一句'现在不太方便' + 关掉该任务所有未收口事件"；同群 10 分钟内最多回一条，避免刷屏。 |
| **不予处理** | 什么都不做，这一行在面板上收起；任务仍留在队列里。 |

**60 秒没点任何动作 = 默认不予处理**（只在页面可见时计时；切走暂停，不会在你人不在时自动跳掉）。

**接手后任务仍是 `running`**：事件已收口，面板（只列 pending/leased 事件）不再显示它；这是
"已接手待收尾"状态。干完必须跑复制文案里的 `task finish`（`blocked` 任务也支持），否则它会以
`running` 留在账本里。`doctor` 新增 `orphan_running_tasks` 一行专门报这批"在办但没有待领事件"的活。

判据（真机已验证）：面板渲染出三按钮与倒计时 → 点「拒绝执行」→ 账本 `state=cancelled`、`steps` 有拒绝记录、对应 work 事件关闭、飞书收到一句"现在不太方便"。

## 飞书任务的工作区（lite 模式下不再自动登记）

- 任务的目录根是 `~/feishu-work/feishu-bridge-worker`（bridge 的 `worker.work_root`，
  面板配置 `workRootMode: bridge` 跟着同一个根）；
- 插件只在**非 lite 且 `ensureWorkspace: true`** 时**尽力**在 DSH 里登记这个工作区（幂等；宿主
  不支持时只在面板上显示一句说明，绝不因此让面板不可用）；默认配置 `ensureWorkspace: false`，
  lite 下不登记；
- 注册信息写在 DSH 自己的 `~/.dsh/storages/workspace.json`，插件不碰它。

## 行为（lite 模式）

1. **显示"留给人"的活**（`events.scope='owner'`）；已被别处（别的会话/机器/消费者）领走的活
   **不在本会话摊成卡片**，只留一句"另有 N 条在办（别处）"——否则同一件事会在每个会话里重复提示。
2. **不预领取、不注入会话、不切 cwd、不写宿主存储**：**不常驻心跳/不注册**（避免让 worker 白等
   120 秒）；唯一的注册与账本写动作都在「复制=接手」里（`register` → claim → note → ack，全走 CLI）。
3. **拒绝**：调 `feishu-bridge task decline`（取消 + 回话 + 关该任务所有未收口事件一条事务；同群 10 分钟节流）。
4. **复制=接手**：先按需注册并收口派发事件，再复制任务/事件/来源会话/原始消息/要求全文 + 回填命令
   （`events register` → `events say --chat` → `task finish`）。接管失败（事件刚好被收口/被别的
   consumer 持有）会如实显示原因；`alreadyTaken` 只表示"别人正在做"，不会假装事件已收口。
5. **旧 `sessionWork:true` 模式**：仍保留"在当前会话开工"的代码，但只有 `scope='worker'` 的事件能被
   批量领取；owner 任务请走 lite 的「复制=接手」。修改 `worker.capabilities` 后，网关批准与重派也
   使用同一份清单（2026-12-17 修）。

## 失败语义（都显示在界面上，不装作成功）

| 情况 | 界面 | 能否重试 |
|---|---|---|
| 注册失败（bridge 太旧 / 无权） | 面板黄字 + 原因 | 修好 bridge 后自动 |
| 领活失败 | 面板黄字（`lastError`） | 下一拍自动 |
| 回填·入队飞书失败 | 行内红字 | 能（条目还在） |
| 账本收尾（`task finish`）失败 | 行内红字「已入队、账本没落」 | 能；幂等键含正文摘要，改稿后重发不会被当重放吞掉 |
| 事件收尾（`ack`）失败 | 行内红字 | 能（租约仍在本机时保留条目） |
| 租约到期还没交付 | 面板黄字 + 自动还原会话 cwd | 已自动交还队列 |

## 跨平台

- **客户端（面板 UI）**：与操作系统无关（纯 React/DOM + 同源 fetch）。
- **Host 半**：跑在 DSH 进程所在系统里。bridge 只支持 macOS 与 Linux/WSL2，所以按这两种系统实现：
  `bridgeHome` 默认值按平台取，每次 CLI 调用都显式带 `--home`（读写同一个目录），
  `bridgeCommand` 可给命令加前缀（例如包一层 `wsl.exe`）。
- **只读账本失败时降级**：sqlite 直读不可用（模块缺失 / schema 不符 / 读失败）时退回 `events list`，
  此时卡片拿不到任务标题（用需求首行代替），其余功能不变。

## 与 DSH 升级的关系

- `package.json` 的 `engines.dsh` **只写下限**（`>=0.2.2-rc.4`），不设上限：DSH 升级不会被插件挡住。
- 版本变了不会让插件消失：面板显示「未适配」黄字（实测版本是 `index.js` 里的 `TESTED_WITH`）。
- 只用公开服务（`webServer` / `connection` / `slots` + 会话服务的**能力探测**）：
  缺哪个就退回只读或显示「当前 DSH 未提供该能力」，不会把宿主搞挂。
- `apply()` 里逐段 try/catch：单条路由注册失败只少一条路由，插件加载失败只少这一行 UI。

## 判据（可复跑）

```bash
node --check dsh-plugin/index.js && node --check dsh-plugin/client.js
(cd dsh-plugin && npm test)      # 纯函数 + stub ctx 冒烟 + 收尾顺序合同（假 CLI）；不碰真 bridge、不发飞书消息
```

真机判据：重启 DSH 后日志出现 `[feishu-bridge] host half ready plugin=<版本>`；
面板显示待办条数 = `feishu-bridge events list --state pending` 的 work 条数。
