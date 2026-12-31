# 飞书助手的 DSH 精简面板

工作台负责跟进和核对结果，网页面板提供待批、待接手、已接手待交付三类快捷入口。关闭网页不会停掉飞书助手。要查一条群消息为何没出现在面板，请在工作台展开「消息处理记录」。后台执行任务、本人已收起和未建卡的消息不在面板的待接手列表。

先在本人工作台或私聊核对卡号和任务书，再批准或拒绝。**复制摘要**只复制定位信息。**我来接手**记录本人负责，随后请在工作台记录办结依据。没有默认倒计时，不替你开会话、发消息或确认送达。详见[任务与提醒](../docs/统一任务与提醒.md)。

默认 `lite: true` 只注册本机读状态和提交决定两个入口。服务端使用与桌面启动器相同的本机授权，通过回环地址访问已启动的工作台。页面没有原群正文、身份凭证或私聊记录。工作台不可用或版本过旧时提示检查，禁止改从原始数据库认领。精简模式请保持 `sessionWork: false`。旧网页缓存需刷新，已打开的任务会话不用重建。

## 安装

```bash
# 1) bridge 侧先装好上面那版 release
# 2) 装进 DSH 的 web profile（本地开发用 link 即可）
dsh plugin --profile web add /path/to/feishu-personal-agent/dsh-plugin
#    或在 DSH 里说：把 <该目录绝对路径> 装成插件（plugin_manager install_bundle）
# 3) 刷新 DSH 页面：输入框上方出现「飞书桥 · 待办 N 条」
```

面板状态按轮询更新，打开页面不等于本人已查看或接手。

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

## 验证

在本目录执行 `node --test 'test/*.test.js'`，覆盖插件路由、权限、网络失败、复制、接手及多张卡展示。
