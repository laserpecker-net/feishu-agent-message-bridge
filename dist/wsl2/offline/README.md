# Windows 前置环境安装包（WSL2 全内 · 离线优先）

给一台**新的 Windows** 准备「能跑 Linux 工具链」的环境。装完这台机器是**准备好的空机器**：
有 WSL2 + Ubuntu + systemd + Node + lark-cli（远程支持另选），**但还没装 bridge 服务、没登录飞书**。

- 断网也能装完：所有依赖都在包里的 `payload\` 下（Ubuntu 镜像 / Node / lark-cli / apt 包 / 两个 MSI）。
- 哪一项载荷缺了才联网补（脚本自己判断，不用你选）。
- 全程三步，都是双击 + 右键「以管理员身份运行」。

> 权威文档（退出码表、阶段划分、排错全集）在包内的 `repo\dist\wsl2\README.md`；
> 本文只讲「这个包怎么用」，不复制那张表。

---

## 0. 先做一件事：把文件夹复制到本机磁盘

**不要直接在 NAS 共享里双击运行。** 从共享路径提权会失败，`wsl --import` 也不该建在网络盘上。

1. 在 NAS 上找到 `feishu-bridge-win-prereq-20261104` 整个文件夹；
2. **整个**复制到本机磁盘，例如 `D:\feishu-kit`（路径别带中文和空格更省事）；
3. 后面三步都在 `D:\feishu-kit\feishu-bridge-win-prereq-20261104\` 里双击。

包约 800 MB，复制要一两分钟。**别只拷一部分**——10 个载荷文件都登记在 `payload\SHA256SUMS`（全包清单是根目录 `MANIFEST.sha256`），少一个自检就会报 `bad`。

---

## 1. 三步顺序（照这个顺序做，别跳）

| 步 | 双击这个文件 | 要管理员吗 | 通过标志（最后一行） | 首次耗时 |
|---|---|---|---|---|
| 1 | `00-自检（先跑这个）.cmd` | 会自己弹 UAC，点是 | `PREFLIGHT ok=… warn=… bad=0` | 10–30 秒（含 800MB 哈希） |
| 2 | `01-装前置环境（右键以管理员运行）.cmd` | 会自己弹 UAC，点是 | `PREREQ_DONE host=<机器名> distro=Ubuntu exit=0` | 10–20 分钟（离线，不看网速） |
| 3 | `02-验收（不需要管理员运行）.cmd` | 不需要 | `VERIFY host=<机器名> distro=Ubuntu exit=0` | 10 秒 |

三条都过了才算装完。**任何一步 `bad`/`fail`/`exit` 不是 0：停下，把窗口最后 30 行原样发回给对接人**，
不要自己改脚本、不要换个方式绕（`WINDOWS-DECISION.md` 里「不要做的 6 件事」第 1 条就是这个）。

---

## 2. 每一步在做什么

### 2.1 `00-自检`（只读，不改任何东西）

回答三件事：

1. **这台机器现在什么状态**：Windows 版本/build、虚拟化、WSL 是否已装、已有哪些发行版、磁盘剩余、22 端口与 sshd 现状；
2. **这个包完不完整**：逐个文件比 `payload\SHA256SUMS` 的 sha256（约 800 MB，本地盘 5–15 秒）；
3. **从这里跑合不合适**：包在共享路径上、不是管理员、磁盘 < 5 GB，都会直接判 `bad`。

⚠ 虚拟化那一项如果是 `[warn]`：去「任务管理器 → 性能 → CPU」看「虚拟化: 已启用」。
显示「已禁用」= BIOS 里 VT-x/AMD-V 没开，**这台机器装不了 WSL2**，得有人坐到机器前开 BIOS。

### 2.2 `01-装前置环境`（装，管理员）

按依赖顺序做五件事，每一步都会先探测、已完成就跳过（可以反复运行）：

| 阶段 | 做什么 | 可能停在这里等人 |
|---|---|---|
| A 环境 | 检查 Windows/WSL2 → 需要时启用 Windows 功能、装包里的 WSL MSI → 导入包里的 Ubuntu 镜像 → 建 Linux 普通用户 → 开 systemd | **要你输一次 Linux 用户名和密码**（见下） |
| B 代码 | 把 `repo\` 复制进 WSL2 的 ext4 家目录 | — |
| C 依赖 | 离线装 sqlite3 → Node ≥18（包里 v22.23.4）→ lark-cli（包里 1.0.98） | **会弹一个 WSL 窗口让你再输一次那个 Linux 密码**（sudo 用）；载荷缺项时才会去联网 |
| D OpenSSH | 默认跳过，显式启用才安装 Windows OpenSSH Server，防火墙默认**只放行 Tailscale 网段** | 家庭版可能要先装 MSI（包里带了） |
| E 体检 | 逐项断言，任一不过退出码 7 | — |

**A 阶段会问一次 Linux 用户名和密码**（这台 WSL2 的账号，和 Windows 账号不是一回事）：

- 用户名：直接回车就用你的 Windows 账号名（小写、非字母数字换成 `-`）；
- 密码：输两遍，屏幕上不显示。它只用来 `sudo`，**不会**写进任何日志、报告或文件；
- 记下来（或现在就用你惯用的密码）——以后在 WSL 里装东西要 `sudo` 会用到。

**同一个密码一共可能输两次**（都是正常的）：
1. A 阶段建 Ubuntu 账号时输两遍（设置）；
2. C 阶段装依赖时会弹出一个 WSL 窗口，`sudo` 要你**再输一次**（输完窗口里会自动继续跑，跑完按回车关掉即可）。
   这一步不能省：离线建出来的账号和商店版 Ubuntu 一样是「有密码的 sudo」，不会给它免密提权。
   如果机器是远程/无人值守（没有窗口可弹），C 阶段会明确失败（退出码 6）并提示——请在机器前双击 01 再跑一次。

**如果最后是 `[REBOOT]`（退出码 3010）**：这是「Windows 功能装好了、需要重启」，不是失败。
重启后**原样再运行一次 01**，已完成的步骤会自动跳过。

### 2.3 `02-验收`（只读，不需要管理员）

跑的是和 01 最后一步**同一套断言**（安装器的 `-Mode PrereqCheck`），不是另写一套判断。逐条 `[ok]`：

- WSL 里：`pid1=systemd`、普通用户 `uid>=1000`、`python3 sqlite3 curl git npm lark-cli` 六个命令都在、Node ≥ 18；
- 仅远程支持检查 Windows 侧的 `sshd` 服务在跑、`127.0.0.1:22` 读到的是**真的 SSH banner**（不是 WSL 转发的假象）。

---

## 3. 装完是什么状态 / 下一步

装完你得到：这台 Windows 上有一个 Ubuntu 24.04 的 WSL2 发行版，`systemd` 正常，Node 22 + lark-cli 1.0.98 可用，
仅选择远程协助时 Windows OpenSSH Server 在 22 端口上（防火墙只放行 Tailscale 网段）。

**还没有**：bridge 服务、飞书登录、飞书自建应用配置、回复能力。这些是下一阶段，见包内
`repo\dist\wsl2\README.md`（`-Mode Install` 一节）与 `repo\docs\windows-prereq-install.md` 文末。

自己确认一下（WSL2 终端里）：

```bash
ps -p 1 -o comm=        # 期望 systemd
node -v                 # 期望 v22.x
lark-cli --version      # 期望 lark-cli version 1.0.98
sudo -n true && echo 免密    # 本包不给人免密提权：正常应要求输密码（这不影响使用）
```

---

## 4. 这个包会动到什么 / 怎么撤销

| 动作 | 落点 | 撤销 |
|---|---|---|
| 启用 Windows 功能（WSL / 虚拟机平台） | Windows 可选功能 | `Disable-WindowsOptionalFeature -Online -FeatureName Microsoft-Windows-Subsystem-Linux,VirtualMachinePlatform`（需重启） |
| 装/升级 WSL 本体（仅当原来不可用时） | 系统 MSI `wsl.3.0.3.0`（上游最新 stable） | 设置 → 应用 → 卸载「Windows Subsystem for Linux」 |
| 导入 Ubuntu 发行版（离线路径） | `C:\WSL\Ubuntu`（默认）；导入后 `ext4.vhdx` 初始约 **1.4 GB**，把盘留 3 GB 以上 | `wsl --unregister Ubuntu`，再删 `C:\WSL\Ubuntu` |
| Ubuntu 里装 Node / lark-cli / sqlite3 | `/usr/local`（node+npm+lark-cli）、apt 包（sqlite3 及其依赖） | 推荐整体清：`wsl --unregister Ubuntu`（发行版没了，这些自然也没了）；只想卸软件包：`sudo apt-get purge sqlite3 libsqlite3-0` + `sudo rm -rf /usr/local/lib/node_modules /usr/local/bin/{node,npm,npx,lark-cli} /usr/local/include/node` |
| 复制代码到 WSL | `~/feishu-personal-agent` | 删该目录 |
| 装 Windows OpenSSH Server | Windows 可选功能 / MSI | `Remove-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0`；MSI 装的走「应用和功能」卸载 |
| 防火墙规则 | 名 `OpenSSH-Server-Tailscale-In-TCP` | `Remove-NetFirewallRule -Name OpenSSH-Server-Tailscale-In-TCP` |
| sshd 设为自启并启动 | 服务 sshd | `Stop-Service sshd; Set-Service sshd -StartupType Disabled` |

**没有做的事**：不改系统 PATH、不写注册表（除 WSL/OpenSSH 自身的正常安装项）、不动你已有的其它 WSL 发行版、
不装浏览器插件、不开外网端口、不打印任何密码或凭据。

---

## 5. 断网 / 联网，到底什么时候会用到网

| 场景 | 需要联网吗 |
|---|---|
| 这台机器已经有可用的 WSL2 + Ubuntu | 不需要 |
| 这台机器没有 WSL，或发行版没注册 | 不需要（用包里 `payload\ubuntu\noble-wsl-amd64.wsl` 与 `payload\windows\wsl.3.0.3.0.x64.msi`） |
| 装 sqlite3 / Node / lark-cli | 不需要（包里都带了） |
| 装 Windows OpenSSH Server | 不需要（包里带 MSI；家庭版也行） |
| 上面某一项在机器上被改坏了 / 载荷校验失败 | 会退到联网安装——**这时别急着让它联网，先把报错发回来**，多半是包没拷全 |

---

## 6. 排错表

| 现象 | 原因 | 处理 |
|---|---|---|
| `00` 报「包在网络共享上」 | 直接在 NAS 目录里运行了 | 整个文件夹复制到本机磁盘再跑 |
| `00` 报 `载荷校验失败` / `载荷缺文件` | 复制不完整或被改动 | 重新从 NAS **整个**复制一次；别用「只复制需要的文件」 |
| `00` 报 `Windows build 过低` | 系统太老 | WSL2 需要 Win10 2004+（build ≥ 19041）或 Win11 |
| `00` 虚拟化 `[warn]` | BIOS 虚拟化没开 | 进 BIOS 打开 VT-x/AMD-V；家庭版同样需要 |
| `01` 卡在问用户名/密码 | 正常，这是建 Ubuntu 账号 | 输入即可；密码不显示是正常的 |
| `01` 退出码 `3010` / `[REBOOT]` | Windows 功能刚启用 | **重启**后原样再跑 01 |
| `01` 退出码 `2` 且提到 `wsl`/发行版 | WSL 装不上或发行版导入失败 | 把最后 30 行发回；不要自己 `wsl --unregister` 或手工 `apt` 绕过 |
| `01` 退出码 `3` | systemd 没起来 | 发回输出；常见于 `.wslconfig` 被手工写坏 |
| `01` 退出码 `6` 且提到 `sudo`/`依赖仍不完整` | 没有可弹的窗口让你输 sudo 密码（远程/无人值守） | 走到机器前双击 01 再跑一次；或在 01 弹出的 WSL 窗口里输密码 |
| `01` 退出码 `6` 其他 | apt/Node/lark-cli 某一步失败 | 看它打印的「下一步」，通常说明载荷缺项 |
| `01` 退出码 `7` | 体检有断言没过 | 上面每条 `[fail]` 就是待处理项 |
| `02` 报 `22 端口读不到 SSH banner` | sshd 没在听，或被 WSL 转发占用 | `Get-Service sshd`；仍不行把输出发回 |
| 装完过一会儿 WSL 就没了 | WSL 在最后一个客户端断开后回收发行版 | 这只影响「常驻跑服务」；装 bridge 时的 holder 保活由下一阶段负责 |
| 窗口闪一下就没了 | 双击的是 `.ps1` 而不是 `.cmd` | 一律双击包里编号的 `.cmd` |

---

## 7. 安全边界

- 包里没有飞书凭据、没有 open_id、没有内网地址、没有任何人的密码；安装过程中问的 Linux 密码只进系统，不进文件。
- 单独选择远程支持时，OpenSSH Server 默认**只放行 Tailscale 网段**，不放行局域网、不开外网端口。想让同网段的人连：给 `scripts\run-prereq.ps1` 加 `-AllowLanSsh`（管理员 PowerShell 里跑，见 §8）。
- 默认不装 sshd。如确需远程支持，由管理员给 `scripts\run-prereq.ps1` 加 `-WithOpenSsh`。**注意**：编号 `.cmd` 不接受参数（会被 UAC 提权丢掉），带参数请直接用 `.ps1`。
- `payload\` 下 10 个载荷文件的校验和都在 `payload\SHA256SUMS`（全包校验和是根目录 `MANIFEST.sha256`），装之前 `00` 会核一遍；装完想复核可以再跑一次 `00`。

---

## 8. 想自己看脚本 / 手工跑

三步的实际实现都在 `scripts\` 下（`.cmd` 只是自提权 + 调它们）。**`.cmd` 故意不接受参数**：经 UAC 提权后参数会静默丢失，带参数请直接在管理员 PowerShell 里调 `.ps1`。

```powershell
# 只读自检
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\preflight.ps1

# 安装（管理员 PowerShell）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run-prereq.ps1

# 验收（不需要管理员）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\verify.ps1
```

可选参数：

| 参数 | 给 `run-prereq.ps1` | 什么时候用 |
|---|---|---|
| `-Distro <名字>` | 例如 `-Distro Ubuntu-24.04` | 机器上已有别的发行版名，`wsl -l -q` 看真名 |
| `-DistroRoot <目录>` | 例如 `-DistroRoot D:\WSL\Ubuntu` | 想把发行版盘放到 D 盘（默认 `C:\WSL\Ubuntu`） |
| `-WithOpenSsh` | — | 经批准启用远程协助 |
| `-AllowLanSsh` | — | 没有 Tailscale、又要让同网段连进来调试 |
| `-SkipHash` | — | 跳过载荷校验（只在已经单独核过哈希时用） |

`repo\` 是仓库快照，可以单独跑它的测试：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\repo\dist\wsl2\tests\InstallWindows.Tests.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\repo\dist\wsl2\tests\WindowsDistribution.Tests.ps1
```
