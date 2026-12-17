# 面板解耦 / 工作区 验收记录（2026-12-09）

被测：面板 `dsh-plugin` 0.5.0，宿主 DSH `0.2.2-rc.4`（macOS 本机）。
目标：① 飞书任务不污染当前会话；② 任务归到固定工作区；③ 面板与 DSH 解耦、升级不炸；④ 不破坏宿主。

## 结论

选 **方案 B**（保留自动登记工作区，但按文档签名 + 形状校验 + 失败只提示），因为下面所有验收项通过；
任何一项不过就退回方案 A（`ensureWorkspace: false`）。

## 验收项

| # | 判据 | 结果 | 证据 |
|---|---|---|---|
| V1 | 面板 Host 半在宿主里加载成功 | 通过 | 日志 `[feishu-bridge] host half ready plugin=0.5.0 dsh=0.2.2-rc.4` |
| V2 | 工作区登记用文档签名，记录 `title` 是字符串 | 通过 | 隔离探针：`create(path,title)` 返回 `{host,id,record}`，`list()` 返回 `{host,id,record}[]`；本机记录 `title: "feishu-bridge-worker"`，无坏记录 |
| V3 | 隔离环境功能探针（不只"能加载"） | 通过 | `tools/dsh-compat-smoke.sh 0.2.2-rc.5` → `workspace title: 'feishu-bridge-worker' ok` + `PASS` |
| V4 | GUI 渲染正常、工作区列表含 `feishu-bridge-worker` | 通过 | 只读截图两轮（`/tmp/gui-check-1.png`、`/tmp/gui-check-2.png`）+ 视觉核对：无白屏/无报错/无错乱 |
| V5 | `sessionWork=false` 时面板不出现「领取并开工」 | 通过 | 页面文本匹配 `领取并开工` = false；面板显示「飞书桥·待办 0 条 v0.5.0」 |
| V6 | 面板单测 | 通过 | 45 个（含工作区签名回归、返回形状、worker 在线判定、sessionWork 默认） |
| V7 | 仓库卫生门禁 | 通过 | `pytest tests/test_repo_hygiene.py` 绿 |
| V8 | 事故修复 | 通过 | 坏记录（title 为对象）已不存在：`bad titles: []`；复盘见 `docs/HISTORY.md` |

## 未覆盖（如实记录）

- `sessionWork=true` 的"在会话里开工"路径：代码路径沿用 0.4.2 行为，本次**没有**在真机点击验证（只保证默认关闭）；
- 自动干活端离线告警：逻辑与单测已加，真机当前 worker 在线，未构造离线现场；
- 每个飞书任务单独开会话（P4）：未实现，需先隔离验证会话创建接口。
