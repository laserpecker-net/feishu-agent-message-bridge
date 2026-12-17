package store

import (
	"context"
	"encoding/json"
	"fmt"
)

// OutboxRow 是投递队列里的一行（payload 是 JSON 文本，由调用方解析）。
type OutboxRow struct {
	ID       string
	ItemID   string
	Op       string
	Payload  json.RawMessage
	Attempts int
}

// DueOutbox 取"到点了"的投递任务，按 id 升序（先排先投）。
func (s *Store) DueOutbox(ctx context.Context, nowMS int64, limit int) ([]OutboxRow, error) {
	if limit <= 0 || limit > 100 {
		limit = 20
	}
	rows, err := s.pool.Query(ctx,
		`SELECT id::text, item_id::text, op, payload_json, attempts
         FROM ks_outbox WHERE next_at_ms <= $1 ORDER BY next_at_ms ASC, id ASC LIMIT $2`, nowMS, limit)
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

// CompleteShare 投递成功：删队列行 + 记下 KS 条目 id。
func (s *Store) CompleteShare(ctx context.Context, outboxID, itemID, ksID string, nowMS int64) error {
	if _, err := s.pool.Exec(ctx,
		`UPDATE ks_link SET ks_id = $2, ks_state = 'ok', last_error = '', attempts = attempts + 1
         WHERE item_id = $1::uuid`, itemID, ksID); err != nil {
		return fmt.Errorf("更新 ks_link：%w", err)
	}
	if _, err := s.pool.Exec(ctx, `DELETE FROM ks_outbox WHERE id = $1::uuid`, outboxID); err != nil {
		return fmt.Errorf("删投递行：%w", err)
	}
	return nil
}

// CompleteRevoke 撤回成功：删队列行 + 删链接记录。
func (s *Store) CompleteRevoke(ctx context.Context, outboxID, itemID string) error {
	if _, err := s.pool.Exec(ctx, `DELETE FROM ks_link WHERE item_id = $1::uuid`, itemID); err != nil {
		return fmt.Errorf("删 ks_link：%w", err)
	}
	if _, err := s.pool.Exec(ctx, `DELETE FROM ks_outbox WHERE id = $1::uuid`, outboxID); err != nil {
		return fmt.Errorf("删投递行：%w", err)
	}
	return nil
}

// FailOutbox 投递失败：可重试的退避重排；不可重试的标 failed 并出队（不再打扰）。
func (s *Store) FailOutbox(ctx context.Context, outboxID, itemID, lastError string,
	attempts, nextAtMS int64, permanent bool) error {
	if permanent {
		if _, err := s.pool.Exec(ctx,
			`UPDATE ks_link SET ks_state = 'failed', last_error = $2, attempts = $3 WHERE item_id = $1::uuid`,
			itemID, lastError, attempts); err != nil {
			return fmt.Errorf("标记 ks_link 失败：%w", err)
		}
		if _, err := s.pool.Exec(ctx, `DELETE FROM ks_outbox WHERE id = $1::uuid`, outboxID); err != nil {
			return fmt.Errorf("删投递行：%w", err)
		}
		return nil
	}
	if _, err := s.pool.Exec(ctx,
		`UPDATE ks_outbox SET attempts = $2, next_at_ms = $3, last_error = $4 WHERE id = $1::uuid`,
		outboxID, attempts, nextAtMS, lastError); err != nil {
		return fmt.Errorf("重排投递：%w", err)
	}
	if _, err := s.pool.Exec(ctx,
		`UPDATE ks_link SET last_error = $2, attempts = $3 WHERE item_id = $1::uuid`,
		itemID, lastError, attempts); err != nil {
		return fmt.Errorf("记 ks_link 错误：%w", err)
	}
	return nil
}
