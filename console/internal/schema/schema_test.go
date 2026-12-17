package schema

import (
	"context"
	"testing"

	"feishu.local/console/internal/testpg"
)

func TestMigrateIsIdempotent(t *testing.T) {
	pool := testpg.New(t)
	ctx := context.Background()
	if err := Migrate(ctx, pool); err != nil {
		t.Fatalf("第一次迁移：%v", err)
	}
	if err := Migrate(ctx, pool); err != nil {
		t.Fatalf("第二次迁移应当幂等：%v", err)
	}
	var version int
	if err := pool.QueryRow(ctx, `SELECT COALESCE(MAX(version), 0) FROM schema_migrations`).Scan(&version); err != nil {
		t.Fatalf("读版本：%v", err)
	}
	if version != Version {
		t.Fatalf("版本=%d，要 %d", version, Version)
	}
}

func TestMigrateCreatesAllTables(t *testing.T) {
	pool := testpg.New(t)
	ctx := context.Background()
	if err := Migrate(ctx, pool); err != nil {
		t.Fatalf("迁移：%v", err)
	}
	want := []string{"person", "machine", "item", "owner_rev", "decision", "ks_link",
		"ks_outbox", "task", "task_event", "session", "oauth_state", "sync_log"}
	for _, table := range want {
		var exists bool
		if err := pool.QueryRow(ctx,
			`SELECT EXISTS (SELECT 1 FROM information_schema.tables
                            WHERE table_schema = current_schema() AND table_name = $1)`,
			table).Scan(&exists); err != nil {
			t.Fatalf("查表 %s：%v", table, err)
		}
		if !exists {
			t.Fatalf("缺表 %s", table)
		}
	}
}

func TestItemStateConstraint(t *testing.T) {
	pool := testpg.New(t)
	ctx := context.Background()
	if err := Migrate(ctx, pool); err != nil {
		t.Fatalf("迁移：%v", err)
	}
	if _, err := pool.Exec(ctx,
		`INSERT INTO person (open_id, name, created_ms) VALUES ('ou_test', '测试', 1)`); err != nil {
		t.Fatalf("插 person：%v", err)
	}
	_, err := pool.Exec(ctx,
		`INSERT INTO item (id, owner_open_id, rev, kind, expose, name, text, text_hash, state, created_ms, updated_ms)
         VALUES (gen_random_uuid(), 'ou_test', 1, 'fact', 'say', 'n', 't', 'h', 'bogus', 1, 1)`)
	if err == nil {
		t.Fatal("item.state 必须是四档之一，'bogus' 应当被 CHECK 拒绝")
	}
}
