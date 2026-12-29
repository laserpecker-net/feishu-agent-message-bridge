// Package store 是 PG 库 kb 的唯一读写入口。
//
// 纪律：所有查询带 ctx 超时由调用方给；这里不判业务状态（状态机在 internal/items），
// 只负责"表怎么读写"。SQL 直写，不引 ORM——schema 只有十来张表，多一层抽象只会多一个要同步的地方。
package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// ErrNotFound 表示目标行不存在。
var ErrNotFound = errors.New("not found")

// Item 是 item 表的一行。JSON tag 用 snake_case：设备 API 直接按它序列化。
type Item struct {
	KSState     string          `json:"ks_state,omitempty"`
	ID          string          `json:"id"`
	OwnerOpenID string          `json:"owner_open_id"`
	Rev         int64           `json:"rev"`
	Kind        string          `json:"kind"`
	Expose      string          `json:"expose"`
	Name        string          `json:"name"`
	Text        string          `json:"text"`
	TextHash    string          `json:"text_hash"`
	State       string          `json:"state"`
	SourceJSON  json.RawMessage `json:"source"`
	Origin      string          `json:"origin"`
	ClientRef   string          `json:"client_ref"`
	Bucket      string          `json:"bucket,omitempty"`
	ValueScore  *float64        `json:"value_score,omitempty"`
	CreatedMS   int64           `json:"created_ms"`
	UpdatedMS   int64           `json:"updated_ms"`
}

// Store 持有连接池。
type Store struct {
	pool *pgxpool.Pool
}

// New 用已有连接池构造 Store。
func New(pool *pgxpool.Pool) *Store { return &Store{pool: pool} }

// Pool 暴露连接池给需要同事务的调用方（标记动作会把 item/owner_rev/decision 放同一事务）。
func (s *Store) Pool() *pgxpool.Pool { return s.pool }

const itemColumns = `id, owner_open_id, rev, kind, expose, name, text, text_hash,
    state, source_json, origin, COALESCE(client_ref, ''), COALESCE(bucket, ''),
    value_score, created_ms, updated_ms`

func scanItem(row pgx.Row, extra ...any) (*Item, error) {
	var item Item
	columns := []any{&item.ID, &item.OwnerOpenID, &item.Rev, &item.Kind, &item.Expose,
		&item.Name, &item.Text, &item.TextHash, &item.State, &item.SourceJSON,
		&item.Origin, &item.ClientRef, &item.Bucket, &item.ValueScore,
		&item.CreatedMS, &item.UpdatedMS}
	err := row.Scan(append(columns, extra...)...)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &item, nil
}

// EnsurePerson 幂等写入账号（登录时调用；设备上报时也会用到）。
func (s *Store) EnsurePerson(ctx context.Context, openID, name string, nowMS int64) error {
	_, err := s.pool.Exec(ctx,
		`INSERT INTO person (open_id, name, created_ms) VALUES ($1, $2, $3)
         ON CONFLICT (open_id) DO UPDATE SET name = CASE WHEN $2 = '' THEN person.name ELSE $2 END`,
		openID, name, nowMS)
	if err != nil {
		return fmt.Errorf("写 person：%w", err)
	}
	return nil
}

// EnsureOwnerRev 读该账号当前的 rev 计数（首次访问时建 0）。改 item 的事务里由调用方 FOR UPDATE。
func (s *Store) EnsureOwnerRev(ctx context.Context, openID string) (int64, error) {
	if _, err := s.pool.Exec(ctx,
		`INSERT INTO owner_rev (open_id, rev) VALUES ($1, 0) ON CONFLICT (open_id) DO NOTHING`,
		openID); err != nil {
		return 0, fmt.Errorf("确保 owner_rev 存在：%w", err)
	}
	var rev int64
	if err := s.pool.QueryRow(ctx, `SELECT rev FROM owner_rev WHERE open_id = $1`, openID).Scan(&rev); err != nil {
		return 0, fmt.Errorf("读 owner_rev：%w", err)
	}
	return rev, nil
}

// GetItem 读一条。
func (s *Store) GetItem(ctx context.Context, id string) (*Item, error) {
	row := s.pool.QueryRow(ctx, `SELECT `+itemColumns+` FROM item WHERE id = $1::uuid`, id)
	item, err := scanItem(row)
	if err != nil {
		return nil, err
	}
	return item, nil
}

// ListItems 按状态分页（rev 倒序）。state 为空表示不过滤；beforeRev>0 表示"上一页最后一条的 rev"。
func (s *Store) ListItems(ctx context.Context, owner, state string, beforeRev int64, limit int) ([]Item, error) {
	if limit <= 0 || limit > 200 {
		limit = 50
	}
	sql := `SELECT ` + itemColumns + `, COALESCE(
        (SELECT k.ks_state FROM ks_link k WHERE k.item_id = item.id), '')
        FROM item WHERE owner_open_id = $1`
	args := []any{owner}
	if state != "" {
		sql += ` AND state = $2`
		args = append(args, state)
	}
	if beforeRev > 0 {
		sql += fmt.Sprintf(` AND rev < $%d`, len(args)+1)
		args = append(args, beforeRev)
	}
	sql += fmt.Sprintf(` ORDER BY rev DESC LIMIT $%d`, len(args)+1)
	args = append(args, limit)

	rows, err := s.pool.Query(ctx, sql, args...)
	if err != nil {
		return nil, fmt.Errorf("列表查询：%w", err)
	}
	defer rows.Close()
	items := make([]Item, 0, limit)
	for rows.Next() {
		var ksState string
		item, err := scanItem(rows, &ksState)
		if err != nil {
			return nil, err
		}
		item.KSState = ksState
		items = append(items, *item)
	}
	return items, rows.Err()
}

// ItemsSince 返回 rev > afterRev 的条目（设备增量同步用，含 rejected 墓碑）。
func (s *Store) ItemsSince(ctx context.Context, owner string, afterRev int64, limit int) ([]Item, error) {
	if limit <= 0 || limit > 500 {
		limit = 500
	}
	rows, err := s.pool.Query(ctx,
		`SELECT `+itemColumns+` FROM item WHERE owner_open_id = $1 AND rev > $2
         ORDER BY rev ASC LIMIT $3`, owner, afterRev, limit)
	if err != nil {
		return nil, fmt.Errorf("增量查询：%w", err)
	}
	defer rows.Close()
	items := make([]Item, 0, limit)
	for rows.Next() {
		item, err := scanItem(rows)
		if err != nil {
			return nil, err
		}
		items = append(items, *item)
	}
	return items, rows.Err()
}

// CountActive 统计 private+shared 条数（200 条上限的唯一判定处）。
func (s *Store) CountActive(ctx context.Context, owner string) (int, error) {
	var count int
	err := s.pool.QueryRow(ctx,
		`SELECT COUNT(*) FROM item WHERE owner_open_id = $1 AND state IN ('private', 'shared')`,
		owner).Scan(&count)
	if err != nil {
		return 0, fmt.Errorf("统计在库条目：%w", err)
	}
	return count, nil
}

// NowMS 是 package 级时钟，测试可替换。
var NowMS = func() int64 { return time.Now().UnixMilli() }

var _ = time.Now
