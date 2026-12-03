package httpapi

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/config"
	"feishu.local/knowledge/internal/schema"
)

const (
	ownerOpenID = "ou_test0000000000000000000000000001"
	peerOpenID  = "ou_test0000000000000000000000000002"
)

const dbSkipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的 healthz 字段测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

// fakeClock 让"uptime / 限流"完全可控，不依赖真实时间。
type fakeClock struct {
	mu sync.Mutex
	t  time.Time
}

func newFakeClock() *fakeClock {
	return &fakeClock{t: time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC)}
}

func (c *fakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *fakeClock) Advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

func testLogger() (*slog.Logger, *bytes.Buffer) {
	var buf bytes.Buffer
	return slog.New(slog.NewJSONHandler(&buf, nil)), &buf
}

func testWhitelist(t *testing.T) *config.Whitelist {
	t.Helper()
	w, err := config.ParseWhitelist(strings.NewReader(`
ou_test0000000000000000000000000001  owner-mac   主人
ou_test0000000000000000000000000002  lisi-mac  李四
`), nil)
	if err != nil {
		t.Fatalf("解析白名单失败：%v", err)
	}
	return w
}

func baseDeps(t *testing.T) Deps {
	t.Helper()
	logger, _ := testLogger()
	return Deps{
		Version:      "1.0.0",
		CodeHash:     "a1b2c3d4",
		NormImplHash: "9f8e7d6c",
		HashAlgo:     schema.HashAlgo,
		Scopes:       []string{"company"},
		Auth:         auth.New(testWhitelist(t), logger),
		Logger:       logger,
		Now:          newFakeClock().Now,
	}
}

func doRequest(t *testing.T, h http.Handler, method, path string, body []byte, headers map[string]string) *httptest.ResponseRecorder {
	t.Helper()
	var reader *bytes.Reader
	if body != nil {
		reader = bytes.NewReader(body)
	} else {
		reader = bytes.NewReader(nil)
	}
	req := httptest.NewRequest(method, path, reader)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func decodeJSONMap(t *testing.T, rec *httptest.ResponseRecorder) map[string]any {
	t.Helper()
	var out map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("响应不是 JSON 对象：%v（body=%s）", err, rec.Body.String())
	}
	return out
}

// migratedPool 在 TEST_DSN 库里建一个独立 schema 并跑 schema.Migrate，返回 pool；
// 没配 TEST_DSN 时 skip（理由写清怎么起库）。
func migratedPool(t *testing.T) *pgxpool.Pool {
	t.Helper()
	dsn := os.Getenv("TEST_DSN")
	if dsn == "" {
		t.Skip(dbSkipReason)
	}
	ctx := context.Background()

	admin, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Skipf("TEST_DSN 指向的 PG 不可用（%v）：跳过", err)
	}
	schemaName := fmt.Sprintf("ks_httpapi_test_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, `CREATE SCHEMA `+schemaName); err != nil {
		admin.Close()
		t.Fatalf("建测试 schema 失败：%v", err)
	}
	admin.Close()

	pc, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatalf("解析 TEST_DSN 失败：%v", err)
	}
	pc.MaxConns = 2
	pc.ConnConfig.RuntimeParams["search_path"] = schemaName
	pool, err := pgxpool.NewWithConfig(ctx, pc)
	if err != nil {
		t.Fatalf("建测试连接池失败：%v", err)
	}
	t.Cleanup(func() {
		pool.Close()
		cleanup, err := pgxpool.New(context.Background(), dsn)
		if err != nil {
			return
		}
		defer cleanup.Close()
		_, _ = cleanup.Exec(context.Background(), `DROP SCHEMA IF EXISTS `+schemaName+` CASCADE`)
	})

	if err := schema.Migrate(ctx, pool, ""); err != nil {
		t.Fatalf("迁移测试库失败：%v", err)
	}
	return pool
}

func TestHealthzFieldsComplete(t *testing.T) {
	pool := migratedPool(t)
	ctx := context.Background()

	// 造数据：2 条 active company 条目 + rev=7 + usage_rejected_total=3
	if _, err := pool.Exec(ctx, `UPDATE ks_meta SET value = '7' WHERE key = 'rev'`); err != nil {
		t.Fatalf("改 rev 失败：%v", err)
	}
	if _, err := pool.Exec(ctx, `UPDATE ks_meta SET value = '3' WHERE key = 'usage_rejected_total'`); err != nil {
		t.Fatalf("改 usage_rejected_total 失败：%v", err)
	}
	for i, hash := range []string{"h1", "h2"} {
		if _, err := pool.Exec(ctx, `
			INSERT INTO teaching(id, scope, owner_open_id, kind, expose, name, text, text_hash, created_at_ms, updated_at_ms)
			VALUES ($1, 'company', $2, 'fact', 'say', $3, $4, $5, 1, 1)`,
			fmt.Sprintf("k-%d", i), ownerOpenID, fmt.Sprintf("条目%d", i), "正文", hash); err != nil {
			t.Fatalf("插条目失败：%v", err)
		}
	}

	deps := baseDeps(t)
	deps.DB = pool
	h := New(deps)

	rec := doRequest(t, h, http.MethodGet, "/healthz", nil, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("healthz 状态 = %d，期望 200：%s", rec.Code, rec.Body.String())
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/json") {
		t.Errorf("Content-Type = %q，期望 application/json", ct)
	}

	body := decodeJSONMap(t, rec)
	// KS-SPEC.md §5.1：字段一个都不能少（you_allowed 只在带 identity 头时出现）
	for _, key := range []string{
		"ok", "version", "api", "code_hash", "norm_impl_hash", "rev", "hash_algo",
		"schema", "company_entries", "allowed_open_ids", "db_ok", "uptime_s", "usage_rejected_total",
	} {
		if _, ok := body[key]; !ok {
			t.Errorf("healthz 响应缺少字段 %q：%v", key, body)
		}
	}
	if _, ok := body["you_allowed"]; ok {
		t.Error("不带 X-KS-Open-Id 时不应出现 you_allowed（KS-SPEC.md §5.1）")
	}

	want := map[string]any{
		"ok":                   true,
		"version":              "1.0.0",
		"api":                  "1",
		"code_hash":            "a1b2c3d4",
		"norm_impl_hash":       "9f8e7d6c",
		"rev":                  float64(7),
		"hash_algo":            schema.HashAlgo,
		"schema":               float64(1),
		"company_entries":      float64(2),
		"allowed_open_ids":     float64(2),
		"db_ok":                true,
		"usage_rejected_total": float64(3),
	}
	for key, expected := range want {
		if got := body[key]; got != expected {
			t.Errorf("%s = %v，期望 %v", key, got, expected)
		}
	}
	if got := body["uptime_s"]; got.(float64) < 0 {
		t.Errorf("uptime_s = %v，不应为负", got)
	}
}

// SIGHUP 热载后 /healthz 的 allowed_open_ids 与 you_allowed 必须立刻反映新名单。
func TestHealthzReflectsWhitelistReload(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "allowed-open-ids")
	if err := os.WriteFile(path, []byte(ownerOpenID+"  owner-mac  张三\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	logger, _ := testLogger()
	wl, err := config.LoadWhitelist(path, logger)
	if err != nil {
		t.Fatalf("加载白名单失败：%v", err)
	}
	authn := auth.New(wl, logger)
	deps := baseDeps(t)
	deps.Auth = authn
	deps.Logger = logger
	h := New(deps)

	body := decodeJSONMap(t, doRequest(t, h, http.MethodGet, "/healthz", nil, nil))
	if body["allowed_open_ids"] != float64(1) {
		t.Fatalf("reload 前 allowed_open_ids = %v，期望 1", body["allowed_open_ids"])
	}

	if err := os.WriteFile(path, []byte(ownerOpenID+"  owner-mac  张三\n"+peerOpenID+"  lisi-mac  李四\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := authn.Reload(path, logger); err != nil {
		t.Fatalf("Reload 失败：%v", err)
	}

	body = decodeJSONMap(t, doRequest(t, h, http.MethodGet, "/healthz", nil, nil))
	if body["allowed_open_ids"] != float64(2) {
		t.Errorf("reload 后 allowed_open_ids = %v，期望 2", body["allowed_open_ids"])
	}
	rec := doRequest(t, h, http.MethodGet, "/healthz", nil, map[string]string{auth.HeaderOpenID: peerOpenID})
	if got := decodeJSONMap(t, rec)["you_allowed"]; got != true {
		t.Errorf("reload 后新机器的 you_allowed = %v，期望 true", got)
	}
}

func TestHealthzUptime(t *testing.T) {
	clock := newFakeClock()
	deps := baseDeps(t)
	deps.Now = clock.Now
	h := New(deps)

	clock.Advance(65 * time.Second)
	body := decodeJSONMap(t, doRequest(t, h, http.MethodGet, "/healthz", nil, nil))
	if got := body["uptime_s"]; got != float64(65) {
		t.Errorf("uptime_s = %v，期望 65", got)
	}
}

func TestHealthzYouAllowed(t *testing.T) {
	h := New(baseDeps(t))

	// 名单内：you_allowed=true，且只回答自己（不多给名单细节）
	rec := doRequest(t, h, http.MethodGet, "/healthz", nil, map[string]string{
		auth.HeaderOpenID: ownerOpenID,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d", rec.Code)
	}
	body := decodeJSONMap(t, rec)
	you, ok := body["you_allowed"]
	if !ok {
		t.Fatal("带 X-KS-Open-Id 时应出现 you_allowed")
	}
	if you != true {
		t.Errorf("名单内成员 you_allowed = %v，期望 true", you)
	}

	// 名单外：you_allowed=false，不是 403（healthz 匿名）
	rec = doRequest(t, h, http.MethodGet, "/healthz", nil, map[string]string{
		auth.HeaderOpenID: "ou_test0000000000000000000000000003",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("名单外成员访问 healthz 也应 200，实际 %d", rec.Code)
	}
	if got := decodeJSONMap(t, rec)["you_allowed"]; got != false {
		t.Errorf("名单外成员 you_allowed = %v，期望 false", got)
	}

	// 头值格式不对：仍然 200 + false（healthz 不做 401）
	rec = doRequest(t, h, http.MethodGet, "/healthz", nil, map[string]string{
		auth.HeaderOpenID: "not-an-open-id",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("坏 open_id 访问 healthz 也应 200，实际 %d", rec.Code)
	}
	if got := decodeJSONMap(t, rec)["you_allowed"]; got != false {
		t.Errorf("坏 open_id 的 you_allowed = %v，期望 false", got)
	}
}

// PG 挂掉：db_ok=false，但 HTTP 仍然 200（客户端据 db_ok 降级，而不是以为 KS 进程死了）。
func TestHealthzDBDownStill200(t *testing.T) {
	ctx := context.Background()
	// 惰性连接池：指向一个没人监听的端口，第一次用才失败
	badPool, err := pgxpool.New(ctx, "postgres://postgres:dev@127.0.0.1:1/postgres?sslmode=disable&connect_timeout=1")
	if err != nil {
		t.Fatalf("建坏连接池失败：%v", err)
	}
	defer badPool.Close()

	deps := baseDeps(t)
	deps.DB = badPool
	h := New(deps)

	rec := doRequest(t, h, http.MethodGet, "/healthz", nil, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("PG 停时 healthz 也应 200，实际 %d：%s", rec.Code, rec.Body.String())
	}
	body := decodeJSONMap(t, rec)
	if body["db_ok"] != false {
		t.Errorf("PG 停时 db_ok = %v，期望 false", body["db_ok"])
	}
	if body["ok"] != true {
		t.Errorf("ok = %v，期望 true（进程活着）", body["ok"])
	}
	// DB 不可用时数字字段保持 0，不编数据
	if body["rev"] != float64(0) || body["company_entries"] != float64(0) {
		t.Errorf("DB 不可用时 rev/company_entries 应为 0：rev=%v entries=%v", body["rev"], body["company_entries"])
	}
}

// 库里没有 schema（没跑 migrate）：db_ok=false（连接通但库不可用），仍然 200。
func TestHealthzMissingSchemaStill200(t *testing.T) {
	dsn := os.Getenv("TEST_DSN")
	if dsn == "" {
		t.Skip(dbSkipReason)
	}
	ctx := context.Background()
	admin, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Skipf("TEST_DSN 指向的 PG 不可用（%v）：跳过", err)
	}
	defer admin.Close()

	schemaName := fmt.Sprintf("ks_httpapi_empty_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, `CREATE SCHEMA `+schemaName); err != nil {
		t.Fatalf("建测试 schema 失败：%v", err)
	}
	defer func() { _, _ = admin.Exec(context.Background(), `DROP SCHEMA IF EXISTS `+schemaName+` CASCADE`) }()

	pc, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatalf("解析 TEST_DSN 失败：%v", err)
	}
	pc.ConnConfig.RuntimeParams["search_path"] = schemaName
	pool, err := pgxpool.NewWithConfig(ctx, pc)
	if err != nil {
		t.Fatalf("建连接池失败：%v", err)
	}
	defer pool.Close()

	deps := baseDeps(t)
	deps.DB = pool
	rec := doRequest(t, New(deps), http.MethodGet, "/healthz", nil, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d", rec.Code)
	}
	if got := decodeJSONMap(t, rec)["db_ok"]; got != false {
		t.Errorf("缺 schema 时 db_ok = %v，期望 false", got)
	}
}

// 限流：同一 open_id 默认 burst=40，第 41 次 → 429 rate_limited；换个 open_id 不受影响。
func TestRateLimited(t *testing.T) {
	clock := newFakeClock() // 冻结时钟：不会补令牌，判定完全确定
	deps := baseDeps(t)
	deps.Now = clock.Now
	h := New(deps)

	headers := map[string]string{auth.HeaderOpenID: ownerOpenID}
	for i := 0; i < 40; i++ {
		if rec := doRequest(t, h, http.MethodGet, "/healthz", nil, headers); rec.Code != http.StatusOK {
			t.Fatalf("第 %d 次请求 = %d，期望 200（burst=40）", i+1, rec.Code)
		}
	}
	rec := doRequest(t, h, http.MethodGet, "/healthz", nil, headers)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("第 41 次请求 = %d，期望 429", rec.Code)
	}
	body := decodeJSONMap(t, rec)
	errInfo, ok := body["error"].(map[string]any)
	if !ok || errInfo["code"] != "rate_limited" {
		t.Errorf("429 响应错误码 = %v，期望 rate_limited", body["error"])
	}

	// 另一个 open_id 有自己的桶，不受影响
	if rec := doRequest(t, h, http.MethodGet, "/healthz", nil, map[string]string{
		auth.HeaderOpenID: peerOpenID,
	}); rec.Code != http.StatusOK {
		t.Errorf("另一个 open_id 不应被连带限流：%d", rec.Code)
	}

	// 每秒补 20 个令牌：推进 100ms → 补 2 个
	clock.Advance(100 * time.Millisecond)
	for i := 0; i < 2; i++ {
		if rec := doRequest(t, h, http.MethodGet, "/healthz", nil, headers); rec.Code != http.StatusOK {
			t.Fatalf("补充令牌后第 %d 次请求 = %d，期望 200", i+1, rec.Code)
		}
	}
	if rec := doRequest(t, h, http.MethodGet, "/healthz", nil, headers); rec.Code != http.StatusTooManyRequests {
		t.Errorf("令牌用完后应再次 429，实际 %d", rec.Code)
	}
}

func TestHealthzAnonymousNotRateLimited(t *testing.T) {
	clock := newFakeClock()
	deps := baseDeps(t)
	deps.Now = clock.Now
	h := New(deps)

	for i := 0; i < 200; i++ {
		if rec := doRequest(t, h, http.MethodGet, "/healthz", nil, nil); rec.Code != http.StatusOK {
			t.Fatalf("匿名探针第 %d 次 = %d：healthz 不能因为限流让运维误判服务挂了", i+1, rec.Code)
		}
	}
}

func TestHealthzReqIDHeader(t *testing.T) {
	h := New(baseDeps(t))

	seen := map[string]bool{}
	for i := 0; i < 3; i++ {
		rec := doRequest(t, h, http.MethodGet, "/healthz", nil, nil)
		id := rec.Header().Get("X-KS-Req-Id")
		if id == "" {
			t.Fatal("响应头缺少 X-KS-Req-Id（两端日志靠它对齐）")
		}
		if len(id) != 16 {
			t.Errorf("X-KS-Req-Id = %q，期望 16 位十六进制", id)
		}
		if seen[id] {
			t.Errorf("X-KS-Req-Id 重复：%q", id)
		}
		seen[id] = true
	}
}

func TestNotFoundJSON(t *testing.T) {
	rec := doRequest(t, New(baseDeps(t)), http.MethodGet, "/v1/nope", nil, nil)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("状态 = %d，期望 404", rec.Code)
	}
	body := decodeJSONMap(t, rec)
	if body["ok"] != false {
		t.Errorf("ok = %v，期望 false", body["ok"])
	}
	errInfo, _ := body["error"].(map[string]any)
	if errInfo["code"] != "not_found" {
		t.Errorf("code = %v，期望 not_found", errInfo["code"])
	}
}
