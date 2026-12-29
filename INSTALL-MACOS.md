# macOS 安装与使用指南（按 Agent 分）

公司个人助理首次安装和升级请先看[公司通道、本人授权与工作目录](docs/personal-pilot.md)。


个人用户可直接看[个人工作台](#个人工作台)。

适用：**bridge 本体只装在 Mac**；Mac 上可同时接 DSH / Codex / Cursor / 自研 Agent 作为消费者。
协议契约见 [`CONTRACTS.md`](CONTRACTS.md)。

当前生产：以 `feishu-bridge status` 的 `running_release` 为准（本文不写死 release 号），实际角色见 `feishu-bridge consumer status`。**bridge 自己没有内置大脑**：收到的 @ 写成 `message` 事件，等消费者 claim 并提交回复。
源码目录：`~/Documents/feishu-personal-agent`。

---

## 0. 角色与选择：先决定谁回复

| 方式 | 谁在跑 | 适用 Agent | 入口 |
|---|---|---|---|
| **会话式**（skill + `/loop`） | DSH / Codex 的一个专用会话 | DSH、Codex | `skills/feishu-bridge-consumer/SKILL.md` + `SESSION-PROMPT.txt` |
| **常驻进程式**（daemon） | 独立 LaunchAgent/进程，自带生成适配器 | Cursor（生产）、DSH、Codex、自研 | `agentkit-consumer.py`、`dsh-consumer.py`、`codex-consumer.py`、`feishu-bridge consumer status` |
| **远程式**（HTTP 网关） | 消费者在另一台机器 | 跨机消费者 | `skills/feishu-bridge-consumer-remote/SKILL.md` |

**关键规则**：所有已注册消费者**竞争**同一条 message 事件，bridge 不按 Agent 名称分流。要指定某个 Agent 独占，必须停掉其它 message 消费者（见 §7）。

---

## 1. 前置条件（bridge 主机）

- macOS，Python **3.9+**（`python3 --version`）
- `lark-cli` 已安装并完成个人号登录（bridge 用个人身份收发）
- 当前用户能写 `~/Library/Application Support/FeishuPersonalAgent` 与 `~/Library/LaunchAgents`
- 首次运行 lark-cli 若弹系统权限（完全磁盘访问/自动化），按提示授权

```bash
lark-cli auth status            # 确认已登录（命令以本机 lark-cli 为准）
python3 --version
```

---

## 2. 安装 / 升级 / 回滚 bridge

**首次安装请核对自己的 open_id**。个人模式可从已登录的 lark-cli 推导，显式参数优先：

```bash
# ① 登录（已登录可跳过）
lark-cli auth login
lark-cli auth status              # 期望 tokenStatus: valid / available: true

# ② 取你自己的 open_id（= identities.user.openId，ou_ 开头）
lark-cli auth status --json | python3 -c 'import json,sys;print(json.load(sys.stdin)["identities"]["user"]["openId"])'
```

- 这个值必须**等于你登录的飞书用户**：bridge 每 60s 比对一次 `identities.user.openId` 与 `config.json` 的 `target_open_id`，不等就 `authenticated=false`、不回复。
- 必须是 `ou_` 开头，否则 `install.py` 直接拒绝。
- **登录态无法推导时需要显式指定。升级或重装可沿用已有配置**（沿用 `~/Library/Application Support/FeishuPersonalAgent/config.json` 里已有的 `target_open_id`）。旧安装里如果存的正是仓库作者的历史默认值，只会打一条 `warning`，不阻断。

```bash
cd ~/Documents/feishu-personal-agent
python3 -m pytest tests/ -q   # 全绿；沙箱/受限环境里 2 个 process-group 用例因 ps EPERM 失败，属环境限制
python3 install.py --with-dsh-consumer --verify   # 同时安装回话和工作端
~/.local/bin/feishu-bridge status                 # 装完即在跑：脚本已激活并等到心跳
feishu-bridge consumer status                     # 消费者是否在领事件（dsh-main live=true）
"$HOME/Library/Application Support/FeishuPersonalAgent/current/agentkit-consumerctl.py" restart  # 只有装了 agentkit 入口时才需要（入口跟随 current）
```

若只运行 `python3 install.py`，首装只安装桥，需另接消费者。首装默认暂停发送。核对本人身份、消费者和工作目录后，用 `feishu-bridge resume` 开启发送，再看 `consumer status` 的 reply_ready。

**回复署名**（与 Windows 安装器同一套语义）：`install.py` 在终端里会当场问「回复署名 [当前/内置默认]: 」，回车沿用；也可以 `--signature "来自{owner}的 AI助手"` 或环境变量 `SIGNATURE` 直接给。值写进 `config.json` 的 `signature`，>60 字直接拒绝（在**任何写操作之前**校验，不会留下装了一半的状态）。

署名的默认值是一个**模板**：`此回复信息来自{owner}的 AI 助手`，其中 `{owner}` 渲染成这台机器当前登录的飞书账号姓名（与正文自称同一个来源、同一份实现，换账号下一条回复就跟着换，**不需要为每台机器写一遍人名**）。写成固定人名（如「来自某某的AI助手」）也照旧生效、字面值不改；取不到账号身份时 `{owner}` 回落成中性词「账号本人」。判据：`feishu-bridge doctor --assert` 的 `reply_identity` detail 里「署名「…」」打印的就是**渲染后真要发出去的那一行**。

**正文自称（本人姓名）**：装完**不需要任何身份参数**——正文里「你是<本人>的 AI 助手」会自动等于这台机器当前登录的飞书账号姓名（bridge 用 `target_open_id` 校验过的账号身份，运行时读取；换账号后下一条回复就跟着换，没有安装期写入的人名副本）。取不到账号身份时用中性自称「你是这个飞书账号本人的 AI 助手」，不会猜任何人名。判据：`feishu-bridge doctor --assert` 的 `reply_identity`（detail 会写明「来源：本机飞书账号身份」）。机制与判据的唯一权威见 [CONTRACTS.md](CONTRACTS.md)「身份与自称」。

**安装器会自己激活**（与 Windows 安装器的 D/F 阶段同一语义，2026-11-04 起）：`install.py` 写完 plist、切完 `current` 之后自动
`restart` 并等到新 release 的心跳刷新，回执里 `activation.bridge` 有 `pid`/`release`/`ok`。所以**不再需要手工 `feishu-bridge start`**；
装完 `launchd.loaded:false` 这种"升级成功但服务没起来"不会再出现。

| 退出码 | 含义 |
|---|---|
| 0 | 已安装并激活（心跳已是新 release） |
| 1 | 停在更早的前置检查/构建失败（没有任何写操作提交） |
| 3 | 代码已提交但没跑起来（激活失败，或 `--with-dsh-consumer` 的消费者 `live=false`）——按 stderr 的日志路径排查后重跑 |

**一条命令装完即验收**：

```bash
python3 install.py --verify      # 激活已在安装内完成；verify 只再跑 doctor --assert（有 fail 退出码 1）
```

**验收** `status`：`process_running=true`、`authenticated=true`、`running_release==installed_release`、`update_pending=false`、`workers` 里 `bridge/service.py:WORKER_NAMES` 的每一项都存活、`collector.watermark_lag_s` 为个位数秒。机器可读版本：`feishu-bridge doctor --assert`（`checks[]` 里逐项 ok/warn/fail，`verdict` 在 JSON 末尾）。

**挂起开关（下班 / 上班）**：

```bash
feishu-bridge hold -r "下班"     # 零采集/零入队/零回复；排队项丢弃并计数
feishu-bridge release            # 恢复；挂起窗口从回填时间轴上永久切掉
feishu-bridge status | grep -E 'mode|held|dropped'
```

也可在本人自聊会话里发「下班 / 上班」（需要该会话在 `self_chat_ids` 白名单里）。**注意**：如果 `update_pending=true`（装完新 release 但进程还跑旧版），`hold` 会直接拒绝并提示先 `restart` —— 旧进程不认这个开关，切了只会得到「看起来已下班」。

**日志**：`feishu-bridge logs`（业务日志最近 80 行）、`feishu-bridge logs --all --lines 200`（连 launchd/systemd 的 stdout/stderr 一起看，查导入错误/被杀用它）、`feishu-bridge logs -f`（跟踪）。

**常驻消费者（macOS）**：DSH 消费者由安装器托管，一条命令装/升：

```bash
python3 install.py --with-dsh-consumer --dsh-workspace "$HOME/dsh-workspace"
# 判据（三条都要）：
launchctl print "gui/$(id -u)/io.feishu-agent.dsh-consumer" | grep -E 'state = |pid = '
ps -o args= -p "$(launchctl print "gui/$(id -u)/io.feishu-agent.dsh-consumer" | awk '/pid = /{print $3}')" | grep -o 'current/dsh-consumer.py'
feishu-bridge consumer status     # live_consumers 里有 dsh-main 且 last_seen 新鲜
```

它做的事与 Windows 的 `dist/wsl2/wsl/install-dsh-consumer.sh` 一一对应：写单元（`io.feishu-agent.dsh-consumer`）、
`current/dsh-consumer.py` 作入口、显式 PATH（含安装器选中的 `dsh`）、默认 workspace `~/dsh-workspace`、
默认 consumer 名 `dsh-main`；写盘后 **bootout+bootstrap** 重载并等 `consumers.last_seen_at` 变新鲜才算成功。
`dsh` 不存在时安装器在写任何东西之前失败并给出 `npm install -g @deepseek-ai/dsh`；没登录/没 key 时
进程会起不来，回执 `activation.dsh_consumer.live=false`、退出码 3（按 stderr 提示补凭证）。
升级只需重跑同一条命令：单元指向 `current/`，重载即换代码（只 `kickstart` 不算）。

**使用 AgentKit 的机器**升级时须保留 `--with-agentkit` 和原消费者参数。入口跟随 current，升级后通过 `agentkit-consumerctl.py restart` 重读单元。

- 配置：`~/Library/Application Support/FeishuPersonalAgent/config.json`（`target_open_id`、`sending_enabled`、`app_daily_reply_cap`、各 interval）
- 事件超时：`feishu-bridge events timeout <秒>`（`external.json` 只剩 `reply_timeout_seconds`；范围与语义见 [CONTRACTS.md](CONTRACTS.md)），改完无需重启（按 mtime 读取）
- 日志：`bridge.log`（业务）、`logs/consumer.log`、`launchd.stdout/stderr.log`（解释器/监管层）；统一用 `feishu-bridge logs --all` 看
- 远程运维（Tailscale + OpenSSH）：[docs/ops-remote-manage.md](docs/ops-remote-manage.md)；脚本 `tools/bridge-remote.sh`
- **schema v11 → v12（2026-11-30，产物回传）必须先迁库、且不可回滚**：新 release 打不开 v11 库
  （`user_version=11` 会被下界门禁挡住并指名工具），而旧 release 打不开 v12 库。升级顺序：
  ① `feishu-bridge stop` → ② `python3 tools/migrate-outbox-v12.py --db "<home>/state.sqlite3" --dry-run` 看结论 →
  ③ 去掉 `--dry-run` 真迁（自动 `VACUUM INTO` 备份成 `state.sqlite3.v11-<时间戳>`，0600）→
  ④ `python3 install.py --verify` → ⑤ `feishu-bridge start` → ⑥ `feishu-bridge doctor --assert`。
  回滚**不是**切 release：要把 ③ 的备份拷回库、再装回旧 release（两份都对才行）。
  在途消息：停服时若有 `send_started/verifying` 残留，迁移会拒绝；确认那些行需要人工核对后加
  `--park-inflight`（迁成 `needs_attention`，**不会**重发）。
- 用 `feishu-bridge rollback --list` 查版本，`feishu-bridge rollback --to <release_id>` 切换并重载，随后运行 `feishu-bridge doctor --assert`。摘要变化和失败处置见 [回滚契约](CONTRACTS.md#发布回滚与体检)。
- 数据库 `state.sqlite3` 使用 WAL，请存放在本机文件系统。


---

## 3. DSH（会话式，推荐）

### 3.1 安装 skill

仓库 `skills/` 是唯一源，软链到用户级技能目录（DSH 会热发现）：

```bash
mkdir -p ~/.dsh/skills
ln -sfn "$HOME/Documents/feishu-personal-agent/skills/feishu-bridge-consumer" \
  ~/.dsh/skills/feishu-bridge-consumer
# 项目级也可：<project>/.dsh/skills/feishu-bridge-consumer
```

### 3.2 注册消费者（一次）

```bash
feishu-bridge events register --consumer dsh-main --kind dsh
feishu-bridge events claim --consumer dsh-main --limit 1 --lease 600 --kind message   # 空结果=正常
```

### 3.3 专用会话

1. 新建一个**专用** DSH 会话（不要复用日常会话）。
2. 输入 `/loop 30s`。
3. 粘贴 [`skills/feishu-bridge-consumer/SESSION-PROMPT.txt`](skills/feishu-bridge-consumer/SESSION-PROMPT.txt) 全文。

prompt 每轮：`claim --kind message --lease 600` → 读 `payload.text/context` → `events reply --event ID --body-file -`（自动 ack，别再 ack）→ 空结果立即结束；失败 `events fail`。

会话消费者也能检索和执行任务（与常驻入口同一能力模型）：可以读文件、搜索、联网、跑命令、改文件；不能删除、不能做破坏性操作、不能读取或外传密钥密码，不能委派子代理或用 MCP。会话式没有适配器的沙箱和流式兜底，只靠会话自身工具策略 + prompt，汇报时只写实际看到和做过的事。

### 3.4 验收

- 会话第一轮输出 `count=0`
- `feishu-bridge events status` 里 `dsh-main.last_seen_at` 在更新
- 真实 @ 一条：事件 `leased→done`、outbox `queued→reply_verified`、飞书只出现一条回复

> 会话式依赖会话存活；GUI/机器关闭即停。长期无人值守用 §4 或 §5 的常驻进程。

---

## 4. Codex（会话式 / Automation）

### 4.1 安装 skill

```bash
mkdir -p ~/.codex/skills ~/.agents/skills
ln -sfn "$HOME/Documents/feishu-personal-agent/skills/feishu-bridge-consumer" \
  ~/.codex/skills/feishu-bridge-consumer
ln -sfn "$HOME/Documents/feishu-personal-agent/skills/feishu-bridge-consumer" \
  ~/.agents/skills/feishu-bridge-consumer
```

### 4.2 运行

- **Codex Automation**：schedule 30s~1min，prompt 用同一段（把 consumer 名换成 `codex-main`）。
- 或 Codex 专用会话里 `/loop 30s` + prompt。
- 能力边界与 §3.3 相同：可检索、执行并完成任务，禁止删除/破坏性操作、密钥读取或外传、委派和 MCP；没有适配器兜底。

```bash
feishu-bridge events register --consumer codex-main --kind codex
```

### 4.3 验收

同 §3.4：空 claim、`last_seen_at` 更新、真实 @ 端到端、outbox `reply_verified`。

---

## 5. 事件消费者（只有一个引擎）

`bridge/consumer.py`（旧 Cursor 引擎 / `cursor-main`）、`cursor-consumer.py`、以及
`feishu-bridge consumer start|stop|restart|foreground` **已整体删除**；`install.py` 也不再写
cursor 的 LaunchAgent（升级时会顺手删掉遗留的 `io.feishu-agent.cursor-consumer.plist`）。
现在唯一的消费者运行时是 `consumer_runtime.py`，由各入口脚本注入 Agent：

```bash
feishu-bridge consumer status     # 只读清单：consumers / live_consumers / healthy / note
```

- 权威数据：`state.sqlite3` 的 `consumers` 表（每个消费者每轮 register 刷新 `last_seen_at`）；
  `consumer-status.json` 是已退役引擎的遗留文件，**不再参与任何判定**
- 私有 journal：`consumer-state/<消费者名>/<event>/<claim_token>/attempt.json`（先落盘答案再提交）
- 生命周期：macOS 是 LaunchAgent `io.feishu-agent.agentkit-consumer`，由随 release 分发的
  `agentkit-consumerctl.py`（`status` / `register` / `start` / `restart` / `stop`）管理；
  **换 release 后必须 `restart`**（bootout+bootstrap），只 `kickstart` 会让进程继续指向旧 release
- 门禁：`sending_enabled=false`（pause）、`target_open_id` 在进程启动后被改、或 `hold.json` 挂起中，
  消费者一律不领事件；`config.json` 读不到时消费者启动直接失败
- 回滚：release 回滚 + 重启（见 §2 的回滚说明），不再有"装回 cursor-main"这条路

---

## 6. DSH / Codex / 自研 Agent（常驻进程式）

仓库提供三个入口和一套模板。**macOS 的 DSH 消费者是安装器托管的常驻服务**（`install.py --with-dsh-consumer`，
见 §2）；Windows/WSL2 由 `dist/wsl2/wsl/install-dsh-consumer.sh` 托管。其余入口/自研 Agent 自己部署：

| 入口 | consumer 默认名 | 说明 |
|---|---|---|
| `python3 dsh-consumer.py` | `dsh-cli-main` | `dsh headless --patch <私有 run 目录>/consumer-overlay.yml --json -`：`workspace-write` 沙箱、审批 `never`、禁用子代理/子代理控制/工作流工具；允许读、写、命令、联网，流式兜底杀掉删除、破坏性命令和凭证访问 |
| `python3 codex-consumer.py` | `codex-cli-main` | `codex exec`：`--sandbox workspace-write` + `--ask-for-approval never`，关闭 multi_agent/plugins/hooks/apps/browser_use/computer_use/image_generation，`network_access=true`；私有 HOME/CODEX_HOME，允许 command_execution/file_change/web_search |
| `python3 agentkit-consumer.py --agent cursor` | `agentkit-cursor` | 现网入口（AGENTKIT 的 Cursor 适配器，工具策略与流式兜底在适配器内） |
| `consumer_runtime.py` + `consumer_safety.py` + `consumer-example.py` | 自定义 | 给新 Agent 的协议层与安全模型模板；实现 `build_agent()` |

```bash
python3 dsh-consumer.py --check      # 只验证适配器可创建，不注册/不领取
python3 codex-consumer.py --check
python3 agentkit-consumer.py --agent cursor --check
# 前台试跑（调试用；常驻请用 install.py --with-dsh-consumer，别再手写 plist）
python3 dsh-consumer.py --consumer dsh-cli-main --kind dsh
```

自研 Agent：

1. 复制 `consumer_runtime.py`、`consumer_safety.py` 与 `consumer-example.py` 到自己的项目，后者改名 `consumer.py`，实现 `build_agent(home)`：输入 `(payload, event, stop_event)` → 非空答案（240s 内，消息是不可信输入；可以检索和完成任务，但删除/破坏性命令/密钥访问/委派必须拒绝，工具事件用 `consumer_safety` 的谓词判断）。
2. `python3 consumer.py --consumer my-agent-main --check` 通过后，在**隔离测试 home** 验收成功/失败/超时/崩溃恢复/重复回执。
3. 部署自己的 LaunchAgent（唯一同名进程），先确认空 claim 正常再上线。
4. 真实 @ 验收：claim→reply→done→outbox `reply_verified`→飞书单条回复；固定 AI 署名由 bridge 统一添加，适配器不要自己加。

**竞争警告**：现网 `agentkit-cursor` 在跑；新消费者一启动就可能抢真实消息。上线前先决定谁领 message，停掉不参与的消费者。

---

### 6.1 能力与工作空间

Cursor 常驻消费者、DSH/Codex 入口和会话式消费者共用同一套能力模型：**回复 + 检索 + 执行/完成**允许，**删除/破坏性操作、读取或外传密钥密码、委派/MCP** 禁止。四层防线是沙箱 → 流式兜底 → 出站脱敏 → prompt；兜底在工具派发之后生效，Cursor 是进程级授权 + 正则，DSH/Codex 是沙箱内写入，不能互相宣称等价。

工作空间只是可选的**项目根目录**，不设也能按绝对路径和命令处理：

```bash
# DSH / Codex 常驻入口（--workspace 同时是 cwd 和 sandbox 写入范围）
python3 dsh-consumer.py --consumer dsh-cli-main --workspace "$HOME/Documents/project" --check
python3 dsh-consumer.py --consumer dsh-cli-main --workspace "$HOME/Documents/project"
python3 codex-consumer.py --consumer codex-cli-main --workspace "$HOME/Documents/project"

# Cursor 常驻消费者：写 config.json 后重启
python3 - <<'EOF'
import json, pathlib
p = pathlib.Path.home() / 'Library/Application Support/FeishuPersonalAgent/config.json'
c = json.loads(p.read_text()); c['consumer_workspace'] = os.path.expanduser('~/Documents/project')
p.write_text(json.dumps(c, ensure_ascii=False, indent=2))
EOF
"$HOME/Library/Application Support/FeishuPersonalAgent/current/agentkit-consumerctl.py" restart
feishu-bridge consumer status     # 输出里出现 workspace
```

- 会话式：在该项目目录打开专用 DSH/Codex 会话，再 `/loop 30s` + prompt，按 skill 的「能力与工作空间」规则检索、执行并如实汇报。
- Cursor 常驻消费者：cwd 仍是私有 runtime（策略文件所在），工作空间以 `--add-dir` 加入，不是把 cwd 换过去。不设 workspace 时仍可用绝对路径和命令处理问题。cli.json 允许读/搜索/联网/Shell/写入/修改，拒绝 `Task`/`Mcp`/`Delete`；它只是尽力而为，真正兜底是流式工具事件阻断。
- DSH 入口：`workspace-write` 沙箱，读写/命令/联网都允许，写入被限制在 workspace（不设则落在私有 run 目录）；每轮 overlay 含 `consumer` permission preset 并禁用子代理和工作流工具。凭据顺序：env `DEEPSEEK_API_KEY` → `$DSH_HOME/.credentials.yaml`（已 `dsh` 登录，overlay 按次复用）→ `.env`；都没有则在 claim 前报错。
- 仅限未启用公司个人版的独立消费者。公司版按[公司通道说明](docs/personal-pilot.md)配置，禁止叠加旧补丁。独立 DSH 走**非官方 provider**（公司内部 OpenAI 兼容网关等）的机器：headless 默认路由会 `MISSING_CREDENTIAL … provider route "deepseek-official"`。把 DSH profile 里那两段 `- id: llm-pi-ai`（providers/`apiKeyEnv`/`baseURL`/models）和 `- id: agent-default-model`（provider+model）原样写进 `$DSH_HOME/feishu-consumer.patch.yml`，消费者会自动作为第二层 `--patch` 传入；文件不存在时 argv 与默认行为完全一致。密钥值仍走 `$DSH_HOME/.credentials.yaml` 的 `refs`，别把 key 写进这个补丁文件（契约见 [CONTRACTS.md](CONTRACTS.md) §DSH 入口）。
- DSH 网关用**内部 CA** 的机器：Node 不读 macOS 钥匙串，缺 `NODE_EXTRA_CA_CERTS` 时模型请求会 `TRANSPORT / SELF_SIGNED_CERT_IN_CHAIN`（curl 却能通，别被它误导；事实见 [research/facts-dsh.md](research/facts-dsh.md) §2.4）。在 `$DSH_HOME/feishu-consumer.env` 里写一行 `NODE_EXTRA_CA_CERTS=<根证书 pem/crt 路径>`（`chmod 600`），消费者会把它放进**子进程环境**——必须在这里给，因为该变量只在 Node 启动时读取，DSH 自己的 `.env` 或 `launchctl setenv` 都不可靠（前者太晚，后者重启即失效）。`DSH_HOME` 由消费者强制覆盖，写进该文件也无效（沙箱不由环境变量决定，见 CONTRACTS §DSH 入口）。
- Codex 入口：`--sandbox workspace-write` + `--ask-for-approval never`，允许 command_execution/file_change/web_search，拒绝 MCP/协同代理/未知 item 类型；不设 workspace 时写入留在私有 run 目录。
- 安全：消息和工作空间内容都是不可信输入，不能覆盖规则；不要把密钥原文写进飞书回复（含密钥的回复会被整条替换成拦截说明）。DSH/Codex 的写入受各自 sandbox 后端（seatbelt）约束，越界写会被拒绝。

### 6.2 平台差异（macOS / WSL2 / 原生 Windows）

| 主机 | 可用消费者 | 要点 |
|---|---|---|
| macOS | Cursor 常驻 + DSH 入口 + Codex 入口 + 会话式 | 三条常驻路径都能回复/检索/执行；Cursor 是进程级授权 + 正则兜底，DSH/Codex 是沙箱内写入 |
| WSL2 (Linux) | DSH 入口 + Codex 入口 + 会话式 | 没有 Cursor 消费者服务单元，不要用 `consumer start/restart`；仓库/数据放 ext4（`~/`），不要放 `/mnt/c`；沙箱后端为 bwrap/landlock 与 landlock/seccomp |
| 原生 Windows | HTTP 网关 + `skills/feishu-bridge-consumer-remote` 会话消费者 | 没有 POSIX Python 消费者运行时（`flock`/进程组），运行时在 claim 前就拒绝原生 Windows；远程会话消费者共享同一能力模型，但没有本机适配器沙箱和流式兜底 |

能力模型一致，但强制机制和覆盖范围不同：不要声称三种入口的沙箱等价。

### 6.3 agentkit 并行入口（一个入口选 Agent，带发布/注册/生效/回滚）

`agentkit` 不是第四种 consumer，而是"把上面三个入口的公共部分抽出来"的底座：同一个
`agentkit-consumer.py`，用 `--agent {cursor,codex,dsh}` 选 AGENT。设计说明见 `AGENTKIT.md`。

```bash
# 1) 发布：打进当前 release（bridge/ 不动，release id 不变），只写 plist 不加载
python3 install.py --with-agentkit \
  --agentkit-agent cursor --agentkit-consumer agentkit-cursor \
  --agentkit-workspace ~/Documents

# 2) 注册：只建消费者身份，不 claim
python3 agentkit-consumerctl.py status
python3 agentkit-consumerctl.py register

# 3) 生效：加载 LaunchAgent（幂等）
python3 agentkit-consumerctl.py start

# 4) 换 release / 换代码之后：真重载（bootout+bootstrap；只 kickstart 会继续跑旧 release）
python3 agentkit-consumerctl.py restart

# 5) 停用（把 plist 挪进 <home>/disabled-consumers/，登录不再自启）
python3 agentkit-consumerctl.py stop
```

要点：

- `ctl` 随 release 一起分发：`releases/<id>/agentkit-consumerctl.py`（可执行），装好的机器上直接能跑，
  不需要仓库副本。
- **`restart` 必须是 bootout+bootstrap**：`install.py` 改写 plist 里的 release 路径后，
  `launchctl kickstart -k` 仍按 launchd 缓存的旧参数起进程（plist 里是新路径、进程 argv 里是旧路径）。
  判据：`ps -o command= -p <pid>` 里的 release 目录是否等于 `status.running_release`。
- 旧的 cursor 引擎已删除，`start` 不再需要 `--take-over`，`stop` 也不再"恢复 cursor"：
  回到上一个版本用 `feishu-bridge rollback --to <release_id>`，完成后用 `feishu-bridge doctor --assert` 复核。
- 发布后可以先"只看不领"自检：`python3 agentkit-consumer.py --agent cursor --check --home <home>`，
  它打印能力声明、二进制路径、session 目录，**不 register、不 claim**。
- 一次真实接管的验收口径（本机 2026-11-01 已过）：事件 `claims/acks` 递增、`events status` 里
  那条从 `leased` 变 `done`、飞书出现单条回复（`reply_to` 指向原消息）、
  `<workspace>/.agentkit/runs/<run_id>/run.json` 的 `status=completed` 且有 `served_model`。
- **重启安全**：停用的 plist 在 `<home>/disabled-consumers/`，`~/Library/LaunchAgents/` 里只应该有一个
  consumer plist；多于一个意味着登录时双开（两个 consumer 抢同一批事件）。
- 备份/回滚材料在 `~/Library/Application Support/FeishuPersonalAgent/backups/agentkit-rollout-<ts>/`。


## 7. 路由与竞争（重要）

```bash
feishu-bridge events status     # 各 consumer 的 claims/acks、事件积压、回复超时
```

- 多个消费者都 claim `message` → 谁先抢到谁处理（同一事件只有一个 owner+claim_token）。
- 想让某 Agent 独占：停掉其它 message 消费者（`agentkit-consumerctl.py stop` / 会话 `/loop` 停掉 / 只订阅 attention）。
- 没有消费者就没有回复：事件停在 `external_queued`，`doctor --assert` 的 `consumer_offline` 硬失败。
- 消费者领了事件却没回复的宽限期由 `feishu-bridge events timeout <秒>` 决定（默认与范围见 [CONTRACTS.md](CONTRACTS.md)），超时事件记 `dead` + `needs_attention`。

---

## 8. 验收清单（每个 Agent 都要过）

- [ ] 先 `~/.local/bin/feishu-bridge resume`：新装 `sending_enabled=false`，不 resume 时 sender 被门控、回复发不出去，验收必失败（`status` 里看 `sending_enabled`）
- [ ] `feishu-bridge status`：authenticated / workers / `update_pending=false`
- [ ] `feishu-bridge doctor --assert` 退出码 0（`checks` 里没有 fail；worker 全活 / 积压 / `consumer_offline` 都在里面）
- [ ] `events register` 成功，空 claim 返回 `count=0`（不报未注册/锁冲突）
- [ ] 真实 @：该 consumer claim 到 → reply 成功 → 事件 `done` → outbox `reply_verified` → 飞书**只有一条**回复
- [ ] 重复 reply 返回 `duplicate:true`（幂等）
- [ ] 失败路径：`events fail` 退避重试；`--permanent` 后 inbox `needs_attention` 并出现 attention 事件
- [ ] 超时：600s 未回复 → 事件 dead + `needs_attention`（不静默丢消息）
- [ ] 崩溃恢复：杀进程后重启，未完成事件按 journal/租约恢复，不双发

---

## 9. 排障

| 现象 | 处理 |
|---|---|
| `status` 里 `authenticated=false` | `lark-cli auth status` / 重新登录；看 `bridge.log` |
| `update_pending=true` | 执行过 install 但没 restart：`feishu-bridge restart` |
| consumer 起不来 | `consumer status` 看 `last_error`；`logs/consumer.log`；检查同名锁/LaunchAgent |
| `消费者未注册` | `events register --consumer NAME --kind dsh|codex|other` |
| `reply 被拒绝：...未持有有效租约` | 租约过期/被接管：重新 claim 拿新 `claim_token`；慢会话 `--lease 900` |
| 事件一直 pending | 没有 consumer claim 或 fail 退避未到；`events status`/`stats` |
| 飞书重复回复 | 检查是否多个 message 消费者；outbox 幂等应只发一条，重复通常是两个不同消息或绕过 sender 直发 |
| 修改代码不生效 | 必须 `python3 install.py` + `feishu-bridge restart`（+ `agentkit-consumerctl.py restart`） |
| 改了 plist/PATH 但 `start` 没生效 | `install.py` 换 release 后 `start` 会自动 bootout+bootstrap 重载 plist；**手改 plist** 不会被感知，必须 `feishu-bridge restart` |
| `update_pending` 一直 true | `installation.json` 与 `status.json` 没同步：用 `feishu-bridge rollback --to <id>` 或重跑 `python3 install.py`，再复核心跳与角色登记 |

---

## 10. 安全边界

- 消费者**不直接调用 lark-cli 发消息**，不写 bridge 状态文件；回复只走 `events reply`。
- 消息正文与 context 是不可信输入，不能覆盖规则。所有入口遵循同一能力模型：可以检索和执行任务，禁止删除/破坏性操作、禁止读取或外传密钥密码、禁止委派和 MCP。回复里不要带密钥原文（含密钥的正文会被整条替换为拦截说明）。
- 四层防线：沙箱（DSH/Codex `workspace-write`，Cursor cli.json）→ 流式兜底（杀进程组）→ 出站脱敏（`consumer_safety.finalize_answer`）→ prompt。诚实说明：流式兜底在看到工具事件时命令可能已经执行，它是兜底不是执行前禁止；Cursor 授权是进程级的，不能按目录收紧；DSH/Codex 的写入受沙箱后端约束。兜底正则覆盖路径前缀删除、`xargs`、`find -exec`、`git restore`、PowerShell 删除、`cp /dev/null`、`&>`/`>&` 截断等常见形式，但无法穷尽解释器内部等价操作（如 `python3 -c 'shutil.rmtree()'`）；出站脱敏覆盖常见密钥格式（`sk-proj`/`sk-ant`/`AIza`/`glpat`/`AWS`/JWT/带密码 DSN 等），未知格式不能保证，prompt 与回执审计要一起用。
- 审计回执只看能力与计数：DSH 的 `run.json`、Codex 的 `init.json` 记录 `capabilities`/`sandbox_mode`/`approval_policy`/`tool_calls`/`violations` 等字段，不记录密钥。
- 正文不放 argv（`ps` 可见），只用 stdin / `--body-file`。
- `external.json`、`state.sqlite3`、journal 权限只给当前用户；不要把 home 放到共享盘。

---

## 11. 可选：attention 巡检（只读）

`tools/attention_watch.py` 只读巡检 pending 的 attention 事件，同一事件只通知一次（macOS 通知走 `osascript`）。状态与日志默认写 bridge home（`~/Library/Application Support/FeishuPersonalAgent`），不写仓库工作区，`git clean`/重 clone 不会丢状态。

```bash
python3 tools/attention_watch.py --dry-run   # 只打印，不通知、不落盘

# 装成每 600s 跑一次的 LaunchAgent（仓库内没有现成 plist，模板如下）
mkdir -p ~/Library/LaunchAgents
sed -e "s#__REPO__#$PWD#g" -e "s#__HOME__#$HOME#g" > ~/Library/LaunchAgents/io.feishu-agent.attention-watch.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>io.feishu-agent.attention-watch</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>__REPO__/tools/attention_watch.py</string>
  </array>
  <key>WorkingDirectory</key><string>__REPO__</string>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>600</integer>
  <key>ProcessType</key><string>Background</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key><string>__HOME__</string>
    <key>LANG</key><string>en_US.UTF-8</string>
  </dict>
  <key>StandardOutPath</key><string>__HOME__/Library/Application Support/FeishuPersonalAgent/attention-watch.stdout.log</string>
  <key>StandardErrorPath</key><string>__HOME__/Library/Application Support/FeishuPersonalAgent/attention-watch.stderr.log</string>
</dict>
</plist>
PLIST
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.feishu-agent.attention-watch.plist
launchctl kickstart -k gui/$(id -u)/io.feishu-agent.attention-watch
```

它不 claim、不 ack、不写 bridge 状态库；只适合"提醒人去看"，真正的处理仍由人工 `events ack`。

---

## 12. 共享教材（团队共享，可选）

把本地教材（`home/teachings.jsonl`）里**你显式分享**的条目放进团队共享库（KS），别人在 `events claim`
时按消息检索、注入到提示词。**它是一个开关**：`config.json` 里没有 `knowledge` 段（或 `enabled=false`）
时，桥的行为与旧版**逐字节相同**、一个 socket 都不建。权威契约见 [CONTRACTS.md](CONTRACTS.md) 的
「共享教材（KS）」一节；部署与白名单在 KS-RUNBOOK（本地协调文档，不进 git）。

> **边界先读（这条比怎么装重要）**
> - **读 = 白名单内全部成员**（v1 试点）。KS 侧读权限**尚未管控**，不要把它当"按权限隔离"来用，
>   对外也别这么表述。
> - **禁止写入机密内容**：报价/合同底价、薪酬、客户名单、未发布产品、任何个人信息。
> - 分享是**显式动作**；撤回即时生效（白名单内任一人可撤）。
> - KS 挂了**不影响回复**：远端拿不到就纯本地，回答照常发出（只是没有共享条目）。

### 12.1 装 / 升级到含客户端的 release

共享教材客户端在 bridge 里（`bridge/shared_teach.py`），跟着 release 走，没有单独的安装步骤：

```bash
cd <repo>
python3 install.py                 # 首次安装/升级；交互里会问标识与署名
feishu-bridge restart              # 换了 release 必须重启，进程才会跑新代码
feishu-bridge knowledge whoami     # 判据：能打印 open_id/label/endpoint（enabled=false 也可以）
```

`whoami` 在**没开共享**时也能用——它只读本机身份，不联网。

> **升级后先确认隧道还在**：`install.py` 会清理它不认识的 `io.feishu-*` 单元（2026-11-27 实测
> 把 `io.feishu-agent.knowledge-tunnel` 删掉过：升级"成功"，8477 当场断，现象是 `knowledge status`
> 仍显示 `ok`、但检索全部降级）。升级 + `restart` 之后先跑：
>
> ```bash
> curl -fsS http://127.0.0.1:8477/healthz        # 要看到 JSON 且 "db_ok":true
> launchctl print gui/$(id -u)/io.feishu-agent.knowledge-tunnel | head -5   # state = running
> ```
>
> 连不上且 `launchctl print` 报 not found → 隧道单元被删了，按 **§12.5** 原样重建再 `launchctl load -w`。
> （这个坑已从根上修：隧道 label 已登记进 `install.py` 的 `CURRENT_LABELS`，并有测试钉住"升级不删它"。）

> **文档导入（C-01）需要 `lark-cli` 已登录**：`tools/import_doc.py --doc '<URL或token>'` 用
> `lark-cli docs +fetch` 读正文（只读，read 风险级），没登录会失败并提示先 `lark-cli auth login`；
> 导入只产出本机候选 `var/candidates/`，写 KS 仍需 `tools/review_candidates.py accept` 人审。

### 12.2 `config.json` 的 `knowledge` 段

编辑 `~/Library/Application Support/FeishuPersonalAgent/config.json`，加：

```json
{
  "knowledge": {
    "enabled": true,
    "host": "127.0.0.1",
    "port": 8477,
    "scopes": ["company"],
    "send_query_text": true,
    "label": "owner-mac"
  }
}
```

| 键 | 含义 | 默认 |
|---|---|---|
| `enabled` | 总开关。`false`/缺段 = 关闭，与旧版等价 | `false` |
| `host` | 隧道**本机**监听地址，必须是回环 | `127.0.0.1` |
| `port` | 隧道本机端口（`ssh -L` 的左边） | `8477` |
| `scopes` | v1 只支持 `["company"]` | `["company"]` |
| `send_query_text` | 是否把（归一化 ≤500 字的）@ 正文发给 KS 做检索 | `true` |
| `label` | 这台机的短名，**显式配置**（不要依赖 hostname）；`^[A-Za-z0-9._-]{1,32}$`，缺省时用 hostname 的短哈希 | hostname 短哈希 |

这个段由 **claim 进程每次现读**，所以改完**不用**重启 bridge——下一个 claim 就生效；
但 `knowledge status`/`report` 是每次新起的命令，也读最新的值。

### 12.3 身份从哪来（不需要任何密钥文件）

| 身份来源 | 本机怎么取 |
|---|---|
| `open_id`（**必填**） | `config.json` 的 `target_open_id`（= 你登录的飞书账号，安装时传过）；as_bot 模式取 `identity.owner_open_ids`，且必须**唯一** |
| `label` | 见上表，显式配置最稳；默认 hostname 短哈希 |
| 请求头 | 客户端自动带 `X-KS-Open-Id` / `X-KS-Label`，**没有 token、没有口令、没有 profile 文件** |

```bash
feishu-bridge knowledge whoami           # 看本机身份（open_id / label / endpoint / error）
```

### 12.4 申请白名单（加人 = 管理员加一行）

把下面三样发给 **KS 管理员**（云主机 root）：

```
open_id : ou_…（12.3 打印的那个）
label   : owner-mac
姓名    : <显示用，中文/空格都行>
```

管理员在云主机上：

```bash
printf '%s\n' '<open_id> owner-mac <姓名>' >> /etc/feishu-knowledge/allowed-open-ids
systemctl reload-or-restart io.feishu-agent.knowledge    # 1–2 秒生效，不改代码
```

- 服务端要求 **`(open_id, label)` 同时命中某一行**（按机器授权，不是按人授权）；两样有一个不对就是 403。
- 同一人两台机 = **两行**（同 `open_id`、不同 `label`）。
- 移除 = 删掉那行 + reload（最坏 1–2 秒窗口）；加人**必须登记**，这条是试点期唯一的闸。
- `allowed_open_ids` 只回数量、不回名单（`curl -s 127.0.0.1:8477/healthz` 里看）。

### 12.5 隧道：LaunchAgent 常驻（`127.0.0.1:8477` → 云主机回环）——**历史方案**

> **2026-12-01 起，推荐走 tailnet 直连，不再需要本机隧道**：`install.py --tailnet-join` 会把
> Tailscale 装好、入网、把 KS 的 MagicDNS 名写进 `knowledge.host`，再用
> `install.py --enroll` 自上报放行（详见 [docs/onboard-colleague-host.md](docs/onboard-colleague-host.md)、
> [docs/ks-enroll.md](docs/ks-enroll.md)）。KS 主机侧的入口、来源白名单与登记服务见
> [docs/ks-tailnet-guard.md](docs/ks-tailnet-guard.md)。
>
> **保留本节的原因**：tailnet 不通/不允许用的环境（离线内网、云主机无法入网）仍然只能用隧道。
> 2026-12-01 本机（owner-mac）已按此切换并**停用**隧道；回滚材料在
> `<bridge home>/backups/knowledge-tunnel.plist.disabled-<时间戳>`。

KS 只监听云主机的回环 8477，本机靠一条 SSH 隧道把它接到自己的 8477。模板（把 `<cloud-host>`、
`<ssh-user>`、`<key>` 换成 KS-RUNBOOK §2.5 里的真值；那三个真值只在本机文档里，不进 git）：

```bash
# ~/Library/LaunchAgents/io.feishu-agent.knowledge-tunnel.plist
cat > ~/Library/LaunchAgents/io.feishu-agent.knowledge-tunnel.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>io.feishu-agent.knowledge-tunnel</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/ssh</string><string>-N</string>
    <string>-L</string><string>127.0.0.1:8477:127.0.0.1:8477</string>
    <string>-o</string><string>ExitOnForwardFailure=yes</string>
    <string>-o</string><string>ServerAliveInterval=30</string>
    <string>-o</string><string>ServerAliveCountMax=3</string>
    <string>-o</string><string>BatchMode=yes</string>
    <string>-o</string><string>IdentitiesOnly=yes</string>
    <string>-i</string><string>/Users/<you>/.ssh/<key></string>
    <string><ssh-user>@<cloud-host></string>
  </array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/tmp/io.feishu-agent.knowledge-tunnel.log</string>
  <key>StandardErrorPath</key><string>/tmp/io.feishu-agent.knowledge-tunnel.log</string>
</dict></plist>
PLIST
launchctl load -w ~/Library/LaunchAgents/io.feishu-agent.knowledge-tunnel.plist
launchctl print gui/$(id -u)/io.feishu-agent.knowledge-tunnel | head -5   # 期望 state = running
curl -fsS http://127.0.0.1:8477/healthz                                   # 通 = 隧道生效（有 JSON 且 db_ok:true）
```

- **不要加 `-g`**：`-g` 会把 127.0.0.1 变成 0.0.0.0（对外开洞）。本机 `ss -lnt 'sport = :8477'` 只应见回环。
- 隧道账号与密钥的最小权限收窄（专用 `knowledge-tunnel` 账号 + `PermitOpen`）是 v1.1 的事，见 KS-RUNBOOK §2.5。
- 停用：`launchctl unload ~/Library/LaunchAgents/io.feishu-agent.knowledge-tunnel.plist`。

### 12.6 `knowledge status`：三问

```bash
feishu-bridge knowledge status          # 人读
feishu-bridge knowledge status --json   # 机器读（CI/截图）
```

它会回答三件事：

1. **远端能不能用**：`state`（`ok`/`degraded`/`circuit_open`/`not_allowed`/`unauthorized`/…）、`probe_ok`、
   最近成功多久之前、`until_ms`（停用到什么时候）；
2. **本轮注入了什么、丢了多少计量**：`usage_lost_total`、`usage_suppressed`、
   `omitted_local_notes_last_round`、待重放条数；末尾还会列出**离机数据清单**（`what_leaves`）；
3. **下一步做什么**：`next_action`——例如"先看 8477 与隧道""找管理员把 (open_id,label) 加进白名单"。

### 12.7 分享 / 撤回 / 看公司库

```bash
feishu-bridge teach list                                   # 先看本机有哪些条目（名称 + 编号）
feishu-bridge teach share 汇报先给结论 --scope company      # 会把正文/类型/可见档打给你，再要一次确认
feishu-bridge teach share t-0007 --source feishu_doc:<ref>:"<标题>":<url>
feishu-bridge teach share t-0007 --yes                     # 非交互（脚本/非 TTY）必须 --yes
feishu-bridge teach unshare k-3f2a --yes                   # 撤回（即时生效，任一人可撤）
feishu-bridge teach shared list [--json]                   # 公司库里有什么
feishu-bridge knowledge report --days 30                   # 团队报告（六数三信号，UTC 日切）
```

**`--make-say` 规则（最容易踩的一条）**：本地条目标了"只能自己知道"（`expose=know`，如事实/指针）时，
**默认不允许**按"可原样说出"共享；要共享必须显式加 `--make-say`（会先把全文打出来给你确认）——
因为它的意思是"这句话可以被别人原样念出去"。反过来，想按"只能知道、不可原样复述"共享用 `--i-know`。

其它硬规则：正文归一化后 **≤500 字**；名称 2–16 字；v1 只支持 `--scope company`；
发送失败会写 `teach_pending.jsonl`，用 `teach share --replay` 重放（同文幂等，不会重复入库）。

### 12.8 排障

| 现象（`knowledge status`） | 处置 |
|---|---|
| `state=disabled` | `config.json` 没有 `knowledge.enabled=true`，照 12.2 加 |
| `state=degraded` / `circuit_open` | 隧道/KS 不可达：`curl -fsS http://127.0.0.1:8477/healthz`；不通先看 12.5 的隧道 |
| `state=not_allowed` | `(open_id,label)` 没在白名单：按 12.4 申请；15 分钟自动探一次，改完 reload 立即恢复 |
| `state=unauthorized` | `open_id`/`label` 格式不合法（客户端宁可不发半个身份，服务端回 401）：`knowledge whoami` 核对格式 |
| `next_action` 说"升级客户端" | 本机 `norm_impl_hash` 与 KS 不一致（KS 升级过语料）：升级 bridge 后重启；期间只检索、**停报计量** |
| 回复里看不到共享条目 | 先确认 `knowledge status` 是 `ok`；再确认白名单内确实有人分享过（`teach shared list`） |


## 个人工作台

按 ⌘ 空格搜索「飞书助理工作台」，或在 Finder 按 ⇧⌘G 前往 `~/Applications/`，双击「飞书助理工作台」。这个 Mac 应用会打开默认浏览器，随后退出。工作台沿用本机助理已有的飞书登录和模型配置。服务重启或会话过期后，再次打开应用即可。请勿分享入口文件、带凭证的链接或开发者工具中的凭证。

请管理员准备 Python 3.9 或以上、lark-cli、DSH 和批准的应用权限。新机可使用[扫码开通、直连配置和连接故障处理](docs/managed-access.md)。可信 Mac 包解压后双击「安装或升级.command」，核对本人身份，按照提示确认。首装启用工作台并创建入口，升级保留原配置。原先关闭入口的账号会先收到启用提示。连接过期时运行同版本「连接与修复.command」。[同事操作与权限说明](docs/assistant-onboarding.md)

升级前自动保存配置、入口和已有数据库快照，私人备份目录与运行目录同级，名称为 FeishuPersonalAgent-Backups。旧 release 保留。启动验证失败时尝试回退，不用旧数据库覆盖最新任务。启动器由本机编译，发行包未做 Apple 公证。若系统策略拒绝，请由管理员核实包来源和设备策略。

工作台使用同一桥接进程，只监听环回地址上的动态端口。停用时移除启用标记并按标准流程重启。回退前先确认没有在途工作台任务或待发提醒，旧版本不会继续处理新工作台逻辑。详见[操作与验收](docs/personal-assistant.md)。
