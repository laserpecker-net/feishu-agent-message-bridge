package teaching

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/textnorm"
)

const dbSkipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的教材读写测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

var baseNow = time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC).UnixMilli()

func testPool(t *testing.T) *pgxpool.Pool {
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
	schemaName := fmt.Sprintf("ks_teaching_test_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, `CREATE SCHEMA `+schemaName); err != nil {
		admin.Close()
		t.Fatalf("建测试 schema 失败：%v", err)
	}
	admin.Close()

	pc, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatalf("解析 TEST_DSN 失败：%v", err)
	}
	pc.MaxConns = 8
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

func testActor(name string) auth.Actor {
	openID := "ou_test0000000000000000000000000001"
	return auth.Actor{OpenID: openID, Label: "owner-mac", Name: name, Origin: auth.OriginOf(openID, "owner-mac")}
}

func input(text string) CreateInput {
	return CreateInput{
		Scope:      "company",
		Kind:       "fact",
		Expose:     "say",
		Name:       "上新流程",
		Text:       text,
		Confidence: 1.0,
		Source:     map[string]any{"kind": "feishu_doc", "title": "新品上架 SOP", "url": "https://example.test/docx/1"},
		Actor:      testActor("张三"),
	}
}

func revOf(t *testing.T, pool *pgxpool.Pool) int {
	t.Helper()
	var rev int
	if err := pool.QueryRow(context.Background(), `SELECT CAST(value AS INTEGER) FROM ks_meta WHERE key='rev'`).Scan(&rev); err != nil {
		t.Fatalf("读 rev 失败：%v", err)
	}
	return rev
}

func countRows(t *testing.T, pool *pgxpool.Pool, sql string, args ...any) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(context.Background(), sql, args...).Scan(&n); err != nil {
		t.Fatalf("计数失败（%s）：%v", sql, err)
	}
	return n
}

func TestCreateNew(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	before := revOf(t, pool)
	out, err := store.Create(ctx, input("上架素材先走运营确认，再给设计出图。"))
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	if out.Deduped {
		t.Error("首次创建不应是 deduped")
	}
	if !strings.HasPrefix(out.ID, "k-") || len(out.ID) != 34 {
		t.Errorf("id = %q，期望 k-+32 hex", out.ID)
	}
	if out.OwnerOpenID != testActor("").OpenID || out.OwnerName != "张三" {
		t.Errorf("owner 快照不对：%+v", out)
	}
	if got := revOf(t, pool); got != before+1 {
		t.Errorf("rev = %d，期望 %d（创建 +1）", got, before+1)
	}

	var status, storedText, textHash, ownerName string
	if err := pool.QueryRow(ctx, `SELECT status, text, text_hash, owner_name FROM teaching WHERE id=$1`, out.ID).
		Scan(&status, &storedText, &textHash, &ownerName); err != nil {
		t.Fatalf("读回条目失败：%v", err)
	}
	if status != "active" || ownerName != "张三" {
		t.Errorf("落库字段不对：status=%s owner_name=%s", status, ownerName)
	}
	wantText := textnorm.Normalize("上架素材先走运营确认，再给设计出图。")
	if storedText != wantText {
		t.Errorf("正文未按 normalize 落库：%q，期望 %q", storedText, wantText)
	}
	wantHash := textnorm.TextHash(storedText)
	if textHash != wantHash {
		t.Errorf("text_hash = %s，期望 %s", textHash, wantHash)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_token WHERE teaching_id=$1`, out.ID); got == 0 {
		t.Error("倒排没写进去")
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_audit WHERE action='create' AND target_id=$1`, out.ID); got != 1 {
		t.Errorf("create 审计条数 = %d，期望 1", got)
	}
}

func TestCreateDedupedMergesSourceWithoutBumpRev(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	first, err := store.Create(ctx, input("同一段正文，第二次应去重。"))
	if err != nil {
		t.Fatalf("首次 Create 失败：%v", err)
	}
	revAfterFirst := revOf(t, pool)

	// 第二个来源（不同标题/URL），同一段正文
	second := input("同一段正文，第二次应去重。")
	second.Source = map[string]any{"kind": "feishu_doc", "title": "另一份 SOP", "url": "https://example.test/docx/2"}
	second.Actor = auth.Actor{OpenID: "ou_test0000000000000000000000000002", Label: "lisi-mac", Name: "李四",
		Origin: auth.OriginOf("ou_test0000000000000000000000000002", "lisi-mac")}

	out, err := store.Create(ctx, second)
	if err != nil {
		t.Fatalf("去重 Create 失败：%v", err)
	}
	if !out.Deduped {
		t.Fatal("第二段同文创建应返回 deduped")
	}
	if out.ID != first.ID {
		t.Errorf("去重应返回既有 id：%s vs %s", out.ID, first.ID)
	}
	if out.OwnerOpenID != first.OwnerOpenID || out.OwnerName != "张三" {
		t.Errorf("去重响应应保留最早 owner 的快照：%+v", out)
	}

	if got := revOf(t, pool); got != revAfterFirst {
		t.Errorf("去重不应 bump rev：%d → %d", revAfterFirst, got)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching WHERE status='active' AND text_hash=$1`,
		textnorm.TextHash("同一段正文，第二次应去重。")); got != 1 {
		t.Errorf("同文 active 条数 = %d，期望 1", got)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_audit WHERE action='dedupe'`); got != 1 {
		t.Errorf("dedupe 审计条数 = %d，期望 1", got)
	}

	var sourceJSON []byte
	if err := pool.QueryRow(ctx, `SELECT source_json FROM teaching WHERE id=$1`, first.ID).Scan(&sourceJSON); err != nil {
		t.Fatalf("读 source_json 失败：%v", err)
	}
	var source map[string]any
	if err := json.Unmarshal(sourceJSON, &source); err != nil {
		t.Fatalf("source_json 不是对象：%v", err)
	}
	if source["title"] != "新品上架 SOP" {
		t.Errorf("应保留最早的正文来源作为顶层 source：%+v", source)
	}
	sources, _ := source["sources"].([]any)
	if len(sources) != 1 {
		t.Fatalf("sources 合并条数 = %d，期望 1：%+v", len(sources), source)
	}
	if inner, _ := sources[0].(map[string]any); inner["title"] != "另一份 SOP" {
		t.Errorf("合并进来的来源不对：%+v", sources[0])
	}
}

// 来源合并上限 8 条（SPEC §5.4）。
func TestMergeSourceCap(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	first, err := store.Create(ctx, input("同一段正文，来源很多。"))
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	for i := 0; i < 12; i++ {
		in := input("同一段正文，来源很多。")
		in.Source = map[string]any{"kind": "feishu_doc", "title": fmt.Sprintf("来源%d", i)}
		if _, err := store.Create(ctx, in); err != nil {
			t.Fatalf("第 %d 次去重失败：%v", i, err)
		}
	}

	var sourceJSON []byte
	if err := pool.QueryRow(ctx, `SELECT source_json FROM teaching WHERE id=$1`, first.ID).Scan(&sourceJSON); err != nil {
		t.Fatalf("读 source_json 失败：%v", err)
	}
	var source map[string]any
	if err := json.Unmarshal(sourceJSON, &source); err != nil {
		t.Fatalf("source_json 解析失败：%v", err)
	}
	sources, _ := source["sources"].([]any)
	if len(sources) > MaxMergedSources {
		t.Errorf("sources 条数 = %d，超过上限 %d", len(sources), MaxMergedSources)
	}
}

// 存储前清洗：全角/空白/零宽都要在落库前处理（SPEC §5.4）。
func TestCreateNormalizesBeforeStore(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	raw := "ＡＢＣ　上架流程\u200b\r\n先确认再出图  "
	out, err := store.Create(ctx, CreateInput{
		Scope: "company", Kind: "fact", Expose: "know", Name: "  ＡＢＣ流程\u200b ",
		Text: raw, Confidence: 1.0, Actor: testActor("张三"),
	})
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}

	var storedText, storedName, storedHash string
	if err := pool.QueryRow(ctx, `SELECT text, name, text_hash FROM teaching WHERE id=$1`, out.ID).
		Scan(&storedText, &storedName, &storedHash); err != nil {
		t.Fatalf("读回失败：%v", err)
	}
	if storedText != "ABC 上架流程 先确认再出图" {
		t.Errorf("落库正文 = %q，期望 normalize 后的结果", storedText)
	}
	if storedName != "ABC流程" {
		t.Errorf("落库 name = %q，期望 normalize 后", storedName)
	}
	if storedHash != textnorm.TextHash(storedText) {
		t.Errorf("text_hash 必须由 normalize 后的正文算出")
	}

	// 归一化后相同的两段文本必须去重到同一条
	again, err := store.Create(ctx, CreateInput{
		Scope: "company", Kind: "fact", Expose: "know", Name: "ABC流程",
		Text: "ABC 上架流程 先确认再出图", Confidence: 1.0, Actor: testActor("张三"),
	})
	if err != nil {
		t.Fatalf("第二次 Create 失败：%v", err)
	}
	if !again.Deduped || again.ID != out.ID {
		t.Errorf("normalize 后同文应去重：%+v", again)
	}
}

func TestCreateValidation(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	cases := []struct {
		name   string
		mutate func(*CreateInput)
	}{
		{"空 scope", func(in *CreateInput) { in.Scope = " " }},
		{"未知 kind", func(in *CreateInput) { in.Kind = "unknown" }},
		{"未知 expose", func(in *CreateInput) { in.Expose = "shout" }},
		{"空正文", func(in *CreateInput) { in.Text = "   " }},
		{"正文超 500 字", func(in *CreateInput) { in.Text = strings.Repeat("字", 501) }},
		{"name 超 16 字", func(in *CreateInput) { in.Name = strings.Repeat("名", 17) }},
		{"name 为空", func(in *CreateInput) { in.Name = " " }},
		{"confidence <0", func(in *CreateInput) { in.Confidence = -0.1 }},
		{"confidence >1", func(in *CreateInput) { in.Confidence = 1.1 }},
		{"source.title 超 40 字", func(in *CreateInput) {
			in.Source = map[string]any{"kind": "feishu_doc", "title": strings.Repeat("题", 41)}
		}},
		{"source.url 非 http(s)", func(in *CreateInput) {
			in.Source = map[string]any{"kind": "feishu_doc", "url": "ftp://example.test/x"}
		}},
		{"source.url 超 512", func(in *CreateInput) {
			in.Source = map[string]any{"kind": "feishu_doc", "url": "https://example.test/" + strings.Repeat("x", 600)}
		}},
		{"source.title 非字符串", func(in *CreateInput) {
			in.Source = map[string]any{"kind": "feishu_doc", "title": 42}
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			in := input("合法的正文")
			c.mutate(&in)
			if _, err := store.Create(ctx, in); !errors.Is(err, ErrInvalid) {
				t.Fatalf("期望 ErrInvalid，实际：%v", err)
			}
		})
	}

	// 边界：恰好 500 字 / 16 字应当通过
	ok := input(strings.Repeat("字", 500))
	ok.Name = strings.Repeat("名", 16)
	if _, err := store.Create(ctx, ok); err != nil {
		t.Fatalf("边界值（500 字正文 / 16 字 name）应通过：%v", err)
	}
}

// 同文并发 100 轮：恰好 1 条 active、0 个错误、只 bump 一次 rev、只有 1 条 create 审计。
func TestCreateConcurrentSameText(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	const rounds = 100
	var wg sync.WaitGroup
	errs := make(chan error, rounds)
	ids := make(chan string, rounds)

	for i := 0; i < rounds; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			out, err := store.Create(ctx, input("并发创建同一段正文：只能有一条 active。"))
			if err != nil {
				errs <- err
				return
			}
			ids <- out.ID
		}()
	}
	wg.Wait()
	close(errs)
	close(ids)

	for err := range errs {
		t.Errorf("并发创建出错（必须 0 个错误）：%v", err)
	}
	unique := map[string]struct{}{}
	for id := range ids {
		unique[id] = struct{}{}
	}
	if len(unique) != 1 {
		t.Errorf("返回的 id 有 %d 个不同值，期望 1 个：%v", len(unique), unique)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching WHERE status='active'`); got != 1 {
		t.Errorf("active 条数 = %d，期望 1", got)
	}
	if got := revOf(t, pool); got != 1 {
		t.Errorf("rev = %d，期望 1（只有一次真正的创建）", got)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_audit WHERE action='create'`); got != 1 {
		t.Errorf("create 审计 = %d，期望 1", got)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_audit WHERE action='dedupe'`); got != rounds-1 {
		t.Errorf("dedupe 审计 = %d，期望 %d", got, rounds-1)
	}
}

func TestRevoke(t *testing.T) {
	pool := testPool(t)
	store := New(pool).WithNow(func() int64 { return baseNow })
	ctx := context.Background()

	created, err := store.Create(ctx, input("待撤回的正文。"))
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	revAfterCreate := revOf(t, pool)

	res, err := store.Revoke(ctx, created.ID, testActor("李四"))
	if err != nil {
		t.Fatalf("Revoke 失败：%v", err)
	}
	if res.ID != created.ID || res.RevokedAtMs != baseNow {
		t.Errorf("撤回结果不对：%+v", res)
	}
	if got := revOf(t, pool); got != revAfterCreate+1 {
		t.Errorf("rev = %d，期望 %d（撤回 +1）", got, revAfterCreate+1)
	}

	var status string
	var revokedAt, purgeAfter *int64
	if err := pool.QueryRow(ctx, `SELECT status, revoked_at_ms, purge_after_ms FROM teaching WHERE id=$1`, created.ID).
		Scan(&status, &revokedAt, &purgeAfter); err != nil {
		t.Fatalf("读回失败：%v", err)
	}
	if status != "revoked" {
		t.Errorf("status = %s，期望 revoked", status)
	}
	if revokedAt == nil || *revokedAt != baseNow {
		t.Errorf("revoked_at_ms = %v，期望 %d", revokedAt, baseNow)
	}
	if purgeAfter == nil || *purgeAfter != baseNow+PurgeAfterMs {
		t.Errorf("purge_after_ms = %v，期望 revoked+90 天", purgeAfter)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_token WHERE teaching_id=$1`, created.ID); got != 0 {
		t.Errorf("撤回后倒排还剩 %d 行，期望 0", got)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_audit WHERE action='revoke' AND target_id=$1`, created.ID); got != 1 {
		t.Errorf("revoke 审计 = %d，期望 1", got)
	}
}

// 连撤两次：同一个 revoked_at_ms、两次都成功、rev 只 +1、audit 只 1 条。
func TestRevokeIdempotent(t *testing.T) {
	pool := testPool(t)
	store := New(pool).WithNow(func() int64 { return baseNow })
	ctx := context.Background()

	created, err := store.Create(ctx, input("幂等撤回的正文。"))
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	first, err := store.Revoke(ctx, created.ID, testActor("张三"))
	if err != nil {
		t.Fatalf("第一次撤回失败：%v", err)
	}
	revAfterFirst := revOf(t, pool)

	second, err := store.Revoke(ctx, created.ID, testActor("李四"))
	if err != nil {
		t.Fatalf("第二次撤回（幂等）失败：%v", err)
	}
	if second.RevokedAtMs != first.RevokedAtMs {
		t.Errorf("重复撤回的时间戳不同：%d vs %d", second.RevokedAtMs, first.RevokedAtMs)
	}
	if got := revOf(t, pool); got != revAfterFirst {
		t.Errorf("重复撤回不应 bump rev：%d → %d", revAfterFirst, got)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_audit WHERE action='revoke' AND target_id=$1`, created.ID); got != 1 {
		t.Errorf("重复撤回应只留 1 条审计，实际 %d", got)
	}
}

func TestRevokeNotFound(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	if _, err := store.Revoke(context.Background(), "k-doesnotexist", testActor("张三")); !errors.Is(err, ErrNotFound) {
		t.Fatalf("不存在的 id 应返回 ErrNotFound，实际：%v", err)
	}
	if _, err := store.Revoke(context.Background(), " ", testActor("张三")); !errors.Is(err, ErrInvalid) {
		t.Fatalf("空 id 应返回 ErrInvalid，实际：%v", err)
	}
}

// 撤回后同文可以重新创建（旧的已退出部分唯一索引，SPEC §6.5）。
func TestRevokeThenCreateSameTextAgain(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	first, err := store.Create(ctx, input("撤回后可以重新发布的正文。"))
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	if _, err := store.Revoke(ctx, first.ID, testActor("张三")); err != nil {
		t.Fatalf("Revoke 失败：%v", err)
	}

	second, err := store.Create(ctx, input("撤回后可以重新发布的正文。"))
	if err != nil {
		t.Fatalf("撤回后重建失败：%v", err)
	}
	if second.Deduped {
		t.Error("撤回后同文重建不应是 deduped")
	}
	if second.ID == first.ID {
		t.Error("重建应产生新 id")
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching WHERE status='active'`); got != 1 {
		t.Errorf("active 条数 = %d，期望 1", got)
	}
}

func TestList(t *testing.T) {
	pool := testPool(t)
	clock := baseNow
	store := New(pool).WithNow(func() int64 { return clock })
	ctx := context.Background()

	ids := make([]string, 0, 3)
	for i := 0; i < 3; i++ {
		out, err := store.Create(ctx, input(fmt.Sprintf("列举用正文第%d条。", i)))
		if err != nil {
			t.Fatalf("Create 失败：%v", err)
		}
		ids = append(ids, out.ID)
		clock += 1000 // 保证 created_at_ms 不同
	}
	// 撤掉一条：列表只应剩"现在可用"的 2 条（撤回条目不再列出）
	if _, err := store.Revoke(ctx, ids[0], testActor("张三")); err != nil {
		t.Fatalf("Revoke 失败：%v", err)
	}

	items, err := store.List(ctx, ListOptions{Scope: "company"})
	if err != nil {
		t.Fatalf("List 失败：%v", err)
	}
	if len(items) != 2 {
		t.Fatalf("条数 = %d，期望 2（撤回条目不应出现在列表里）", len(items))
	}
	if items[0].ID != ids[2] || items[1].ID != ids[1] {
		t.Errorf("排序应为 created_at_ms DESC，且不含撤回条目：%v", []string{items[0].ID, items[1].ID})
	}
	for _, it := range items {
		if it.ID == ids[0] {
			t.Errorf("撤回条目 %s 泄漏到列表里", it.ID)
		}
		if it.Status != "active" {
			t.Errorf("列表里的 status 应为 active，实际 %q（%s）", it.Status, it.ID)
		}
	}
	if items[0].OwnerOpenID == "" || items[0].AtMs == 0 {
		t.Errorf("列举项缺字段：%+v", items[0])
	}
	if items[0].Source["title"] != "新品上架 SOP" {
		t.Errorf("source 未透出：%+v", items[0].Source)
	}

	// limit
	limited, err := store.List(ctx, ListOptions{Scope: "company", Limit: 1})
	if err != nil {
		t.Fatalf("List 失败：%v", err)
	}
	if len(limited) != 1 || limited[0].ID != ids[2] {
		t.Errorf("limit=1 时 = %+v，期望只有最新一条 %s", limited, ids[2])
	}

	// 游标翻页：用第一页最后一条的 id 继续
	page2, err := store.List(ctx, ListOptions{Scope: "company", Limit: 1, After: limited[0].ID})
	if err != nil {
		t.Fatalf("List 游标失败：%v", err)
	}
	if len(page2) != 1 || page2[0].ID != ids[1] {
		t.Errorf("第二页 = %+v，期望只剩 %s", page2, ids[1])
	}

	// scope 过滤：别的 scope 查不到
	other, err := store.List(ctx, ListOptions{Scope: "team:ops"})
	if err != nil {
		t.Fatalf("List 失败：%v", err)
	}
	if len(other) != 0 {
		t.Errorf("team:ops scope 应为空，实际 %d 条", len(other))
	}

	// 非法游标
	if _, err := store.List(ctx, ListOptions{After: "not-a-cursor"}); !errors.Is(err, ErrInvalid) {
		t.Errorf("非法游标应 ErrInvalid，实际：%v", err)
	}
}

// 列表条数必须等于"现在可用的条目数"（= /healthz.company_entries），撤回的要消失。
func TestListHidesRevokedAfterRevoke(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	first, err := store.Create(ctx, input("建 2 撤 1 的第一条。"))
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	second, err := store.Create(ctx, input("建 2 撤 1 的第二条。"))
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}

	before, err := store.List(ctx, ListOptions{Scope: "company"})
	if err != nil {
		t.Fatalf("List 失败：%v", err)
	}
	if len(before) != 2 {
		t.Fatalf("撤回前列表 = %d 条，期望 2", len(before))
	}

	if _, err := store.Revoke(ctx, first.ID, testActor("张三")); err != nil {
		t.Fatalf("Revoke 失败：%v", err)
	}
	if _, err := store.List(ctx, ListOptions{}); err != nil {
		t.Fatalf("List 失败：%v", err)
	}

	after, err := store.List(ctx, ListOptions{Scope: "company"})
	if err != nil {
		t.Fatalf("List 失败：%v", err)
	}
	if len(after) != 1 || after[0].ID != second.ID {
		t.Fatalf("撤回后列表 = %+v，期望只剩 %s", after, second.ID)
	}

	// 与 /healthz.company_entries 同口径：active 条数
	var active int
	if err := pool.QueryRow(ctx, `SELECT count(*) FROM teaching WHERE status='active'`).Scan(&active); err != nil {
		t.Fatalf("统计 active 失败：%v", err)
	}
	if active != len(after) {
		t.Errorf("active 条数 = %d，列表条数 = %d（必须一致，列表 = 现在可用的条目）", active, len(after))
	}
}

func TestNewTeachingIDUnique(t *testing.T) {
	seen := map[string]struct{}{}
	for i := 0; i < 1000; i++ {
		id := newTeachingID()
		if len(id) != 34 || !strings.HasPrefix(id, "k-") {
			t.Fatalf("id = %q，期望 k-+32 hex", id)
		}
		if _, dup := seen[id]; dup {
			t.Fatalf("id 重复：%s", id)
		}
		seen[id] = struct{}{}
	}
}
