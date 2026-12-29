package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"

	"feishu.local/console/internal/items"
)

// outboxClaimTTLMS 是一轮 worker 领取后允许执行的最长时间（20 条 × 8s 超时也够）。
// 超过后才允许别的 worker 重新领取，避免并发投递同一条意图。
const outboxClaimTTLMS int64 = 10 * 60 * 1000

// OutboxRow 是投递队列里的一行（payload 是 JSON 文本，由调用方解析）。
type OutboxRow struct {
	ID       string
	ItemID   string
	Op       string
	Payload  json.RawMessage
	Attempts int
}

// DueOutbox 原子领取"到点了"的投递任务。
//
// 同一个 item 只领取**最早创建**的一条，且该 item 没有别的未过期在途行：
// 共享/撤回是同一份远端副本上的顺序操作，旧行与新行并发投递会让迟到响应互相覆盖。
func (s *Store) DueOutbox(ctx context.Context, nowMS int64, limit int) ([]OutboxRow, error) {
	if limit <= 0 || limit > 100 {
		limit = 20
	}
	rows, err := s.pool.Query(ctx,
		`WITH due AS (
             SELECT o.id FROM ks_outbox o
             WHERE o.next_at_ms <= $1
               AND (o.claimed_at_ms IS NULL OR o.claimed_at_ms <= $1 - $3)
               AND NOT EXISTS (
                   SELECT 1 FROM ks_outbox p
                   WHERE p.item_id = o.item_id
                     AND (p.created_ms < o.created_ms
                          OR (p.created_ms = o.created_ms AND (p.op, p.id) < (o.op, o.id)))
               )
               AND NOT EXISTS (
                   SELECT 1 FROM ks_outbox c
                   WHERE c.item_id = o.item_id AND c.id <> o.id
                     AND c.claimed_at_ms IS NOT NULL
                     AND c.claimed_at_ms > $1 - $3
               )
             ORDER BY o.created_ms ASC, o.id ASC
             LIMIT $2
             FOR UPDATE SKIP LOCKED
         )
         UPDATE ks_outbox AS o SET claimed_at_ms = $1
         FROM due WHERE o.id = due.id
         RETURNING o.id::text, o.item_id::text, o.op, o.payload_json, o.attempts`,
		nowMS, limit, outboxClaimTTLMS)
	if err != nil {
		return nil, fmt.Errorf("取投递任务：%w", err)
	}
	defer rows.Close()
	out := make([]OutboxRow, 0, limit)
	for rows.Next() {
		var row OutboxRow
		if err := rows.Scan(&row.ID, &row.ItemID, &row.Op, &row.Payload, &row.Attempts); err != nil {
			return nil, err
		}
		out = append(out, row)
	}
	return out, rows.Err()
}

// CompleteShare 投递成功：在一个事务里记录远端 ID、删除本次在途行，并按**当前**意图对账。
//
// 行已不存在说明这是过期重放（更早的完成/取消已经处理过）：直接幂等返回，
// 绝不用旧结果改写当前 ks_link——否则迟到的 k1 会覆盖后来成功共享的 k2。
func (s *Store) CompleteShare(ctx context.Context, outboxID, itemID, ksID string, nowMS int64) error {
	if ksID == "" {
		return fmt.Errorf("共享完成但远端未返回 id，无法对账")
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("开共享完成事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	item, err := lockItemTx(ctx, tx, itemID)
	if err != nil {
		return err
	}
	currentID, linkState, sharedAt, err := lockLinkTx(ctx, tx, itemID, true, nowMS)
	if err != nil {
		return err
	}
	row, err := outboxRowTx(ctx, tx, outboxID)
	if err != nil {
		return err
	}
	if row == nil {
		return nil
	}
	if row.ItemID != itemID || row.Op != "share" {
		return fmt.Errorf("投递行与完成请求不一致：row=%s/%s", row.ItemID, row.Op)
	}
	shareAt := payloadShareAt(row.Payload)
	stale := currentID != "" && currentID != ksID &&
		((shareAt > 0 && sharedAt > 0 && shareAt < sharedAt) ||
			(shareAt == 0 && linkState == "ok"))
	if stale {
		// 这里已经记着另一次成功共享（k2），或本次是更早意图的迟到完成：
		// 只清掉自己的旧行，绝不用旧结果改写当前远端 ID。
		if err := deleteOutboxRowTx(ctx, tx, outboxID); err != nil {
			return err
		}
		return tx.Commit(ctx)
	}
	tag, err := tx.Exec(ctx,
		`UPDATE ks_link SET ks_id = $2, last_error = '', attempts = attempts + 1
         WHERE item_id = $1::uuid`, itemID, ksID)
	if err != nil {
		return fmt.Errorf("记录远端 id：%w", err)
	}
	if tag.RowsAffected() != 1 {
		return fmt.Errorf("记录远端 id 未命中 ks_link：%s", itemID)
	}
	if err := deleteOutboxRowTx(ctx, tx, outboxID); err != nil {
		return err
	}

	if items.State(item.State) == items.Shared {
		// 其它远端 ID 的撤回保留到确认。每个 item 的旧撤回排在新共享之前。
		if _, err := tx.Exec(ctx,
			`UPDATE ks_link SET ks_state = 'ok' WHERE item_id = $1::uuid`, itemID); err != nil {
			return fmt.Errorf("标记已共享：%w", err)
		}
	} else if err := ensureRevoke(ctx, tx, item.ID, item.OwnerOpenID, ksID, nowMS); err != nil {
		return err
	}

	if err := tx.Commit(ctx); err != nil {
		return fmt.Errorf("提交共享完成事务：%w", err)
	}
	return nil
}

// CompleteRevoke 撤回成功（含 404）：远端已确认这条 ks_id 不存在。
//
// 只允许清掉**本次撤回的那个 ks_id**。如果当前 ks_link 已经指向后来成功共享的 k2，
// 旧撤回迟到只能删自己的队列行，不能动 k2。行缺失（过期重放）同样幂等无操作。
func (s *Store) CompleteRevoke(ctx context.Context, outboxID, itemID string) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("开撤回完成事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	item, err := lockItemTx(ctx, tx, itemID)
	if err != nil {
		return err
	}
	currentID, _, _, err := lockLinkTx(ctx, tx, itemID, false, 0)
	if err != nil {
		return err
	}
	row, err := outboxRowTx(ctx, tx, outboxID)
	if err != nil {
		return err
	}
	if row == nil {
		return nil
	}
	if row.ItemID != itemID || row.Op != "revoke" {
		return fmt.Errorf("投递行与完成请求不一致：row=%s/%s", row.ItemID, row.Op)
	}
	revokedID := payloadKsID(row.Payload)
	if revokedID == "" {
		return fmt.Errorf("撤回行缺 ks_id：%s", outboxID)
	}
	if err := deleteOutboxRowTx(ctx, tx, outboxID); err != nil {
		return err
	}

	if currentID != "" && currentID != revokedID {
		// 撤回的是旧副本，当前链接已经指着后来成功共享的 k2：保留 k2。
		// 若用户此刻仍处于不共享状态，还要保证 k2 也有撤回意图。
		if items.State(item.State) != items.Shared {
			if err := ensureRevoke(ctx, tx, item.ID, item.OwnerOpenID, currentID, nowMSOf(item)); err != nil {
				return err
			}
		}
		return tx.Commit(ctx)
	}

	if items.State(item.State) == items.Shared {
		// 撤回的是当前副本，且用户又点了共享：远端已确认没有，清掉旧 ID 并保证有一条共享。
		nowMS := nowMSOf(item)
		if _, _, _, err := lockLinkTx(ctx, tx, itemID, true, nowMS); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx,
			`UPDATE ks_link SET ks_id = NULL, ks_state = 'pending', last_error = '' WHERE item_id = $1::uuid`,
			itemID); err != nil {
			return fmt.Errorf("重置 ks_link：%w", err)
		}
		hasShare, err := hasOutboxOp(ctx, tx, itemID, "share")
		if err != nil {
			return err
		}
		if !hasShare {
			if err := enqueueShare(ctx, tx, item, nowMS); err != nil {
				return err
			}
		}
	} else {
		// 用户不再要共享：远端已确认不存在，清掉未尝试的排队意图并删链接行。
		if _, err := tx.Exec(ctx,
			`DELETE FROM ks_outbox WHERE item_id = $1::uuid AND claimed_at_ms IS NULL AND attempts = 0`,
			itemID); err != nil {
			return fmt.Errorf("清旧投递：%w", err)
		}
		if _, err := tx.Exec(ctx, `DELETE FROM ks_link WHERE item_id = $1::uuid`, itemID); err != nil {
			return fmt.Errorf("删 ks_link：%w", err)
		}
	}

	if err := tx.Commit(ctx); err != nil {
		return fmt.Errorf("提交撤回完成事务：%w", err)
	}
	return nil
}

// FailOutbox 投递失败：可重试的退避重排；不可重试的标 failed 并出队（不再打扰）。
//
// 可重试失败里包含**结果不确定**（超时、5xx、本地记账失败）。这类行保留 attempts 并重新可领，
// 下一轮用同一个 outbox id（幂等键）重试；撤回不会只凭"claimed_at 为空"就把它当成没发过。
func (s *Store) FailOutbox(ctx context.Context, outboxID, itemID, lastError string,
	attempts, nextAtMS int64, permanent bool) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("开投递失败事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	item, err := lockItemTx(ctx, tx, itemID)
	if err != nil {
		return err
	}
	currentID, _, _, err := lockLinkTx(ctx, tx, itemID, false, 0)
	if err != nil {
		return err
	}
	row, err := outboxRowTx(ctx, tx, outboxID)
	if err != nil {
		return err
	}
	if row == nil {
		// 行已被完成/取消：失败回执是迟到的，不能拿它改 ks_link。
		return nil
	}
	if row.ItemID != itemID {
		return fmt.Errorf("投递行与失败请求不一致：row=%s", row.ItemID)
	}

	if !permanent {
		if err := updateOutboxFailureTx(ctx, tx, outboxID, lastError, attempts, nextAtMS, false); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx,
			`UPDATE ks_link SET last_error = $2, attempts = $3 WHERE item_id = $1::uuid`,
			itemID, lastError, attempts); err != nil {
			return fmt.Errorf("记 ks_link 错误：%w", err)
		}
		return tx.Commit(ctx)
	}

	if err := deleteOutboxRowTx(ctx, tx, outboxID); err != nil {
		return err
	}
	op := row.Op
	revokedID := payloadKsID(row.Payload)
	if op == "revoke" && revokedID != "" && currentID != "" && currentID != revokedID {
		// 撤回的是旧副本，当前已经共享了 k2：旧撤回失败不影响 k2。
		return tx.Commit(ctx)
	}
	if op == "revoke" {
		if items.State(item.State) == items.Shared {
			// 撤回失败但用户仍要共享：远端还在，恢复"已共享"。
			if _, err := tx.Exec(ctx,
				`UPDATE ks_link SET ks_state = 'ok', last_error = $2 WHERE item_id = $1::uuid`,
				itemID, lastError); err != nil {
				return fmt.Errorf("恢复已共享：%w", err)
			}
		} else if _, err := tx.Exec(ctx,
			`UPDATE ks_link SET ks_state = 'failed', last_error = $2, attempts = $3 WHERE item_id = $1::uuid`,
			itemID, lastError, attempts); err != nil {
			return fmt.Errorf("标记撤回失败：%w", err)
		}
	} else if items.State(item.State) != items.Shared {
		if currentID != "" {
			if err := ensureRevoke(ctx, tx, itemID, item.OwnerOpenID, currentID, nextAtMS); err != nil {
				return err
			}
		} else if row.Attempts > 0 || attempts > 1 {
			// 前面已经尝试过（结果可能已在远端生效），但始终没拿到 ks_id：不能删掉链接假装没发生。
			if _, err := tx.Exec(ctx,
				`INSERT INTO ks_link (item_id, ks_state, last_error, attempts)
                 VALUES ($1::uuid, 'failed', $2, $3)
                 ON CONFLICT (item_id) DO UPDATE SET ks_state = 'failed', last_error = $2, attempts = $3`,
				itemID, lastError, attempts); err != nil {
				return fmt.Errorf("标记不确定的共享：%w", err)
			}
		} else if _, err := tx.Exec(ctx, `DELETE FROM ks_link WHERE item_id = $1::uuid`, itemID); err != nil {
			return fmt.Errorf("清除未送达链接：%w", err)
		}
	} else if _, err := tx.Exec(ctx,
		`UPDATE ks_link SET ks_state = 'failed', last_error = $2, attempts = $3 WHERE item_id = $1::uuid`,
		itemID, lastError, attempts); err != nil {
		return fmt.Errorf("标记 ks_link 失败：%w", err)
	}

	if err := tx.Commit(ctx); err != nil {
		return fmt.Errorf("提交投递失败事务：%w", err)
	}
	return nil
}

// lockLinkTx 读并锁住 ks_link；create 为真且不存在时先建一条 pending。
func lockLinkTx(ctx context.Context, tx pgx.Tx, itemID string, create bool, nowMS int64) (string, string, int64, error) {
	var ksID string
	var state string
	var sharedAt int64
	err := tx.QueryRow(ctx,
		`SELECT COALESCE(ks_id, ''), ks_state, COALESCE(shared_at_ms, 0)
         FROM ks_link WHERE item_id = $1::uuid FOR UPDATE`,
		itemID).Scan(&ksID, &state, &sharedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		if !create {
			return "", "", 0, nil
		}
		if _, err := tx.Exec(ctx,
			`INSERT INTO ks_link (item_id, ks_state, shared_at_ms, last_error)
             VALUES ($1::uuid, 'pending', $2, '')
             ON CONFLICT (item_id) DO NOTHING`, itemID, nowMS); err != nil {
			return "", "", 0, fmt.Errorf("确保 ks_link：%w", err)
		}
		if err := tx.QueryRow(ctx,
			`SELECT COALESCE(ks_id, ''), ks_state, COALESCE(shared_at_ms, 0)
             FROM ks_link WHERE item_id = $1::uuid FOR UPDATE`,
			itemID).Scan(&ksID, &state, &sharedAt); err != nil {
			return "", "", 0, fmt.Errorf("锁定 ks_link：%w", err)
		}
		return ksID, state, sharedAt, nil
	}
	if err != nil {
		return "", "", 0, fmt.Errorf("锁定 ks_link：%w", err)
	}
	return ksID, state, sharedAt, nil
}

func outboxRowTx(ctx context.Context, tx pgx.Tx, outboxID string) (*OutboxRow, error) {
	var row OutboxRow
	err := tx.QueryRow(ctx,
		`SELECT id::text, item_id::text, op, payload_json, attempts
         FROM ks_outbox WHERE id = $1::uuid FOR UPDATE`, outboxID).
		Scan(&row.ID, &row.ItemID, &row.Op, &row.Payload, &row.Attempts)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("读投递行：%w", err)
	}
	return &row, nil
}

func deleteOutboxRowTx(ctx context.Context, tx pgx.Tx, outboxID string) error {
	tag, err := tx.Exec(ctx, `DELETE FROM ks_outbox WHERE id = $1::uuid`, outboxID)
	if err != nil {
		return fmt.Errorf("删投递行：%w", err)
	}
	if tag.RowsAffected() != 1 {
		return fmt.Errorf("删除未命中投递行：%s", outboxID)
	}
	return nil
}

func updateOutboxFailureTx(ctx context.Context, tx pgx.Tx, outboxID, lastError string,
	attempts, nextAtMS int64, claimed bool) error {
	tag, err := tx.Exec(ctx,
		`UPDATE ks_outbox SET attempts = $2, next_at_ms = $3, last_error = $4,
            claimed_at_ms = CASE WHEN $5 THEN claimed_at_ms ELSE NULL END
         WHERE id = $1::uuid`, outboxID, attempts, nextAtMS, lastError, claimed)
	if err != nil {
		return fmt.Errorf("重排投递：%w", err)
	}
	if tag.RowsAffected() != 1 {
		return fmt.Errorf("重排未命中投递行：%s", outboxID)
	}
	return nil
}

func hasOutboxOp(ctx context.Context, tx pgx.Tx, itemID, op string) (bool, error) {
	var exists bool
	if err := tx.QueryRow(ctx,
		`SELECT EXISTS (SELECT 1 FROM ks_outbox WHERE item_id = $1::uuid AND op = $2)`,
		itemID, op).Scan(&exists); err != nil {
		return false, fmt.Errorf("查投递队列：%w", err)
	}
	return exists, nil
}

func payloadShareAt(payload json.RawMessage) int64 {
	var value struct {
		ShareAtMS int64 `json:"share_at_ms"`
	}
	if err := json.Unmarshal(payload, &value); err != nil {
		return 0
	}
	return value.ShareAtMS
}

func payloadKsID(payload json.RawMessage) string {
	var value struct {
		KsID string `json:"ks_id"`
	}
	if err := json.Unmarshal(payload, &value); err != nil {
		return ""
	}
	return value.KsID
}

func nowMSOf(item *Item) int64 {
	if item.UpdatedMS > 0 {
		return item.UpdatedMS
	}
	return NowMS()
}
