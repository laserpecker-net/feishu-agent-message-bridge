package metrics

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/teaching"
)

const dbSkipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的 report 测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

var fixNow = time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC).UnixMilli()
var day = int64(86400000)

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
	schemaName := fmt.Sprintf("ks_metrics_test_%d", time.Now().UnixNano())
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

const (
	ownerOpenID = "ou_test0000000000000000000000000001"
	peerOpenID  = "ou_test0000000000000000000000000002"
)

func ownerActor() auth.Actor {
	return auth.Actor{OpenID: ownerOpenID, Label: "owner-mac", Name: "张三", Origin: auth.OriginOf(ownerOpenID, "owner-mac")}
}

func peerActor() auth.Actor {
	return auth.Actor{OpenID: peerOpenID, Label: "lisi-mac", Name: "李四", Origin: auth.OriginOf(peerOpenID, "lisi-mac")}
}

// makeTeaching 建条目并可指定 created_at（走真实 teaching.Store，再改时间戳保证可控）。
func makeTeaching(t *testing.T, pool *pgxpool.Pool, text string, createdAtMs int64) string {
	t.Helper()
	store := teaching.New(pool).WithNow(func() int64 { return createdAtMs })
	out, err := store.Create(context.Background(), teaching.CreateInput{
		Scope: "company", Kind: "fact", Expose: "know", Name: "条目", Text: text,
		Confidence: 1.0, Actor: ownerActor(),
	})
	if err != nil {
		t.Fatalf("造教材失败：%v", err)
	}
	// Create 用 WithNow 写 created_at_ms，但 id/审计也用同一时钟；这里再兜一次底
	if _, err := pool.Exec(context.Background(), `UPDATE teaching SET created_at_ms=$1 WHERE id=$2`, createdAtMs, out.ID); err != nil {
		t.Fatalf("改 created_at_ms 失败：%v", err)
	}
	return out.ID
}

func insertUsage(t *testing.T, pool *pgxpool.Pool, actor auth.Actor, eventRef, teachingID string, usedAtMs int64) {
	t.Helper()
	if _, err := pool.Exec(context.Background(), `
		INSERT INTO teaching_usage(origin, event_ref, teaching_id, phase, actor_open_id, used_at_ms)
		VALUES ($1,$2,$3,'injected',$4,$5) ON CONFLICT DO NOTHING`,
		actor.Origin, eventRef, teachingID, actor.OpenID, usedAtMs); err != nil {
		t.Fatalf("插 usage 失败：%v", err)
	}
}

func TestReportNumbersAndSignals(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()

	// 三条 active + 一条 revoked
	oldReused := makeTeaching(t, pool, "40 天前分享且被他人复用。", fixNow-40*day)
	makeTeaching(t, pool, "40 天前分享但没人用过（孤岛）。", fixNow-40*day)
	newEntry := makeTeaching(t, pool, "5 天前分享（待观察）。", fixNow-5*day)
	revoked := makeTeaching(t, pool, "40 天前分享后撤回。", fixNow-40*day)
	if _, err := teaching.New(pool).Revoke(ctx, revoked, ownerActor()); err != nil {
		t.Fatalf("撤回失败：%v", err)
	}

	// 复用：他人（peer）在两个不同 UTC 天各注入一次老条目 = 2 轮；新条目 1 轮
	insertUsage(t, pool, peerActor(), "ev-1", oldReused, fixNow-10*day)         // day A
	insertUsage(t, pool, peerActor(), "ev-2", oldReused, fixNow-10*day+3600000) // 同一天：只算 1 轮
	insertUsage(t, pool, peerActor(), "ev-3", oldReused, fixNow-9*day)          // day B：第 2 轮
	insertUsage(t, pool, peerActor(), "ev-4", newEntry, fixNow-1*day)           // 1 轮
	// 自己用自己：不算复用、不算轮次
	insertUsage(t, pool, ownerActor(), "ev-5", oldReused, fixNow-1*day)
	// 窗口外的历史复用：进 reuse_all，不进 30 天轮次
	insertUsage(t, pool, peerActor(), "ev-old", oldReused, fixNow-100*day)

	// rejected 计数
	if _, err := pool.Exec(ctx, `UPDATE ks_meta SET value='5' WHERE key='usage_rejected_total'`); err != nil {
		t.Fatalf("改 rejected 失败：%v", err)
	}

	store := New(pool).WithNow(func() int64 { return fixNow })
	rep, err := store.Report(ctx, 30)
	if err != nil {
		t.Fatalf("Report 失败：%v", err)
	}

	if rep.Days != 30 || rep.TZ != "UTC" || rep.GeneratedAtMs != fixNow {
		t.Errorf("报告头不对：days=%d tz=%q generated=%d", rep.Days, rep.TZ, rep.GeneratedAtMs)
	}
	wantNumbers := Numbers{
		Stock:          3, // 4 条里撤回 1 条
		Added30d:       1, // 只有 newEntry 在 30 天内
		ReuseAll:       2, // oldReused + newEntry 被人用过（含窗口外历史）
		ReuseRounds30d: 3, // oldReused 两天 2 轮 + newEntry 1 轮（同人同天同条只算 1）
		Islands:        1, // 40 天前、零他人注入的那条
		Observing:      1, // 未满 30 天的那条
	}
	if rep.Numbers != wantNumbers {
		t.Errorf("numbers = %+v，期望 %+v", rep.Numbers, wantNumbers)
	}

	wantSignals := Signals{
		ReuseBidirectional: true, // owner + peer 都产生过 injected
		OriginCount:        2,    // 窗口内两台机
		ActivePeople:       2,    // 窗口内两个 open_id
		UsageRejectedTotal: 5,
	}
	if rep.Signals != wantSignals {
		t.Errorf("signals = %+v，期望 %+v", rep.Signals, wantSignals)
	}

	if len(rep.TopEntries) == 0 || rep.TopEntries[0].ID != oldReused || rep.TopEntries[0].Rounds != 2 {
		t.Errorf("top_entries = %+v，期望第一条是 %s（2 轮）", rep.TopEntries, oldReused)
	}
	if len(rep.Recent) == 0 || rep.Recent[0].ID != newEntry {
		t.Errorf("recent = %+v，期望最新是 %s", rep.Recent, newEntry)
	}
	if rep.Snapshot != "" {
		t.Errorf("没有快照时 snapshot = %q，期望空串", rep.Snapshot)
	}
}

// 撤回不回溯历史复用（SPEC §10 的"复利口径"判据）。
func TestReportRevokeDoesNotRollbackReuse(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()

	id := makeTeaching(t, pool, "分享后被他人复用，随后撤回。", fixNow-5*day)
	insertUsage(t, pool, peerActor(), "ev-1", id, fixNow-1*day)
	if _, err := teaching.New(pool).Revoke(ctx, id, ownerActor()); err != nil {
		t.Fatalf("撤回失败：%v", err)
	}

	rep, err := New(pool).WithNow(func() int64 { return fixNow }).Report(ctx, 30)
	if err != nil {
		t.Fatalf("Report 失败：%v", err)
	}
	if rep.Numbers.Stock != 0 {
		t.Errorf("stock = %d，期望 0（已撤回）", rep.Numbers.Stock)
	}
	if rep.Numbers.ReuseAll != 1 {
		t.Errorf("reuse_all = %d，期望 1（撤回不回滚历史复用）", rep.Numbers.ReuseAll)
	}
}

// 月度快照：有 report_snapshot 时把最新一天带出来（SPEC §5.8 的 snapshot 字段）。
func TestReportSnapshotDate(t *testing.T) {
	pool := testPool(t)
	if _, err := pool.Exec(context.Background(),
		`INSERT INTO report_snapshot(day, metrics_json, computed_at_ms) VALUES ('2026-10-01','{"v":1}', $1)`,
		fixNow); err != nil {
		t.Fatalf("插快照失败：%v", err)
	}
	rep, err := New(pool).WithNow(func() int64 { return fixNow }).Report(context.Background(), 30)
	if err != nil {
		t.Fatalf("Report 失败：%v", err)
	}
	if rep.Snapshot != "2026-10-01" {
		t.Errorf("snapshot = %q，期望 2026-10-01", rep.Snapshot)
	}
}

func TestReportEmptyDatabase(t *testing.T) {
	pool := testPool(t)
	rep, err := New(pool).WithNow(func() int64 { return fixNow }).Report(context.Background(), 30)
	if err != nil {
		t.Fatalf("空库 Report 失败：%v", err)
	}
	if rep.Numbers != (Numbers{}) {
		t.Errorf("空库 numbers = %+v，期望全 0", rep.Numbers)
	}
	if rep.Signals.ReuseBidirectional {
		t.Error("空库不应判为双向复用")
	}
	if len(rep.TopEntries) != 0 || len(rep.Recent) != 0 {
		t.Errorf("空库 top_entries/recent 应为空：%+v %+v", rep.TopEntries, rep.Recent)
	}
}

func TestReportDaysClamping(t *testing.T) {
	pool := testPool(t)
	store := New(pool).WithNow(func() int64 { return fixNow })

	for _, c := range []struct{ in, want int }{{0, DefaultDays}, {-5, DefaultDays}, {9999, MaxDays}, {7, 7}} {
		rep, err := store.Report(context.Background(), c.in)
		if err != nil {
			t.Fatalf("Report(%d) 失败：%v", c.in, err)
		}
		if rep.Days != c.want {
			t.Errorf("Report(%d).Days = %d，期望 %d", c.in, rep.Days, c.want)
		}
	}
}

func TestReportNilPool(t *testing.T) {
	if _, err := New(nil).Report(context.Background(), 30); err == nil {
		t.Fatal("nil 连接池应返回明确错误")
	}
}

// EXPLAIN 断言（SPEC §10）：report 的每条查询都必须走索引，不能全表扫 teaching_usage。
// 断言方式：解析 `EXPLAIN (FORMAT JSON)` 的 Plan 树，检查 Node Type / Relation Name。
// 表小的时候 planner 可能选 Seq Scan，所以用 `SET LOCAL enable_seqscan = off` 逼出"有索引就用"。
func TestReportQueriesUseIndexes(t *testing.T) {
	pool := testPool(t)

	// 造一点数据，避免"空表规划"和真实形状差太远
	id := makeTeaching(t, pool, "EXPLAIN 用条目。", fixNow-10*day)
	insertUsage(t, pool, peerActor(), "ev-1", id, fixNow-day)

	args := map[string][]any{
		"added":         {fixNow - 30*day},
		"reuse_rounds":  {fixNow - 30*day},
		"islands":       {fixNow - 30*day},
		"observing":     {fixNow - 30*day},
		"origins":       {fixNow - 30*day},
		"active_people": {fixNow - 30*day},
		"top_entries":   {fixNow - 30*day},
	}

	for name, query := range Queries() {
		t.Run(name, func(t *testing.T) {
			plan := explainPlan(t, pool, query, args[name]...)
			seqOnUsage, indexOnUsage := scanPlan(plan)
			if seqOnUsage {
				t.Errorf("%s 对 teaching_usage 做了 Seq Scan（缺索引或查询没走索引）", name)
			}
			if queryUsesUsage(name) && !indexOnUsage {
				t.Errorf("%s 应通过索引访问 teaching_usage，plan 里没找到 Index/Bitmap 节点", name)
			}
		})
	}
}

func queryUsesUsage(name string) bool {
	switch name {
	case "reuse_all", "reuse_rounds", "islands", "bidirectional", "origins", "active_people", "top_entries":
		return true
	}
	return false
}

// explainPlan 返回 Plan 根节点。
func explainPlan(t *testing.T, pool *pgxpool.Pool, query string, args ...any) map[string]any {
	t.Helper()
	ctx := context.Background()
	tx, err := pool.Begin(ctx)
	if err != nil {
		t.Fatalf("BEGIN 失败：%v", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()
	if _, err := tx.Exec(ctx, `SET LOCAL enable_seqscan = off`); err != nil {
		t.Fatalf("SET LOCAL 失败：%v", err)
	}

	var raw []byte
	if err := tx.QueryRow(ctx, `EXPLAIN (FORMAT JSON) `+query, args...).Scan(&raw); err != nil {
		t.Fatalf("EXPLAIN 失败：%v", err)
	}
	var doc []map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("EXPLAIN 输出不是 JSON：%v（%s）", err, string(raw))
	}
	if len(doc) == 0 {
		t.Fatal("EXPLAIN 没有返回 plan")
	}
	plan, _ := doc[0]["Plan"].(map[string]any)
	if plan == nil {
		t.Fatalf("plan 结构不对：%v", doc[0])
	}
	return plan
}

// scanPlan 递归找：teaching_usage 上有没有 Seq Scan / 有没有 Index 访问。
func scanPlan(plan map[string]any) (seqOnUsage, indexOnUsage bool) {
	nodeType, _ := plan["Node Type"].(string)
	relation, _ := plan["Relation Name"].(string)

	if relation == "teaching_usage" {
		switch nodeType {
		case "Seq Scan":
			seqOnUsage = true
		case "Index Scan", "Index Only Scan", "Bitmap Index Scan", "Bitmap Heap Scan":
			indexOnUsage = true
		}
	}
	if children, ok := plan["Plans"].([]any); ok {
		for _, child := range children {
			childPlan, ok := child.(map[string]any)
			if !ok {
				continue
			}
			seq, idx := scanPlan(childPlan)
			seqOnUsage = seqOnUsage || seq
			indexOnUsage = indexOnUsage || idx
		}
	}
	return seqOnUsage, indexOnUsage
}
