# 飞书任务收件箱（Feishu Bridge inbox）—— 实现说明

把本地 `feishu-bridge`（飞书个人助手）派来的活，显示在 DSH 输入框上方的 dock 里：
人在环时领取、在会话里干、回填飞书；人不在时交还机器。**本文只写"怎么实现的"，
行为与失败语义以 [README.md](../README.md) 为准，配置以 [cordis.patch.yml](../cordis.patch.yml) 为准。**

## 两半

| 半 | 文件 | 跑在哪 | 职责 |
|---|---|---|---|
| Host | `index.js` | DSH 宿主进程 | 只读账本、调 bridge CLI、5 条同源路由、会话注入、看门狗/保活 |
| Client | `client.js` | 浏览器 | `conversation.input.dock` 里渲染卡片，所有数据走 Host 的同源路由 |

## Host 半：路由

全部挂在 `/feishu-bridge/*`，每条都过 DSH `connection.requestRejection()`（Host/Origin 围栏，
挡 DNS rebinding 与跨站调用）——与官方 `dsh-host-open-in-app` 同一套写法。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/feishu-bridge/status` | 账本快照 + 本进程持有的活 + 健康信息（同时算作"面板在线"） |
| POST | `/feishu-bridge/start` | 开工：切 cwd + 注入任务说明 |
| POST | `/feishu-bridge/release` | 退回给机器（`events fail --retry-delay 0`） |
| POST | `/feishu-bridge/draft` | 读会话最后一条 assistant 文本当草稿 |
| POST | `/feishu-bridge/report` | 回填：入队 → 落账 → 收尾 |
| POST | `/feishu-bridge/approve` | 批卡：`task approve --kind panel` / `task reject`（面板上的「批准」「不做」）|
| POST | `/feishu-bridge/take` | lite「复制」= 接手：按需注册 `dsh-panel` → `events claim --event --lease 120` → `task note` → `events ack`（ack 失败立刻 `events fail --retry-delay 0` 退回）；已被别处领走的返回 `alreadyTaken` |

POST 的请求体三道门：`application/json`（否则 415）、≤64KiB（否则 413）、合法 JSON 对象（否则 400）。
超过上限不 `destroy()` 连接，而是 `resume()` 读掉余量，保证错误响应写得回去。

## Host 半：读账本

1. 优先 `node:sqlite` 的 `DatabaseSync(path, { readOnly: true })` 直读 `state.sqlite3`
   （`PRAGMA user_version` 必须等于 13，不等就明确说「未适配」，不做任何猜测）；
   已被别处（其它消费者/机器）领走的 `leased` 事件**不进卡片列表**，只折成 `counts.elsewhere`；
2. 直读不可用（模块缺失 / schema 不符 / 读失败）→ 退回 `feishu-bridge events list --state pending,leased`
   （3s 短缓存），此时拿不到任务标题，卡片用需求首行代替；
3. 账本**永远只读**：插件没有、也不会有一条写 `state.sqlite3` 的代码路径。

快照里有三个数组，对应三条**不同的队列**：

- `events`：`kind='work'` 且 `pending/leased` —— **能领的活**（在办区）；
- `approvals`：`tasks.state='open'` 且还没有 `approval_mid` —— **等主人点头的卡**（待批区）。
  这条 SQL 是 `bridge/store.py:Store.approval_queue` 的镜像（同一口径：`state='open'` + 无
  `approval_mid`，按 `created_at` 升序、卡号来自 `cards.card_no`）。桥改判据，这里必须跟着改 ——
  同一个问题不能有两个答案。
- `attention`：`needs_attention` 的 inbox / `needs_attention|outcome_unknown` 的 outbox /
  `dead` 事件（任何 kind）+ `pending` 的 `attention` 事件 —— **没回上的**（只读展示）。
  口径是 `bridge/store.py:Store.attention_items` 的镜像，同样"桥改这里必须跟着改"；
  `summarizeAttention` 还做一件事：同一次失败常常对应三条账本记录（消息行 + dead 事件 + 派生待办），
  展示上按 `mid:<消息 id>` 归并成一行（派生项进 `also`；每来源取前 5 条，超限时只保留已加载行），
  `total`=几件事、`entries`=账本条数（`entries` 用 DB 总数兜底）。
  `test/attention-list.test.js` 钉住这些口径，
  面板**不领取**这批事件：它们属于回话端（`replier`），`panel` 角色本来也领不到。

## Host 半：写动作只经 CLI

`invocation()` 每次都拼成 `feishu-bridge --home <bridgeHome> <子命令> …`
（`--home` 必须放在子命令前，`bridge/cli.py` 的解析器就是这么认的）。正文一律走 stdin，
从不出现在 argv 里（`ps` 看不到活的内容）。

## 面板上批卡（0.4.0）

```
POST /feishu-bridge/approve  {taskId, decision: "approve"|"reject", note?}
  → feishu-bridge task approve <id> --mid panel:<consumer>:<uuid> --kind panel --body-file -
    （仅 lite:false + sessionWork:true 追加 --executor dsh-panel@<host>；lite 只是批准，不写 executor）
  （reject 走 task reject <id> --mid panel:<consumer>:<uuid>，没有 --kind）
  → bridge 在同一事务里 approve_task → running + 落 work 事件
  → worker 领取执行；lite 面板不领，owner 组在面板上等「复制=接手」
```

三个刻意的选择：

1. **`--kind panel` 是独立一档**，不过 `approval.parse_answer` 的自然语言三态判定——面板上没有
   "他说了什么"，只有一次点击；混进 `command` 就等于在审计列里写假话。
2. **形状在插件这层先校验**（`tsk_` 前缀 + 两个决定词）：请求不对直接 400，**一次 CLI 都不起**。
3. **三种失败分开说**：`old-bridge`（老 release 没有 `--kind panel`，让人去飞书批）、
   `not-pending`（这张卡已经被批/拒/过期）、`cli-failed`（真出错）。不给一句"失败"了事。

## 2026-12-17：lite 的注册/接手/收尾边界

- **lite 不常驻注册**：`tick()` 在 lite 下不调用 `heartbeat()`；只在 `take` 前按需注册。
  这样面板开着也不会让 headless worker 每次白等 `PANEL_GRACE_SECONDS=120` 秒。
- **`take` 用短租约（≤120s）**：claim → note → ack 是瞬间动作；进程若死在中间，事件最多
  2 分钟回队列，不会锁 `workLeaseSeconds=7200` 秒。ack 失败会 `events fail --retry-delay 0`
  立刻退回；被别的 consumer 持有（claim 空 + 快照 leased）返回 `alreadyTaken`。
- **复制文案**：taken 分支也带 `events register --consumer dsh-manual`（幂等）；非 taken 分支的
  `task finish` 带 `--keep-event`，随后 `events ack` 才关事件。
- **`report` 的 finish 带 `--keep-event`**：保持 say → finish → ack 合同；老 bridge 不认识该参数时
  自动退回不带它的 finish（旧语义），再 ack。
- **`task finish` 接受 `blocked`**：worker `release_to_owner`/`blocked` 后人工接手能结案；
  终态任务不再留 pending/leased work 事件。
- **已知缺口**：attention 栏每来源只取 5 条，超过 5 条时 `total` 按已加载行归并会偏小；
  权威清单仍是 `feishu-bridge attention list`（详见 README）。`sessionWork:true` 旧模式只对
  `scope='worker'` 的活生效，owner 任务请走 lite「复制=接手」。

## 收尾顺序（合同）

```
events say   （入队 → outbox，挂原消息，失败降级 --chat）
task finish  （落账：running/blocked→done + 扫产物登记；report 传 --keep-event）
events ack   （收尾事件、释放租约）
```

与 `bridge/worker.py` 的 `_conclude` 同一纪律："① 入队 → ② 落账 → ③ ack"。
反过来的后果很具体：ack 成功而 finish 失败时，事件已 done、任务仍 running，谁都没法再收尾。
所以 **finish 失败就不 ack**：保留条目与租约，界面上让人重试（`say` 的幂等键带正文摘要，不会重复发）。

## Host 半：状态文件

`<DSH_HOME>/feishu-bridge/inbox-state.json`（0600，`schema: 1`）记"本进程认为是自己持有的活"：
eventId / taskId / claim token / 租约 / 阶段 / 会话 / 原 cwd / 工作目录。

- 写：临时文件 + `rename` 原子替换；读-改-写整段持一把 `flock` 式锁文件（`inbox-state.json.lock`，
  `open(..., 'wx')`，超过 5s 视为残留锁），并在锁内**先读回磁盘再改**——两个宿主实例共用同一个
  profile 时不会互相覆盖。
- 这不是 bridge 的账本，删掉它的后果只是"面板不知道自己在持有什么"，bridge 侧租约到期会自动回队列。

## Host 半：启动对账与看门狗

- 启动：本地记录逐条问 bridge「还是我在租吗」，不是就丢、是就同步令牌与租约；
  顺手统计"桥上挂着我的名字但本地没记录"的租约（只**显示**不抢——多个宿主实例共用 consumer 名时，
  抢会把别人正在干的活顶掉）。
- 每拍（`pollMs`）：归还超时保留（`reserved`）、`working` 租约到期先还原 cwd 再丢记录、
  在办期间按 `keepAliveSeconds` `task note` 保活。
- **没有客户端在线时不领活也不读账本**（`tick` 的 presence 闸）：DSH 只是启动着、没人打开页面时，
  不会把活抢走再超时退回。
- 但**看门狗与保活在没人看页面时照样跑**：关了标签页不等于放弃已经在办的活——`reserved` 到期照样退回、
  `working` 照样按 `keepAliveSeconds` 刷 `updated_at`（否则长活会被 `recover_tasks` 判停滞）。

## Host 半：开工与注入

- 任务目录：`session` 模式 `<会话当前 cwd>/.dsh-feishu-tasks/<task_id>`；`bridge` 模式
  `<work_root>/<task_id>/space`。任务 id 只接受 `[A-Za-z0-9._-]{1,64}`（它会被拼进路径）。
  拿不到会话 cwd 时会退回 `<work_root>` 下的同名目录——所以"不写 bridge 状态库"不等于"不写任何文件"：
  插件会建任务目录，但**不会**写 `state.sqlite3` / `hold.json` / `config.json`。
- 注入：`sessionController.prompt({ sessionId, mode: 'queue', content: [...] })`。任务说明里
  **只放任务要求**（任务卡 / `requirement`）；来源消息原文不进会话——它是不可信输入，
  只给会话 id 让人自己去飞书看。
- 落在会话里的第一句是带纪律的说明（产物写在工作目录内、不删除、不碰密钥、只汇报实际做过的事）。

## 安全

- 零 `@deepseek-ai/*` 运行时依赖；只用 Cordis ctx 服务 + `node:*` 内置模块。
- 所有路由都过 `connection.requestRejection()`；缺 `connection` 服务时回 503（失败关闭，不是放行）。
- 任何异常都不向 Cordis 抛：`apply()` 逐段 try/catch，加载失败只让这一行 UI 不出现。
- 只有一个 `setInterval`、一个 `fs.watch` 和短命的 CLI 子进程：不常驻子进程，
  不会干扰 `dsh-web restart` 的忙闲检测。
- 客户端文案目前是中文（与这套系统其它文档一致）；要加多语言时走客户端 locale，别在组件里写死。

## 运维：怎么就地更新（不重启宿主）

1. 改代码 → `node --check` + `npm test`（本目录）；
2. `touch` 一下 profile 的 `cordis.patch.yml`（真改一个字符也算，注释即可）触发 `patchReload: live`；
3. 看 `<DSH_HOME>/logs/web-stdout.log` 是否出现新的 `host half ready plugin=<版本>`，以及
   `web-stderr.log` 是否干净；
4. 面板刷新一次：`GET /feishu-bridge/status` 的 `pluginVersion` 应该就是新版本。

为什么可行：HMR 的 profile 重载会比对 `profileRoots()` 里已加载模块的 mtime；`profileRoots()`
包含 `node_modules` 下**指向真实目录的符号链接目标**，而插件正是 `link:` 装的，所以它的
`index.js` 在比对范围内，变了就从 ESM 缓存里 `evict()` 再 `import()`。
单纯改插件代码不会触发（源码监听要 `hmr.root`），所以要"碰一下" patch 文件。

## 测试

```bash
node --check index.js && node --check client.js
npm test          # = node --test "test/*.test.js"
```

- `test/pure.test.js`：配置归一化、取件顺序、单条静默、注入文案、幂等键、老 bridge 识别；
- `test/host.test.js`：stub ctx（假 webServer/connection/effect + 临时 bridgeHome + `/bin/false`
  当 CLI）验证路由注册、status 结构、三道门的状态码、以及"没人看面板时不注册不领活"；
- `test/report-order.test.js`：**收尾顺序合同**（say → finish → ack）用假 CLI 钉住，
  覆盖 finish 可重试失败 / ack 失败 / `state-refused` / 老 bridge 没有 finish 四种结局。
  **三份测试都不碰真 bridge、不发任何飞书消息、不写 `~/.dsh` 以外的任何地方。**

## 2026-12-09：宿主编排收口到 `compat.js`；默认不占会话

- **DSH 依赖面**：`compat.js` 是唯一碰 `sessionController` / `workingDirectory` / `agents` /
  `sessions` / `workspaceRegistry` 的文件；`index.js` 只调它的窄接口。每个能力先探测，
  缺了返回 `{unsupported:true}`，调用方给可读错误而不是抛异常。
- **默认零污染**：`sessionWork: false` 时 ①面板不 quickClaim（活由 dsh-worker 领）；
  ②`start` 直接返回 `session-work-disabled`；③客户端不渲染「开工」按钮，只显示一句说明。
- **版本探测**：`readDshVersion()` 依赖 `DSH_INSTALL_DIR` 或 argv 推断；探不到时
  `dshVersionKnown=false`、`dshTested=false`，客户端显示「宿主版本未知」而不是假装适配。
- **升级冒烟**：`tools/dsh-compat-smoke.sh <版本>` 在隔离 prefix/home/端口里跑一遍；
  判据是 `host half ready` 日志 + 五个注入服务名仍在目标版本文档里。

## 2026-12-09（续）：飞书任务工作区

- 目录根：`worker.work_root = ~/feishu-work/feishu-bridge-worker`（bridge 重启后生效）；
  面板 `workRootMode: bridge` 用同一个根，任务目录是 `<根>/<task>/space`。
- 登记：插件启动时 `compat.ensureWorkspace()` 幂等登记 `feishu-bridge-worker`。
  实测 `workspaceRegistry.create(path, { name })` 是位置参数签名（对象签名会抛
  `The "path" argument must be of type string`），所以 compat 里先试对象、失败退回位置参数。
- 失败不阻断：宿主没这个能力时面板照常，只在健康提示里写一句"任务工作区没有登记"。
