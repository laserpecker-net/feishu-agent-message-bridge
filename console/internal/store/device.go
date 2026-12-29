package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"
)

// CurrentRev 返回该人当前 rev（设备用来判断"我还有没有落后"）。
func (s *Store) CurrentRev(ctx context.Context, owner string) (int64, error) {
	var rev int64
	err := s.pool.QueryRow(ctx,
		`SELECT COALESCE((SELECT rev FROM owner_rev WHERE open_id = $1), 0)`, owner).Scan(&rev)
	if err != nil {
		return 0, fmt.Errorf("读 rev：%w", err)
	}
	return rev, nil
}

// ItemsSinceForDevice 是设备增量同步：只下发"已确认"的条目（private/shared），
// 外加 rejected 墓碑（让机器把缓存里对应条目删掉）。pending 永不下发。
func (s *Store) ItemsSinceForDevice(ctx context.Context, owner string, afterRev int64, limit int) ([]Item, error) {
	if limit <= 0 || limit > 500 {
		limit = 500
	}
	rows, err := s.pool.Query(ctx,
		`SELECT `+itemColumns+` FROM item
         WHERE owner_open_id = $1 AND rev > $2 AND state <> 'pending'
         ORDER BY rev ASC LIMIT $3`, owner, afterRev, limit)
	if err != nil {
		return nil, fmt.Errorf("设备增量查询：%w", err)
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

// ErrReferenceConflict 拒绝将同一设备引用绑定到另一段正文。
var ErrReferenceConflict = errors.New("知识引用冲突，请核对原条目")

// DeviceItem 是设备上报的一条内容（教材或候选）。
type DeviceItem struct {
	ClientRef  string
	Kind       string
	Expose     string
	Name       string
	Text       string
	TextHash   string
	State      string // private（聊天天教的）或 pending（挖出来的候选）
	SourceJSON json.RawMessage
	Origin     string
	// AllowRejected 只对 pending 生效：链接任务的「重新导入」明确要重新提出同一段文本，
	// 允许绕过 rejected 墓碑；自动挖掘默认 false（拒绝过的文本不再每天冒出来）。
	AllowRejected bool
}

// UpsertDeviceItem 幂等写入一条上报：先按 (owner, client_ref) 判重，再按 (owner, text_hash) 判重。
// 返回 (item, created, err)；created=false 表示"已经有了"，调用方不要重复计数。
func (s *Store) UpsertDeviceItem(ctx context.Context, owner string, in DeviceItem, nowMS int64) (*Item, bool, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return nil, false, fmt.Errorf("开上报事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	// 两台机器同时提交时，引用检查与正文判重必须在同一个账号写锁内。
	if _, err := tx.Exec(ctx, `SELECT open_id FROM person WHERE open_id=$1 FOR UPDATE`, owner); err != nil {
		return nil, false, fmt.Errorf("锁定上报账号：%w", err)
	}
	if in.ClientRef != "" {
		existing, err := getItemByClientRefTx(ctx, tx, owner, in.ClientRef)
		if err != nil && !errors.Is(err, ErrNotFound) {
			return nil, false, err
		}
		if existing != nil {
			if existing.TextHash != in.TextHash || (existing.State == "rejected" && in.State == "private") {
				return nil, false, ErrReferenceConflict
			}
			return existing, false, nil
		}
	}
	var existingID string
	query := `SELECT id::text FROM item WHERE owner_open_id = $1 AND text_hash = $2`
	if in.State != "pending" || in.AllowRejected {
		// private（重新教）和带 allow_rejected 的链接任务重导：允许绕过 rejected。
		query += ` AND state <> 'rejected'`
	}
	if in.State == "pending" && !in.AllowRejected {
		// 同文本曾有 private/shared 与 rejected 两条时，优先命中非 rejected，避免误判。
		query += ` ORDER BY (state = 'rejected') ASC, rev DESC LIMIT 1`
	}
	err = tx.QueryRow(ctx, query, owner, in.TextHash).Scan(&existingID)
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
	err = tx.QueryRow(ctx,
		`INSERT INTO item (id, owner_open_id, rev, kind, expose, name, text, text_hash, state,
                           source_json, origin, client_ref, created_ms, updated_ms)
         VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $12)
         RETURNING id::text`,
		owner, rev, in.Kind, in.Expose, in.Name, in.Text, in.TextHash, in.State,
		source, in.Origin, in.ClientRef, nowMS).Scan(&id)
	if err != nil {
		return nil, false, fmt.Errorf("写条目：%w", err)
	}
	item, err := scanItem(tx.QueryRow(ctx, `SELECT `+itemColumns+` FROM item WHERE id = $1::uuid`, id))
	if err != nil {
		return nil, false, err
	}
	if err := tx.Commit(ctx); err != nil {
		return nil, false, fmt.Errorf("提交上报事务：%w", err)
	}
	return item, true, nil
}

// GetItemByClientRef 按机器侧编号找条目（决策回写用）。
func (s *Store) GetItemByClientRef(ctx context.Context, owner, clientRef string) (*Item, error) {
	return getItemByClientRefTx(ctx, s.pool, owner, clientRef)
}

// GetItemForOwner 按服务端条目标识找条目，且必须属于当前用户。
// 设备决策传 server_id 时只走这一条；查不到或不属于本人一律当不存在，不做 client_ref 回退。
func (s *Store) GetItemForOwner(ctx context.Context, owner, itemID string) (*Item, error) {
	row := s.pool.QueryRow(ctx,
		`SELECT `+itemColumns+` FROM item WHERE id = $1::uuid AND owner_open_id = $2`, itemID, owner)
	item, err := scanItem(row)
	if errors.Is(err, ErrNotFound) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("按 id 查条目：%w", err)
	}
	return item, nil
}

type rowQuerier interface {
	QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
}

func getItemByClientRefTx(ctx context.Context, q rowQuerier, owner, clientRef string) (*Item, error) {
	row := q.QueryRow(ctx,
		`SELECT `+itemColumns+` FROM item WHERE owner_open_id = $1 AND client_ref = $2`, owner, clientRef)
	item, err := scanItem(row)
	if errors.Is(err, ErrNotFound) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("按 client_ref 查条目：%w", err)
	}
	return item, nil
}

// UpsertMachine 记录一台机器的同步状态（capabilities 决定任务能派给谁）。
func (s *Store) UpsertMachine(ctx context.Context, owner, label string, capabilities []string, nowMS int64) error {
	_, err := s.pool.Exec(ctx,
		// COALESCE 必须在子查询**外面**：从来没有 owner_rev 行的空账户也要落 0，
		// 否则 last_rev 会拿到 NULL 并触发非空约束，首次设备同步直接 500。
		`INSERT INTO machine (open_id, label, capabilities, last_sync_ms, last_rev)
         VALUES ($1, $2, $3, $4, COALESCE((SELECT rev FROM owner_rev WHERE open_id = $1), 0))
         ON CONFLICT (open_id, label) DO UPDATE
           SET capabilities = EXCLUDED.capabilities, last_sync_ms = EXCLUDED.last_sync_ms,
               last_rev = EXCLUDED.last_rev`,
		owner, label, capabilities, nowMS)
	if err != nil {
		return fmt.Errorf("写 machine：%w", err)
	}
	return nil
}
