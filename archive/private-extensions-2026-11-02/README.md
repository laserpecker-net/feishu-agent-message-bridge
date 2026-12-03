# 私有扩展归档（2026-11-02）

这些是**本机私有分支**里的扩展，不属于 `dist/wsl2` 发行包，也**不在运行**。

> ⚠️ 目录内的 `dist/wsl2/BRINGUP-20261028.md` 里的保活方案（每 5 分钟 watchdog、用户级 systemd unit、
> `vmIdleTimeout=86400000`）**已被现行设计推翻**（现行为系统级 unit + 登录触发的 holder，见
> [docs/HISTORY.md](../../docs/HISTORY.md) §1/§2）。只当历史原件读，别照着装。
2026-11-02 做 Windows 干净重装时，它们对应的 systemd unit 全部被 `stop`+`disable`；
源码只散落在目标机的旧目录（`~/feishu-personal-agent.old-20261102/dist/wsl2/`）里，
随时会被清理掉，所以原样搬进本目录做只读归档。

- 来源：某台 Windows 主机（机名见本机台账，不在仓库里）→ WSL2 Ubuntu 24.04.5 → `~/feishu-personal-agent.old-20261102`
- 采集时间：2026-11-02 17:0x
- 采集方式：`tar` 原样打包（去掉了 `__pycache__`），**未做任何改写**
- 状态：**归档，不运行**。发行包里不含本目录（`dist/wsl2/pack-windows.sh` 显式排除）。

## 内容

| 路径 | 是什么 | 曾经监听/占用 |
|---|---|---|
| `dist/wsl2/bot-lane/bot_bus.py` | 机器人总线（Peggy 通道），轮询 bot 事件并投递给下游 | `:8768` |
| `dist/wsl2/bot-lane/bot_lane.py` | 机器人 lane：把 bot 收到的消息按 events 网关契约（claim/reply/ack/fail）暴露 | `:8768` |
| `dist/wsl2/bot-lane/bus-health.py` | 总线健康探测（给 supervisor 用） | — |
| `dist/wsl2/bot-lane/test_to_message.py` | 手工造一条消息事件做联调 | — |
| `dist/wsl2/timeout-replier/replier.py` | 超时兜底回复器（agent 卡住时替人回一句"稍后答复"） | — |
| `dist/wsl2/supervisor.sh` | 自愈监督器：进程/端口/长连接异常自己重启，不告警 | 由 timer 每 2 分钟 |
| `dist/wsl2/prune.sh` | 留存执行器：日志原地截断、DB 保留期、报告清理、`wal_checkpoint(TRUNCATE)` | 由 timer 每天 04:30 |
| `dist/wsl2/postboot-check.sh` | 开机自检：身份/端口/token/unit/consumer 一把过 | — |
| `dist/wsl2/bootstrap-stage*.{ps1,sh}`、`bootstrap-after-reboot.ps1`、`bootstrap-from-rootfs.ps1` | 私有版从零拉起 WSL2 的分阶段脚本（**已被 `install-windows.ps1` 取代，仅作历史参考**） | — |
| `dist/wsl2/BRINGUP-20261028.md` | 上述私有栈的 bring-up 记录与坑 | — |
| `systemd/*.service`、`*.timer` | 被停用的 9 个系统级 unit 原件（从 `/etc/systemd/system/backup-20261102-local-units/` 取） | 见各 unit |

`dsh-consumer.py` 没有放进这里——它在仓库根目录且已被 git 跟踪，不算丢失风险。

## 恢复步骤（真的要用的时候）

1. 把 `dist/wsl2/` 下的文件放回 `~/feishu-personal-agent/dist/wsl2/` 对应位置（`bot-lane/`、`timeout-replier/`、三个 `*.sh`）。
2. 需要外部消费者通道时先开闸：`feishu-bridge events enable`（`~/.feishu-personal-agent/external.json`），否则 `gateway` 的 claim 恒为 0。
3. unit 拷回：`sudo cp systemd/*.service systemd/*.timer /etc/systemd/system/ && sudo systemctl daemon-reload`。
4. 逐条按需启动，**先确认绑定地址**：
   ```bash
   sudo systemctl enable --now feishu-bridge-gateway.service     # :8766，只绑 127.0.0.1
   sudo systemctl enable --now feishu-bot-bus.service feishu-bot-lane.service  # :8768
   sudo systemctl enable --now feishu-bridge-prune.timer feishu-bridge-supervisor.timer
   ```
5. 验收：`bash dist/wsl2/postboot-check.sh`（它对 8766/8768、token 文件权限、unit 状态逐条断言）。

## 安全约束（恢复前必须复核）

- **8766 / 8768 一律只绑 `127.0.0.1`**，不要暴露到 LAN/公网；Windows 侧访问走 WSL 回环或 SSH 隧道。
- token 文件 `~/.feishu-personal-agent/gateway-token`、`~/.feishu-bot-lane/gateway-token` 必须是 `600`；`bot_lane.py` 会在文件不存在时用 `secrets.token_hex(24)` 现场生成。
- `bootstrap-stage2.sh` 里写的是 **`NOPASSWD:ALL`** 的 sudoers（私有 bring-up 用），发行包里对应的是**限定命令**的 scoped sudoers —— 恢复旧栈时不要顺手把这条 `ALL` 规则也装回去。
- `bot_lane.py` 里出现的 `APP_ID`（`cli_example00000000`）是应用标识、不是密钥；仓库里没有任何 app secret 字面量（已扫过）。
- 这些都是**未经发行包测试**的代码，恢复后要自己跑一遍 `postboot-check.sh`，别假设它还兼容新版本 bridge 的事件契约。
