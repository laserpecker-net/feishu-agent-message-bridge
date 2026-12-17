package store

import (
	"context"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"
)

// Decision 是审计表的一行（append-only）。
type Decision struct {
	ID          string `json:"id"`
	ItemID      string `json:"item_id"`
	ActorOpenID string `json:"actor_open_id"`
	Action      string `json:"action"`
	BeforeState string `json:"before_state"`
	AfterState  string `json:"after_state"`
	Note        string `json:"note"`
	AtMS        int64  `json:"at_ms"`
}

// DecisionsForItem 按时间正序返回一条知识的全部决策。
func (s *Store) DecisionsForItem(ctx context.Context, itemID string) ([]Decision, error) {
	rows, err := s.pool.Query(ctx,
		`SELECT id::text, item_id::text, actor_open_id, action, before_state, after_state, note, at_ms
         FROM decision WHERE item_id = $1::uuid ORDER BY at_ms ASC, id ASC`, itemID)
	if err != nil {
		return nil, fmt.Errorf("读审计链：%w", err)
	}
	defer rows.Close()
	out := make([]Decision, 0, 4)
	for rows.Next() {
		var d Decision
		if err := rows.Scan(&d.ID, &d.ItemID, &d.ActorOpenID, &d.Action, &d.BeforeState,
			&d.AfterState, &d.Note, &d.AtMS); err != nil {
			return nil, err
		}
		out = append(out, d)
	}
	return out, rows.Err()
}

// CountStates 返回该人四档各自的条数（缺的档位不出现）。
func (s *Store) CountStates(ctx context.Context, owner string) (map[string]int, error) {
	rows, err := s.pool.Query(ctx,
		`SELECT state, COUNT(*) FROM item WHERE owner_open_id = $1 GROUP BY state`, owner)
	if err != nil {
		return nil, fmt.Errorf("统计四档：%w", err)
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

// KSLink 是条目与 KS 副本的关联状态（界面显示"同步中/已共享/失败"用）。
type KSLink struct {
	ItemID    string `json:"item_id"`
	KSID      string `json:"ks_id"`
	State     string `json:"state"`
	LastError string `json:"last_error"`
	Attempts  int    `json:"attempts"`
}

// KSLinkFor 读一条条目的 KS 关联；不存在返回 nil。
func (s *Store) KSLinkFor(ctx context.Context, itemID string) (*KSLink, error) {
	var link KSLink
	err := s.pool.QueryRow(ctx,
		`SELECT item_id::text, COALESCE(ks_id, ''), ks_state, last_error, attempts
         FROM ks_link WHERE item_id = $1::uuid`, itemID).
		Scan(&link.ItemID, &link.KSID, &link.State, &link.LastError, &link.Attempts)
	if err != nil {
		if isNoRows(err) {
			return nil, nil
		}
		return nil, fmt.Errorf("读 ks_link：%w", err)
	}
	return &link, nil
}

func isNoRows(err error) bool { return errors.Is(err, pgx.ErrNoRows) }

// OutboxDepth 返回待投递的 KS 任务数（健康页用）。
func (s *Store) OutboxDepth(ctx context.Context) (int, error) {
	var count int
	if err := s.pool.QueryRow(ctx, `SELECT COUNT(*) FROM ks_outbox`).Scan(&count); err != nil {
		return 0, fmt.Errorf("统计投递队列：%w", err)
	}
	return count, nil
}

// FailedKsLinks 返回投递失败的条目数。
func (s *Store) FailedKsLinks(ctx context.Context) (int, error) {
	var count int
	if err := s.pool.QueryRow(ctx, `SELECT COUNT(*) FROM ks_link WHERE ks_state = 'failed'`).Scan(&count); err != nil {
		return 0, fmt.Errorf("统计失败投递：%w", err)
	}
	return count, nil
}

// MachineStatus 是一台机器的同步状态（健康页用）。
type MachineStatus struct {
	Label      string `json:"label"`
	LastSyncMS int64  `json:"last_sync_ms"`
	LastRev    int64  `json:"last_rev"`
}

// Machines 返回该人的机器及最后同步时间（最近同步的在前）。
func (s *Store) Machines(ctx context.Context, owner string) ([]MachineStatus, error) {
	rows, err := s.pool.Query(ctx,
		`SELECT label, COALESCE(last_sync_ms, 0), COALESCE(last_rev, 0)
         FROM machine WHERE open_id = $1 ORDER BY last_sync_ms DESC NULLS LAST LIMIT 20`, owner)
	if err != nil {
		return nil, fmt.Errorf("读机器状态：%w", err)
	}
	defer rows.Close()
	out := make([]MachineStatus, 0, 4)
	for rows.Next() {
		var row MachineStatus
		if err := rows.Scan(&row.Label, &row.LastSyncMS, &row.LastRev); err != nil {
			return nil, err
		}
		out = append(out, row)
	}
	return out, rows.Err()
}
