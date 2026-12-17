package store

import (
	"context"
	"testing"

	"feishu.local/console/internal/schema"
	"feishu.local/console/internal/testpg"
)

func newStore(t *testing.T) (*Store, context.Context) {
	t.Helper()
	ctx := context.Background()
	pool := testpg.New(t)
	if err := schema.Migrate(ctx, pool); err != nil {
		t.Fatalf("迁移：%v", err)
	}
	return New(pool), ctx
}

func insertItem(t *testing.T, st *Store, owner string, rev int64, state, hash string) string {
	t.Helper()
	var id string
	err := st.Pool().QueryRow(context.Background(),
		`INSERT INTO item (id, owner_open_id, rev, kind, expose, name, text, text_hash, state, created_ms, updated_ms)
         VALUES (gen_random_uuid(), $1, $2, 'fact', 'say', '名字', '正文', $3, $4, 1, 1) RETURNING id::text`,
		owner, rev, hash, state).Scan(&id)
	if err != nil {
		t.Fatalf("插 item：%v", err)
	}
	return id
}

func TestEnsurePersonAndOwnerRev(t *testing.T) {
	st, ctx := newStore(t)
	if err := st.EnsurePerson(ctx, "ou_a", "甲", 1); err != nil {
		t.Fatalf("EnsurePerson：%v", err)
	}
	rev, err := st.EnsureOwnerRev(ctx, "ou_a")
	if err != nil {
		t.Fatalf("EnsureOwnerRev：%v", err)
	}
	if rev != 0 {
		t.Fatalf("首次 rev 应为 0，得到 %d", rev)
	}
	rev, err = st.EnsureOwnerRev(ctx, "ou_a")
	if err != nil {
		t.Fatalf("EnsureOwnerRev 第二次：%v", err)
	}
	if rev != 0 {
		t.Fatalf("读 rev 不该有副作用，第二次仍应为 0，得到 %d", rev)
	}
}

func TestListItemsIsolatesOwnersAndPaginates(t *testing.T) {
	st, ctx := newStore(t)
	if err := st.EnsurePerson(ctx, "ou_a", "甲", 1); err != nil {
		t.Fatal(err)
	}
	if err := st.EnsurePerson(ctx, "ou_b", "乙", 1); err != nil {
		t.Fatal(err)
	}
	insertItem(t, st, "ou_a", 1, "private", "h1")
	insertItem(t, st, "ou_a", 2, "shared", "h2")
	insertItem(t, st, "ou_a", 3, "pending", "h3")
	insertItem(t, st, "ou_b", 4, "private", "h4")

	page, err := st.ListItems(ctx, "ou_a", "", 0, 2)
	if err != nil {
		t.Fatalf("ListItems：%v", err)
	}
	if len(page) != 2 {
		t.Fatalf("第一页要 2 条，得到 %d", len(page))
	}
	if page[0].Rev != 3 || page[1].Rev != 2 {
		t.Fatalf("按 rev 倒序，得到 %d/%d", page[0].Rev, page[1].Rev)
	}
	next, err := st.ListItems(ctx, "ou_a", "", page[1].Rev, 2)
	if err != nil {
		t.Fatalf("翻页：%v", err)
	}
	if len(next) != 1 || next[0].Rev != 1 {
		t.Fatalf("第二页应只剩 rev=1，得到 %+v", next)
	}
	only, err := st.ListItems(ctx, "ou_a", "shared", 0, 10)
	if err != nil {
		t.Fatalf("按状态过滤：%v", err)
	}
	if len(only) != 1 || only[0].State != "shared" {
		t.Fatalf("状态过滤不对：%+v", only)
	}
}

func TestItemsSinceIncludesTombstones(t *testing.T) {
	st, ctx := newStore(t)
	if err := st.EnsurePerson(ctx, "ou_a", "甲", 1); err != nil {
		t.Fatal(err)
	}
	insertItem(t, st, "ou_a", 1, "private", "h1")
	insertItem(t, st, "ou_a", 2, "rejected", "h2")
	items, err := st.ItemsSince(ctx, "ou_a", 1, 10)
	if err != nil {
		t.Fatalf("ItemsSince：%v", err)
	}
	if len(items) != 1 || items[0].State != "rejected" {
		t.Fatalf("增量同步必须带上 rejected 墓碑，得到 %+v", items)
	}
}

func TestCountActiveOnlyCountsPrivateAndShared(t *testing.T) {
	st, ctx := newStore(t)
	if err := st.EnsurePerson(ctx, "ou_a", "甲", 1); err != nil {
		t.Fatal(err)
	}
	insertItem(t, st, "ou_a", 1, "private", "h1")
	insertItem(t, st, "ou_a", 2, "shared", "h2")
	insertItem(t, st, "ou_a", 3, "pending", "h3")
	insertItem(t, st, "ou_a", 4, "rejected", "h4")
	count, err := st.CountActive(ctx, "ou_a")
	if err != nil {
		t.Fatalf("CountActive：%v", err)
	}
	if count != 2 {
		t.Fatalf("只有 private+shared 计入上限，应为 2，得到 %d", count)
	}
}

func TestGetItemNotFound(t *testing.T) {
	st, ctx := newStore(t)
	_, err := st.GetItem(ctx, "00000000-0000-0000-0000-000000000000")
	if err != ErrNotFound {
		t.Fatalf("不存在的 id 应返回 ErrNotFound，得到 %v", err)
	}
}
