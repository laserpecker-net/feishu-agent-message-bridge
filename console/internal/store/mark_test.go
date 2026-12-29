package store

import (
	"context"
	"errors"
	"testing"

	"feishu.local/console/internal/items"
	"feishu.local/console/internal/schema"
	"feishu.local/console/internal/testpg"
)

func newStoreWithSchema(t *testing.T) (*Store, context.Context) {
	t.Helper()
	ctx := context.Background()
	pool := testpg.New(t)
	if err := schema.Migrate(ctx, pool); err != nil {
		t.Fatalf("迁移：%v", err)
	}
	st := New(pool)
	if err := st.EnsurePerson(ctx, "ou_a", "甲", 1); err != nil {
		t.Fatal(err)
	}
	if _, err := st.EnsureOwnerRev(ctx, "ou_a"); err != nil {
		t.Fatal(err)
	}
	return st, ctx
}

func insertPending(t *testing.T, st *Store) string {
	t.Helper()
	// 夹具必须像真实写入一样先推进 owner_rev，再用新 rev 插条目；
	// 裸插 rev=1 会让随后的 Mark 也只拿到 1，测试就永远看不到 rev 增长。
	var rev int64
	if err := st.Pool().QueryRow(context.Background(),
		`UPDATE owner_rev SET rev = rev + 1 WHERE open_id = 'ou_a' RETURNING rev`).Scan(&rev); err != nil {
		t.Fatalf("推进 owner_rev：%v", err)
	}
	var id string
	err := st.Pool().QueryRow(context.Background(),
		`INSERT INTO item (id, owner_open_id, rev, kind, expose, name, text, text_hash, state, created_ms, updated_ms)
         VALUES (gen_random_uuid(), 'ou_a', $1, 'fact', 'say', '名字', '正文', 'h1', 'pending', 1, 1)
         RETURNING id::text`, rev).Scan(&id)
	if err != nil {
		t.Fatalf("插 item：%v", err)
	}
	return id
}

func TestMarkConfirmPrivateCreatesDecision(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	item, err := st.Mark(ctx, id, "ou_a", "confirm_private", "", 10)
	if err != nil {
		t.Fatalf("Mark：%v", err)
	}
	if item.State != "private" || item.Rev <= 1 {
		t.Fatalf("状态或 rev 不对：%+v", item)
	}
	var before, after, action string
	if err := st.Pool().QueryRow(ctx,
		`SELECT before_state, after_state, action FROM decision WHERE item_id = $1::uuid`, id).
		Scan(&before, &after, &action); err != nil {
		t.Fatalf("读审计：%v", err)
	}
	if before != "pending" || after != "private" || action != "confirm_private" {
		t.Fatalf("审计内容不对：%s→%s (%s)", before, after, action)
	}
}

func TestMarkRejectsInvalidTransition(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 10); !errors.Is(err, items.ErrInvalidTransition) {
		t.Fatalf("pending 上撤回共享应非法，得到 %v", err)
	}
	// 第二次确认也应非法（已经 private）
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_private", "", 11); err != nil {
		t.Fatalf("第一次确认应成功：%v", err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_private", "", 12); !errors.Is(err, items.ErrInvalidTransition) {
		t.Fatalf("重复确认应非法，得到 %v", err)
	}
	var decisions int
	if err := st.Pool().QueryRow(ctx, `SELECT COUNT(*) FROM decision WHERE item_id = $1::uuid`, id).
		Scan(&decisions); err != nil {
		t.Fatal(err)
	}
	if decisions != 1 {
		t.Fatalf("非法动作不该留审计，决策数=%d", decisions)
	}
}

func TestMarkOtherOwnerLooksMissing(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_b", "confirm_private", "", 10); !errors.Is(err, ErrNotFound) {
		t.Fatalf("别人的条目要当不存在，得到 %v", err)
	}
}

func TestMarkSharedEnqueuesShare(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatalf("Mark：%v", err)
	}
	var op string
	if err := st.Pool().QueryRow(ctx, `SELECT op FROM ks_outbox WHERE item_id = $1::uuid`, id).Scan(&op); err != nil {
		t.Fatalf("应排一条投递：%v", err)
	}
	if op != "share" {
		t.Fatalf("op=%s", op)
	}
	var ksState string
	if err := st.Pool().QueryRow(ctx, `SELECT ks_state FROM ks_link WHERE item_id = $1::uuid`, id).Scan(&ksState); err != nil {
		t.Fatal(err)
	}
	if ksState != "pending" {
		t.Fatalf("ks_state=%s", ksState)
	}
}

func TestMarkUnshareAfterDeliveredEnqueuesRevoke(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatal(err)
	}
	// 模拟投递成功
	if _, err := st.Pool().Exec(ctx,
		`UPDATE ks_link SET ks_id = 'k-1', ks_state = 'ok' WHERE item_id = $1::uuid`, id); err != nil {
		t.Fatal(err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 11); err != nil {
		t.Fatalf("撤回：%v", err)
	}
	var op string
	if err := st.Pool().QueryRow(ctx, `SELECT op FROM ks_outbox WHERE item_id = $1::uuid`, id).Scan(&op); err != nil {
		t.Fatalf("应排 revoke：%v", err)
	}
	if op != "revoke" {
		t.Fatalf("op=%s", op)
	}
}

func TestMarkUnshareBeforeDeliveredJustCancels(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatal(err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 11); err != nil {
		t.Fatal(err)
	}
	var outbox, links int
	if err := st.Pool().QueryRow(ctx, `SELECT COUNT(*) FROM ks_outbox WHERE item_id = $1::uuid`, id).Scan(&outbox); err != nil {
		t.Fatal(err)
	}
	if err := st.Pool().QueryRow(ctx, `SELECT COUNT(*) FROM ks_link WHERE item_id = $1::uuid`, id).Scan(&links); err != nil {
		t.Fatal(err)
	}
	if outbox != 0 || links != 0 {
		t.Fatalf("未投递就撤回：不该留投递或链接，outbox=%d links=%d", outbox, links)
	}
}
