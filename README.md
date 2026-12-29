# 飞书个人助手（Feishu Personal Assistant）

公司个人助理首次安装和升级请先看[公司通道、本人授权与工作目录](docs/personal-pilot.md)。


首次使用请看[同事使用指南与验收标准](docs/assistant-onboarding.md)。

[个人助理工作台与飞书用法](docs/personal-assistant.md) · [跟进与设置](docs/workspace-control.md) · [Mac 入口](INSTALL-MACOS.md#个人工作台)


用**你自己的飞书账号**收发消息：群里 @ 你的事件由本机会话里的 AI 接住并回复；需要动手的活，
先起一张卡片等你点头，再交给**干活端**在独立目录里做，结果带回群里。

> **这是"个人账号自动化"工具，不是飞书官方机器人。** 使用前请确认这符合你所在组织的合规要求；
> 它读写的是你自己的会话，凭据只落在本机（`0600`）。

---

---

## 两个入口：人装，或让 AI agent 装

- **人装（双击）**：管理员打一个 `feishu-onboard-<label>.zip`，同事双击 `开始安装.command`（mac）
  或 `开始安装.cmd`（Windows），输一次密码/UAC 即可。见
  [docs/onboard-colleague-host.md](docs/onboard-colleague-host.md)。
- **个人知识库网页（已上线）**：`kb-console`——飞书扫码登录后，四档标记自己的知识（待确认/已私有/已共享/不入库）、
  一键共享到团队库、丢外部链接变成候选。部署与回滚见 [docs/ops-kb-console.md](docs/ops-kb-console.md)。
- **网页自服务（规划中）**：KS 上跑一个安装门户，同事打开链接 → 生成并下载自己的安装包 → 双击装 →
  页面显示"已登记"。流程与安全清单见 [docs/portal.md](docs/portal.md)。
- **agent 装**：把仓库地址和三个凭据文件交给同事的 agent，让它照
  [AGENT-INSTALL.md](AGENT-INSTALL.md) 做（clone → 一条安装命令 → 五条自检 → 删凭据 → 回报）。

> 本仓库是**公开**的，但**任何密钥都不在仓库里**：Tailscale key / 登记令牌 / 应用 secret /
> LLM key 一律由管理员单独发、只放 0600 文件、用完即删。`tests/test_repo_hygiene.py` 会扫
> 真密钥形状与个人信息，进 git 前先过它。

## 它解决什么问题

在飞书里被 @ 的时候，人往往**不在电脑前**，或者回答一句要跳三个地方查资料。
这个桥把"被 @ 的消息"变成三件可以自动化的事：

1. **回话**：AI 读懂消息、查资料、给出回答，挂在原消息下面（带引用）
2. **帮你办事**。在已启用的本人自聊里 @ 自己，写清要交付的文件和要求。信息足够时，助手会给出任务编号。其他人提出的任务先等你批准，超出自动执行范围的任务会提示等待人工接手。
3. **查进度、收结果**。在本人自聊里发 `进度 1`，把数字换成实际卡号。助手会告诉你是否已经开工、遇到什么阻碍，以及结果和附件是否已经发送。

例如，在本人自聊里 @ 自己后说「把这两笔订单做成 UTF-8 的 orders.csv，A 买 3 件，单价 29 元，B 买 2 件，单价 41 元。逐行算小计，最后加总数和总金额，在这里交付。」核对结果应为 5 件、169 元。

桥自己**没有大脑**：它只负责采集、排队、发出去。回话与干活是两个职责不同的消费者进程。

---

## 三个角色（代码里就是这样分工的）

| 角色 | 进程 | 职责 | 沙箱 |
|---|---|---|---|
| 桥 | `feishu-bridge foreground` | 采集消息 → 生成事件 → 排队出站 → 读回校验 | —— |
| 回话端 | `dsh-consumer.py`（`dsh-main`） | 答题、起草任务卡、发回执、**只读** | `read-only` |
| 干活端 | `dsh-worker.py`（`dsh-worker`） | 领批准过的活，在 `work/<task>/space/` 里干活、交产物 | `workspace-write` |

- 事件按角色路由：`message`/`attention` 只给回话端，`work` 只给干活端；抢错会直接报错
- 回话端**写不进去**（沙箱只读），所以它不会"顺手把文件改了"
- 干活端**不替你做决定**：只领已经批准（或本人直派）的活

---

## 关键特性

- **出站唯一出口**：普通回复、任务结论和到点提醒先入队。普通回复再回读校验，提醒以平台受理为准。结果未知时需人工核实
- **任务卡与审批**：四档批准（引用回复 / 唯一待批 / `执行` 命令 / 本人直派），有 TTL、有审计三件套
- **一次一个目录**：每个活一个独立目录，产物是文件清单；**不假设 git**（同事机器上没有 git 也能干活）
- **看得见附件**：有人在群里发图片/文件并 @ 我，附件会被真的下到本机（`<home>/inbound/<消息 id>/`，
  文件名由我们重写、单文件 ≤30 MB、7 天自动清理），模型读到的就是本机绝对路径；
  下载失败会在提示词里明说"有附件没读到"，不假装看过
- **文件回到原会话**。摘要说明附件排队情况，实际发送前重新核对大小与内容摘要。权限不足或超过上限时会说明未排队的数量。详见[产物回传](CONTRACTS.md#产物回传outbox-kindfileschema-v122026-11-30)。
- **失败必交接**：超时 / 被沙箱拦 / 机器睡过去，都给交接单（需求原文、卡在哪一步、产物、续跑命令）
- **慢答复有心跳**：15 秒还没答完先说「收到，我先看一下」，60 秒报进度并带「卡在哪一步」，
  之后每静默 60 秒续报一句「还在看（N 分钟）」——**最多 7 条**（覆盖最长 7 分钟的回话预算；
  能改消息的渠道是原地刷新，纯文本只能续发，所以条数上限就是「别吵」这道边界）；一答完立刻闭嘴
- **预算跟着窗口走**：回话不再写死 240 秒——剩余窗口宽裕时最多给 7 分钟（还来得及的答案不会被砍），
  窗口紧张时缩到 2 分钟（至少答一句）；中途 3 分钟没有任何进展就判「卡住」早收工
- **结论只投给还在等的活**：投递前再读一次账本，活被作废了就不往群里报「跑完了」（留痕在账本里）
- **能力自述**：`doctor` 有一行 `capabilities`，直接说清这台机器「缺哪个授权」「哪些能力我们根本没实现」
  （四种状态：能做 / 缺授权 / 判断不了 / 未实现；**不许乐观**——判断不了就写判断不了）。
  每一项还写着「平台那边行不行 + 证据」和「做不到时你实际会得到什么」，两种债分开记账：
  *平台能做我们没做*（卡片/语音）与 *平台就不行*（个人账号改不了已发出的消息、收不到卡片回调）
- **卡住会早说**：干活端连续 10 分钟没有任何进展事件就判「卡住不动了」并交接，
  不会把 30 分钟预算烧完再只说一句「超时了」
- **挂起开关**：`下班` / `上班`，挂起时停止业务收发，保留本人控制通道，重启保持
- **两端等价**：macOS（launchd）与 Windows（WSL2 + systemd）同一份代码，只有平台实现差异

---

## 快速开始

### macOS

```bash
git clone https://github.com/laserpecker-net/feishu-agent-message-bridge.git
cd feishu-agent-message-bridge
python3 install.py --with-dsh-consumer --verify  # 安装桥、回话端和工作端
feishu-bridge status                   # running_release / mode
feishu-bridge doctor --assert; echo rc=$?
```

前置：`lark-cli`（`npm i -g @larksuite/cli`）已登录你的飞书账号；AI 引擎（`dsh`）可用。
首次安装默认暂停发送。先核对本人身份、两个消费者的角色及版本。确定要启用自动发送时运行 `feishu-bridge resume`，再检查 `feishu-bridge consumer status` 的 `reply_ready` 和 `feishu-bridge doctor --assert`。
完整步骤见 [INSTALL-MACOS.md](INSTALL-MACOS.md)。

### Windows（WSL2 全内，推荐）

拓扑决策见 **[WINDOWS-DECISION.md](WINDOWS-DECISION.md)**（只支持 WSL2 全内，不支持原生 Windows 跑桥）。

```powershell
# 在解压后的发行包里（dist/wsl2 打包生成）
install.cmd            # 自动装依赖 + 在 WSL 里装 bridge + 两个消费者
```

装完应看到：

```
bridge       active
dsh-main     live      ← 回话端
dsh-worker   live      ← 干活端
```

细节（退出码、阶段、离线安装、故障排查）见 [INSTALL-WINDOWS.md](INSTALL-WINDOWS.md) 与 [dist/wsl2/README.md](dist/wsl2/README.md)。

---

## 目录结构

```
bridge/          桥本体（采集/事件/出站队列/任务账本/网关/命令）
dsh-consumer.py  回话端入口
dsh-worker.py    干活端入口
agentkit/        把"起进程/读流/超时/杀进程组"收成平台层（多引擎适配）
install.py       安装与升级（release 快照 + 服务定义 + 激活）
dist/wsl2/       Windows(WSL2) 发行包与安装脚本
tools/           迁移、体检、导出公开快照等一次性工具
dsh-plugin/      可选的 DSH 面板插件：在 DSH 里领活、干活、回填飞书（需要 panel 角色与 task finish；
                 更新不必重启 dsh-web，见 dsh-plugin/README.md「更新（不重启 DSH）」）
docs/            设计、历史与运维文档
```

---

## 配置

单一配置：`config.json`（在 bridge home 下）。常用的几项：

| 键 | 含义 |
|---|---|
| `target_open_id` | 你本人的 open_id（只服务本人） |
| `self_chat_ids` | 允许「本人发的消息也处理」的会话白名单 |
| `signature` | 回复末尾的署名 |
| `reply_to_bots` | 是否回复其他机器人。缺键时允许，如需避免互刷请显式设为 `false` |
| `workbench` | 干活端用哪个工作台（`direct` / `cmd-interop`，CLI 路径与 home） |
| `worker.work_root` | 干活目录根（Windows 上要放在 `/mnt/c/...`，即 `C:\...`） |

命令与说明书：私聊发 `help` 会返回完整使用说明；常用命令 `状态` / `上班` / `下班` / `执行` / `清单` / `撤回`。

**发不出去的会话（外部群）**：跨租户外部群里以本人身份发消息会被平台拒（`access denied … restricted
by tenant policy`）。bridge 会在**第一次撞上**时记下这个会话：该群的待发行收口、消息只入库不回复、
给你私聊提醒一次（不写 `config.json`——这是平台事实，不是你的意愿）。飞书侧权限放开之后：

```bash
feishu-bridge chats --list            # 哪些会话发不出去（含群名）
feishu-bridge chats --allow <oc_…>    # 解除某个会话的标记
```

---

## 验收与运维

```bash
feishu-bridge status                # 进程、release、采集延迟、错误
feishu-bridge doctor --assert       # 服务/心跳/token/release/worker/积压/消费者，fail 时退出码 1
feishu-bridge consumer status       # 谁在领事件
feishu-bridge hold -r "下班"        # 挂起业务收发
feishu-bridge release               # 恢复
```

Windows 上额外的只读复核：`sudo bash dist/wsl2/wsl/check-consumers.sh --user <用户>`（六条判据）。

---

## 安全与隐私

- 凭据、会话库、日志**只在本机**；`config.json` / 凭据文件权限 `0600`
- 群里主要处理 @ 消息。本人自聊可自动启用，白名单会话和机器人私聊另有规则，见 [会话和命令边界](CONTRACTS.md#会话和命令边界)
- 回复一律带署名，可区分"人说的"和"助手说的"
- 仓库里带脱敏门禁（`pytest tests/test_repo_hygiene.py`），提交前会拦住真实 open_id / 内网地址 / 机器名
- 公开仓库是由 `tools/export-public.sh` 生成的**单提交快照**，不含私有运维台账与历史

---

## 文档

| 文档 | 内容 |
|---|---|
| [docs/GUIDE-BEGINNER.md](docs/GUIDE-BEGINNER.md) | **第一次装的人从这里开始**：申请飞书自建应用 → 配 App ID/Secret → 装桥 → 配事件订阅 → 怎么用 |
| [CONTRACTS.md](CONTRACTS.md) | 数据模型、事件与命令的唯一事实源 |
| [AGENTS.md](AGENTS.md) | 改这个仓库的规矩（根治优先、一条事实一个答案、判据可复跑） |
| [docs/HISTORY.md](docs/HISTORY.md) | 踩过的坑与当时的判据（含真实事故复盘） |
| [AGENTKIT.md](AGENTKIT.md) | 多引擎适配层设计 |
| [CONSUMER-TEMPLATE.md](CONSUMER-TEMPLATE.md) | 接入自己的 Agent 时的能力模型与协议 |
| [docs/local-only.md](docs/local-only.md) | 哪些文件只在本机、不进 git |

---

## 许可

[MIT](LICENSE) © 2026 LaserPecker.net / 激光啄木鸟
