package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"

	"feishu.local/console/internal/items"
)

// Mark 执行一次标记：改状态 + rev++ + 追加审计，并在需要时排 KS 投递。
//
// 全部在一个事务里完成；并发点两次同一动作，第二次会拿到 items.ErrInvalidTransition
// （状态机不允许），不会产生第二条审计——"重复点击不出第二份数据"就是这个实现。
//
// 调用方必须已经 EnsureOwnerRev 过（保证 owner_rev 行存在）。
func (s *Store) Mark(ctx context.Context, itemID, actor, actionRaw, note string, nowMS int64) (*Item, error) {
	action, err := items.ParseAction(actionRaw)
	if err != nil {
		return nil, err
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return nil, fmt.Errorf("开标记事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	item, err := lockItemTx(ctx, tx, itemID)
	if err != nil {
		return nil, err
	}
	if item.OwnerOpenID != actor {
		// 别人的条目一律当不存在：不泄露"存在但没权限"。
		return nil, ErrNotFound
	}
	// 忘掉的成功回包丢失后，只有在同一账号的同一条目已被拒绝时才幂等成功。
	if action == items.Forget && item.State == string(items.Rejected) {
		return item, nil
	}
	next, err := items.Apply(items.State(item.State), action)
	if err != nil {
		return nil, err
	}

	if _, err := tx.Exec(ctx,
		`INSERT INTO owner_rev (open_id, rev) VALUES ($1, 0) ON CONFLICT (open_id) DO NOTHING`, actor); err != nil {
		return nil, fmt.Errorf("确保 owner_rev 存在：%w", err)
	}
	var rev int64
	if err := tx.QueryRow(ctx,
		`UPDATE owner_rev SET rev = rev + 1 WHERE open_id = $1 RETURNING rev`, actor).Scan(&rev); err != nil {
		return nil, fmt.Errorf("推进 rev：%w", err)
	}
	if _, err := tx.Exec(ctx,
		`UPDATE item SET state = $2, rev = $3, updated_ms = $4 WHERE id = $1::uuid`,
		itemID, string(next), rev, nowMS); err != nil {
		return nil, fmt.Errorf("改状态：%w", err)
	}
	if _, err := tx.Exec(ctx,
		`INSERT INTO decision (id, item_id, actor_open_id, action, before_state, after_state, note, at_ms)
         VALUES (gen_random_uuid(), $1::uuid, $2, $3, $4, $5, $6, $7)`,
		itemID, actor, string(action), item.State, string(next), note, nowMS); err != nil {
		return nil, fmt.Errorf("写审计：%w", err)
	}

	wasShared := items.State(item.State) == items.Shared
	nowShared := next == items.Shared
	switch {
	case !wasShared && nowShared:
		if err := enqueueShare(ctx, tx, item, nowMS); err != nil {
			return nil, err
		}
	case wasShared && !nowShared:
		if err := enqueueRevoke(ctx, tx, itemID, nowMS); err != nil {
			return nil, err
		}
	}

	if err := tx.Commit(ctx); err != nil {
		return nil, fmt.Errorf("提交标记事务：%w", err)
	}
	updated := *item
	updated.State = string(next)
	updated.Rev = rev
	updated.UpdatedMS = nowMS
	return &updated, nil
}

func lockItemTx(ctx context.Context, tx pgx.Tx, itemID string) (*Item, error) {
	row := tx.QueryRow(ctx, `SELECT `+itemColumns+` FROM item WHERE id = $1::uuid FOR UPDATE`, itemID)
	item, err := scanItem(row)
	if err != nil {
		return nil, err
	}
	return item, nil
}

// enqueueShare 把"共享这条"排进 outbox；投递由后台 worker 做（接口立即返回）。
//
// 只取消**从未尝试过**的排队意图：已领取或已尝试过的行代表远端可能已经生效，
// 删掉它会让迟到的响应失去落点。同一条共享已有在途/不确定行时不再重复插入。
func enqueueShare(ctx context.Context, tx pgx.Tx, item *Item, nowMS int64) error {
	payload, err := json.Marshal(map[string]any{
		"item_id":       item.ID,
		"owner_open_id": item.OwnerOpenID,
		"kind":          item.Kind,
		"text":          item.Text,
		"name":          item.Name,
		"expose":        item.Expose,
		// share_at_ms 是本次共享意图的生成时间：较晚的意图才算"更新"，迟到结果不能覆盖它。
		"share_at_ms": nowMS,
	})
	if err != nil {
		return fmt.Errorf("序列化共享载荷：%w", err)
	}
	// 保留已记录的 ks_id：远端可能还存在（撤回在途/结果不确定），重新分享不能把线索抹掉。
	if _, err := tx.Exec(ctx,
		`INSERT INTO ks_link (item_id, ks_state, shared_at_ms, last_error)
         VALUES ($1::uuid, 'pending', $2, '')
         ON CONFLICT (item_id) DO UPDATE SET ks_state = 'pending', shared_at_ms = $2, last_error = ''`,
		item.ID, nowMS); err != nil {
		return fmt.Errorf("写 ks_link：%w", err)
	}
	if _, err := tx.Exec(ctx,
		`DELETE FROM ks_outbox WHERE item_id = $1::uuid AND op = 'share' AND claimed_at_ms IS NULL AND attempts = 0`,
		item.ID); err != nil {
		return fmt.Errorf("清旧投递：%w", err)
	}
	var queued bool
	if err := tx.QueryRow(ctx,
		`SELECT EXISTS (SELECT 1 FROM ks_outbox WHERE item_id = $1::uuid AND op = 'share')`,
		item.ID).Scan(&queued); err != nil {
		return fmt.Errorf("查共享队列：%w", err)
	}
	if queued {
		return nil
	}
	if _, err := tx.Exec(ctx,
		`INSERT INTO ks_outbox (id, item_id, op, payload_json, next_at_ms, created_ms)
         VALUES (gen_random_uuid(), $1::uuid, 'share', $2::jsonb, $3, $3)`,
		item.ID, payload, nowMS); err != nil {
		return fmt.Errorf("排共享投递：%w", err)
	}
	return nil
}

// enqueueRevoke 撤回共享：从未尝试过的排队意图可以直接取消；已投递或结果不确定的必须保留/补偿。
//
// 没有已知远端 ID 且共享/撤回可能已生效时，只记 revoking 意图，等完成函数拿到 ID 后补撤回。
func enqueueRevoke(ctx context.Context, tx pgx.Tx, itemID string, nowMS int64) error {
	var ksID *string
	err := tx.QueryRow(ctx, `SELECT ks_id FROM ks_link WHERE item_id = $1::uuid FOR UPDATE`, itemID).Scan(&ksID)
	hasLink := true
	if errors.Is(err, pgx.ErrNoRows) {
		hasLink = false
	} else if err != nil {
		return fmt.Errorf("读 ks_link：%w", err)
	}
	// 未尝试过的行（attempts=0 且未领取）是安全的取消对象；已尝试的行一律保留。
	if _, err := tx.Exec(ctx,
		`DELETE FROM ks_outbox WHERE item_id = $1::uuid AND claimed_at_ms IS NULL AND attempts = 0`,
		itemID); err != nil {
		return fmt.Errorf("清旧投递：%w", err)
	}
	var uncertain bool
	if err := tx.QueryRow(ctx,
		`SELECT EXISTS (SELECT 1 FROM ks_outbox WHERE item_id = $1::uuid
                        AND (attempts > 0 OR claimed_at_ms IS NOT NULL))`,
		itemID).Scan(&uncertain); err != nil {
		return fmt.Errorf("查不确定投递：%w", err)
	}
	if hasLink && ksID != nil && *ksID != "" {
		var owner string
		if err := tx.QueryRow(ctx, `SELECT owner_open_id FROM item WHERE id = $1::uuid`, itemID).Scan(&owner); err != nil {
			return fmt.Errorf("读条目归属：%w", err)
		}
		return ensureRevoke(ctx, tx, itemID, owner, *ksID, nowMS)
	}
	if uncertain {
		// 没有远端 ID，但请求可能已经生效：保留不确定行，等它完成后再补偿撤回。
		if _, err := tx.Exec(ctx,
			`INSERT INTO ks_link (item_id, ks_state) VALUES ($1::uuid, 'revoking')
             ON CONFLICT (item_id) DO UPDATE SET ks_state = 'revoking', last_error = ''`, itemID); err != nil {
			return fmt.Errorf("记撤回意图：%w", err)
		}
		return nil
	}
	// 确认从未送达 KS：撤掉链接记录即可（KS 上什么都没有）。
	if _, err := tx.Exec(ctx, `DELETE FROM ks_link WHERE item_id = $1::uuid`, itemID); err != nil {
		return fmt.Errorf("清未投递的 ks_link：%w", err)
	}
	return nil
}

// ensureRevoke 保证队列里有一条针对**这个 ks_id** 的撤回；同 ID 已有行时不重复插入。
// 旧的未尝试撤回先清掉；已尝试/在途的旧行保留，由完成函数按 ks_id 对账。
func ensureRevoke(ctx context.Context, tx pgx.Tx, itemID, owner, ksID string, nowMS int64) error {
	if _, err := tx.Exec(ctx,
		`DELETE FROM ks_outbox WHERE item_id = $1::uuid
           AND claimed_at_ms IS NULL AND attempts = 0
           AND (op = 'revoke' OR op = 'share')`, itemID); err != nil {
		return fmt.Errorf("清旧投递：%w", err)
	}
	var exists bool
	if err := tx.QueryRow(ctx,
		`SELECT EXISTS (SELECT 1 FROM ks_outbox
                        WHERE item_id = $1::uuid AND op = 'revoke'
                          AND payload_json->>'ks_id' = $2)`, itemID, ksID).Scan(&exists); err != nil {
		return fmt.Errorf("查撤回队列：%w", err)
	}
	if !exists {
		payload, err := json.Marshal(map[string]any{"ks_id": ksID, "item_id": itemID, "owner_open_id": owner})
		if err != nil {
			return fmt.Errorf("序列化撤回载荷：%w", err)
		}
		if _, err := tx.Exec(ctx,
			`INSERT INTO ks_outbox (id, item_id, op, payload_json, next_at_ms, created_ms)
             VALUES (gen_random_uuid(), $1::uuid, 'revoke', $2::jsonb, $3, $3)`,
			itemID, payload, nowMS); err != nil {
			return fmt.Errorf("排撤回投递：%w", err)
		}
	}
	if _, err := tx.Exec(ctx,
		`UPDATE ks_link SET ks_state = 'revoking', last_error = '' WHERE item_id = $1::uuid`,
		itemID); err != nil {
		return fmt.Errorf("记撤回意图：%w", err)
	}
	return nil
}
