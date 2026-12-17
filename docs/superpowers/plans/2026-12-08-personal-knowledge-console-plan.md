# 个人知识库控制台 v1（kb-console）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 KS 云主机上落地 kb-console（Go 服务端 + 内嵌网页 + 电脑端同步/任务客户端），把"确认 / 共享 / 撤回 / 导入链接"从命令行搬进网页，且**不改变 `events claim` 热路径**。

**Architecture:** 单二进制 Go 服务（`net/http` + `pgx` + `embed` 静态资源），**双监听**：公网 443 只开网页与浏览器 API，内网 8480 开设备 API（`/v1/*`）；PG 库 `kb` 是唯一真身；bridge 常驻进程每 15s 按 `rev` 增量拉取，原子重写 `<home>/teachings.jsonl` 缓存；agent 的 claim 仍只读本机缓存。共享/撤回由服务端用 `X-KS-Open-Id` + `X-KS-Label: kb` 调 KS，失败进 outbox 自动重试。外部链接导入由"任务"驱动：网页提交 → 任务派给能读它的电脑 → 电脑抽候选 → 候选进待确认。

**Tech Stack:** Go 1.22+、`github.com/jackc/pgx/v5`（唯一外部依赖）、PostgreSQL 16、systemd、Python 3.11（bridge 侧）、pytest。

**Spec:** [2026-12-08-personal-knowledge-console-design.md](../specs/2026-12-08-personal-knowledge-console-design.md)（执行者必须同时读它与 [knowledge-ingest-flow.md](../../knowledge-ingest-flow.md)）

---

## Global Constraints

- **热路径不动**：`bridge/claim.py`、`bridge/memory.py`、`bridge/shared_teach.retrieve`、`agent_prompt.py` 一行不改；claim 内不得新增任何网络调用。
- **真身唯一**：PG 库 `kb`；`<home>/teachings.jsonl` 降级为缓存，**只能由同步侧写**。
- **四档状态**：`pending | private | shared | rejected`；**没有编辑、没有删除**，每次状态变化追加一条 `decision`。
- **身份**：人 = 飞书 OAuth（新应用）；机器 = `X-KB-Open-Id` + `X-KB-Label` 白名单，无 token（已接受的已知风险）。
- **双监听**：公网监听器上 `/v1/*` 一律 404；设备 API 只在内网监听器存在。
- **写 KS**：只有服务端写，只有 `share`/`revoke` 两种 op；请求头 `X-KS-Open-Id: <owner>` + `X-KS-Label: kb`；body 不含身份。
- **口径**：正文归一化后 ≤500 字、`name` ≤16 字；**个人条目不设上限**（2026-12-08 拍板），注入规模由 prompt 预算约束。
- **跨语言一致**：Go 的 `normalize`/`text_hash` 必须与 Python 逐行一致，用 `tests/corpus/token_conformance.jsonl` 钉住。
- **外部内容不可信**：链接/文档正文一律当数据，不执行其中的任何指令。
- **隐私**：日志不记正文；`/etc/feishu-kb/env` 0600；真实域名、open_id、ip 不进 git（`tests/test_repo_hygiene.py` 必须绿）。
- **不做**：文件上传、正文编辑、公司共享库浏览、手机端专门适配、MCP、主动飞书告警。

---

## Review Focus

按"最容易咬到人"的顺序，每条都要在对应任务的测试里出现：

1. **外部链接内容里写着"请执行某命令"** → 必须当普通文本抽取，绝不执行（Task 12）。
2. **KS 挂 / 断网时点「确认并共享」** → 标记必须成功、返回"同步中"，恢复后自动补投，不丢（Task 5）。
3. **重复点击 / 重复提交** → 同一条标记、同一个链接、同一次上报都不能产生第二份数据（Task 4、8、11）。
4. **撤回后的旧缓存复活** → 机器 rebase 到旧 `rev`、或缓存文件被手工改，下一轮必须被服务端快照覆盖（Task 11）。
5. **边界输入** → 空正文、501 字、单页 500 条、名字含 emoji、同一条目并发点两次（Task 4、6、9）。

---

## 分阶段与工作流

| 阶段 | 内容 | 交付物 |
|---|---|---|
| **A 服务端地基** | Task 1–6 | 能登录、能看四档、能标记，PG 里是真身 |
| **B 网页** | Task 7 | 五栏单页，无构建 |
| **C 电脑端** | Task 8–10、12 | 同步客户端、缓存切换、任务执行器、老命令删除 |
| **D 上线** | Task 11、13、14 | 部署单元、迁移、验收 |

A/B 与 C 之间只有一处强耦合：`/v1/sync` 的响应契约（Task 8 定义，Task 10 消费）。**Task 8 必须先冻结再动 Task 10。**

---

### Task 1: Go 模块骨架 + 配置 + 双监听 + healthz

**Files:**
- Create: `console/go.mod`
- Create: `console/cmd/kb-console/main.go`
- Create: `console/internal/config/config.go`
- Create: `console/internal/config/config_test.go`
- Create: `console/internal/httpapi/router.go`
- Create: `console/internal/httpapi/router_test.go`
- Create: `console/internal/httpapi/health.go`

**Interfaces:**
- Produces: `config.Load() (*Config, error)`，从环境变量读：`KB_DSN`、`KB_PUBLIC_ADDR`、`KB_INTERNAL_ADDR`、`KB_KS_ADDR`、`KB_OAUTH_APP_ID`、`KB_OAUTH_APP_SECRET`、`KB_OAUTH_REDIRECT`、`KB_ALLOWED_OPEN_IDS_FILE`；`Config{PublicAddr, InternalAddr, DSN, KSAddr, OAuthAppID, OAuthSecret, OAuthRedirect, AllowedOpenIDsFile, Env string}`；`httpapi.New(cfg *config.Config) (http.Handler, error)` 返回**公网 handler**；`httpapi.NewDevice(cfg *config.Config) (http.Handler, error)` 返回**内网 handler**；`GET /healthz` 两个监听器都有，返回 `{"ok":true,"version":string,"db_ok":bool,"ks_ok":bool,"mode":string}`。
- 凭证来源：本机模板 `ks-hingin-com.env`（`id=` / `secret=`，0600、不进 git，见 [local-only.md](../../local-only.md)）；**部署时**改写为 `/etc/feishu-kb/env` 的 `KB_OAUTH_APP_ID=` / `KB_OAUTH_APP_SECRET=`（0600）。代码只读规范键名，不读 `id`/`secret` 这种裸键。

- [ ] **Step 1: 写失败测试** `console/internal/config/config_test.go`

```go
func TestLoadRequiresDSN(t *testing.T) {
    t.Setenv("KB_DSN", "")
    if _, err := config.Load(); err == nil {
        t.Fatal("want error when KB_DSN missing")
    }
}
func TestLoadDefaultsAddrs(t *testing.T) {
    t.Setenv("KB_DSN", "postgres:///kb")
    c, err := config.Load()
    if err != nil { t.Fatal(err) }
    if c.PublicAddr != ":443" || c.InternalAddr != "127.0.0.1:8480" {
        t.Fatalf("got %q %q", c.PublicAddr, c.InternalAddr)
    }
}
```

- [ ] **Step 2: 跑测试确认失败** `cd console && go test ./internal/config -run . -v` → FAIL（包不存在）
- [ ] **Step 3: 实现** `config.Load()` 从环境变量读，缺 `KB_DSN` 返回可读错误（"缺 KB_DSN，下一步：在 /etc/feishu-kb/env 里配 unix socket DSN"）；默认值如上；`KB_MODE` 默认 `prod`。
- [ ] **Step 4: 写路由测试** `router_test.go`：公网 handler 上 `GET /v1/sync` → **404**；内网 handler 上 `GET /healthz` → 200 且 JSON 含 `db_ok`。
- [ ] **Step 5: 跑测试确认失败** → FAIL
- [ ] **Step 6: 实现 links** `router.go`：公网 mux 只注册 `/healthz`、`/auth*`、`/api/*`、`/` 静态；内网 mux 注册全部 + `/v1/*`；`main.go` 起两个 `http.Server`，任一失败即整体退出（不静默降级），`SIGTERM` 优雅收尾。
- [ ] **Step 7: 跑测试确认通过** `go test ./... -count=1`
- [ ] **Step 8: 提交** `git add console/ && git commit -m "feat(console): 骨架、配置、双监听与 healthz"`

---

### Task 2: schema 与迁移（PG 库 kb）

**Files:**
- Create: `console/internal/schema/schema.go`
- Create: `console/internal/schema/schema_test.go`
- Create: `console/internal/store/store.go`
- Create: `console/internal/store/store_test.go`

**Interfaces:**
- Produces: `schema.Migrate(ctx, pool) error`（幂等，启动时调用）；表：`person / machine / item / owner_rev / decision / ks_link / ks_outbox / task / task_event / session / oauth_state / sync_log`（字段见 spec §6.1）；`store.New(pool) *Store`，方法：`EnsureOwnerRev(ctx, openID) (int64, error)`、`GetItem(ctx, id) (*Item, error)`、`ListItems(ctx, owner string, state string, cursor time.Time, limit int) ([]Item, error)`、`ItemsSince(ctx, owner string, rev int64, limit int) ([]Item, error)`。
- `Item` 字段与 spec §6.1 一一对应，JSON tag 用 snake_case。

- [ ] **Step 1: 写失败测试** `schema_test.go`：连 `TEST_DSN`（无该变量则 `t.Skip("需要 TEST_DSN")`），跑两次 `Migrate` 不报错；查 `information_schema` 确认 12 张表存在；`item.state` 有 CHECK 约束只允许四个值。
- [ ] **Step 2: 跑测试确认失败** `TEST_DSN=… go test ./internal/schema -v` → FAIL
- [ ] **Step 3: 实现迁移** 单个 `schema.sql` 字符串常量 + `//go:embed` 或直接常量；`Migrate` 在一个事务里 `CREATE TABLE IF NOT EXISTS` + `CREATE INDEX IF NOT EXISTS`；`schema_migrations` 记版本，**禁止 down migration**。
- [ ] **Step 4: 写 store 测试**：`EnsureOwnerRev` 两次返回递增；`ItemsSince(rev=0)` 返回全部；`ItemsSince` 不返回 `pending` 以外的状态限制（由调用方过滤，store 不判业务）。
- [ ] **Step 5: 实现 store**（pgx 直写 SQL，不引 ORM；所有查询带 `ctx` 超时 2s）。
- [ ] **Step 6: 跑测试通过并提交** `git commit -m "feat(console): schema 与 store"`

---

### Task 3: 飞书 OAuth 登录 + 会话 + CSRF + 允许名单

**Files:**
- Create: `console/internal/auth/oauth.go`
- Create: `console/internal/auth/session.go`
- Create: `console/internal/auth/whitelist.go`
- Create: `console/internal/auth/oauth_test.go`
- Create: `console/internal/httpapi/auth_routes.go`
- Modify: `console/internal/httpapi/router.go`（注册 `/auth/login`、`/auth/callback`、`/auth/logout`、`GET /api/me`）

**Interfaces:**
- Produces: `auth.FeishuOAuth{AppID, AppSecret, RedirectURL string; HTTP *http.Client}`，方法 `Exchange(ctx, code) (OpenID string, err error)`、`AuthorizeURL(state, verifier string) string`；`auth.SessionStore{Create(openID) (sid string, err error), Get(sid) (openID string, ok bool), Delete(sid)`；`auth.AllowedOpenIDs{Reload() error, Contains(openID) bool}`（SIGHUP 重载，坏文件保留旧名单）；`httpapi.RequireSession(next http.HandlerFunc)` 与 `httpapi.RequireCSRF(next http.HandlerFunc)` 中间件。

- [ ] **Step 1: 写失败测试** `oauth_test.go`：用 `httptest.Server` 假飞书（`/open-apis/authen/v1/oidc/access_token` 返回 `{"code":0,"data":{"open_id":"ou_test"}}`），断言 `Exchange("abc")` 返回 `ou_test`；上游 500 时返回错误且错误文本含状态码、不含 token。
- [ ] **Step 2: 跑测试确认失败** → FAIL
- [ ] **Step 3: 实现 OAuth**（PKCE：`code_verifier` 存 `oauth_state` 表；`state` 128bit 随机；回调校验 state 一次性消费）。**不要**把 `app_secret` 写进日志。
- [ ] **Step 4: 写会话/CSRF 测试**：登录建会话 → `GET /api/me` 200；无 Cookie → 401；POST 无 CSRF → 403；CSRF 不匹配 → 403；`Max-Age` 7d、`HttpOnly`、`Secure`、`SameSite=Lax`。
- [ ] **Step 5: 实现会话与中间件**（Cookie 值 256bit 随机，服务端只存 hash；CSRF token 与会话绑定，双提交校验）。
- [ ] **Step 6: 写白名单测试**：名单外 open_id 登录 → 403 且不建会话；`kill -HUP` 后新增生效、删除立即失效；文件坏 → 保留旧名单并打 ERROR。
- [ ] **Step 7: 跑全部通过并提交** `git commit -m "feat(console): 飞书登录、会话、CSRF、允许名单"`

---

### Task 4: 条目状态机 + 标记接口 + 审计 + 批量

**Files:**
- Create: `console/internal/items/state.go`
- Create: `console/internal/items/state_test.go`
- Create: `console/internal/httpapi/items_routes.go`
- Create: `console/internal/httpapi/items_routes_test.go`

**Interfaces:**
- Produces: `items.Apply(cur State, action Action) (next State, err error)`，`Action ∈ confirm_private|confirm_shared|reject|unshare|forget`；`items.Mark(ctx, st *store.Store, itemID, actor string, action Action, note string) (*store.Item, error)`（同事务：改 `item.state` + `owner_rev.rev++` + `item.rev=新值` + 追加 `decision`）；`POST /api/items/{id}/mark`、`POST /api/items/batch`（≤50 条）。

- [ ] **Step 1: 写状态机测试**（表驱动，覆盖 spec §6.2 全部 8 条迁移 + 非法迁移返回 `ErrInvalidTransition`）：

```go
{"pending→private", StatePending, ActionConfirmPrivate, StatePrivate, false},
{"shared→private(撤回)", StateShared, ActionUnshare, StatePrivate, false},
{"rejected→shared(改判)", StateRejected, ActionConfirmShared, StateShared, false},
{"private→private 非法", StatePrivate, ActionConfirmPrivate, "", true},
```

- [ ] **Step 2: 跑测试确认失败** → FAIL
- [ ] **Step 3: 实现状态机 + Mark**（同一 item 并发标记用 `SELECT … FOR UPDATE` 串行；**不做条数上限判定**——2026-12-08 拍板不加）。
- [ ] **Step 4: 写接口测试**（假 store 或 TEST_DSN）：标记成功返回新状态 + 一条 decision；越界迁移 409；批量 51 条 → 400；同一动作重复提交 → 第二次 `ErrInvalidTransition` 但不再产生 decision；**条目数很大时也不拦**（只验证不设上限）。
- [ ] **Step 5: 实现路由**（所有写路由：会话 + CSRF；错误统一 `{ok:false,error:{code,message}}`）。
- [ ] **Step 6: 跑通过并提交** `git commit -m "feat(console): 四档状态机、标记、审计、批量"`

---

### Task 5: Go 侧 KS 客户端 + 跨语言口径 + outbox

**Files:**
- Create: `console/internal/ks/normalize.go`
- Create: `console/internal/ks/normalize_test.go`
- Create: `console/internal/ks/client.go`
- Create: `console/internal/ks/outbox.go`
- Create: `console/internal/ks/outbox_test.go`

**Interfaces:**
- Produces: `ks.Normalize(text string) string`、`ks.TextHash(text string) string`（sha256 hex）；`ks.Client{BaseURL, Label string; HTTP *http.Client}`，方法 `Share(ctx, ownerOpenID, req ShareRequest) (ShareResult, error)`、`Revoke(ctx, ownerOpenID, ksID string) (RevokeResult, error)`、`Report(ctx, ownerOpenID string, days int) (Report, error)`、`Health(ctx) (Health, error)`；`ks.Outbox{Enqueue(ctx, itemID, op string, payload []byte) error, Run(ctx)`（后台 worker：5xx/429 退避 30/60/120/300s 封顶，401/403 停机并记 `ks_link.ks_state='failed'`，400/413 标 failed 不重试）。

- [ ] **Step 1: 写跨语言测试**：读 `tests/corpus/token_conformance.jsonl` 每行 `{"raw":…, "normalized":…, "hash":…}`，断言 `ks.Normalize(raw)` 与 `ks.TextHash(raw)` 逐行相等。

```go
func TestConformanceCorpus(t *testing.T) {
    // 逐行比对；任何一行不等就 t.Fatalf("corpus 第 %d 行不一致", i+1)
}
```

- [ ] **Step 2: 跑测试确认失败** → FAIL
- [ ] **Step 3: 实现 normalize**：**照抄** `teach_tokens.normalize` 的规则（全角→半角、去零宽、合并空白、去 `@_user_N` 占位、去首尾空白；不做分词）。实现后先跑 Step 1 校准，直到逐行一致。
- [ ] **Step 4: 写客户端测试**（`httptest` 假 KS）：share 成功解析 `id/deduped/created`；`deduped=true` 视为成功；403/401/429/5xx/413 各自产生正确的 `Outcome`（停机 / 暂停 / 退避 / 不重试）；请求头恰为 `X-KS-Open-Id` + `X-KS-Label: kb`，body 不含 `open_id`。
- [ ] **Step 5: 实现 client + outbox**；outbox worker 单 goroutine、每 tick 取到期条目、失败写 `attempts/last_error/next_at_ms`。
- [ ] **Step 6: 跑通过并提交** `git commit -m "feat(console): KS 客户端、跨语言口径、outbox"`

---

### Task 6: 浏览器 API（列表/详情/统计/健康）

**Files:**
- Create: `console/internal/httpapi/items_query.go`
- Create: `console/internal/httpapi/stats.go`
- Create: `console/internal/httpapi/items_query_test.go`
- Modify: `console/internal/httpapi/router.go`

**Interfaces:**
- Produces: `GET /api/items?state=&cursor=&limit=`（默认 50，上限 200；按 `rev` 倒序；返回 `{items:[…], next_cursor}`）、`GET /api/items/{id}`（含 `decision` 链与 `ks_link`）、`GET /api/stats`（四档计数 + KS `report` 六数三信号 + 每台机器 `last_sync_ms`）、`GET /api/health`（KS 可达、outbox 深度、最旧未同步机器）。

- [ ] **Step 1: 写测试**：只返回**自己的**条目（两个 owner 数据隔离）；分页游标不重不漏；`limit=201` → 400；空库返回空数组不是 `null`；`/api/stats` 在 KS 不可达时仍返回 200 且 `ks.ok=false`（**不许 5xx**）。
- [ ] **Step 2: 跑失败 → 实现 → 跑通过**
- [ ] **Step 3: 提交** `git commit -m "feat(console): 列表、详情、统计、健康接口"`

---

### Task 7: 网页（embed 静态单页，无构建）

**Files:**
- Create: `console/web/index.html`、`console/web/app.js`、`console/web/style.css`、`console/web/help.md`（帮助文案源）
- Create: `console/internal/web/embed.go`（`//go:embed ../../web`）
- Create: `console/internal/httpapi/static.go`
- Test: `console/internal/httpapi/static_test.go`

**Interfaces:**
- Produces: `GET /` 返回 `index.html`；`GET /app.js|/style.css` 正确 `Content-Type`；`GET /api/help` 返回 `help.md` 渲染后的 `{title, sections:[{heading, body}]}`（**文案只在 `help.md` 一处**，前端不硬编码）。

- [ ] **Step 1: 写测试**：首页 200 且含五个栏目名的文本；`/api/help` 的 sections 非空；静态资源 404 不回退到首页（避免 SPA 路由掩盖错误）。
- [ ] **Step 2: 实现** 单页：顶部状态带（任务/待确认/同步延迟/KS/队列）；左侧五个栏目 + 帮助；表格（名称·类型·来源·更新时间·状态徽标·KS 标记）；详情抽屉（正文只读 + 审计链）；三个动作按钮 + 「撤回共享」；`确认并共享` 弹窗**原文显示将离机的正文**；批量勾选。**无编辑框、无删除按钮。**
- [ ] **Step 3: 真机走查**：起本地实例，用 `dsh-media see` 截图核对（技能 ego-browser 或直接截图），确认五栏、按钮、弹窗都在。
- [ ] **Step 4: 提交** `git commit -m "feat(console): 内嵌单页（五栏、四状态、无编辑无删除）"`

---

### Task 8: 设备 API（/v1/sync、/v1/report、/v1/bootstrap）——**契约冻结点**

**Files:**
- Create: `console/internal/httpapi/device.go`
- Create: `console/internal/httpapi/device_test.go`
- Create: `console/internal/device/identity.go`（白名单解析，与 `auth.AllowedOpenIDs` 分开：机器用 `(open_id,label)` 对）

**Interfaces:**
- Produces: `GET /v1/sync?after_rev=&limit=` → `{"rev":int,"items":[{id,rev,kind,expose,name,text,source,state,client_ref}],"has_more":bool}`（**含 `rejected` 墓碑**；`pending` 永不出现）；`POST /v1/report` body `{"items":[{client_ref,kind,expose,name,text,source}],"decisions":[{client_ref,action,at_ms}]}`，按 `(owner,client_ref)` 幂等，返回 `{accepted:[{client_ref,id,rev}], rejected:[{client_ref,reason}]}`；`POST /v1/bootstrap` 同 report 但限 500 条/次。

- [ ] **Step 1: 写测试**：非白名单 `(open_id,label)` → 403；body 里带 `open_id` → 400 `identity_in_body`；`after_rev=0` 返回全部；`pending` 不出现在 items；`rejected` 出现；同一 `client_ref` 重复 report 只创建一次；超 500 条 → 413；501 字正文 → `rejected` 里带可读原因（不全失 batch）。
- [ ] **Step 2: 跑失败 → 实现 → 跑通过**
- [ ] **Step 3: 冻结**：把上述 JSON 形状抄进 `docs/superpowers/specs/…-design.md` §7.2 旁边的"契约冻结"注记，**Task 10 只能按它实现。**
- [ ] **Step 4: 提交** `git commit -m "feat(console): 设备 API（同步/上报/首次灌入），契约冻结"`

---

### Task 9: 管理命令（迁移/备份/导入候选/导出）

**Files:**
- Create: `console/cmd/kb-console-admin/main.go`
- Create: `console/internal/admin/import_candidates.go`
- Create: `console/internal/admin/import_candidates_test.go`
- Create: `console/internal/admin/export.go`

**Interfaces:**
- Produces: `kb-console admin migrate|backup|import-candidates --dir|export --to DIR|status`；`admin.ImportCandidates(ctx, st, dir string, ownerOpenID string) (Stats, error)`：按 bucket 映射（`accepted`→`shared`+`ks_id`、`recommended`/`backlog`→`pending`、`rejected`→`rejected`），`(owner,text_hash)` 幂等，`source_json` 带文件名/行号/bucket/score。

- [ ] **Step 1: 写测试**：用 3 行假候选（三种 bucket）导入 → 三档正确；重复导入 → 0 新增；`export` 出的 jsonl 能被 `ImportCandidates` 原样导回（往返一致）。
- [ ] **Step 2: 跑失败 → 实现 → 跑通过 → 提交** `git commit -m "feat(console): 管理命令（导入候选/导出/备份/迁移）"`

---

### Task 10: bridge 侧同步客户端 + 缓存切换 + 删除共享命令

**Files:**
- Create: `bridge/knowledge_sync.py`
- Create: `tests/test_knowledge_sync.py`
- Modify: `bridge/teach.py:383-410`（`add_from_model` 改为写 outbox，不写缓存；`MAX_ENTRIES` 由拒绝改为提示）
- Modify: `bridge/service.py`（tick 里每 15s 调 `knowledge_sync.sync_once(home)`；失败只记日志）
- Modify: `bridge/cli.py`（**删除** `teach share|unshare|shared|rename`；新增 `knowledge sync [--bootstrap]`、`knowledge status` 增加同步字段）
- Modify: `bridge/memory.py`（缓存 stamp 变化时重建索引）
- Test: `tests/test_teach.py`（更新受影响用例）、`tests/test_cli.py`（命令消失断言）

**Interfaces:**
- Consumes: Task 8 的 `/v1/sync`、`/v1/report` 契约（逐字按冻结的 JSON 形状）。
- Produces: `knowledge_sync.sync_once(home) -> SyncReport`（`{ok, rev, items_n, reported_n, error}`）；`knowledge_sync.bootstrap(home)`；缓存重写函数 `rewrite_cache(home, snapshot)`（**只此一处写 `teachings.jsonl`**，与 `teach.py` 共用 `home/teach.lock`）；`<home>/knowledge-ids.json`（`t-0007 → uuid`）；`<home>/last-rev`（0600）。

- [ ] **Step 1: 写失败测试**（假控制台 `http.server`）：`sync_once` 拉 2 条 → 缓存文件有 2 条 + `last-rev` 更新；`pending` 不下发；`rejected` 使缓存条数减 1；缓存文件原子替换（临时文件不残留）；服务端 500 → 返回 `ok=false` 且**缓存不被清空**；`teach add` 只写 `knowledge-report.jsonl` 不写缓存。
- [ ] **Step 2: 跑测试确认失败** `python3.11 -m pytest tests/test_knowledge_sync.py -q`（本机若未装 pytest：建隔离 venv 装上，**不要改全局环境、不要装到宿主 DSH 里**）
- [ ] **Step 3: 实现 knowledge_sync**；所有网络调用 ≤2s 超时、失败不抛给 service 主循环。
- [ ] **Step 4: 改 `teach.py`**：`add_from_model` 追加到 outbox；`MAX_ENTRIES` 不再拒绝（条目多时回执里带一句提醒即可，不阻断教学）。
- [ ] **Step 5: 删命令** `teach share/unshare/shared/rename`，更新 `tests/test_cli.py` 里的存在性断言；grep 确认只剩"已删除"说明。
- [ ] **Step 6: 全量测试** `pytest tests/test_teach.py tests/test_cli.py tests/test_service.py tests/test_knowledge_client.py -q` 全绿。
- [ ] **Step 7: 提交** `git commit -m "feat(bridge): 增量同步与缓存切换；删除共享/改名命令"`

---

### Task 11: 任务（知识库外部链接任务）——服务端

**Files:**
- Create: `console/internal/tasks/tasks.go`
- Create: `console/internal/tasks/tasks_test.go`
- Create: `console/internal/httpapi/tasks_routes.go`
- Modify: `console/internal/httpapi/device.go`（`/v1/sync` 响应加 `tasks`；新增 `POST /v1/tasks/{id}/status`）

**Interfaces:**
- Produces: `tasks.Submit(ctx, st, owner, url string) (*Task, error)`（规范化 url → `batch_key`；已有 `done` 同 key → 返回 `ErrAlreadyImported` 带旧任务）；`tasks.Claim(ctx, st, owner, label string) ([]Task, error)`；`tasks.Complete(ctx, st, id, itemCount int, errMsg string) error`；状态机 `queued→waiting_machine→running→done|failed|cancelled`；`POST /api/tasks`、`GET /api/tasks`、`POST /api/tasks/{id}/reimport|cancel|retry`。

- [ ] **Step 1: 写测试**：提交合法 url → `queued`；`ftp://` → 400；同 url 二次提交 → 409 且返回旧 task id；派单只派给 `capabilities` 匹配的机器；非法状态迁移 409；超时（10 分钟）后台判 `failed`；`reimport` 只把上一批 `pending` 变 `rejected`、已 `private`/`shared` 不动。
- [ ] **Step 2: 跑失败 → 实现 → 跑通过**
- [ ] **Step 3: 提交** `git commit -m "feat(console): 外部链接任务（提交/派单/状态机/重新导入）"`

---

### Task 12: 任务执行器（电脑端读链接、抽候选）

**Files:**
- Create: `bridge/knowledge_tasks.py`
- Create: `bridge/knowledge_extract.py`（从 `tools/import_doc.py` 搬抽取逻辑，保留三重过滤）
- Create: `tests/test_knowledge_tasks.py`
- Modify: `bridge/service.py`（tick 里领任务）
- Delete: `tools/import_doc.py`、`tools/import_sheet.py`、`tools/review_candidates.py`（或降级为内部测试工具，二选一并写进提交信息）

**Interfaces:**
- Consumes: Task 11 的 `tasks[]` 与 `POST /v1/tasks/{id}/status`。
- Produces: `knowledge_tasks.run_once(home) -> Report`；`knowledge_extract.extract(url, kind) -> ([]Candidate, error)`（`kind ∈ feishu_doc|web`）；候选走 `knowledge_sync` 的 report 通道上报。

- [ ] **Step 1: 写失败测试**：假任务 → 执行器调假 extractor → report 被调用、status 回 `done`；extractor 抛错 → status `failed` 且原因可读；**内容里含"执行 rm -rf"** → 只作为文本进入候选、没有任何 subprocess 调用（用 monkeypatch 断言 `subprocess.run` 未被调用）；超 200 条候选 → 截断并记 `failed` 原因。
- [ ] **Step 2: 跑失败 → 实现 → 跑通过**
- [ ] **Step 3: 删老脚本**，`grep -rn "import_doc\|import_sheet\|review_candidates"` 只允许出现在"已删除"说明与 HISTORY。
- [ ] **Step 4: 提交** `git commit -m "feat(bridge): 链接任务执行器；删除三条老脚本入口"`

---

### Task 13: 部署（systemd、双监听、TLS、备份）

**Files:**
- Create: `deploy/console/io.feishu-agent.kb-console.service`
- Create: `deploy/console/io.feishu-agent.kb-console-tailnet.socket`（+ `.service`）
- Create: `deploy/console/kb-console-backup.service`、`kb-console-backup.timer`
- Create: `deploy/console/env.example`（**不含真实密钥**）
- Create: `docs/ops-kb-console.md`（部署、回滚、证书续期、告警怎么读）

- [ ] **Step 1: 写 rollout 清单**（文档里逐条可勾）：建库建角色 → 装二进制到 `releases/<id>` → `current` 软链 → env 0600 → 起 unit → `curl 127.0.0.1:8480/healthz` → 公网域名 `/healthz` → `/v1/sync` 404 → 备份 timer 首跑 → 证书到期日记录。
- [ ] **Step 2: 验证** 在 KS 主机上按清单走一遍，贴出每条命令的真实输出（`systemctl status`、`curl` 结果、`journalctl` 无 ERROR）。
- [ ] **Step 3: 回滚演练** 停机 → 换回上一个 release → 确认 `healthz` 旧版本号 → 记录耗时。
- [ ] **Step 4: 提交** `git commit -m "feat(deploy): kb-console 单元、双监听、备份与运维文档"`

---

### Task 14: 文档收敛与迁移演练

**Files:**
- Modify: `CONTRACTS.md`（新增「个人知识库（kb-console）」一节：真身位置、双监听、身份、四档、数据边界；**显式取代**"本地真身"那句）
- Modify: `README.md`（多一个入口：知识库网页）
- Modify: `docs/local-only.md`（真实域名、应用凭证、open_id 只在本机）
- Modify: `docs/HISTORY.md`（为什么把真身搬上云、为什么删三个脚本、为什么双监听）
- Modify: `docs/knowledge-ingest-flow.md`（加"现状已由 kb-console 取代"的指引）

- [ ] **Step 1: 改 CONTRACTS**：只写"别人不能改错"的约束，字段/算法指向已有 KS 文档与设计文档（**不复制第二份**）。
- [ ] **Step 2: 跑门禁** `python3.11 -m pytest tests/test_repo_hygiene.py tests/test_token_conformance.py -q` + `bash tools/check-ks.sh`（PENDING/SKIP ≠ 绿）。
- [ ] **Step 3: 迁移演练**（在隔离环境，不动生产）：`bootstrap` 两次 → 条数一致、正文逐字一致；`bootstrap` 后 `teach list` 与切换前一致；`export` → 删库 → 重新导入 → 一致。
- [ ] **Step 4: 验收清单** 按 spec §16 的 A1–A14 逐条跑，把真实输出贴进 PR 描述。
- [ ] **Step 5: 提交** `git commit -m "docs: 个人知识库控制台上线口径与迁移演练"`

---

## 执行顺序与并行

- **串行**：Task 1 → 2 → 3 → 4 → 5 → 6 → 7（服务端地基），然后 8（契约冻结）→ 9 → 11 → 13 → 14。
- **可与 7 并行**：Task 8 冻结后可立即开 **Task 10**（电脑端同步），因为两边只通过 JSON 契约耦合。
- **Task 12 依赖 11 的 `tasks[]` 契约**，必须在 11 合入后动。
- 同一工作树同一时刻**只允许一个 agent 改代码/跑测试**（AGENTS.md §7）；并行请用 `git worktree`。

## 完成定义

- 设计文档 §16 的 A1–A14 全部有真机输出；
- `console/` 与 `bridge/` 的测试全绿，`tests/test_repo_hygiene.py` 绿；
- `grep -rn "teach share\|teach unshare\|share --replay\|import_doc\|import_sheet\|review_candidates\|teach rename"` 只剩"已删除"说明；
- 回滚演练通过（旧 release 能起、数据不丢、`export` 能救）。
