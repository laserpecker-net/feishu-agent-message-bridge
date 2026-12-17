package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"
)

// ImportItem 是管理命令的一次性导入：与设备上报同一套判重，但允许直接落 shared + ks_link。
func (s *Store) ImportItem(ctx context.Context, owner string, in DeviceItem, ksID string, nowMS int64) (*Item, bool, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return nil, false, fmt.Errorf("开导入事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	if in.ClientRef != "" {
		existing, err := getItemByClientRefTx(ctx, tx, owner, in.ClientRef)
		if err != nil && !errors.Is(err, ErrNotFound) {
			return nil, false, err
		}
		if existing != nil {
			return existing, false, nil
		}
	}
	var existingID string
	// 一次性导入必须包含 rejected：同一段文本已被主人标「不入库」时，重跑导入不能把它复活成
	// pending/shared。任务「重新导入」走 RejectPendingFromTask + CreateTask，不走这里。
	err = tx.QueryRow(ctx,
		`SELECT id::text FROM item WHERE owner_open_id = $1 AND text_hash = $2`,
		owner, in.TextHash).Scan(&existingID)
	if err == nil {
		item, getErr := scanItem(tx.QueryRow(ctx, `SELECT `+itemColumns+` FROM item WHERE id = $1::uuid`, existingID))
		if getErr != nil {
			return nil, false, getErr
		}
		return item, false, nil
	}
	if !errors.Is(err, pgx.ErrNoRows) {
		return nil, false, fmt.Errorf("按 text_hash 判重：%w", err)
	}

	if _, err := tx.Exec(ctx,
		`INSERT INTO owner_rev (open_id, rev) VALUES ($1, 0) ON CONFLICT (open_id) DO NOTHING`, owner); err != nil {
		return nil, false, fmt.Errorf("确保 owner_rev：%w", err)
	}
	var rev int64
	if err := tx.QueryRow(ctx,
		`UPDATE owner_rev SET rev = rev + 1 WHERE open_id = $1 RETURNING rev`, owner).Scan(&rev); err != nil {
		return nil, false, fmt.Errorf("推进 rev：%w", err)
	}
	source := in.SourceJSON
	if len(source) == 0 {
		source = json.RawMessage(`{}`)
	}
	var id string
	if err := tx.QueryRow(ctx,
		`INSERT INTO item (id, owner_open_id, rev, kind, expose, name, text, text_hash, state,
                           source_json, origin, client_ref, created_ms, updated_ms)
         VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $12)
         RETURNING id::text`,
		owner, rev, in.Kind, in.Expose, in.Name, in.Text, in.TextHash, in.State,
		source, in.Origin, in.ClientRef, nowMS).Scan(&id); err != nil {
		return nil, false, fmt.Errorf("导入条目：%w", err)
	}
	if in.State == "shared" && ksID != "" {
		if _, err := tx.Exec(ctx,
			`INSERT INTO ks_link (item_id, ks_id, ks_state, shared_at_ms, attempts)
             VALUES ($1::uuid, $2, 'ok', $3, 1)
             ON CONFLICT (item_id) DO UPDATE SET ks_id = $2, ks_state = 'ok', shared_at_ms = $3`,
			id, ksID, nowMS); err != nil {
			return nil, false, fmt.Errorf("导入 ks_link：%w", err)
		}
	}
	item, err := scanItem(tx.QueryRow(ctx, `SELECT `+itemColumns+` FROM item WHERE id = $1::uuid`, id))
	if err != nil {
		return nil, false, err
	}
	if err := tx.Commit(ctx); err != nil {
		return nil, false, fmt.Errorf("提交导入事务：%w", err)
	}
	return item, true, nil
}

// StateCounts 返回全库按状态计数（管理命令 status 用）。
func (s *Store) StateCounts(ctx context.Context) (map[string]int, error) {
	rows, err := s.pool.Query(ctx, `SELECT state, COUNT(*) FROM item GROUP BY state`)
	if err != nil {
		return nil, fmt.Errorf("统计全库：%w", err)
	}
	defer rows.Close()
	out := map[string]int{}
	for rows.Next() {
		var state string
		var count int
		if err := rows.Scan(&state, &count); err != nil {
			return nil, err
		}
		out[state] = count
	}
	return out, rows.Err()
}

// AllItems 按 rev 顺序导出（备份/迁移用）。
func (s *Store) AllItems(ctx context.Context, limit int) ([]Item, error) {
	if limit <= 0 || limit > 5000 {
		limit = 5000
	}
	rows, err := s.pool.Query(ctx, `SELECT `+itemColumns+` FROM item ORDER BY owner_open_id, rev ASC LIMIT $1`, limit)
	if err != nil {
		return nil, fmt.Errorf("导出条目：%w", err)
	}
	defer rows.Close()
	out := make([]Item, 0, limit)
	for rows.Next() {
		item, err := scanItem(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, *item)
	}
	return out, rows.Err()
}
