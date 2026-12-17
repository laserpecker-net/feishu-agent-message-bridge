# worker 加固第一步验收 · 2026-12-10

主人拍板：采纳三条建议（套笼子、补批准锁、跑通复制链路），开始实施。本文件记录当天完成项。

## 当天完成

| # | 事项 | 结果 | 判据 |
|---|---|---|---|
| 1 | 网关批准加三道锁 | 完成 | 单测 35 条：过期 mid 403、同一条 mid 批第二张卡 403、`kind=owner_direct` 经网关 403 |
| 2 | 文档分清"派单策略"与"执行权限" | 完成 | `CONTRACTS.md` 两节；执行权限节如实写明"尚未收紧" |
| 3 | 复制→claim→回填真机走通 | 完成 | 自聊 fixture：任务 `done`、事件 `done`、产物登记 `{path,bytes,sha256}`、飞书收到回话 |
| 4 | 复制模板补一句提示 | 完成 | 面板重载正常；文案提示"claim_token 在 stdout，前面的日志属 stderr" |

## 真机链路细节（fixture 自检，已清理）

- 四步命令都按模板执行：`events register` → `events claim --event … --lease 14400` →
  `events say --chat …` → `task finish … --artifacts-dir` → `events ack --claim-token`；
- 中途发现"claim 输出里先有一行日志"——那是写 **stderr** 的遥测，不是 stdout 的 JSON；
  我一开始把 stderr 也重定向进来才误判，命令本身没问题（模板已补提示）；
- 测试数据（任务/事件）事后删除，未留孤儿（cards 无行，FK 干净）。

## 接下来（按排期）

1. 按 needs 发工具包（local-files/tests 关 web 工具，docs/report 保留）；
2. `sandbox-exec` 笼子（禁读 bridge 凭证、出网只放行模型端点），时间盒一天，做不通就退回；
3. 派单空间快照 + 退回比对（只提醒不拦截）；
4. 体检加三项、一次约 5 分钟重启窗口。

## 第二批（同日）：按 needs 发工具包 + 文件笼子

| # | 事项 | 结果 | 判据 |
|---|---|---|---|
| 5 | needs→工具包：本地文件/测试关 `tool-web`，文档/报告/代码保留 | 完成 | `tests/test_role_boundary.py` 新增 3 条；overlay 文本可验证 |
| 6 | `sandbox-exec` 文件笼子包住 `dsh headless` | 完成并启用 | 真机 smoke：读 `gateway-token`/`config.json`/`~/.ssh` 全部非零；`state.sqlite3` 可读；`node` 可跑 |
| 7 | 真机执行验证（worker 在笼子里干一件活） | 通过 | fixture 任务 `done`；run 目录生成 `sandbox.sb`；产物 `hello.txt` 正常 |
| 8 | 失败关闭 | 完成 | 开关 `worker.sandbox`；缺 `sandbox-exec` 时 `--check` 失败，不静默降级 |
| 9 | 网络出口隔离 | **未做** | seatbelt 只接受 `*`/`localhost`；具体 IP 报 `host must be * or localhost`。需代理或 pf，另行排期 |

## 残余风险（写清楚）

- 笼子只挡"读钥匙文件"；**网络仍开着**，所以被注入时仍可能把工作区内容外发（但拿不到 token/密钥）；
- worker 进程本身（不在笼子里）仍与 bridge 同用户，能读库与凭证——它只做领活/落账/回话，不跑模型生成；
- 需要网络隔离时再上本地代理或 pf，不在本轮。
