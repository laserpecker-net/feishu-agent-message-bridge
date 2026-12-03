package maintenance

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/teaching"
)

const dbSkipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的维护作业测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

var fixNow = time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC).UnixMilli()
var dayMs = int64(86400000)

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
	schemaName := fmt.Sprintf("ks_maint_test_%d", time.Now().UnixNano())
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

func testLogger() (*slog.Logger, *bytes.Buffer) {
	var buf bytes.Buffer
	return slog.New(slog.NewJSONHandler(&buf, nil)), &buf
}

func ownerActor() auth.Actor {
	return auth.Actor{OpenID: "ou_test0000000000000000000000000001", Label: "owner-mac", Name: "张三",
		Origin: auth.OriginOf("ou_test0000000000000000000000000001", "owner-mac")}
}

// insertUsageRows 批量造 usage（generate_series，1.2 万行秒级完成）。
func insertUsageRows(t *testing.T, pool *pgxpool.Pool, n int, usedAtMs int64) {
	t.Helper()
	insertUsageRowsFrom(t, pool, n, usedAtMs, 0)
}

// insertUsageRowsFrom 用 offset 错开 event_ref，避免多次调用撞主键。
func insertUsageRowsFrom(t *testing.T, pool *pgxpool.Pool, n int, usedAtMs int64, offset int) {
	t.Helper()
	if _, err := pool.Exec(context.Background(), `
		INSERT INTO teaching_usage(origin, event_ref, teaching_id, phase, actor_open_id, used_at_ms)
		SELECT 'origin-' || (g % 3), 'ev-' || (g + $4), 'k-' || (g % 17), 'injected', $1, $2
		  FROM generate_series(1, $3) g`,
		ownerActor().OpenID, usedAtMs, n, offset); err != nil {
		t.Fatalf("造 usage 失败：%v", err)
	}
}

func countRows(t *testing.T, pool *pgxpool.Pool, sql string, args ...any) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(context.Background(), sql, args...).Scan(&n); err != nil {
		t.Fatalf("计数失败：%v", err)
	}
	return n
}

// 分批收敛：1.2 万行 → 3 批（5000/5000/2000），批间 sleep 两次，全部删干净。
func TestPurgeUsageBatches(t *testing.T) {
	pool := testPool(t)
	expired := fixNow - 500*dayMs
	insertUsageRows(t, pool, 12000, expired)
	insertUsageRowsFrom(t, pool, 10, fixNow, 100000) // 未过期，必须留着

	logger, _ := testLogger()
	sleeps := 0
	store := New(pool, logger).WithNow(func() int64 { return fixNow }).WithSleep(func(ctx context.Context, d time.Duration) error {
		sleeps++
		if d != BatchSleep {
			t.Errorf("批间 sleep = %v，期望 %v", d, BatchSleep)
		}
		return nil
	})

	res, err := store.PurgeUsage(context.Background(), fixNow-UsageRetentionDays*dayMs)
	if err != nil {
		t.Fatalf("PurgeUsage 失败：%v", err)
	}
	if res.UsageDeleted != 12000 {
		t.Errorf("删除行数 = %d，期望 12000", res.UsageDeleted)
	}
	if res.UsageBatches != 3 {
		t.Errorf("批数 = %d，期望 3（5000 + 5000 + 2000）", res.UsageBatches)
	}
	if len(res.BatchMs) != 3 {
		t.Errorf("batch_ms 记录条数 = %d，期望 3", len(res.BatchMs))
	}
	if sleeps != 2 {
		t.Errorf("批间 sleep 次数 = %d，期望 2", sleeps)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_usage`); got != 10 {
		t.Errorf("剩余行数 = %d，期望 10（未过期的不动）", got)
	}
}

func TestPurgeUsageContextCancelled(t *testing.T) {
	pool := testPool(t)
	insertUsageRows(t, pool, 6000, fixNow-500*dayMs)
	logger, _ := testLogger()
	store := New(pool, logger).WithNow(func() int64 { return fixNow })

	ctx, cancel := context.WithCancel(context.Background())
	store = store.WithSleep(func(ctx context.Context, d time.Duration) error {
		cancel() // 第一批之后取消：应停止循环
		return ctx.Err()
	})
	if _, err := store.PurgeUsage(ctx, fixNow-UsageRetentionDays*dayMs); err == nil {
		t.Fatal("ctx 取消后 PurgeUsage 应返回错误")
	}
}

// 撤回满 90 天清正文：text 置空、倒排删除、audit(purge)、purge_after_ms 置 NULL。
func TestPurgeRevokedBodies(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	store := teaching.New(pool).WithNow(func() int64 { return fixNow })
	logger, _ := testLogger()

	due, err := store.Create(ctx, teaching.CreateInput{
		Scope: "company", Kind: "fact", Expose: "know", Name: "到期待清", Text: "到期的撤回正文。",
		Confidence: 1.0, Actor: ownerActor(),
	})
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	if _, err := store.Revoke(ctx, due.ID, ownerActor()); err != nil {
		t.Fatalf("Revoke 失败：%v", err)
	}
	// 把 purge_after_ms 拨到过去（模拟 90 天已到）
	if _, err := pool.Exec(ctx, `UPDATE teaching SET purge_after_ms = $1 WHERE id = $2`, fixNow-1000, due.ID); err != nil {
		t.Fatalf("改 purge_after_ms 失败：%v", err)
	}

	notDue, err := store.Create(ctx, teaching.CreateInput{
		Scope: "company", Kind: "fact", Expose: "know", Name: "未到期", Text: "还没到期的撤回正文。",
		Confidence: 1.0, Actor: ownerActor(),
	})
	if err != nil {
		t.Fatalf("Create 失败：%v", err)
	}
	if _, err := store.Revoke(ctx, notDue.ID, ownerActor()); err != nil {
		t.Fatalf("Revoke 失败：%v", err)
	}

	maint := New(pool, logger).WithNow(func() int64 { return fixNow })
	cleared, err := maint.PurgeRevokedBodies(ctx, fixNow)
	if err != nil {
		t.Fatalf("PurgeRevokedBodies 失败：%v", err)
	}
	if cleared != 1 {
		t.Errorf("清理条数 = %d，期望 1", cleared)
	}

	var text string
	var purgeAfter *int64
	if err := pool.QueryRow(ctx, `SELECT text, purge_after_ms FROM teaching WHERE id=$1`, due.ID).Scan(&text, &purgeAfter); err != nil {
		t.Fatalf("读回失败：%v", err)
	}
	if text != "" || purgeAfter != nil {
		t.Errorf("到期条目应清正文且 purge_after_ms=NULL，实际 text=%q purge_after=%v", text, purgeAfter)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_token WHERE teaching_id=$1`, due.ID); got != 0 {
		t.Errorf("到期条目的倒排应删光，剩余 %d 行", got)
	}
	if got := countRows(t, pool, `SELECT count(*) FROM teaching_audit WHERE action='purge' AND target_id=$1`, due.ID); got != 1 {
		t.Errorf("purge 审计条数 = %d，期望 1", got)
	}

	var notDueText string
	if err := pool.QueryRow(ctx, `SELECT text FROM teaching WHERE id=$1`, notDue.ID).Scan(&notDueText); err != nil {
		t.Fatalf("读回失败：%v", err)
	}
	if notDueText == "" {
		t.Error("未到期的撤回正文不应被清")
	}
}

func TestOrphanTokens(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	maint := New(pool, nil)

	if n, err := maint.OrphanTokens(ctx); err != nil || n != 0 {
		t.Fatalf("干净库孤儿数 = %d, err=%v，期望 0", n, err)
	}

	// 造一条孤儿倒排（teaching_id 不存在）
	if _, err := pool.Exec(ctx, `INSERT INTO teaching_token(token, teaching_id) VALUES ('孤儿', 'k-missing')`); err != nil {
		t.Fatalf("造孤儿失败：%v", err)
	}
	if n, err := maint.OrphanTokens(ctx); err != nil || n != 1 {
		t.Fatalf("孤儿数 = %d, err=%v，期望 1", n, err)
	}
}

func TestSnapshotUpsert(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	maint := New(pool, nil).WithNow(func() int64 { return fixNow })

	rep := metrics.Report{OK: true, Days: 30, TZ: "UTC", GeneratedAtMs: fixNow}
	day := time.UnixMilli(fixNow).UTC()
	if err := maint.Snapshot(ctx, day, rep); err != nil {
		t.Fatalf("Snapshot 失败：%v", err)
	}
	// 同一天再写一次：upsert，不新增行
	rep.Numbers.Stock = 99
	if err := maint.Snapshot(ctx, day, rep); err != nil {
		t.Fatalf("第二次 Snapshot 失败：%v", err)
	}

	if got := countRows(t, pool, `SELECT count(*) FROM report_snapshot`); got != 1 {
		t.Fatalf("快照行数 = %d，期望 1（同日 upsert）", got)
	}
	var raw []byte
	if err := pool.QueryRow(ctx, `SELECT metrics_json FROM report_snapshot WHERE day=$1`, day.Format("2006-01-02")).Scan(&raw); err != nil {
		t.Fatalf("读快照失败：%v", err)
	}
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil {
		t.Fatalf("快照不是 JSON 对象：%v", err)
	}
	if payload["v"] != float64(1) {
		t.Errorf("快照应带 v:1，实际 %v", payload["v"])
	}
	numbers, _ := payload["numbers"].(map[string]any)
	if numbers["stock"] != float64(99) {
		t.Errorf("upsert 后应是最新数据，stock=%v", numbers["stock"])
	}
}

func TestVacuumAnalyze(t *testing.T) {
	pool := testPool(t)
	if err := New(pool, nil).VacuumAnalyze(context.Background()); err != nil {
		t.Fatalf("VACUUM (ANALYZE) 失败：%v", err)
	}
}

// 日作业：不 panic、每步都跑、结果可观测；月度快照只在每月 1 日写。
func TestDaily(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	logger, logs := testLogger()

	// 让"今天"是 12 月 1 日（UTC）→ 应写 11 月 30 日的快照
	monthStart := time.Date(2026, 12, 1, 3, 0, 0, 0, time.UTC).UnixMilli()
	maint := New(pool, logger).WithNow(func() int64 { return monthStart }).WithSleep(func(ctx context.Context, d time.Duration) error {
		return nil
	})
	reportFunc := func(ctx context.Context) (metrics.Report, error) {
		return metrics.Report{OK: true, Days: 30, TZ: "UTC"}, nil
	}

	res, err := maint.Daily(ctx, reportFunc)
	if err != nil {
		t.Fatalf("Daily 失败：%v", err)
	}
	if res.OrphanTokens != 0 {
		t.Errorf("孤儿数 = %d，期望 0", res.OrphanTokens)
	}
	if res.SnapshotDay != "2026-11-30" {
		t.Errorf("快照日期 = %q，期望 2026-11-30（每月 1 日写上月最后一天）", res.SnapshotDay)
	}
	if !strings.Contains(logs.String(), "orphan_tokens") {
		t.Errorf("日志里应有 orphan_tokens 步骤：%s", logs.String())
	}
}

// 某一步失败不中断后续步骤（reportFunc 报错，但孤儿巡检已经算出来、函数返回聚合错误）。
func TestDailyStepFailureDoesNotAbort(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	logger, logs := testLogger()
	monthStart := time.Date(2026, 12, 1, 3, 0, 0, 0, time.UTC).UnixMilli()
	maint := New(pool, logger).WithNow(func() int64 { return monthStart })

	res, err := maint.Daily(ctx, func(context.Context) (metrics.Report, error) {
		return metrics.Report{}, fmt.Errorf("report 挂了")
	})
	if err == nil {
		t.Fatal("有步骤失败时应返回聚合错误")
	}
	if res.SnapshotDay != "" {
		t.Errorf("快照失败时不应有 SnapshotDay，实际 %q", res.SnapshotDay)
	}
	if !strings.Contains(logs.String(), "snapshot_report") {
		t.Errorf("日志里应记录失败步骤：%s", logs.String())
	}
	// 其余步骤仍然执行过（孤儿巡检记录在日志里）
	if !strings.Contains(logs.String(), "orphan_tokens") {
		t.Errorf("失败不应中断后续步骤：%s", logs.String())
	}
}

func TestWeeklyBoundaryNotMonthly(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	logger, _ := testLogger()
	// 11 月 15 日：不是 1 日，不写快照
	midMonth := time.Date(2026, 11, 15, 3, 0, 0, 0, time.UTC).UnixMilli()
	maint := New(pool, logger).WithNow(func() int64 { return midMonth })
	res, err := maint.Daily(ctx, func(context.Context) (metrics.Report, error) {
		return metrics.Report{OK: true}, nil
	})
	if err != nil {
		t.Fatalf("Daily 失败：%v", err)
	}
	if res.SnapshotDay != "" {
		t.Errorf("非月初不应写快照，实际 %q", res.SnapshotDay)
	}
}
