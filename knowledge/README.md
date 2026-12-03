# knowledge —— KS（Knowledge Service）

共享教材服务端（Go，独立 module `feishu.local/knowledge`，**不进** bridge release）。

## 规范来源（本目录只实现，不重新定义）

| 文档 | 内容 |
|---|---|
| `KS-SPEC.md` | 数据模型 / HTTP 契约 / 权限 / 检索算法 / 计量口径 / 失败语义（**后端契约的唯一权威**） |
| `KS-IMPLEMENTATION.md` | 实现指引（代码落点、配置、DB、schema、HTTP、构建与部署产物） |
| `KS-PROTOCOL.md` | 两端交互行为（调用点、预算、超时、熔断）——客户端侧权威 |
| `KS-RUNBOOK.md` | 部署与处置；**systemd 单元的唯一来源是 §1.4**，`deploy/` 下是同一份副本 |

四份文档位于 `coordination/feishu-kb-20261125/`（本地协调目录，不进 git）。

## 目录

```
cmd/knowledge-server/   服务入口
cmd/knowledge-admin/    离线管理（migrate / backup / status / report）
internal/               实现包（config、db、schema、auth、policy、httpapi …）
deploy/                 systemd 单元与 env 示例
```

## 构建

```bash
go build ./...            # 编译校验
go vet ./...              # 静态检查
go test ./...             # 单元测试（无 TEST_DSN 时 DB 相关用例 skip）
make build                # 出 bin/knowledge-server 与 bin/knowledge-admin（CGO_ENABLED=0）
make build-id             # 打印 build_id = git 短哈希-二进制 sha256 前 8 位
```

依赖只在 `PG` 驱动上是外部的：`github.com/jackc/pgx/v5`（纯 Go，无 cgo）。
拉包失败时 `export GOPROXY=https://goproxy.cn,direct` 重试，不要改全局 toolchain。

## 运行

```bash
./bin/knowledge-server -version    # 打印版本 / 协议主版本 / code_hash 后退出

export KS_LISTEN=127.0.0.1:8477
export KS_DB_DSN='postgres:///ks?host=/var/run/postgresql&user=feishu_knowledge'
export KS_ALLOWED_OPEN_IDS_FILE=/etc/feishu-knowledge/allowed-open-ids
./bin/knowledge-server             # 启动：配置 → 白名单 → PG 迁移/自检 → 监听 → 等 SIGTERM
curl -s 127.0.0.1:8477/healthz | python3 -m json.tool
```

任何一步不满足都**拒绝启动并说明下一步**（监听非回环、白名单缺失、schema 迁移失败、
schema 版本高于本二进制、`teaching_scope_hash` 定义漂移）。运行中 PG 挂掉时
`/healthz` 仍是 200 且 `db_ok:false`（客户端据此降级，而不是以为进程死了）。

改白名单**不用重启**：`kill -HUP <pid>`（或 `systemctl reload io.feishu-agent.knowledge`，
unit 里有 `ExecReload=/bin/kill -HUP $MAINPID`）会重读 `KS_ALLOWED_OPEN_IDS_FILE` 并原子替换；
新加的机器立刻可用、移掉的立刻 403；**文件坏了/删了则保留旧名单 + ERROR 日志**，进程不退出。

## 测试

```bash
go test ./...                       # 无 TEST_DSN 时，需要 PG 的用例 skip 并写明怎么起库
export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'
go test ./... -count=1              # 含真 PG：建表幂等、索引漂移、advisory lock、事务、healthz 字段
```

`TEST_DSN` 指向的库会被建独立 schema（用完删），不碰 `public`。
