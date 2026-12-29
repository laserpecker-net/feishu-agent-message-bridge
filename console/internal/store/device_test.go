package store

import (
	"errors"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
)

func TestUpsertMachineEmptyAccountSucceeds(t *testing.T) {
	st, ctx := newStore(t)
	// 空账户只有 person，还没有 owner_rev；首次同步写 machine 不能因为 last_rev 非空约束失败。
	if err := st.EnsurePerson(ctx, "ou_empty", "新人", 1); err != nil {
		t.Fatalf("EnsurePerson：%v", err)
	}
	if err := st.UpsertMachine(ctx, "ou_empty", "laptop", []string{"web"}, 2); err != nil {
		t.Fatalf("空账户首次写 machine 应成功：%v", err)
	}
	var lastRev int64
	if err := st.Pool().QueryRow(ctx,
		`SELECT last_rev FROM machine WHERE open_id = 'ou_empty' AND label = 'laptop'`).Scan(&lastRev); err != nil {
		t.Fatalf("读 machine：%v", err)
	}
	if lastRev != 0 {
		t.Fatalf("空账户 last_rev 应为 0，得到 %d", lastRev)
	}
	rev, err := st.CurrentRev(ctx, "ou_empty")
	if err != nil || rev != 0 {
		t.Fatalf("空账户当前 rev 应为 0，得到 %d / %v", rev, err)
	}
	items, err := st.ItemsSinceForDevice(ctx, "ou_empty", 0, 500)
	if err != nil {
		t.Fatalf("空账户增量同步：%v", err)
	}
	if len(items) != 0 {
		t.Fatalf("空账户首次同步应返回空列表，得到 %d 条", len(items))
	}
}

func TestGetItemForOwnerRejectsOtherUsers(t *testing.T) {
	st, ctx := newStore(t)
	if err := st.EnsurePerson(ctx, "ou_a", "甲", 1); err != nil {
		t.Fatal(err)
	}
	if err := st.EnsurePerson(ctx, "ou_b", "乙", 1); err != nil {
		t.Fatal(err)
	}
	id := insertItem(t, st, "ou_a", 1, "private", "owner-hash")
	if _, err := st.GetItemForOwner(ctx, "ou_a", id); err != nil {
		t.Fatalf("本人条目应可查：%v", err)
	}
	if _, err := st.GetItemForOwner(ctx, "ou_b", id); !errors.Is(err, ErrNotFound) {
		t.Fatalf("别人的条目必须当不存在，得到 %v", err)
	}
}

func TestDueOutboxClaimsOnlyOnce(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatalf("Mark：%v", err)
	}
	first, err := st.DueOutbox(ctx, 10, 20)
	if err != nil || len(first) != 1 {
		t.Fatalf("首次领取应有 1 条，得到 %d / %v", len(first), err)
	}
	second, err := st.DueOutbox(ctx, 10, 20)
	if err != nil {
		t.Fatal(err)
	}
	if len(second) != 0 {
		t.Fatalf("同一行在领取 TTL 内不能被第二个 worker 拿到，得到 %d 条", len(second))
	}
	third, err := st.DueOutbox(ctx, 10+outboxClaimTTLMS+1, 20)
	if err != nil {
		t.Fatal(err)
	}
	if len(third) != 1 {
		t.Fatalf("领取超时后应重新可取，得到 %d 条", len(third))
	}
}

func TestLateShareAfterUnshareKeepsRemoteIDAndCompensates(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatalf("共享：%v", err)
	}
	rows, err := st.DueOutbox(ctx, 10, 20)
	if err != nil || len(rows) != 1 || rows[0].Op != "share" {
		t.Fatalf("应取出 1 条共享任务：%+v / %v", rows, err)
	}
	// 投递在途时用户撤回：在途行必须保留，否则迟到的远端 ID 会丢。
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 11); err != nil {
		t.Fatalf("撤回：%v", err)
	}
	list, err := st.ListItems(ctx, "ou_a", "private", 0, 20)
	if err != nil || len(list) != 1 || list[0].KSState != "revoking" {
		t.Fatalf("本地 private 不能掩盖团队库仍在撤回：%v %v", list, err)
	}
	var outboxCount int
	if err := st.Pool().QueryRow(ctx,
		`SELECT COUNT(*) FROM ks_outbox WHERE item_id = $1::uuid`, id).Scan(&outboxCount); err != nil {
		t.Fatal(err)
	}
	if outboxCount != 1 {
		t.Fatalf("在途共享行不能被清掉，outbox=%d", outboxCount)
	}
	var state string
	if err := st.Pool().QueryRow(ctx,
		`SELECT ks_state FROM ks_link WHERE item_id = $1::uuid`, id).Scan(&state); err != nil {
		t.Fatal(err)
	}
	if state != "revoking" {
		t.Fatalf("意图已撤回，ks_link 应为 revoking，得到 %s", state)
	}
	// 迟到的成功：保留远端 ID，并补一条带该 ID 的 revoke。
	if err := st.CompleteShare(ctx, rows[0].ID, id, "k-late", 12); err != nil {
		t.Fatalf("迟到完成应成功：%v", err)
	}
	var ksID, revokePayload string
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatalf("读 ks_link：%v", err)
	}
	if ksID != "k-late" || state != "revoking" {
		t.Fatalf("远端 ID 与撤回意图都要保留：ks_id=%s state=%s", ksID, state)
	}
	if err := st.Pool().QueryRow(ctx,
		`SELECT op || ':' || (payload_json->>'ks_id') FROM ks_outbox WHERE item_id = $1::uuid`, id).
		Scan(&revokePayload); err != nil {
		t.Fatalf("应补一条撤回：%v", err)
	}
	if revokePayload != "revoke:k-late" {
		t.Fatalf("补偿撤回应带远端 ID，得到 %s", revokePayload)
	}
	revokes, err := st.DueOutbox(ctx, 12, 20)
	if err != nil || len(revokes) != 1 || revokes[0].Op != "revoke" {
		t.Fatalf("应能取出补偿撤回：%+v / %v", revokes, err)
	}
	// 只有远端确认不存在（撤回成功/404）后才允许删除链接行。
	if err := st.CompleteRevoke(ctx, revokes[0].ID, id); err != nil {
		t.Fatalf("撤回完成：%v", err)
	}
	var links, outbox int
	if err := st.Pool().QueryRow(ctx, `SELECT COUNT(*) FROM ks_link WHERE item_id = $1::uuid`, id).Scan(&links); err != nil {
		t.Fatal(err)
	}
	if err := st.Pool().QueryRow(ctx, `SELECT COUNT(*) FROM ks_outbox WHERE item_id = $1::uuid`, id).Scan(&outbox); err != nil {
		t.Fatal(err)
	}
	if links != 0 || outbox != 0 {
		t.Fatalf("确认撤回后应收尾，links=%d outbox=%d", links, outbox)
	}
}

func TestLateRevokeAfterReshareTriggersNewShare(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatalf("共享：%v", err)
	}
	shares, err := st.DueOutbox(ctx, 10, 20)
	if err != nil || len(shares) != 1 {
		t.Fatalf("取共享任务：%+v / %v", shares, err)
	}
	if err := st.CompleteShare(ctx, shares[0].ID, id, "k-1", 11); err != nil {
		t.Fatalf("共享完成：%v", err)
	}
	// 撤回在途时用户又点共享。
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 12); err != nil {
		t.Fatalf("撤回：%v", err)
	}
	revokes, err := st.DueOutbox(ctx, 12, 20)
	if err != nil || len(revokes) != 1 || revokes[0].Op != "revoke" {
		t.Fatalf("应取出撤回：%+v / %v", revokes, err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 13); err != nil {
		t.Fatalf("再次共享：%v", err)
	}
	// 迟到的撤回成功：远端已确认没有，必须重新排共享，不能让用户看到"已撤回"。
	if err := st.CompleteRevoke(ctx, revokes[0].ID, id); err != nil {
		t.Fatalf("撤回完成：%v", err)
	}
	var ksID, state, op string
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatalf("读 ks_link：%v", err)
	}
	if ksID != "" || state != "pending" {
		t.Fatalf("撤回确认后应清掉旧远端 ID 并待重投：ks_id=%s state=%s", ksID, state)
	}
	if err := st.Pool().QueryRow(ctx,
		`SELECT op FROM ks_outbox WHERE item_id = $1::uuid`, id).Scan(&op); err != nil {
		t.Fatalf("应重新排共享：%v", err)
	}
	if op != "share" {
		t.Fatalf("应排 share，得到 %s", op)
	}
	shares2, err := st.DueOutbox(ctx, 14, 20)
	if err != nil || len(shares2) != 1 {
		t.Fatalf("取补偿共享：%+v / %v", shares2, err)
	}
	if err := st.CompleteShare(ctx, shares2[0].ID, id, "k-2", 15); err != nil {
		t.Fatalf("补偿共享完成：%v", err)
	}
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatal(err)
	}
	if ksID != "k-2" || state != "ok" {
		t.Fatalf("最终应恢复共享：ks_id=%s state=%s", ksID, state)
	}
}

// 请求超时（结果不确定）后用户撤回：未完成的共享行必须保留，重试拿到远端 ID 后再补偿撤回。
func TestUncertainShareSurvivesUnshareAndCompensates(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatal(err)
	}
	rows, err := st.DueOutbox(ctx, 10, 20)
	if err != nil || len(rows) != 1 {
		t.Fatalf("取共享：%+v / %v", rows, err)
	}
	// 模拟请求超时：远端可能已经写入，但本地还不知道。
	if err := st.FailOutbox(ctx, rows[0].ID, id, "transport", 1, 40, false); err != nil {
		t.Fatalf("记超时：%v", err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 11); err != nil {
		t.Fatalf("撤回：%v", err)
	}
	var op string
	var attempts int
	if err := st.Pool().QueryRow(ctx,
		`SELECT op, attempts FROM ks_outbox WHERE id = $1::uuid`, rows[0].ID).Scan(&op, &attempts); err != nil {
		t.Fatalf("不确定的共享行不能被删：%v", err)
	}
	if op != "share" || attempts != 1 {
		t.Fatalf("应保留原共享行与原尝试数，得到 op=%s attempts=%d", op, attempts)
	}
	var state string
	var ksID *string
	if err := st.Pool().QueryRow(ctx,
		`SELECT ks_state, ks_id FROM ks_link WHERE item_id = $1::uuid`, id).Scan(&state, &ksID); err != nil {
		t.Fatalf("链接行不能被删：%v", err)
	}
	if state != "revoking" || ksID != nil {
		t.Fatalf("应记撤回意图且不伪造远端 ID：state=%s ks_id=%v", state, ksID)
	}
	// 同一个 outbox id 重试，成功后补一条带该 ID 的撤回。
	retry, err := st.DueOutbox(ctx, 40, 20)
	if err != nil || len(retry) != 1 || retry[0].ID != rows[0].ID {
		t.Fatalf("应重试同一条共享：%+v / %v", retry, err)
	}
	if err := st.CompleteShare(ctx, retry[0].ID, id, "k-late", 41); err != nil {
		t.Fatalf("迟到成功：%v", err)
	}
	var revokeKsID string
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(payload_json->>'ks_id', '') FROM ks_outbox
         WHERE item_id = $1::uuid AND op = 'revoke'`, id).Scan(&revokeKsID); err != nil {
		t.Fatalf("应补撤回：%v", err)
	}
	if revokeKsID != "k-late" {
		t.Fatalf("补偿撤回要指向真实远端 ID，得到 %q", revokeKsID)
	}
	revokes, err := st.DueOutbox(ctx, 41, 20)
	if err != nil || len(revokes) != 1 || revokes[0].Op != "revoke" {
		t.Fatalf("取补偿撤回：%+v / %v", revokes, err)
	}
	if err := st.CompleteRevoke(ctx, revokes[0].ID, id); err != nil {
		t.Fatalf("撤回完成：%v", err)
	}
	var outbox, links int
	if err := st.Pool().QueryRow(ctx, `SELECT COUNT(*) FROM ks_outbox WHERE item_id = $1::uuid`, id).Scan(&outbox); err != nil {
		t.Fatal(err)
	}
	if err := st.Pool().QueryRow(ctx, `SELECT COUNT(*) FROM ks_link WHERE item_id = $1::uuid`, id).Scan(&links); err != nil {
		t.Fatal(err)
	}
	if outbox != 0 || links != 0 {
		t.Fatalf("确认撤回后应收尾：outbox=%d links=%d", outbox, links)
	}
}

// 反向：撤回超时（结果不确定）后用户又共享，撤回行不能被重新共享取消；先撤旧副本再投新共享。
func TestUncertainRevokeSurvivesReshare(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatal(err)
	}
	shares, err := st.DueOutbox(ctx, 10, 20)
	if err != nil || len(shares) != 1 {
		t.Fatalf("取共享：%+v / %v", shares, err)
	}
	if err := st.CompleteShare(ctx, shares[0].ID, id, "k-1", 11); err != nil {
		t.Fatal(err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 12); err != nil {
		t.Fatal(err)
	}
	revokes, err := st.DueOutbox(ctx, 12, 20)
	if err != nil || len(revokes) != 1 || revokes[0].Op != "revoke" {
		t.Fatalf("取撤回：%+v / %v", revokes, err)
	}
	if err := st.FailOutbox(ctx, revokes[0].ID, id, "transport", 1, 42, false); err != nil {
		t.Fatalf("记超时：%v", err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 13); err != nil {
		t.Fatalf("重新共享：%v", err)
	}
	var revokeCount int
	if err := st.Pool().QueryRow(ctx,
		`SELECT COUNT(*) FROM ks_outbox WHERE item_id = $1::uuid AND op = 'revoke'`, id).Scan(&revokeCount); err != nil {
		t.Fatal(err)
	}
	if revokeCount != 1 {
		t.Fatalf("不确定的撤回行不能被重新共享取消，得到 %d 条", revokeCount)
	}
	// 队头必须是旧撤回，不能把新共享先投出去。
	head, err := st.DueOutbox(ctx, 42, 20)
	if err != nil || len(head) != 1 || head[0].ID != revokes[0].ID || head[0].Op != "revoke" {
		t.Fatalf("应优先重试旧撤回：%+v / %v", head, err)
	}
	if err := st.CompleteRevoke(ctx, head[0].ID, id); err != nil {
		t.Fatalf("旧撤回完成：%v", err)
	}
	// 旧副本确认消失后，保留下来的共享行接上，最终落到 k-2。
	next, err := st.DueOutbox(ctx, 43, 20)
	if err != nil || len(next) != 1 || next[0].Op != "share" {
		t.Fatalf("应继续投新共享：%+v / %v", next, err)
	}
	if err := st.CompleteShare(ctx, next[0].ID, id, "k-2", 44); err != nil {
		t.Fatal(err)
	}
	var ksID, state string
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatal(err)
	}
	if ksID != "k-2" || state != "ok" {
		t.Fatalf("最终应共享 k-2：ks_id=%s state=%s", ksID, state)
	}
}

// 迟到撤回只能清自己撤的那个 ks_id；后来成功共享的 k2 不能被清掉。
func TestLateRevokeDoesNotClobberLaterShare(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatal(err)
	}
	shares, _ := st.DueOutbox(ctx, 10, 20)
	if err := st.CompleteShare(ctx, shares[0].ID, id, "k-1", 11); err != nil {
		t.Fatal(err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 12); err != nil {
		t.Fatal(err)
	}
	revokes, _ := st.DueOutbox(ctx, 12, 20)
	if len(revokes) != 1 {
		t.Fatalf("取撤回：%+v", revokes)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 13); err != nil {
		t.Fatal(err)
	}
	var shareID string
	if err := st.Pool().QueryRow(ctx,
		`SELECT id::text FROM ks_outbox WHERE item_id = $1::uuid AND op = 'share'`, id).Scan(&shareID); err != nil {
		t.Fatal(err)
	}
	// 模拟旧撤回还没回来，新共享已经成功。
	if err := st.CompleteShare(ctx, shareID, id, "k-2", 14); err != nil {
		t.Fatalf("新共享完成：%v", err)
	}
	if err := st.CompleteRevoke(ctx, revokes[0].ID, id); err != nil {
		t.Fatalf("迟到撤回：%v", err)
	}
	var ksID, state string
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatal(err)
	}
	if ksID != "k-2" || state != "ok" {
		t.Fatalf("迟到撤回清掉了 k-2：ks_id=%s state=%s", ksID, state)
	}
	var newShares int
	if err := st.Pool().QueryRow(ctx,
		`SELECT COUNT(*) FROM ks_outbox WHERE item_id = $1::uuid AND op = 'share'`, id).Scan(&newShares); err != nil {
		t.Fatal(err)
	}
	if newShares != 0 {
		t.Fatalf("k-2 还在，不该再排共享：%d", newShares)
	}
	// 旧共享行的迟到完成（行还在）也不能覆盖 k-2；即使当前已进入撤回。
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 16); err != nil {
		t.Fatal(err)
	}
	var staleID string
	if err := st.Pool().QueryRow(ctx,
		`INSERT INTO ks_outbox (id, item_id, op, payload_json, next_at_ms, created_ms)
         VALUES (gen_random_uuid(), $1::uuid, 'share',
                 jsonb_build_object('ks_id', 'k-1', 'share_at_ms', 10), 5, 5)
         RETURNING id::text`, id).Scan(&staleID); err != nil {
		t.Fatalf("插旧共享行：%v", err)
	}
	if err := st.CompleteShare(ctx, staleID, id, "k-1", 17); err != nil {
		t.Fatalf("迟到共享重放：%v", err)
	}
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatal(err)
	}
	if ksID != "k-2" || state != "revoking" {
		t.Fatalf("迟到共享覆盖了 k-2：ks_id=%s state=%s", ksID, state)
	}
	// 行已丢失的过期重放同样幂等。
	const missing = "00000000-0000-0000-0000-000000000000"
	if err := st.CompleteRevoke(ctx, missing, id); err != nil {
		t.Fatalf("过期撤回重放应幂等：%v", err)
	}
	if err := st.CompleteShare(ctx, missing, id, "k-1", 15); err != nil {
		t.Fatalf("过期共享重放应幂等：%v", err)
	}
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatal(err)
	}
	if ksID != "k-2" || state != "revoking" {
		t.Fatalf("过期重放改动了当前撤回：ks_id=%s state=%s", ksID, state)
	}
}

// 同一 item 只允许最早的一条意图在途，旧行未完成时新行不能并发投递。
func TestDueOutboxSerializesPerItem(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatal(err)
	}
	first, err := st.DueOutbox(ctx, 10, 20)
	if err != nil || len(first) != 1 {
		t.Fatalf("取第一条：%+v / %v", first, err)
	}
	// 在第一条在途时撤回再共享，制造同一 item 的第二条意图。
	if _, err := st.Mark(ctx, id, "ou_a", "unshare", "", 11); err != nil {
		t.Fatal(err)
	}
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 12); err != nil {
		t.Fatal(err)
	}
	second, err := st.DueOutbox(ctx, 13, 20)
	if err != nil {
		t.Fatal(err)
	}
	if len(second) != 0 {
		t.Fatalf("旧行在途时不能并发投递新行：%+v", second)
	}
	if err := st.CompleteShare(ctx, first[0].ID, id, "k-1", 14); err != nil {
		t.Fatal(err)
	}
	// 旧行完成后，用户最终意图仍是共享，旧结果正好就是它，不需要再排一条。
	third, err := st.DueOutbox(ctx, 14, 20)
	if err != nil {
		t.Fatal(err)
	}
	if len(third) != 0 {
		t.Fatalf("旧行完成后不应留下重复共享：%+v", third)
	}
	var ksID, state string
	if err := st.Pool().QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state FROM ks_link WHERE item_id = $1::uuid`, id).
		Scan(&ksID, &state); err != nil {
		t.Fatal(err)
	}
	if ksID != "k-1" || state != "ok" {
		t.Fatalf("旧共享应直接满足当前意图：ks_id=%s state=%s", ksID, state)
	}
}

func TestGetItemForOwnerRejectsMalformedUUID(t *testing.T) {
	st, ctx := newStore(t)
	if err := st.EnsurePerson(ctx, "ou_a", "甲", 1); err != nil {
		t.Fatal(err)
	}
	_, err := st.GetItemForOwner(ctx, "ou_a", "not-a-uuid")
	var pgErr *pgconn.PgError
	if !errors.As(err, &pgErr) || pgErr.Code != "22P02" {
		t.Fatalf("非法 UUID 应原样暴露 22P02 供 HTTP 层分类，得到 %v", err)
	}
}

func TestReferenceConflictAndForgetReplay(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	if err := st.EnsurePerson(ctx, "ou_a", "A", 1); err != nil {
		t.Fatal(err)
	}
	in := DeviceItem{ClientRef: "stable-1", Text: "first", TextHash: "h1", Name: "demo", Kind: "fact", Expose: "say", State: "private"}
	item, created, err := st.UpsertDeviceItem(ctx, "ou_a", in, 2)
	if err != nil || !created {
		t.Fatalf("创建失败 %v", err)
	}
	for i := 0; i < 2; i++ {
		if _, err := st.Mark(ctx, item.ID, "ou_a", "forget", "", 3); err != nil {
			t.Fatal(err)
		}
	}
	if rows, err := st.DecisionsForItem(ctx, item.ID); err != nil || len(rows) != 1 {
		t.Fatalf("审计应恰好一条 %v %v", rows, err)
	}
	in.Text, in.TextHash = "second", "h2"
	if _, _, err := st.UpsertDeviceItem(ctx, "ou_a", in, 4); !errors.Is(err, ErrReferenceConflict) {
		t.Fatalf("复用旧编号应报告冲突 %v", err)
	}
	in.ClientRef = "stable-2"
	if fresh, created, err := st.UpsertDeviceItem(ctx, "ou_a", in, 5); err != nil || !created || fresh.ID == item.ID {
		t.Fatalf("新引用应独立创建 %v", err)
	}
}

func TestReshareBeforeRevokeClaimKeepsOldRemoteTarget(t *testing.T) {
	st, ctx := newStoreWithSchema(t)
	id := insertPending(t, st)
	if _, err := st.Mark(ctx, id, "ou_a", "confirm_shared", "", 10); err != nil {
		t.Fatal(err)
	}
	rows, err := st.DueOutbox(ctx, 10, 1)
	if err != nil || len(rows) != 1 {
		t.Fatalf("%v %v", rows, err)
	}
	if err := st.CompleteShare(ctx, rows[0].ID, id, "old-copy", 11); err != nil {
		t.Fatal(err)
	}
	for _, action := range []string{"unshare", "confirm_shared"} {
		if _, err := st.Mark(ctx, id, "ou_a", action, "", 12); err != nil {
			t.Fatal(err)
		}
	}
	rows, err = st.DueOutbox(ctx, 12, 20)
	if err != nil || len(rows) != 1 || rows[0].Op != "revoke" {
		t.Fatalf("旧副本尚未撤回 %v %v", rows, err)
	}
	if err := st.CompleteRevoke(ctx, rows[0].ID, id); err != nil {
		t.Fatal(err)
	}
	rows, err = st.DueOutbox(ctx, 13, 20)
	if err != nil || len(rows) != 1 || rows[0].Op != "share" {
		t.Fatalf("应接续新共享 %v %v", rows, err)
	}
}
