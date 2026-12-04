# 安装门户（网页版自服务）：流程与设计

> 目标：同事**不用等管理员发 zip**。打开一个链接，确认几个参数，下载安装包，双击装完。
> 最后一公里仍是"双击"（浏览器不能替人装软件），但**发 key / 签令牌 / 写参数 / 打包**这四件事
> 全部由网页背后自动完成。

## 0. 一句话流程

**管理员发一个链接 → 同事打开 → 点「生成我的安装包」 → 下载 → 双击装 → 页面显示"已登记"。**

## 1. 角色与动作

| 角色 | 动作 | 频次 |
|---|---|---|
| 管理员 | `onboard-portal.sh invite --label <label> --name <姓名> --open-id <ou_…>` → 得到邀请链接 | 每人一次 |
| 同事 | 打开链接 → 确认姓名/机器名/系统 → 点「生成我的安装包」→ 下载 zip → 双击安装 | 每人一次 |
| 同事 | 装完回页面点「检查状态」→ 看到"已登记 / 最近上报" | 可选 |
| 管理员 | 打开 `/admin`（带管理员令牌）→ 谁装好了、谁没装、撤销邀请 | 随时 |

## 2. 页面序列（同事视角，共 3 屏）

```
① /i/<code>            确认页
   为「张三」准备的安装包
   ├─ 姓名         [张三]            （预填，可改）
   ├─ 机器标识     [zhangsan-mac]    （预填，可改；= KS 白名单里的 label）
   ├─ 系统         ( ) macOS  ( ) Windows     （按 UA 预选）
   └─ [ 生成我的安装包 ]   ← 一个按钮，背后做四件事

② /i/<code>/bundle     下载页（生成完成后自动跳到这里）
   ✅ 安装包已生成（有效期 1 小时 / 只能下载一次）
   [ 下载安装包（macOS 24 MB） ]
   安装步骤：
     macOS：解压 → 双击「双击我安装.app」→「开始安装」→ 输一次开机密码
     Windows：解压 → 双击「双击我安装.cmd」→「开始安装」→ 授权点「是」
              （第一次装可能要重启一次：重启后再双击同一个文件即可）
   [ 检查安装状态 ]   [ 只下载配置文件 onboard.json（给 agent 用） ]

③ /i/<code>/status     状态页（可反复刷新）
   机器标识      zhangsan-mac
   是否已登记    ✅ 已登记（2026-12-04 10:21）
   最近上报      12 秒前
   共享库读取    ok
```

## 3. 「生成我的安装包」背后（服务器侧，1–3 秒）

```
校验邀请码（128 bit 随机、24h、一次性）
  → 1. 向 Tailscale 管理 API 签一把带 tag:feishu-kb-client 的预授权 key（TTL 1h）
  → 2. 在本机签一次性登记令牌（TTL 15min，绑定邀请里的 open_id）
  → 3. 渲染 onboard.json（label / ks_host / identity=user / target_open_id）
  → 4. 打包：仓库树 + 上面两个密钥（0600）+ onboard.json + 笔记本平台入口（.app / .cmd）
  → 5. 返回一次性下载地址（下完即焚）
```

同事不需要知道这四步；页面上只看到一个按钮和一次下载。

## 4. 为什么这么设计（取舍）

| 选择 | 理由 |
|---|---|
| **邀请码 + open_id**（暂不做飞书 OAuth） | 飞书 OAuth 要在开放平台配 redirect URI、还要 https 域名；邀请码只需管理员在签发时带上 open_id（他能查到）。以后可平滑加 OAuth。 |
| **key 由服务器签，不让同事自己申** | "申请 Tailscale key" 需要管理权限。放服务器 = 同事不用学 Tailscale；权限边界留在服务器。 |
| **一次性下载 + 短 TTL** | 安装包里含密钥；链接一旦转出去就失效，避免"链接被转发后别人也能装"。 |
| **页面不列任何人、无用户数据库** | 邀请表只有 code/label/name/open_id/状态；被扫到也拿不到别的东西。 |
| **`/admin` 单独令牌** | 总览与撤销是管理员功能，不能和同事页面共用一个入口。 |
| **保留命令行路径** | agent 场景直接 `curl -fsSL "<链接>/bundle.zip" -o b.zip` 或用 `onboard-host.sh`；网页只是多一种入口。 |

## 5. 部署形态（KS 主机，不新开公网端口）

```
KS 主机（tailnet 内）
  ├─ knowledge 8477（现状）
  ├─ enroll    8478（现状，只收 tailnet）
  └─ portal    8090（新建；只绑 127.0.0.1）
        ↑
   tailscale funnel 8090   →  https://feishu-ks.<tailnet>.ts.net  （Tailscale 边缘提供 TLS）
```

- 不动机器防火墙/云安全组；Funnel 由 Tailscale 边缘终止 TLS。
- 需要 tailnet 允许 Funnel（ACL `nodeAttrs: funnel` 给 `tag:ks-host`），并对 KS 启用 HTTPS 证书。
- 门户只读 KS 数据库里"这台机最近上报"，不写业务表。

## 6. 安全清单（上线前逐条打勾）

- [ ] 邀请码 128 bit（`secrets.token_urlsafe(24)`）、24h 过期、下载一次即失效
- [ ] 所有密钥只在内存/临时目录，进程退出即删；日志不打印密钥
- [ ] 下载接口 `Cache-Control: no-store`，禁止被中间缓存
- [ ] 每 IP 限流（生成 5 次/分钟、下载 10 次/分钟），全局并发上限
- [ ] `/admin` 需要独立随机令牌（≥32 字节），与邀请码不同源
- [ ] 门户以非 root 用户运行，只读 `/opt/feishu-knowledge` 的本地 API（不直连 PG）
- [ ] Tailscale API token 只放在 KS 上 0600 文件；**后续换 OAuth client 最小作用域**
- [ ] Funnel 只暴露 8090；`/admin` 与生成接口可再限制到 tailnet 来源
- [ ] 失败一律 4xx + 一句人话，不暴露内部路径

## 7. 落地步骤（我做）

1. KS 上新增 `ks-portal.service`（Python 标准库，无第三方依赖）+ 邀请表（SQLite，0600）
2. 页面（单文件 HTML，无构建）：确认页 / 下载页 / 状态页 / admin 总览
3. `tools/onboard-portal.sh`：`invite` / `list` / `revoke` / `status`（走 tailnet）
4. 打包复用 `tools/make-onboard-bundle.py`（服务器端调用同一函数，避免两套实现）
5. 开 Funnel + HTTPS 证书（需要 tailnet 管理员开关 + ACL 一条 nodeAttrs）
6. 判据：邀请 → 生成 → 下载 → 装 → 状态页显示"已登记"全链路走通；邀请过期/重复下载/限流都有用例

## 8. 仍然需要人做的两件（绕不过）

- **双击安装**（浏览器不能装软件）；
- **Windows 第一次装可能要重启一次**（微软 WSL2 要求；页面和包里都会提示）。
