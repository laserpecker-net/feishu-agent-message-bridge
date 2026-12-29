# sidecar：as_bot 的长连接收消息侧

## 它做什么

```
飞书 --WS--> sidecar/index.js --POST 127.0.0.1/v1/ingest--> 桥（与 as_user 相同的下游）
```

只做三件事：**建长连接、把 `im.message.receive_v1` 原样转发、断线重连**。
谁该不该回、怎么回，全在桥里；sidecar 不做业务判断。

## 为什么不用 webhook

webhook 要求一个**公网可达的 HTTPS 入口**（域名 + 证书 + 签名校验），内网/家用机器基本开不出来。
长连接不需要任何入站端口——这也是多数飞书机器人的做法。

## 安装

机器人安装时由安装器在临时目录准备 SDK，再交给对应版本的 `sidecar/node_modules`。进程使用 `current/sidecar/index.js`。缺少依赖时安装失败，重新运行安装器准备依赖。回滚时校验目标版本的依赖是否在位。

## 运行（由桥自动拉起，一般不用手工跑）

```bash
FEISHU_APP_ID=cli_xxx \
FEISHU_APP_SECRET=xxx \
FEISHU_INGEST_URL=http://127.0.0.1:8787/v1/ingest \
FEISHU_INGEST_TOKEN_FILE="$HOME/Library/Application Support/FeishuPersonalAgent/gateway-token" \
node sidecar/index.js
```

- `FEISHU_INGEST_URL` **只接受 127.0.0.1 / ::1**（脚本自己会拒绝其它 host 并退出码 2）
- token 轮换后会自动重读 token 文件（401 时重试一次）
- 桥侧另有一条对账路径（`BotIdentity.collect`）：断线窗口按时间窗补，不依赖 sidecar 队列
