package usage

import (
	"context"
	"errors"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/teaching"
)

const dbSkipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的 usage 测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

var fixNow = time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC).UnixMilli()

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
	schemaName := fmt.Sprintf("ks_usage_test_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, `CREATE SCHEMA `+schemaName); err != nil {
		admin.Close()
		t.Fatalf("建测试 schema 失败：%v", err)
	}
	admin.Close()

	pc, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatalf("解析 TEST_DSN 失败：%v", err)
	}
	pc.MaxConns = 4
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

func ownerActor() auth.Actor {
	return auth.Actor{OpenID: "ou_test0000000000000000000000000001", Label: "owner-mac", Name: "张三",
		Origin: auth.OriginOf("ou_test0000000000000000000000000001", "owner-mac")}
}

func peerActor() auth.Actor {
	return auth.Actor{OpenID: "ou_test0000000000000000000000000002", Label: "lisi-mac", Name: "李四",
		Origin: auth.OriginOf("ou_test0000000000000000000000000002", "lisi-mac")}
}

// makeTeaching 用真实的 teaching.Store 建条目（保证 id 与状态和生产一致）。
func makeTeaching(t *testing.T, pool *pgxpool.Pool, text string) string {
	t.Helper()
	store := teaching.New(pool)
	out, err := store.Create(context.Background(), teaching.CreateInput{
		Scope: "company", Kind: "fact", Expose: "know", Name: "条目", Text: text, Confidence: 1.0,
		Actor: ownerActor(),
	})
	if err != nil {
		t.Fatalf("造教材失败：%v", err)
	}
	return out.ID
}

func revOf(t *testing.T, pool *pgxpool.Pool) int {
	t.Helper()
	var rev int
	if err := pool.QueryRow(context.Background(), `SELECT CAST(value AS INTEGER) FROM ks_meta WHERE key='rev'`).Scan(&rev); err != nil {
		t.Fatalf("读 rev 失败：%v", err)
	}
	return rev
}

func rejectedTotal(t *testing.T, pool *pgxpool.Pool) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(context.Background(), `SELECT CAST(value AS INTEGER) FROM ks_meta WHERE key='usage_rejected_total'`).Scan(&n); err != nil {
		t.Fatalf("读 usage_rejected_total 失败：%v", err)
	}
	return n
}

func countUsage(t *testing.T, pool *pgxpool.Pool, origin, eventRef string) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(context.Background(),
		`SELECT count(*) FROM teaching_usage WHERE origin=$1 AND event_ref=$2`, origin, eventRef).Scan(&n); err != nil {
		t.Fatalf("统计 usage 失败：%v", err)
	}
	return n
}

func TestReplaceBasic(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "第一条教材。")
	idB := makeTeaching(t, pool, "第二条教材。")
	store := New(pool).WithNow(func() int64 { return fixNow })
	revBefore := revOf(t, pool)

	res, err := store.Replace(context.Background(), ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idA, idB}}},
		Actor:  ownerActor(),
	})
	if err != nil {
		t.Fatalf("Replace 失败：%v", err)
	}
	if res.Applied != 2 || res.Rejected != 0 {
		t.Errorf("applied/rejected = %d/%d，期望 2/0", res.Applied, res.Rejected)
	}
	if got := countUsage(t, pool, ownerActor().Origin, "ev-1"); got != 2 {
		t.Errorf("usage 行数 = %d，期望 2", got)
	}
	if got := revOf(t, pool); got != revBefore {
		t.Errorf("usage 不应 bump rev：%d → %d", revBefore, got)
	}

	var usedAt int64
	if err := pool.QueryRow(context.Background(),
		`SELECT used_at_ms FROM teaching_usage WHERE origin=$1 AND event_ref=$2 AND teaching_id=$3`,
		ownerActor().Origin, "ev-1", idA).Scan(&usedAt); err != nil {
		t.Fatalf("读 used_at_ms 失败：%v", err)
	}
	if usedAt != fixNow {
		t.Errorf("used_at_ms = %d，期望 %d（服务端取时）", usedAt, fixNow)
	}
}

// 重放同集合：结果一致（幂等），不会变成 4 行。
func TestReplaceIdempotent(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "重放用教材 A。")
	idB := makeTeaching(t, pool, "重放用教材 B。")
	store := New(pool)
	ctx := context.Background()
	in := ReplaceInput{Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idA, idB}}}, Actor: ownerActor()}

	first, err := store.Replace(ctx, in)
	if err != nil {
		t.Fatalf("第一次 Replace 失败：%v", err)
	}
	second, err := store.Replace(ctx, in)
	if err != nil {
		t.Fatalf("重放 Replace 失败：%v", err)
	}
	if first != second {
		t.Errorf("重放结果不一致：%+v vs %+v", first, second)
	}
	if got := countUsage(t, pool, ownerActor().Origin, "ev-1"); got != 2 {
		t.Errorf("重放后行数 = %d，期望 2（整体替换）", got)
	}
}

// 后到覆盖先到（LWW）：集合换成另一批，旧行消失。
func TestReplaceLastWriteWins(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "LWW 教材 A。")
	idB := makeTeaching(t, pool, "LWW 教材 B。")
	store := New(pool)
	ctx := context.Background()

	if _, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idA}}}, Actor: ownerActor(),
	}); err != nil {
		t.Fatalf("Replace 失败：%v", err)
	}
	if _, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idB}}}, Actor: ownerActor(),
	}); err != nil {
		t.Fatalf("Replace 失败：%v", err)
	}

	var ids []string
	rows, err := pool.Query(ctx, `SELECT teaching_id FROM teaching_usage WHERE origin=$1 AND event_ref=$2 ORDER BY teaching_id`,
		ownerActor().Origin, "ev-1")
	if err != nil {
		t.Fatalf("读 usage 失败：%v", err)
	}
	defer rows.Close()
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			t.Fatalf("扫描失败：%v", err)
		}
		ids = append(ids, id)
	}
	if len(ids) != 1 || ids[0] != idB {
		t.Errorf("LWW 后应为 [%s]，实际 %v", idB, ids)
	}
}

// teaching_ids=[] 等价清空（applied 可以为 0）。
func TestReplaceEmptyClears(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "清空用教材。")
	store := New(pool)
	ctx := context.Background()

	if _, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idA}}}, Actor: ownerActor(),
	}); err != nil {
		t.Fatalf("Replace 失败：%v", err)
	}
	res, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{}}}, Actor: ownerActor(),
	})
	if err != nil {
		t.Fatalf("清空 Replace 失败：%v", err)
	}
	if res.Applied != 0 || res.Rejected != 0 {
		t.Errorf("清空时 applied/rejected = %d/%d，期望 0/0", res.Applied, res.Rejected)
	}
	if got := countUsage(t, pool, ownerActor().Origin, "ev-1"); got != 0 {
		t.Errorf("清空后行数 = %d，期望 0", got)
	}
}

// 同一批里重复 id：不 500，也只算一次。
func TestReplaceDuplicateIDs(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "重复 id 教材 A。")
	idB := makeTeaching(t, pool, "重复 id 教材 B。")
	store := New(pool)

	res, err := store.Replace(context.Background(), ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idA, idA, idB, idB, ""}}},
		Actor:  ownerActor(),
	})
	if err != nil {
		t.Fatalf("重复 id 不应报错：%v", err)
	}
	if res.Applied != 2 || res.Rejected != 0 {
		t.Errorf("applied/rejected = %d/%d，期望 2/0（空串与重复都先去重）", res.Applied, res.Rejected)
	}
	if got := countUsage(t, pool, ownerActor().Origin, "ev-1"); got != 2 {
		t.Errorf("行数 = %d，期望 2", got)
	}
}

// 不可见 / 不存在 / 已撤回的 id：静默丢弃 + 计入 rejected（不能用来伪造复用）。
func TestReplaceRejectsInvisibleIDs(t *testing.T) {
	pool := testPool(t)
	idLive := makeTeaching(t, pool, "在架教材。")
	idRevoked := makeTeaching(t, pool, "将被撤回的教材。")
	if _, err := teaching.New(pool).Revoke(context.Background(), idRevoked, ownerActor()); err != nil {
		t.Fatalf("撤回失败：%v", err)
	}
	store := New(pool)
	beforeTotal := rejectedTotal(t, pool)

	res, err := store.Replace(context.Background(), ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idLive, idRevoked, "k-doesnotexist"}}},
		Actor:  ownerActor(),
	})
	if err != nil {
		t.Fatalf("Replace 失败：%v", err)
	}
	if res.Applied != 1 || res.Rejected != 2 {
		t.Errorf("applied/rejected = %d/%d，期望 1/2", res.Applied, res.Rejected)
	}
	if got := countUsage(t, pool, ownerActor().Origin, "ev-1"); got != 1 {
		t.Errorf("usage 行数 = %d，期望 1（只存可见条目）", got)
	}
	if got := rejectedTotal(t, pool); got != beforeTotal+2 {
		t.Errorf("usage_rejected_total = %d，期望 %d", got, beforeTotal+2)
	}

	// 再发一次同样的集合：rejected 继续累加（服务端自己算）
	if _, err := store.Replace(context.Background(), ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idLive, idRevoked}}},
		Actor:  ownerActor(),
	}); err != nil {
		t.Fatalf("Replace 失败：%v", err)
	}
	if got := rejectedTotal(t, pool); got != beforeTotal+3 {
		t.Errorf("第二次 rejected 累加后 = %d，期望 %d", got, beforeTotal+3)
	}
}

// 可见性钩子（v2 由 policy 接管）：不可见 id 进 rejected。
func TestReplaceVisibilityHook(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "可见性 A。")
	idB := makeTeaching(t, pool, "可见性 B。")
	store := New(pool)

	res, err := store.Replace(context.Background(), ReplaceInput{
		Events:  []Event{{EventRef: "ev-1", TeachingIDs: []string{idA, idB}}},
		Actor:   ownerActor(),
		Visible: func(id string) bool { return id == idA },
	})
	if err != nil {
		t.Fatalf("Replace 失败：%v", err)
	}
	if res.Applied != 1 || res.Rejected != 1 {
		t.Errorf("applied/rejected = %d/%d，期望 1/1", res.Applied, res.Rejected)
	}
}

// 同一事件不同机器（origin 不同）：各存各的，互不覆盖（复利按 origin 区分机器）。
func TestReplacePerOrigin(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "跨机器教材。")
	store := New(pool)
	ctx := context.Background()

	if _, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idA}}}, Actor: ownerActor(),
	}); err != nil {
		t.Fatalf("owner Replace 失败：%v", err)
	}
	if _, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: "ev-1", TeachingIDs: []string{idA}}}, Actor: peerActor(),
	}); err != nil {
		t.Fatalf("peer Replace 失败：%v", err)
	}
	if got := countUsage(t, pool, ownerActor().Origin, "ev-1"); got != 1 {
		t.Errorf("owner 的 usage 行数 = %d，期望 1", got)
	}
	if got := countUsage(t, pool, peerActor().Origin, "ev-1"); got != 1 {
		t.Errorf("peer 的 usage 行数 = %d，期望 1（不能被对方覆盖）", got)
	}
}

func TestReplaceValidation(t *testing.T) {
	pool := testPool(t)
	store := New(pool)
	ctx := context.Background()

	if _, err := store.Replace(ctx, ReplaceInput{
		Phase: "answered", Events: []Event{{EventRef: "ev-1"}}, Actor: ownerActor(),
	}); !errors.Is(err, ErrInvalid) {
		t.Errorf("未知 phase 应 ErrInvalid，实际：%v", err)
	}
	if _, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: ""}}, Actor: ownerActor(),
	}); !errors.Is(err, ErrInvalid) {
		t.Errorf("空 event_ref 应 ErrInvalid，实际：%v", err)
	}
	if _, err := store.Replace(ctx, ReplaceInput{
		Events: []Event{{EventRef: string(make([]byte, 65))}}, Actor: ownerActor(),
	}); !errors.Is(err, ErrInvalid) {
		t.Errorf("超长 event_ref 应 ErrInvalid，实际：%v", err)
	}
}

func TestReplaceNilPool(t *testing.T) {
	if _, err := New(nil).Replace(context.Background(), ReplaceInput{}); err == nil {
		t.Fatal("nil 连接池应返回明确错误")
	}
}

// 只发 usage 时 rev 完全不变（SPEC §10 的 rev 语义判据）。
func TestUsageNeverBumpsRev(t *testing.T) {
	pool := testPool(t)
	idA := makeTeaching(t, pool, "rev 不变判据 A。")
	idB := makeTeaching(t, pool, "rev 不变判据 B。")
	revBefore := revOf(t, pool)

	store := New(pool)
	ctx := context.Background()
	for i := 0; i < 5; i++ {
		if _, err := store.Replace(ctx, ReplaceInput{
			Events: []Event{{EventRef: fmt.Sprintf("ev-%d", i), TeachingIDs: []string{idA, idB}}},
			Actor:  ownerActor(),
		}); err != nil {
			t.Fatalf("Replace 失败：%v", err)
		}
	}
	if got := revOf(t, pool); got != revBefore {
		t.Errorf("连续 5 次 usage 后 rev = %d，期望不变（%d）", got, revBefore)
	}
}
