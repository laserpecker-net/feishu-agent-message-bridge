# Windows 发行包：WSL2 形态 A（可复制安装）

> 拓扑决策唯一权威：[WINDOWS-DECISION.md](../../WINDOWS-DECISION.md)。本目录实现**形态 A：bridge 跑在这台 Windows 的 WSL2 Ubuntu 里**。
> 原生 Windows 跑不了 bridge：代码依赖 POSIX 文件锁（`fcntl`）、进程组信号（`os.killpg`）、用户级服务管理。WSL2 提供 Linux 内核，Python 代码零改动。

---

## 一页速览

只从公司指定渠道领取本压缩包；安装包不含个人凭据，不要从同事电脑复制配置、通道文件、密钥或数据目录。

```text
同事日常：解压 → 双击「打开工作台.cmd」→ 只读体检通过就打开工作台；未装好则按提示联系公司 IT。
首次/升级：由 IT（或按 IT 指引）右键 install.cmd「以管理员身份运行」→ 按窗口完成本人飞书登录。首装同时要求本人网关文件、DSH 与受管凭据；缺一会当场说清原因。
```

`打开工作台.cmd` 只做两件事：先跑 `-Mode Check`（只读、不提权、不改任何东西），返回 0 才启动工作台；
不通过时给中文结论并提示联系 IT。`check.cmd`、`install.cmd`、`prereq.cmd` 保留为运维入口。

| 阶段 | 命令 | 耗时 |
|---|---|---|
| 同事一键入口（只读 check → 打开工作台） | `打开工作台.cmd` | 10 秒 |
| 只装前置资源和环境（WSL2/Ubuntu/systemd/apt/Node/lark-cli，幂等） | `prereq.cmd` | 首次 10–20 分钟；重跑 1–2 分钟 |
| 只读体检（任何人、不需要管理员） | `check.cmd` | 10 秒 |
| 安装 / 修复 / 升级（幂等，保留账号/任务/知识/发送设置） | `install.cmd` | 首次 5–10 分钟；已装过约 1 分钟 |
| 拆除托管（保留数据） | `repo\dist\wsl2\install-windows.ps1 -Mode Uninstall` | 10 秒 |

### 公司个人版与零密钥

- 飞书应用、域名与 `lark-cli config init` 由管理员受控配置；同事只做 `lark-cli auth login`（本人账号）。
- 公司模型通道由 IT 放到 WSL 内本人固定路径 `~/.feishu-personal-agent-channel.json`，或显式设置
  `FEISHU_ASSISTANT_CHANNEL_FILE`。安装器只把路径交给 `install.py` 做严格校验，凭据由 DSH 引用，
  不读取、不复制、不显示内容。不要把这个文件发给同事。
- 默认 `sending_enabled=false`：装完可在本机工作台使用，但不会自动向飞书发消息；需要时由本人在工作台确认。
- 升级保留 `~/.feishu-personal-agent` 里的账号、任务、知识、发送设置；升级后用 `打开工作台.cmd` 复核当前可用。

装完在 WSL2 终端里随时验收：`feishu-bridge status`，要求 `process_running=true`、`receiving_healthy=true`、`workers` 里 `bridge/service.py:WORKER_NAMES` 的每一项都是 `true`。

**装完就是"能用"，不只是"装上了"**：`setup.sh` 第 7.5 步会装并启动**两个消费者**——回话端 `dsh-main`
（只说话、沙箱 read-only）与干活端 `dsh-worker`（只动手、沙箱 workspace-write）——并在第 8 步断言
"两个都 live"。三件事缺一不算装完：`io.feishu-agent.bridge` / `io.feishu-agent.dsh-consumer` /
`io.feishu-agent.dsh-worker` 三个单元都 active，且 `feishu-bridge consumer status` 里 `dsh-main`、
`dsh-worker` 的 `live` 都是 `true`。随时可重放（只读）：
`sudo bash dist/wsl2/wsl/check-consumers.sh --user <你>`。

> 2026-11-20 真机教训：只 `enable` 不 `start` = 桥在跑、没人回话；干活端单元手写 = 不算交付。
> 判据必须是"进程真的起来了并登记"，不是"单元文件存在"。

---

## 一、你会得到什么

```text
Windows 11/10（管理员）
├─ 计划任务 FeishuBridgeBoot        仅登录触发一次（动作包 conhost --headless，无窗口）
│    └─ feishu-holder.ps1            常驻「隐藏的 wsl.exe 客户端」顶住发行版
│         └─ wsl.exe -d Ubuntu --exec /bin/sleep infinity
└─ WSL2 Ubuntu 24.04
     └─ systemd 系统级 unit：io.feishu-agent.bridge.service
          User=<你的 Linux 用户>，Restart=always，加固项齐全
          └─ ~/.feishu-personal-agent/bin/feishu-bridge foreground
```

| 位置 | 内容 |
|---|---|
| `~/feishu-personal-agent` | 代码（WSL2 ext4 内；**不能**放在 `/mnt/c`） |
| `~/.feishu-personal-agent/` | 安装根：`config.json`、`status.json`、`bin/`、`releases/`、日志 `bridge.stdout.log` / `bridge.stderr.log` |
| `/etc/systemd/system/io.feishu-agent.bridge.service` | 托管单元（旧版本升级会自动改名为新前缀并删除旧 unit，见 `docs/HISTORY.md` §9.1）|
| `/etc/sudoers.d/feishu-bridge-<用户>` | 仅本 unit 启停查询的免密规则（`visudo -cf` 校验过） |
| `%LOCALAPPDATA%\feishu-bridge\` | Windows 侧 holder 脚本 |
| 桌面 `feishu-bridge-install-<时间>.md` | 每次安装/体检的报告（阶段结果 + 运维命令） |

端口：不监听任何公网端口；外部消费者网关（8766/8768）**不在本包内**，需要时按对应消费者文档单独部署。

---

## 二、前置条件

| 项 | 要求 |
|---|---|
| Windows | 10 2004+（build 19041+）或 Windows 11；BIOS 已开 VT-x/AMD-V |
| 权限 | 安装需要管理员（`install.cmd` 会自己弹 UAC）；`check.cmd` 不需要 |
| 磁盘 | ≥ 5 GB（WSL2 + 依赖 + 若干 release） |
| 账号 | 能登录飞书（安装时要在浏览器完成一次授权） |
| 网络 | 能访问 apt 源、npm registry、飞书开放平台 |
| 飞书应用 | 企业自建应用 + 5 个 scope 已审批（`lark-cli config init` 要用；安装器的登录窗口不会代建应用） |
| OpenSSH Server（可选，默认不装） | 只有显式加 `-WithOpenSsh` 才会安装并启动 Windows OpenSSH Server；首次安装不会静默多出远程入口。**装了 sshd ≠ 能远程登录**（还要授权公钥，见 INSTALL-WINDOWS.md §13.2）。|
| 回复引擎（可选） | Node ≥ 20.12 + `bubblewrap`（DSH 沙箱后端）+ 公司模型通道（由 DSH 引用，同事零密钥）且 DSH 受管凭据；完整分阶段流程（含 WSL/Tailscale/OpenSSH）见 [docs/onboard-windows-dsh-colleague.md](../../docs/onboard-windows-dsh-colleague.md) |

---

## 三、安装

### 3.1 图形流程（同事日常 / IT 首次安装）

1. 解压 `feishu-bridge-windows-<版本>.zip` 到本机磁盘的任意目录（不要放网络共享；路径别带中文和空格更省事）。
2. **同事日常**：双击 `打开工作台.cmd`。它先跑只读 `-Mode Check`：安装通过就打开工作台（新机尚未启用工作台时，窗口会先询问是否启用）；未装或未就绪会明确提示
   「请联系公司 IT」，并说明可运行 `check.cmd` 查看详细原因。它不会安装、不会提权、不会改设置。
3. **首次安装/升级由 IT 执行**：先右键 `prereq.cmd` → **以管理员身份运行**，把前置资源装好（只停两次：
   Ubuntu 建用户、sudo 密码）；看到「前置资源就绪」后再右键 `install.cmd` → **以管理员身份运行** 装 bridge。
   想一步到位也可以直接 `install.cmd`：它会先做同一套前置检查再装 bridge，只是失败时不好区分是环境问题还是
   bridge 问题。`prereq.cmd` **默认不安装 OpenSSH**；只有明确需要远程协助时才加 `-WithOpenSsh`。
4. `install.cmd` 自己跑完 A–F 六个阶段，中途可能停三次等人：
   - **Ubuntu 首次初始化**：会弹出 Ubuntu 窗口，按提示建用户名和密码（不要用 root），回到安装窗口按 Enter。
   - **飞书登录**：会弹出一个 WSL 窗口打印授权链接，复制到 Windows 浏览器打开并授权；完成后回到安装窗口按 Enter。
   - **回复署名**：安装最后会问一句"回复正文末尾的署名"（模板写法 `来自{owner}的AI助手`，`{owner}` 渲染成这台机器当前登录的飞书账号姓名）。**署名文案由你决定**，直接回车则沿用上次的署名或内置模板——默认就带账号名，不必为每台机器手写人名。
5. 看到「安装完成」+ 桌面报告即结束；随后可用 `打开工作台.cmd` 复核。

### 3.2 命令行（同样的东西）

```powershell
# 完整安装（幂等，可在任何状态重跑：装过就走升级路径）
powershell -NoProfile -ExecutionPolicy Bypass -File .\repo\dist\wsl2\install-windows.ps1

# 只装前置资源和环境（= prereq.cmd 等价命令；装完不装 bridge）
powershell -NoProfile -ExecutionPolicy Bypass -File .\repo\dist\wsl2\install-windows.ps1 -Mode Prereq

# 常用参数
-Mode Install|Prereq|PrereqCheck|Check|Uninstall   # 默认 Install；Check / PrereqCheck 都只读、不需要管理员
-Distro Ubuntu              # 发行版名
-TargetOpenId ou_xxx        # 已知 open_id 时直接指定，跳过登录窗口
-SourcePath D:\code\repo    # 代码不在 .\repo 时指定
-SkipHolder                 # 不装 Windows 保活（你另有常驻手段时才用）
-WithOpenSsh                # 仅显式选用：Prereq 才安装/启动 Windows OpenSSH Server
-AllowLanSsh                # 随 -WithOpenSsh 装 OpenSSH 时，防火墙额外放行局域网（默认只放行 Tailscale 网段）
-Signature 来自{owner}的AI助手   # 直接给署名模板，跳过提问（不传就当场问 / 沿用既有）
-LinuxUser demo            # WSL 内的运行用户（不给就取发行版默认用户）
-LinuxPassword <SecureString>  # 无人值守：离线导入后自动建用户，并让 setup.sh 的 sudo 不提问
                            #   只在**本进程内**有效（向导 exe 直接传对象）；需自提权时仍走交互提问
-ReportPath D:\report.md    # 报告落点
```

退出码（**全仓唯一一份**，其它文档只链接这里）：`0` 成功；`1` 提权/参数；`2` Windows/WSL 前置（仅显式 `-WithOpenSsh` 时含 Windows OpenSSH Server 装不上）；`3` systemd；`4` 代码/补丁；`5` 拿不到飞书 open_id（没登录/没给 -TargetOpenId）；`6` 依赖安装失败（apt/Node/lark-cli 或 install.py）；`7` 验收/前置体检未通过；`8` 保活；`3010` 需要重启 Windows 后重跑。

`-Mode PrereqCheck` 只返回 `0`（通过）/ `7`（有断言没过）/ `2`（读不到 WSL 等前置）。离线（`-PayloadDir`）**不新增退出码**：
参数错 `1`、前置或载荷错 `2`、systemd `3`、依赖 `6`、需要重启 `3010`。

### 3.3 安装器做了什么（六个阶段）

| 阶段 | 动作 | 幂等判定 |
|---|---|---|
| A 环境 | 检查 build/WSL2 → 装发行版 → 建 Linux 用户 → 写发行版 `/etc/wsl.conf` 的 `[boot] systemd=true` → `wsl --shutdown` → 验 systemd | 已满足则只校验 |
| B 代码 | 把发行包 `repo\` **镜像**进 WSL2 **ext4** 家目录（`/mnt` 下跑服务不成立） | 镜像同步（`wsl/mirror-repo.py`：源树删掉的文件一并移除，保留 `.git` 与构建缓存） |
| C 安装 | 先问署名；未装：`dist/wsl2/setup.sh`（依赖 → lark-cli → `install.py` → fail-fast 验收）；已装：`python3 install.py`（**保留配置/身份/状态**，署名沿用既有的） | 看 `config.json` + 启动器是否存在 |
| D 托管 | 系统级 unit + 停用户级 unit + scoped sudoers + 启动 + 重载已装的 DSH 消费者 | unit 内容一致则跳过写入 |
| E 保活 | 写 holder 脚本 → 注册计划任务（**仅登录触发**，动作 `conhost.exe --headless`）→ 立刻拉起并确认 holder 在位 | 任务和 holder 都在则跳过 |
| F 验收 | `wsl/verify.sh` 的逐条断言 + 桌面报告 | 每次都跑 |

### 3.3.1 Prereq 走哪几步（只装前置资源，不装 bridge）

只定义在这里；`prereq.cmd`、`docs/windows-prereq-install.md`、`INSTALL-WINDOWS.md` 都只链接本表。

| 步骤 | 动作 | 幂等判定 |
|---|---|---|
| A 环境 | 同 §3.3 的 A | 已满足只校验 |
| B 代码 | 把 `repo\` **镜像**进 WSL2 ext4 家目录（依赖脚本从这里跑；**不装服务**） | 镜像同步（同一份 `wsl/mirror-repo.py`） |
| C 依赖 | `dist/wsl2/setup.sh --deps-only`：apt 基础包 → Node ≥18 → lark-cli | 逐个命令探测，已齐则整段跳过 |
| D OpenSSH | **默认跳过，不安装也不启动**；只有显式 `-WithOpenSsh` 才复用 `tools/windows/install-openssh.ps1`（防火墙默认只放行 Tailscale 网段，并停用系统自带的「全来源」规则）。已有但未运行的 sshd 不会被拉起或改启动类型 | 未选用时只记录 skip |
| E 体检 | 逐项断言：pid1=systemd / uid≥1000 / python3 sqlite3 curl git npm / node≥18 / lark-cli；仅 `-WithOpenSsh` 时再断言 sshd Running / 22 在 listen | 每次都跑；不通过退出码 7 |

Prereq 装完**不会**装 bridge：不碰 `~/.feishu-personal-agent`、不登录飞书、不装计划任务。下一步按
[docs/windows-prereq-install.md](../../docs/windows-prereq-install.md) 的「装 bridge」一节继续。

没有外网、或不想让安装依赖网络时，同一套阶段可以走**离线载荷**（`-PayloadDir`）：
见 §3.4。判定与断言完全同上表，只是 A/C/D 三阶段的「东西从哪来」换成包里。

---

### 3.4 离线安装包（没有外网 / 不想依赖网络）

**同一套阶段、同一套断言**，只是 A/C/D 阶段的「东西从哪来」换成包内 `payload\`：
`-PayloadDir` 为空就是上面 §3.1–§3.3.1 的纯在线路径，行为一个字节都不变。

#### 3.4.1 产物怎么来

```bash
# 在仓库根执行（macOS/Linux）。载荷目录的采集与校验见下方 §3.4.4。
bash dist/wsl2/pack-offline.sh \
  --payload /path/to/payload \
  --out     /path/to/feishu-bridge-win-prereq-<日期> \
  --zip
```

`pack-offline.sh` **不重写打包逻辑**：它先调 `pack-windows.sh` 产出普通发行包（repo 快照），
再叠加三步脚本、`payload\` 与校验和，最后统一规范编码（`.ps1` 带 BOM、`.cmd` 纯 ASCII + CRLF）。

#### 3.4.2 包内结构

| 路径 | 是什么 |
|---|---|
| `00-自检（先跑这个）.cmd` | 只读：运行位置/权限/Windows/WSL 现状/磁盘/22 端口/**载荷 sha256** → `PREFLIGHT ok=… bad=…` |
| `01-装前置环境（右键以管理员运行）.cmd` | 装前置环境（= `-Mode Prereq -PayloadDir …`）→ `PREREQ_DONE … exit=…` |
| `02-验收（不需要管理员运行）.cmd` | 只读断言（= `-Mode PrereqCheck`）→ `VERIFY … exit=…` |
| `scripts\*.ps1` | 上面三个 `.cmd` 的实现（`.cmd` 只负责自提权与调用） |
| `repo\` | 仓库快照（含本文件的实现与测试） |
| `payload\` | 离线依赖（见 §3.4.3），外加 `SHA256SUMS` 与 `PROVENANCE.md` |
| `MANIFEST.sha256` | 全包校验和；`payload\SHA256SUMS` 是载荷子集（自检用） |
| `README.md` | 给同事看的顺序/撤销/排错说明（源文件 `dist/wsl2/offline/README.md`） |

执行顺序固定为 **00 → 01 → 02**，且必须先把整个文件夹复制到**本机磁盘**再双击：
从网络共享（`\\…`）提权会失败，`wsl --import` 也不该把发行版建在网络盘上（安装器直接 `exit 2` 拒绝）。

#### 3.4.3 载荷与离线语义

| `payload\` 下 | 版本 | 覆盖的在线依赖 |
|---|---|---|
| `ubuntu\noble-wsl-amd64.wsl` | Ubuntu 24.04 | `wsl --install -d Ubuntu`（商店） |
| `windows\wsl.3.0.3.0.x64.msi` | WSL 3.0.3（当前最新 **stable**；3.0.4/3.0.5 上游标 `prerelease`，不押） | `wsl --install --no-distribution`（商店/Windows Update） |
| `node\node-v22.23.4-linux-x64.tar.xz` | Node 22.23.4 | NodeSource `setup_22.x` |
| `npm\lark-cli-1.0.98-x64.tar.gz` | lark-cli 1.0.98 | `npm install -g @larksuite/cli` |
| `apt\*.deb` | sqlite3 及依赖闭包 | `apt-get install sqlite3` |
| `windows\OpenSSH-Win64-v10.4.0.0.msi` | Win32-OpenSSH 10.4 | 可选功能失败时从 GitHub 取 MSI |

- A 阶段：`wsl --import <Distro> <DistroRoot> <payload 的 .wsl>`，然后由安装器**自己建** Linux 普通用户
  （问一次用户名/密码，密码只经 stdin 交给 `chpasswd`，不进日志/报告），写 `/etc/wsl.conf`
  （`[boot] systemd=true` + `[user] default=<user>`）。`-DistroRoot` 默认 `%SystemDrive%\WSL\<Distro>`。
- C 阶段：`setup.sh --payload` 每步「先探测 → 已就绪跳过 → 缺了先用载荷 → 载荷没有或不可用才联网」，
  并打印 `DEPS source=payload|online step=apt|node|lark-cli` 供上层核对。
- D 阶段：仅显式 `-WithOpenSsh` 时执行 `install-openssh.ps1 -MsiPath <payload 内的 MSI>`；默认跳过，不会静默启动 sshd。
- **给了 `-PayloadDir` 而某项载荷缺失 = 明确失败**（`exit 2` + 指出缺哪一项），不会静默改成联网。

#### 3.4.4 载荷采集与校验

载荷不进 git（800 MB 二进制 + 微软 MSI）。采集方式与逐项校验记录写在 `payload\PROVENANCE.md`，
校验和写在 `payload\SHA256SUMS`；`pack-offline.sh` 打包前会**逐个比对磁盘与 `SHA256SUMS`**，
不一致直接拒绝出包（否则「装前自检」就变成摆设）。

常用校验（在包根执行）：

```powershell
Get-Content .\payload\SHA256SUMS | ForEach-Object {
  $parts = $_ -split '\s+', 2
  $actual = (Get-FileHash -LiteralPath (Join-Path '.\payload' ($parts[1] -replace '/', '\')) -Algorithm SHA256).Hash.ToLower()
  '{0}  {1}' -f $(if ($actual -eq $parts[0].ToLower()) { 'OK  ' } else { 'FAIL' }), $parts[1]
}
```

#### 3.4.5 离线包不覆盖什么

不装 bridge（不登录飞书、不写 `~/.feishu-personal-agent`）、不装 DSH 常驻消费者、不配 Tailscale。
这些是装完机器之后的阶段，仍走 §3.1–§3.3 的 `-Mode Install`。

---

## 四、验收

```powershell
.\打开工作台.cmd       # 同事日常：只读 check 通过才打开工作台
.\check.cmd            # 运维复核：只读，不改任何东西
```

```bash
# 或进 WSL2 自己看
wsl -d Ubuntu -- bash -lc 'feishu-bridge status'
```

必须同时成立：

| 断言 | 期望 |
|---|---|
| `process_running` | `true`（进程在） |
| `receiving_healthy` | `true`（心跳新鲜，不是刚启动的空转）；**`mode=held`（已下班）时故意为 `false`** |
| `authenticated` | `true`（飞书 token 可用） |
| `workers` | collector / details / sender 全 `true` |
| `systemd.scope` | `system`（用户级会在客户端断开后被 WSL 回收） |
| `running_release` | 与自己安装的 release 一致（`update_pending=false`） |
| `installed_release == running_release` | `doctor --assert` 的 `release_match` 为 ok |
| `sending_enabled` | `local-only` 表示自动发送已关闭，仍可用工作台。本人需要飞书回复时在设置中明确开启。 |
| `search_fresh` / `collector lag` | 采集活性；`mode=held` 时跳过（有意不采集） |

命令行版逐条验收（不靠人眼读 JSON）：

```bash
cd ~/feishu-personal-agent && bash dist/wsl2/wsl/verify.sh
```

跨平台同一套断言（macOS/Linux 通用，可进 CI / 远程巡检）：

```bash
feishu-bridge doctor --assert      # 退出码 0 = 通过；checks[] 里逐项 ok/warn/fail
feishu-bridge logs --all --lines 200   # 业务日志没线索时看 launchd/systemd 的 stderr
```

> `doctor` 检查的是「服务/心跳/认证/release/worker 全活（`bridge/service.py:WORKER_NAMES`）/积压与放弃事件/消费者在线（`consumer_offline`）」；
> `verify.sh` 额外断言 WSL2 专属的东西（systemd **系统级**作用域、holder 计划任务、`mode=held`）。
> 两者互补：换平台时 `doctor` 结论应一致，`verify.sh` 只在 Windows 宿主有。

远程运维（Tailscale + OpenSSH，一条命令升级/体检 Windows）：见
[docs/ops-remote-manage.md](../../docs/ops-remote-manage.md) 与 `tools/bridge-remote.sh`。

---

## 五、日常运维

```bash
# WSL2 终端
feishu-bridge status      # 健康快照
feishu-bridge restart     # 重启（走系统级 unit；sudoers 已放行，不输密码）
feishu-bridge logs        # 最近日志
feishu-bridge stop
sudo systemctl status io.feishu-agent.bridge.service   # 托管视角
journalctl -u io.feishu-agent.bridge -n 100            # systemd 视角
```

```powershell
# Windows PowerShell
schtasks /query /tn FeishuBridgeBoot /v /fo list   # 保活任务状态
schtasks /run   /tn FeishuBridgeBoot               # 手动触发保活
wsl --list --running                               # 发行版是否在跑
```

**WSL 被 `wsl --shutdown` 之后**：holder **15 秒内**自己重连（计划任务只在登录时跑一次，不负责重试） → 发行版启动 → 系统级 unit 自动启动 bridge。也可以立刻手动触发一次任务。

### 5.1 下班 / 上班（挂起开关）

**挂起 ≠ 静音**：静音照常收件入队、只是不回复；挂起是**零采集、零入队、零回复**，恢复后挂起窗口内的消息**不补答**（丢弃条数在恢复回执里写明，也见 `status` 的 `hold.dropped_during_hold`）。

```bash
feishu-bridge hold -r "下班"     # 下班：立刻停止采集；排队中的消息作废并计数
feishu-bridge release            # 上班：只处理此刻之后的新消息
```

飞书里也能操作（前提：配置过自聊控制频道，见下）：

```text
在自己跟自己的会话里发「下班」→ 回执「已下班（挂起中）…」
在自己跟自己的会话里发「上班」→ 回执「已恢复接待…」
```

- 控制通道是**轮询**（约 30 秒一轮）：个人账号收不到推送事件，只能拉取自聊消息。
- 只认**本人**发出的**精确**指令（`下班`/`上班`/`挂起`/`恢复`），其他人、其他文本一律读完即丢、不落库。
- 挂起是**持久**的：重启机器、`systemctl restart` 之后依然是挂起状态，不会自动恢复。
- 自聊控制频道配置（只需一次；`<oc_...>` 是你的自聊 chat_id）：

```bash
feishu-bridge self-chat --add <oc_...>
```

- `check.cmd` 打印的是解析后的 `[ok]/[fail]` 行；`verify.sh` 本身才输出 `VERIFY ...=...`（两者结论等价）。挂起时能看到 `mode=held` 与 `hold=dropped=N`：**挂起不是故障**，进程、心跳、worker 都正常，只是有意不采集。

---

## 六、升级

升级前先双击 `打开工作台.cmd` 确认当前可用。升级保留 `~/.feishu-personal-agent`
里的账号、任务、知识、发送设置和公司模型通道；不要删除该目录，也不要把旧包里的 `repo\` 手工覆盖回去。

```powershell
# 1) 解压新包到新目录（不要覆盖旧包，便于回退）
# 2) 双击新包的 打开工作台.cmd：先只读确认当前状态（此时旧版本仍可用）
# 3) 右键新包的 install.cmd → 以管理员身份运行；看到「安装完成」+ 新报告即结束
# 4) 再双击 打开工作台.cmd 复核
```

> **消费者也指向 release**：`io.feishu-agent.dsh-consumer.service` 的 `ExecStart` 是
> `~/.feishu-personal-agent/current/dsh-consumer.py`（与 macOS 一致，`releases/<id>/` 是唯一
> 可运行副本，不再从仓库树跑）。所以升级包之后**必须重启这个单元**才吃到新代码；D 阶段
> （finalize-systemd.sh）会自动做，手工路径是：
> `sudo bash dist/wsl2/wsl/install-dsh-consumer.sh --user <你> --restart`；
> 干活端同理：`sudo bash dist/wsl2/wsl/install-dsh-worker.sh --user <你> --restart`。

```powershell
# 推荐：拿到新发行包，重跑 install.cmd（幂等；C 阶段自动走 install.py 升级）
.\install.cmd
```

```bash
# 只有「git clone 装的机器」才有这条路：发行包安装的 ~/feishu-personal-agent 是解压快照，没有 .git
cd ~/feishu-personal-agent && git pull && python3 install.py
```

发行包安装的机器走远程升级（在运维机上）：

```bash
bash dist/wsl2/pack-windows.sh
tools/bridge-remote.sh --host <magicdns> --user <user> upgrade dist/windows/feishu-bridge-windows-<日期>.zip
tools/bridge-remote.sh --host <magicdns> --user <user> check      # 退出码 0 才算成功
```

只有 **git clone 装的机器**才要手工补托管阶段（`install.py` 会重新启用用户级 unit）：

```bash
sudo bash ~/feishu-personal-agent/dist/wsl2/wsl/finalize-systemd.sh
```

> 发行包安装的机器不用手工跑：`install.cmd` / `bridge-remote.sh upgrade` 的 D 阶段自己会做（幂等）。

---

## 七、卸载与回滚

```powershell
# 拆除保活任务 + 系统级托管；保留 ~/.feishu-personal-agent（config/状态）与代码
powershell -NoProfile -ExecutionPolicy Bypass -File .\repo\dist\wsl2\install-windows.ps1 -Mode Uninstall
```

```bash
# 只拆 WSL 侧托管
sudo bash ~/feishu-personal-agent/dist/wsl2/wsl/finalize-systemd.sh --uninstall
```

彻底清理（会丢配置和状态，含未回复消息的水位）：

```powershell
schtasks /delete /tn FeishuBridgeBoot /f
wsl --unregister Ubuntu        # 删掉整个发行版（不可恢复）
Remove-Item "$env:LOCALAPPDATA\feishu-bridge" -Recurse -Force
```

---

## 八、排障对照表

| 症状 | 原因 | 处理 |
|---|---|---|
| 双击 `打开工作台.cmd` 说「还没有装好…请联系公司 IT」 | 只读 `-Mode Check` 未通过：未安装、服务未运行、holder 不在位或验收断言失败 | 在本机运行 `check.cmd` 看第一条 `[fail]`，按提示联系公司 IT 在本机处理；不要上传含个人消息或安装报告的文件，也不要自行安装远程运维软件或复制同事配置 |
| 安装提示「公司个人版首装未就绪」 / 模型调用报 `MISSING_CREDENTIAL` | 本人通道文件不在固定路径，或 DSH 未登录/没有受管凭据 | 让 IT 准备本人专用的 `~/.feishu-personal-agent-channel.json` 并完成 DSH 受管登录（`~/.dsh/.credentials.yaml`）；由 DSH 引用凭据。不要复制同事的文件或密钥 |
| 执行 `prereq.cmd` 后没有 sshd / 22 端口 | 默认不再安装 OpenSSH（避免首装静默多出远程入口） | 确需远程协助时由 IT 显式加 `-WithOpenSsh` 重跑；已有 sshd 不会被自动启动或改启动类型 |
| 升级后仍打开旧工作台 / 旧版本 | 用的是旧包入口，或新包未解压到新目录 | 用新包里的 `打开工作台.cmd`；升级由新包 `install.cmd` 完成，数据目录不要手工替换 |
| `status` 说 `process_running=false`，但服务其实在跑 | bridge 装在系统级 unit，老版 CLI 只查用户级 | 本包已带补丁（`bridge/cli.py` 的 `_system_scope_installed`）；`install.cmd` 会校验，缺失直接拒绝安装 |
| 过一会儿 bridge 就没了 / `systemctl --user` 报 bus 错 | WSL 在最后一个客户端断开后回收发行版，连带回收用户级 systemd | 这就是本包用**系统级 unit + holder 保活**的原因；`check.cmd` 会报「holder 不在位」 |
| 弹出一个黑窗口一直不消失 | 用 `-WindowStyle Hidden` 起 holder，Win11 会把它接到 Windows Terminal | 本包用 `CreateNoWindow`；改脚本时请注意 |
| `feishu-bridge restart` 要密码 | sudoers 规则没装上（或用户名变了） | 重跑 `sudo bash dist/wsl2/wsl/finalize-systemd.sh` |
| 安装卡在「登录飞书」 | WSL 内没有浏览器 | 复制窗口里的 URL 到 Windows 浏览器；或用 `-TargetOpenId` 直接指定 |
| `check.cmd` 报 `target_open_id=missing` | `config.json` 里没有身份 | 正常流程会在 C 阶段写入；手工补 `target_open_id` 后重跑 |
| 计划任务 `LastTaskResult` 非 0 | 任务被禁用/被安全软件拦 | `schtasks /query /tn FeishuBridgeBoot /v /fo list` 看原因；重新 `install.cmd` |
| 桌面没有报告 | 报告目录不可写 | 用 `-ReportPath` 指定路径 |
| 想改回复末尾的署名 | 署名存在 `config.json` 的 `signature` | 重跑 `install.cmd` 时回答提问，或加 `-Signature <新署名>`；也可直接改 `~/.feishu-personal-agent/config.json` 后 `feishu-bridge restart`（不用重装） |
| `message` 事件一直 `pending`，`doctor --assert` 报 `consumer_offline`，消息一直不回 | 没有消费者在领（没装/没起/重载失败）——桥本身不会回答 | 按文末「让这台机器能回复」装 DSH 常驻消费者；`feishu-bridge events status` 看 `consumers[].last_seen_at` |
| 想确认事件超时设成多少了 | `home/external.json` 只有 `reply_timeout_seconds` | `feishu-bridge events timeout <秒>`（默认与范围见 [CONTRACTS.md](../../CONTRACTS.md)；改完无需重启） |
| 飞书里发自聊「下班」没反应 | 没配置自聊控制频道（`self_chat_ids` 为空）或服务重启前改的配置 | `feishu-bridge self-chat --add <oc_...>` 然后 `feishu-bridge restart`；`status` 里 `control_channel` 应为 `polling` |
| 挂起后 `check.cmd` 里 `receiving_healthy` 是 false | 挂起时有意不采集，这是预期 | 看 `VERIFY mode=held` 和 `VERIFY hold=dropped=N`；`release` 后自动恢复 |
| 桌面闪一个 **1129×635 的黑色 `Terminal` 窗口**，登录时或**每次重装/升级后**闪一下 | 计划任务用 `powershell.exe` 起 launcher 时，Task Scheduler 为它创建控制台窗口（Windows 11 交给 Windows Terminal 托管）；安装器最后一步 `Start-ScheduledTask` 正是触发点。`Settings.Hidden` 只隐藏任务条目，不隐藏窗口 | 安装器 2026-11-03 起动作已改为 `conhost.exe --headless powershell.exe ...`（含老系统回退）；老包要重装一次才生效 |
| 桌面闪一下但**没有窗口记录**、`msrdc` 也没有 | DSH Desktop 自己的 shell 工具（父进程 `DeepSeek Harness.exe`） | 停掉那个会话或退出桌面，与 bridge 无关 |
| 桌面每隔几分钟闪一下（全屏黑，任务管理器里看到 `msrdc.exe`） | **WSLg 的 `msrdc.exe` 全屏窗口**：每次 WSL 虚机启动都会 show 一个屏幕大小（1920×1080）的窗口约 0.4 秒再隐藏。而虚机被 `vmIdleTimeout`（默认 60 秒空闲回收）反复回收，`feishu-holder.ps1` 每 15 秒又把它拉起来，于是「回收 → 拉起 → 闪一下」成了循环；WSLg 的 `weston` 崩溃重启也会拉起它 | 跑 `windows\quiet-wsl-flash.ps1`：把 `guiApplications=false`（不需要 Linux 图形界面）和 `vmIdleTimeout=-1`（虚机不再空闲回收）合并进 `%USERPROFILE%\.wslconfig` 并重启 WSL |

---

## 九、设计说明：为什么不是「装完就完」

两个都是真机踩出来的，不是预防性设计：

1. **用户级 systemd 会被回收。** WSL2 在最后一个 `wsl.exe` 客户端断开后关闭发行版，并销毁用户级 systemd 实例；`Linger=yes` 也挡不住。用户级 unit 因此会跟着消失。→ 托管改用**系统级 unit**（`User=<user>` 运行，不是 root），CLI 增加作用域识别与回退。
2. **发行版会在零客户端时被关掉。** 系统级 unit 能让 bridge 在发行版活着时一直跑，但发行版本身需要有人「顶住」。→ Windows 侧常驻一个隐藏的 `wsl.exe --exec /bin/sleep infinity` 客户端（holder），由计划任务在登录时拉起；holder 进程内每 15 秒自愈（**不要**再加"每 5 分钟重复触发"，实测每次触发都会弹一个控制台窗口）。

由此得到的分层责任：**Windows 负责让发行版活着（holder），WSL 负责让 bridge 活着（systemd 系统级 unit），CLI 负责如实报告（scope）**。三者缺一，症状都是「过一会儿就不回消息了」。

---

## 十、打包与分发

两套 PowerShell 测试位于 `repo/dist/wsl2/tests/`（**只有解压出来的包里有这个路径**，
仓库工作树里是 `dist/wsl2/tests/`），装完后可直接在解压目录里跑：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\repo\dist\wsl2\tests\WindowsDistribution.Tests.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\repo\dist\wsl2\tests\InstallWindows.Tests.ps1
```

远程跑这两套测试：`tools/bridge-remote.sh ps-tests`（见 [docs/ops-remote-manage.md](../../docs/ops-remote-manage.md)）。

```bash
# 在仓库根执行（macOS/Linux）
bash dist/wsl2/pack-windows.sh
# → dist/windows/feishu-bridge-windows-<日期>.zip
```

包里是**工作树快照**（含未提交的补丁），所以给同事的版本就是当前验证过的版本。发之前建议先跑：

```bash
python3 -m pytest tests/ -q                 # 仓库测试
```

```powershell
# PowerShell 侧（在 Windows 上跑）
powershell -NoProfile -ExecutionPolicy Bypass -File dist\wsl2\tests\InstallWindows.Tests.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File dist\wsl2\tests\WindowsDistribution.Tests.ps1
```

给同事的一句话说明：

> 解压后右键 `install.cmd` → 以管理员身份运行；中途会弹 Ubuntu 建用户窗口和飞书登录窗口，照着做；最后看到「安装完成」就行。以后想确认状态就双击 `check.cmd`。

---

## 十一、边界（本包不覆盖）

- **原生 Windows 跑 bridge**：不做（见 WINDOWS-DECISION.md）。
- **外部消费者网关（8766/8768）、bot-lane、supervisor/prune**：属于本机私有扩展，不在发行物里（打包脚本显式排除 `archive/`）。源码与 9 个被停用 unit 的原件已归档在仓库 `archive/private-extensions-2026-11-02/`，恢复步骤与安全约束也在那份 README 里。
- **DSH 常驻消费者**：**脚本随包**（`wsl/install-dsh-consumer.sh` / `wsl/enable-reply.sh`），但不预装、不预启用——装完按文末「让这台机器能回复」按需启用。
- **SSH 远程调试通道**：不属于安装主链路；需要时见 `tools/windows/`。有外网用 `setup-remote-debug.ps1`（Tailscale + 仅 tailnet 放行 22 + 关密码）；无外网用离线包 `win-ssh-bootstrap-v1.1.zip` + `tools/windows/ssh-bootstrap/harden-tailscale.ps1`（归档与校验值见该目录 `NOTES.md`）。
- **署名**：`config.signature` 是**模板**，由安装者决定文案（见 §3.1/§3.2）；模板里的 `{owner}` 渲染成这台机器当前登录的飞书账号姓名，取不到账号身份则回落成「账号本人」。不配就用内置模板 `此回复信息来自{owner}的 AI 助手`。
- **按群忽略**：本包**不支持**（上游无此逻辑）。曾经的 `ignored_chat_ids` 键已从本机配置清理掉——配置里不再出现"看起来生效但实际无效"的键；需要"某个群不回复"请从账号侧退群或用 `sending_enabled` 整体静音。

## 让这台机器能回复：装 DSH 常驻消费者（可选）

默认安装后 WSL2 里没有消费者，所以这台机器只收不发：@ 会被写成 `message` 事件排队等领，
`doctor --assert` 的 `consumer_offline` 会一直 fail。要让它像 macOS 那样回 @：

```bash
# 1) Node ≥ 20.12（DSH 的硬要求；Ubuntu 自带的 18 不够）
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs

# 2) 沙箱后端：DSH 在 Linux 上优先 bwrap，其次 Landlock；两者都不可用会以
#    SANDBOX_UNAVAILABLE 拒绝执行（不会无沙箱运行）
sudo apt-get install -y bubblewrap

# 3) DSH CLI + 平台原生绑定（Linux 上全局安装常漏 optional 平台包，脚本会自动补）
sudo npm install -g --prefix /usr/local @deepseek-ai/dsh

# 4) 装成 systemd 系统级常驻单元（WSL 断开也不停），同时做自检
sudo bash ~/feishu-personal-agent/dist/wsl2/wsl/install-dsh-consumer.sh --user "$USER" --check
sudo bash ~/feishu-personal-agent/dist/wsl2/wsl/install-dsh-consumer.sh --user "$USER" --start

# 5) 凭证：任选其一（没有凭证时 consumer 会在领事件前就失败）
#    a) 这台机器（或同一个 Windows 账号）装过 DSH Desktop 并登录过 →
#       凭证已在 ~/.dsh/.credentials.yaml（Windows 侧 C:\Users\<user>\.dsh\ 里那份是同名的同名文件），
#       不用再填 key：消费者会用 overlay 恢复这份登录。
#    b) 或者放 API key（无头场景最直接）
sudo editor /etc/feishu-bridge/dsh.env     # DEEPSEEK_API_KEY=sk-...
#   或者用该用户登录一次 dsh，生成 ~/.dsh/.credentials.yaml

# 6) 起来就在领：单元 active 即开始 claim，没有"开闸"这步
systemctl is-active io.feishu-agent.dsh-consumer
feishu-bridge events status          # consumers[].last_seen_at 应在跳
feishu-bridge doctor --assert        # consumer_offline 应不再是 fail

# 一条命令版（确认 DSH 凭证 → 重启消费者 → 证明它在轮询；不打印凭证）
sudo bash ~/feishu-personal-agent/dist/wsl2/wsl/enable-reply.sh --user "$USER"
#    只体检：  sudo bash ... --check
#    停回复：  sudo bash ... --disable（只停消费者，消息排队等下次开工）
```

排错要点：

| 现象 | 原因 / 处理 |
|---|---|
| `No usable native binding found for node-addon-require-builtin-linux-x64-gnu` | 平台包没装到 dsh 的 prefix；脚本会按 `--prefix` 补装；手工：`sudo npm install -g --prefix /usr/local node-addon-require-builtin-linux-x64-gnu@<版本>` |
| `Cannot find module '@deepseek-ai/node-addon-system-linux-x64/package.json'` | 同类问题（optional 平台包丢失）；用 `sudo npm install -g --prefix /usr/local --include=optional @deepseek-ai/dsh@<版本>` 重装 |
| `SANDBOX_UNAVAILABLE` / `dsh` 拒绝执行命令 | 没有可用沙箱后端：`sudo apt-get install -y bubblewrap`；或内核 <5.13 无 Landlock |
| `MISSING_CREDENTIAL: no API key for provider route "deepseek-official"` | **先看是不是裸跑 `dsh headless` 造成的假报错**：headless 默认禁用已保存登录，要像消费者那样加 overlay（`credentials` / `authorization` / `deepseek-account` 三个插件 `disabled: false`）才会用上 DSH Desktop 的登录——`dsh-consumer.py` 的 overlay 已经这么做了。真的没有凭证时再按第 5 步放 key，然后 `sudo systemctl restart io.feishu-agent.dsh-consumer` |
| consumer 活着但事件不流动 | `events status` 里看 consumer 的 `last_seen_at` 是否在跳；再看 `events stats` 有没有 pending 积压（没积压就是本来没有新 @） |
| 想临时停回复 | `feishu-bridge hold -r "下班"`（零采集/零入队/零回复，重启仍保持挂起；恢复用 `release`）；停 consumer 也行，但事件会积压并让 `doctor` 报 `consumer_offline` |
