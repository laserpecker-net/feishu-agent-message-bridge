package schema

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

const skipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的 schema 测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

// testPool 为每个测试建一个独立 schema（search_path 隔离），用完 CASCADE 删掉：
// 这样多个测试并行/重复跑都不会互相踩，也不碰 public。
func testPool(t *testing.T) *pgxpool.Pool {
	t.Helper()
	dsn := os.Getenv("TEST_DSN")
	if dsn == "" {
		t.Skip(skipReason)
	}
	ctx := context.Background()

	admin, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Skipf("TEST_DSN 指向的 PG 不可用（%v）：跳过", err)
	}
	schemaName := fmt.Sprintf("ks_schema_test_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, `CREATE SCHEMA `+schemaName); err != nil {
		admin.Close()
		t.Fatalf("建测试 schema 失败：%v", err)
	}
	admin.Close()

	pc, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatalf("解析 TEST_DSN 失败：%v", err)
	}
	pc.MaxConns = 3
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
	return pool
}

func migrateOK(t *testing.T, pool *pgxpool.Pool) {
	t.Helper()
	ctx := context.Background()
	if err := Migrate(ctx, pool, ""); err != nil {
		t.Fatalf("Migrate 失败：%v", err)
	}
}

func tableExists(t *testing.T, pool *pgxpool.Pool, name string) bool {
	t.Helper()
	var exists bool
	if err := pool.QueryRow(context.Background(), `SELECT to_regclass($1) IS NOT NULL`, name).Scan(&exists); err != nil {
		t.Fatalf("检查表 %s 失败：%v", name, err)
	}
	return exists
}

func metaValue(t *testing.T, pool *pgxpool.Pool, key string) string {
	t.Helper()
	var v string
	if err := pool.QueryRow(context.Background(), `SELECT value FROM ks_meta WHERE key = $1`, key).Scan(&v); err != nil {
		t.Fatalf("读 ks_meta.%s 失败：%v", key, err)
	}
	return v
}

func TestMigrateCreatesSchemaFromScratch(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	migrateOK(t, pool)

	// 7 张表齐全（KS-SPEC.md §3）
	for _, table := range expectedTables {
		if !tableExists(t, pool, table) {
			t.Errorf("表 %s 缺失", table)
		}
	}

	// 版本：两个来源都写成了 1
	var applied int
	if err := pool.QueryRow(ctx, `SELECT COALESCE(MAX(version), 0) FROM schema_migrations`).Scan(&applied); err != nil {
		t.Fatalf("读 schema_migrations 失败：%v", err)
	}
	if applied != Version {
		t.Errorf("schema_migrations 最高版本 = %d，期望 %d", applied, Version)
	}
	if got := metaValue(t, pool, "schema"); got != "1" {
		t.Errorf("ks_meta.schema = %q，期望 \"1\"", got)
	}
	if got := metaValue(t, pool, "rev"); got != "0" {
		t.Errorf("ks_meta.rev = %q，期望 \"0\"", got)
	}
	if got := metaValue(t, pool, "usage_rejected_total"); got != "0" {
		t.Errorf("ks_meta.usage_rejected_total = %q，期望 \"0\"", got)
	}

	// 索引齐全，且 teaching_scope_hash 仍是部分唯一索引
	for _, idx := range expectedIndexes {
		if _, err := indexDef(ctx, pool, idx); err != nil {
			t.Errorf("索引 %s 缺失：%v", idx, err)
		}
	}
	def, err := indexDef(ctx, pool, "teaching_scope_hash")
	if err != nil {
		t.Fatalf("读 teaching_scope_hash 定义失败：%v", err)
	}
	// 等价于 `\d+ teaching_scope_hash` 里必须能看到 WHERE
	if !strings.Contains(def, "WHERE") || !strings.Contains(normalizeIndexDef(def), "status='active'") {
		t.Fatalf("teaching_scope_hash 定义缺少 `WHERE status = 'active'`：%s", def)
	}
	if !strings.Contains(def, "UNIQUE") {
		t.Fatalf("teaching_scope_hash 必须是唯一索引：%s", def)
	}

	// 自检通过
	if err := Verify(ctx, pool); err != nil {
		t.Fatalf("迁移后自检应通过：%v", err)
	}
}

func TestMigrateIsIdempotent(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	migrateOK(t, pool)
	migrateOK(t, pool) // 第二次：已是最新版本，只做自检

	var n int
	if err := pool.QueryRow(ctx, `SELECT count(*) FROM schema_migrations`).Scan(&n); err != nil {
		t.Fatalf("读 schema_migrations 失败：%v", err)
	}
	if n != 1 {
		t.Errorf("schema_migrations 行数 = %d，期望 1（幂等建表不能重复记版本）", n)
	}
}

func TestVerifyRejectsFreshDatabase(t *testing.T) {
	pool := testPool(t)
	err := Verify(context.Background(), pool)
	if !errors.Is(err, ErrNotMigrated) {
		t.Fatalf("空库自检应返回 ErrNotMigrated，实际：%v", err)
	}
}

func TestMigrateRejectsNewerSchema(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	migrateOK(t, pool)

	// 模拟"库被新版本迁移过，本二进制是旧的"
	if _, err := pool.Exec(ctx, `INSERT INTO schema_migrations(version) VALUES (2)`); err != nil {
		t.Fatalf("插版本失败：%v", err)
	}
	if _, err := pool.Exec(ctx, `UPDATE ks_meta SET value = '2' WHERE key = 'schema'`); err != nil {
		t.Fatalf("改 ks_meta.schema 失败：%v", err)
	}

	if err := Migrate(ctx, pool, ""); !errors.Is(err, ErrNewerSchema) {
		t.Fatalf("Migrate 应拒绝更新的 schema，实际：%v", err)
	}
	if err := Verify(ctx, pool); !errors.Is(err, ErrNewerSchema) {
		t.Fatalf("Verify 应拒绝更新的 schema，实际：%v", err)
	}
}

func TestVerifyRejectsScopeHashIndexDrift(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	migrateOK(t, pool)

	// 漂移：去掉部分唯一索引的谓词（现实里可能是手工重建索引时漏了 WHERE）
	if _, err := pool.Exec(ctx, `DROP INDEX teaching_scope_hash`); err != nil {
		t.Fatalf("删索引失败：%v", err)
	}
	if _, err := pool.Exec(ctx, `CREATE UNIQUE INDEX teaching_scope_hash ON teaching(scope, text_hash)`); err != nil {
		t.Fatalf("重建无谓词索引失败：%v", err)
	}

	err := Verify(ctx, pool)
	if !errors.Is(err, ErrIndexDrift) {
		t.Fatalf("索引漂移应返回 ErrIndexDrift，实际：%v", err)
	}
	if !strings.Contains(err.Error(), "index definition drift") {
		t.Errorf("错误信息必须包含 `index definition drift`（KS-SPEC.md §10），实际：%v", err)
	}

	// 已是最新版本时 Migrate 也走自检，同样拒绝
	if err := Migrate(ctx, pool, ""); !errors.Is(err, ErrIndexDrift) {
		t.Fatalf("Migrate 应拒绝索引漂移，实际：%v", err)
	}
}

func TestVerifyRejectsMissingIndex(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	migrateOK(t, pool)

	if _, err := pool.Exec(ctx, `DROP INDEX teaching_usage_by_teaching`); err != nil {
		t.Fatalf("删索引失败：%v", err)
	}
	err := Verify(ctx, pool)
	if !errors.Is(err, ErrIndexDrift) {
		t.Fatalf("缺索引应返回 ErrIndexDrift，实际：%v", err)
	}
	if !strings.Contains(err.Error(), "teaching_usage_by_teaching") {
		t.Errorf("错误信息应点名缺哪个索引：%v", err)
	}
}

func TestVerifyRejectsVersionMismatch(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()
	migrateOK(t, pool)

	if _, err := pool.Exec(ctx, `UPDATE ks_meta SET value = '0' WHERE key = 'schema'`); err != nil {
		t.Fatalf("改 ks_meta.schema 失败：%v", err)
	}
	if err := Verify(ctx, pool); !errors.Is(err, ErrInconsistent) {
		t.Fatalf("两个版本来源矛盾应返回 ErrInconsistent，实际：%v", err)
	}
}

func TestMigrateTakesAdvisoryLock(t *testing.T) {
	pool := testPool(t)
	ctx := context.Background()

	// 先由一个会话拿住锁，模拟"另一个进程正在迁移"
	locker, err := pool.Acquire(ctx)
	if err != nil {
		t.Fatalf("Acquire 失败：%v", err)
	}
	if _, err := locker.Exec(ctx, `SELECT pg_advisory_lock(hashtext('ks_migrate'))`); err != nil {
		locker.Release()
		t.Fatalf("加锁失败：%v", err)
	}

	lockedCtx, cancel := context.WithTimeout(ctx, 300*time.Millisecond)
	err = Migrate(lockedCtx, pool, "")
	cancel()
	if _, unlockErr := locker.Exec(ctx, `SELECT pg_advisory_unlock(hashtext('ks_migrate'))`); unlockErr != nil {
		t.Fatalf("解锁失败：%v", unlockErr)
	}
	locker.Release()

	if err == nil {
		t.Fatal("锁被占用时 Migrate 应阻塞到 ctx 超时并报错")
	}
	if !strings.Contains(err.Error(), "pg_advisory_lock") {
		t.Errorf("错误信息应说明卡在 pg_advisory_lock：%v", err)
	}

	// 锁释放后必须能正常迁移（证明刚才只是被锁挡住，不是永久坏掉）
	migrateOK(t, pool)
}

func TestRunBackupContract(t *testing.T) {
	ctx := context.Background()

	// 注入的备份必须被执行
	called := 0
	if err := runBackup(ctx, nil, options{backup: func(context.Context) error {
		called++
		return nil
	}}); err != nil {
		t.Fatalf("注入备份应成功：%v", err)
	}
	if called != 1 {
		t.Fatalf("备份钩子调用次数 = %d，期望 1", called)
	}

	// 备份失败必须阻断迁移（不能"备份挂了照迁"）
	sentinel := errors.New("pg_dump 挂了")
	err := runBackup(ctx, nil, options{backup: func(context.Context) error { return sentinel }})
	if !errors.Is(err, sentinel) {
		t.Fatalf("备份失败应原样透出原因，实际：%v", err)
	}

	// 没有钩子又没有目录：明确报错，不静默跳过
	if err := runBackup(ctx, nil, options{}); err == nil {
		t.Fatal("backupDir 为空且无钩子时应报错")
	}
}

func TestMigrateSkipsBackupOnFreshDB(t *testing.T) {
	pool := testPool(t)
	called := 0
	if err := migrate(context.Background(), pool, options{
		backupDir: "/nonexistent-should-not-be-used",
		backup:    func(context.Context) error { called++; return nil },
	}); err != nil {
		t.Fatalf("新库迁移不应调用备份：%v", err)
	}
	if called != 0 {
		t.Fatalf("全新空库没有东西可备份，备份钩子却被调用 %d 次", called)
	}
}

// 硬规则：DDL 里不允许出现任何 SQLite 语法（KS-SPEC.md §3 末段的转换清单）。
func TestDDLHasNoSQLiteSyntax(t *testing.T) {
	forbidden := []string{
		"PRAGMA", "WITHOUT ROWID", "AUTOINCREMENT", "INSERT OR IGNORE",
		"changes()", "VACUUM INTO", "user_version", "sqlite",
	}
	lower := strings.ToLower(ddlSQL)
	for _, token := range forbidden {
		if strings.Contains(lower, strings.ToLower(token)) {
			t.Errorf("DDL 里出现 SQLite 语法 %q（必须是 PostgreSQL 16 写法）", token)
		}
	}
}

func TestDDLShape(t *testing.T) {
	if got, want := len(ddl), 14; got != want {
		t.Fatalf("DDL 语句数 = %d，期望 %d（7 张表 + 7 个索引）", got, want)
	}
	for _, table := range expectedTables {
		if !strings.Contains(ddlSQL, "CREATE TABLE IF NOT EXISTS "+table+" ") {
			t.Errorf("DDL 缺少建表 %s", table)
		}
	}
	for _, idx := range expectedIndexes {
		if !strings.Contains(ddlSQL, "INDEX IF NOT EXISTS "+idx+" ") {
			t.Errorf("DDL 缺少索引 %s", idx)
		}
	}
	// ON CONFLICT 目标依赖的部分唯一索引必须带谓词
	if !strings.Contains(ddlSQL, "ON teaching(scope, text_hash) WHERE status = 'active';") {
		t.Error("teaching_scope_hash 必须带 `WHERE status = 'active'`（ON CONFLICT 目标，KS-SPEC.md §5.4）")
	}
	if !strings.Contains(ddlSQL, `DEFAULT '{}'::jsonb`) || !strings.Contains(ddlSQL, "GENERATED ALWAYS AS IDENTITY") {
		t.Error("DDL 必须是 PG 写法：jsonb 默认值 + GENERATED ALWAYS AS IDENTITY")
	}
}

func TestNormalizeIndexDef(t *testing.T) {
	cases := map[string]bool{
		`CREATE UNIQUE INDEX teaching_scope_hash ON public.teaching USING btree (scope, text_hash) WHERE (status = 'active'::text)`: true,
		`CREATE UNIQUE INDEX teaching_scope_hash ON public.teaching USING btree (scope, text_hash) WHERE ("status" = 'active')`:     true,
		`CREATE UNIQUE INDEX teaching_scope_hash ON public.teaching USING btree (scope, text_hash)`:                                 false,
		`CREATE INDEX teaching_scope_hash ON public.teaching USING btree (scope, text_hash) WHERE (status = 'active'::text)`:        false, // 不唯一
	}
	for def, want := range cases {
		got := checkScopeHashIndex(def) == nil
		if got != want {
			t.Errorf("checkScopeHashIndex(%q) = %v，期望 %v", def, got, want)
		}
	}
}

func TestSplitStatements(t *testing.T) {
	got := splitStatements("SELECT 1;\n\nSELECT 2;  \n")
	if len(got) != 2 || got[0] != "SELECT 1" || got[1] != "SELECT 2" {
		t.Fatalf("splitStatements = %#v", got)
	}
	if got := splitStatements(";;\n"); len(got) != 0 {
		t.Fatalf("空语句应被丢弃：%#v", got)
	}
}
