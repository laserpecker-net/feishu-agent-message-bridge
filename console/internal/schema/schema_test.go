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

func TestMigrateUpgradesV1WithData(t *testing.T) {
	pool := testpg.New(t)
	ctx := context.Background()
	// 真实的 v1 库：没有 claimed_at_ms，ks_state 只允许 pending/ok/failed，且已有业务数据。
	if _, err := pool.Exec(ctx, ddlV1); err != nil {
		t.Fatalf("建 v1 结构：%v", err)
	}
	if _, err := pool.Exec(ctx,
		`INSERT INTO schema_migrations (version, applied_ms) VALUES (1, 1)`); err != nil {
		t.Fatalf("记 v1 版本：%v", err)
	}
	if _, err := pool.Exec(ctx,
		`INSERT INTO person (open_id, name, created_ms) VALUES ('ou_v1', '老用户', 1)`); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(ctx,
		`INSERT INTO owner_rev (open_id, rev) VALUES ('ou_v1', 7)`); err != nil {
		t.Fatal(err)
	}
	var itemID string
	if err := pool.QueryRow(ctx,
		`INSERT INTO item (id, owner_open_id, rev, kind, expose, name, text, text_hash, state, created_ms, updated_ms)
         VALUES (gen_random_uuid(), 'ou_v1', 7, 'fact', 'say', '旧名字', '旧正文', 'h-v1', 'shared', 1, 1)
         RETURNING id::text`).Scan(&itemID); err != nil {
		t.Fatalf("插 v1 条目：%v", err)
	}
	if _, err := pool.Exec(ctx,
		`INSERT INTO ks_link (item_id, ks_id, ks_state, shared_at_ms, attempts)
         VALUES ($1::uuid, 'k-old', 'ok', 1, 2)`, itemID); err != nil {
		t.Fatalf("插 v1 链接：%v", err)
	}
	var outboxID string
	if err := pool.QueryRow(ctx,
		`INSERT INTO ks_outbox (id, item_id, op, payload_json, attempts, next_at_ms, created_ms)
         VALUES (gen_random_uuid(), $1::uuid, 'share', '{"item_id":"x"}'::jsonb, 3, 2, 2)
         RETURNING id::text`, itemID).Scan(&outboxID); err != nil {
		t.Fatalf("插 v1 投递行：%v", err)
	}

	if err := Migrate(ctx, pool); err != nil {
		t.Fatalf("v1 升级到 v%d：%v", Version, err)
	}
	// 版本与数据都保留。
	var version, rev, attempts int64
	if err := pool.QueryRow(ctx, `SELECT MAX(version) FROM schema_migrations`).Scan(&version); err != nil {
		t.Fatal(err)
	}
	if version != Version {
		t.Fatalf("升级后版本=%d，要 %d", version, Version)
	}
	var text, ksID, ksState string
	if err := pool.QueryRow(ctx,
		`SELECT i.rev, i.text, l.ks_id, l.ks_state, l.attempts
         FROM item i JOIN ks_link l ON l.item_id = i.id WHERE i.id = $1::uuid`, itemID).
		Scan(&rev, &text, &ksID, &ksState, &attempts); err != nil {
		t.Fatalf("读升级后的数据：%v", err)
	}
	if rev != 7 || text != "旧正文" || ksID != "k-old" || ksState != "ok" || attempts != 2 {
		t.Fatalf("升级改坏了数据：rev=%d text=%q ks_id=%s state=%s attempts=%d",
			rev, text, ksID, ksState, attempts)
	}
	var claimedSet bool
	var oldAttempts int
	if err := pool.QueryRow(ctx,
		`SELECT claimed_at_ms IS NOT NULL, attempts FROM ks_outbox WHERE id = $1::uuid`, outboxID).
		Scan(&claimedSet, &oldAttempts); err != nil {
		t.Fatalf("读升级后的投递行：%v", err)
	}
	if claimedSet || oldAttempts != 3 {
		t.Fatalf("旧投递行应保留且 claimed_at_ms 为空：claimed=%v attempts=%d", claimedSet, oldAttempts)
	}
	// 新状态与领取标记在升级后可用。
	if _, err := pool.Exec(ctx,
		`UPDATE ks_link SET ks_state = 'revoking' WHERE item_id = $1::uuid`, itemID); err != nil {
		t.Fatalf("升级后应允许 revoking：%v", err)
	}
	if _, err := pool.Exec(ctx,
		`UPDATE ks_outbox SET claimed_at_ms = 9 WHERE id = $1::uuid`, outboxID); err != nil {
		t.Fatalf("升级后应能写 claimed_at_ms：%v", err)
	}
}

func TestMigrateRejectsNewerSchema(t *testing.T) {
	pool := testpg.New(t)
	ctx := context.Background()
	if _, err := pool.Exec(ctx, ddlV1); err != nil {
		t.Fatalf("建结构：%v", err)
	}
	if _, err := pool.Exec(ctx,
		`INSERT INTO schema_migrations (version, applied_ms) VALUES ($1, 1)`, Version+1); err != nil {
		t.Fatalf("记更高版本：%v", err)
	}
	if err := Migrate(ctx, pool); err == nil {
		t.Fatal("schema 版本高于二进制时必须拒绝启动")
	}
}
