// Package usage 实现注入计量 usage 的整体替换（KS-SPEC.md §5.3、KS-CORE-DESIGN.md §2）。
//
// 语义（一句话）：**每个 `(origin, event_ref, phase)` 的集合被整体替换**，
// 后到覆盖先到（LWW，服务端提交序），重试安全，不需要版本号。
//
// 三条必须守住的纪律：
//  1. 每个 event_ref 一个事务：先 DELETE 该集合，再 `INSERT … ON CONFLICT DO NOTHING`；
//  2. Go 侧先做 set 去重（同批重复 id 不能 500），不可见/不存在/已撤回的 id **静默丢弃**并计入 rejected
//     （不能用来伪造复用），rejected 累加到 `ks_meta.usage_rejected_total`；
//  3. **不 bump `rev`**：`rev` 是语料版本，usage 每轮都写，bump 会让客户端缓存与探针全部失效。
package usage

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/db"
)

// 契约常量（KS-SPEC.md §5.3）。
const (
	// PhaseInjected 是 v1 唯一的 phase（phase 在主键里，v1.1 加 answered 不必重建表）。
	PhaseInjected = "injected"
	// MaxEventRefLen 与 retrieve 的 event_ref 同口径（1..64）。
	MaxEventRefLen = 64
)

// ErrInvalid 是请求字段不合法（httpapi 映射成 400 invalid_field）。
var ErrInvalid = errors.New("invalid_field")

// Event 是一个事件要上报的注入集合；`TeachingIDs=[]` 等价"本事件没有注入远端条目"（清空）。
type Event struct {
	EventRef    string
	TeachingIDs []string
}

// ReplaceInput 是一次 usage 上报。
type ReplaceInput struct {
	Phase  string // v1 只接受 "injected"
	Events []Event
	Actor  auth.Actor
	// Visible 是 id 级可见性判定（v1 恒真；v2 由 policy 接管）。nil = 只校验"存在且 active"。
	Visible func(teachingID string) bool
}

// ReplaceResult 是响应里的两个计数（`{"applied":2,"rejected":0}`）。
type ReplaceResult struct {
	Applied  int
	Rejected int
}

// Store 是 usage 存储。
type Store struct {
	pool *pgxpool.Pool
	now  func() int64
}

// New 构造 Store。
func New(pool *pgxpool.Pool) *Store {
	return &Store{pool: pool, now: func() int64 { return time.Now().UnixMilli() }}
}

// WithNow 注入时钟（测试断言 used_at_ms）。
func (s *Store) WithNow(now func() int64) *Store {
	clone := *s
	clone.now = now
	return &clone
}

// Replace 整体替换一组事件的注入集合（每个 event_ref 一个事务）。
//
// 单事件失败是否整单失败：是——错误向上返回，由 httpapi 回 500（客户端按 5xx 重试，
// 重试安全因为集合是整体替换）；不会"半成功却回 200"。
func (s *Store) Replace(ctx context.Context, in ReplaceInput) (ReplaceResult, error) {
	if s.pool == nil {
		return ReplaceResult{}, errors.New("连接池未初始化")
	}
	if in.Phase == "" {
		in.Phase = PhaseInjected // 缺省 phase 就是 injected（客户端可省略）
	}
	if err := validate(in); err != nil {
		return ReplaceResult{}, err
	}

	var out ReplaceResult
	for _, ev := range in.Events {
		applied, rejected, err := s.replaceOne(ctx, in, ev)
		if err != nil {
			return ReplaceResult{}, err
		}
		out.Applied += applied
		out.Rejected += rejected
	}
	return out, nil
}

// replaceOne 处理一个 event_ref：DELETE 旧集合 → 插入可见且 active 的 id → 累加 rejected。
func (s *Store) replaceOne(ctx context.Context, in ReplaceInput, ev Event) (applied, rejected int, err error) {
	ids := dedupe(ev.TeachingIDs)
	now := s.now()

	err = db.Tx(ctx, s.pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx,
			`DELETE FROM teaching_usage WHERE origin = $1 AND event_ref = $2 AND phase = $3`,
			in.Actor.Origin, ev.EventRef, in.Phase); err != nil {
			return fmt.Errorf("删除旧 usage 集合失败：%w", err)
		}

		if len(ids) > 0 {
			visible, err := activeIDs(ctx, tx, ids, in.Visible)
			if err != nil {
				return err
			}
			kept := make([]string, 0, len(ids))
			for _, id := range ids { // 保持请求里的顺序（确定性与可读性）
				if _, ok := visible[id]; ok {
					kept = append(kept, id)
				}
			}
			applied = len(kept)
			rejected = len(ids) - applied

			if len(kept) > 0 {
				if _, err := tx.Exec(ctx, `
					INSERT INTO teaching_usage(origin, event_ref, teaching_id, phase, actor_open_id, used_at_ms)
					SELECT $1::text, $2::text, unnest($3::text[]), $4::text, $5::text, $6::bigint
					ON CONFLICT DO NOTHING`,
					in.Actor.Origin, ev.EventRef, kept, in.Phase, in.Actor.OpenID, now); err != nil {
					return fmt.Errorf("写入 usage 失败：%w", err)
				}
			}
		}

		if rejected > 0 {
			// rejected 是服务端自己算的累计量，report 直接读（不能由客户端决定）
			tag, err := tx.Exec(ctx,
				`UPDATE ks_meta SET value = CAST(value AS INTEGER) + $1 WHERE key = 'usage_rejected_total'`, rejected)
			if err != nil {
				return fmt.Errorf("累加 usage_rejected_total 失败：%w", err)
			}
			if tag.RowsAffected() != 1 {
				return fmt.Errorf("ks_meta.usage_rejected_total 不存在，无法累加")
			}
		}
		return nil
	})
	if err != nil {
		return 0, 0, err
	}
	return applied, rejected, nil
}

// activeIDs 过滤出"此刻存在且 status='active' 且可见"的 teaching id。
func activeIDs(ctx context.Context, tx pgx.Tx, ids []string, visible func(string) bool) (map[string]struct{}, error) {
	rows, err := tx.Query(ctx, `SELECT id FROM teaching WHERE id = ANY($1) AND status = 'active'`, ids)
	if err != nil {
		return nil, fmt.Errorf("查询可见条目失败：%w", err)
	}
	defer rows.Close()

	out := make(map[string]struct{}, len(ids))
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, fmt.Errorf("读可见条目失败：%w", err)
		}
		if visible != nil && !visible(id) {
			continue
		}
		out[id] = struct{}{}
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("读可见条目失败：%w", err)
	}
	return out, nil
}

// validate 校验 phase / event_ref（字段级错误 → 400 invalid_field）。
func validate(in ReplaceInput) error {
	if in.Phase != PhaseInjected {
		return fmt.Errorf("%w：phase=%q，v1 只接受 %q", ErrInvalid, in.Phase, PhaseInjected)
	}
	for i, ev := range in.Events {
		ref := strings.TrimSpace(ev.EventRef)
		if ref == "" || len(ref) > MaxEventRefLen {
			return fmt.Errorf("%w：events[%d].event_ref 长度必须是 1..%d", ErrInvalid, i, MaxEventRefLen)
		}
	}
	return nil
}

// dedupe 保序去重（同批重复 id 不报 500、也只算一次 rejected）。
func dedupe(ids []string) []string {
	if len(ids) == 0 {
		return nil
	}
	seen := make(map[string]struct{}, len(ids))
	out := make([]string, 0, len(ids))
	for _, id := range ids {
		id = strings.TrimSpace(id)
		if id == "" {
			continue
		}
		if _, ok := seen[id]; ok {
			continue
		}
		seen[id] = struct{}{}
		out = append(out, id)
	}
	return out
}
