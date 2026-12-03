// Package metrics 实现 `/v1/report` 的 6 个数字 + 3 个信号（KS-SPEC.md §5.8/§10、PLAN §8）。
//
// 口径纪律（写死在 SQL 里，不靠调用方记得）：
//   - 「复用」= **另一个** actor_open_id 注入过（同人两台机不算复用）；
//   - `reuse_all` **不 join status='active'**：撤回不回溯历史复用；
//   - `reuse_rounds_30d` 按「人-教材-天」去重（UTC 日切）：同人两台机同一消息只算 1 轮；
//   - 闸门只用信号 1（双向性），origin_count / rejected 是回归信号；
//   - 注入 ≠ 有用：报告只是计量，不宣称收益。
package metrics

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// 常量（KS-SPEC.md §5.8）。
const (
	DefaultDays = 30
	MaxDays     = 365
	TZ          = "UTC" // 一律 UTC 日切，不用本地时区（换 unit 不漂移）
	dayMs       = int64(86400000)
)

// Numbers 是 6 个数字。
type Numbers struct {
	Stock          int `json:"stock"`            // 当前生效条目
	// 字段名沿用 `added_30d`（客户端/看板已依赖这个 JSON 名），但**统计窗口是请求的 days**，
	// 不是固定 30 天：名字里的 30d 只表示历史默认值（2026-12-01 圆桌 A13）。
	Added30d       int `json:"added_30d"`        // 窗口内新增（窗口 = days 参数）
	ReuseAll       int `json:"reuse_all"`        // 全部历史被他人注入过的条目数（不随撤回回滚）
	ReuseRounds30d int `json:"reuse_rounds_30d"` // 窗口内「人-教材-天」轮次
	Islands        int `json:"islands"`          // active、分享满 30 天、零他人注入
	Observing      int `json:"observing"`        // active、分享未满 30 天
}

// Signals 是 3 个信号。
type Signals struct {
	ReuseBidirectional bool `json:"reuse_bidirectional"` // 闸门口径：≥2 个 open_id 产生过注入
	OriginCount        int  `json:"origin_count"`        // 窗口内出现过的机器数
	ActivePeople       int  `json:"active_people"`       // 窗口内出现过注入的 open_id 数
	UsageRejectedTotal int  `json:"usage_rejected_total"`
}

// TopEntry 是复用最多的条目。
type TopEntry struct {
	ID     string `json:"id"`
	Name   string `json:"name"`
	Users  int    `json:"users"`
	Rounds int    `json:"rounds"`
}

// RecentEntry 是最近发布的条目。
type RecentEntry struct {
	ID          string `json:"id"`
	Name        string `json:"name"`
	OwnerOpenID string `json:"owner_open_id"`
	OwnerName   string `json:"owner_name"`
	AtMs        int64  `json:"at_ms"`
}

// Report 是 `/v1/report` 的响应体。
type Report struct {
	OK            bool          `json:"ok"`
	Days          int           `json:"days"`
	TZ            string        `json:"tz"`
	GeneratedAtMs int64         `json:"generated_at_ms"`
	Numbers       Numbers       `json:"numbers"`
	Signals       Signals       `json:"signals"`
	TopEntries    []TopEntry    `json:"top_entries"`
	Recent        []RecentEntry `json:"recent"`
	Snapshot      string        `json:"snapshot"`
}

// SQL 常量：每个查询都必须走索引（KS-SPEC.md §10 的 EXPLAIN 判据）。
// `used_at_ms / 86400000` 是 UTC 日切（整数除法），即 dedupe 的第三维。
const (
	qStock = `SELECT COUNT(*) FROM teaching WHERE status = 'active'`

	qAdded = `SELECT COUNT(*) FROM teaching
	           WHERE status = 'active' AND created_at_ms >= $1`

	qReuseAll = `SELECT COUNT(DISTINCT u.teaching_id)
	  FROM teaching_usage u
	  JOIN teaching t ON t.id = u.teaching_id
	 WHERE u.phase = 'injected' AND u.actor_open_id <> t.owner_open_id`

	qReuseRounds = `SELECT COUNT(*) FROM (
	    SELECT DISTINCT u.actor_open_id, u.teaching_id, u.used_at_ms / 86400000
	      FROM teaching_usage u
	      JOIN teaching t ON t.id = u.teaching_id
	     WHERE u.phase = 'injected' AND u.actor_open_id <> t.owner_open_id
	       AND u.used_at_ms >= $1
	  ) rounds`

	qIslands = `SELECT COUNT(*) FROM teaching t
	 WHERE t.status = 'active'
	   AND t.created_at_ms <= $1
	   AND NOT EXISTS (SELECT 1 FROM teaching_usage u
	                    WHERE u.teaching_id = t.id AND u.actor_open_id <> t.owner_open_id)`

	qObserving = `SELECT COUNT(*) FROM teaching
	   WHERE status = 'active' AND created_at_ms > $1`

	qBidirectional = `SELECT COUNT(DISTINCT actor_open_id) FROM teaching_usage WHERE phase = 'injected'`

	qOrigins = `SELECT COUNT(DISTINCT origin) FROM teaching_usage
	             WHERE phase = 'injected' AND used_at_ms >= $1`

	qActivePeople = `SELECT COUNT(DISTINCT actor_open_id) FROM teaching_usage
	                  WHERE phase = 'injected' AND used_at_ms >= $1`

	qRejected = `SELECT CAST(COALESCE(value,'0') AS INTEGER) FROM ks_meta WHERE key = 'usage_rejected_total'`

	// rounds 与 reuse_rounds_30d 同口径（人-教材-天），否则报告里两个数会互相矛盾
	qTopEntries = `SELECT u.teaching_id, t.name,
	       COUNT(DISTINCT u.actor_open_id) AS users,
	       COUNT(DISTINCT (u.actor_open_id, u.used_at_ms / 86400000)) AS rounds
	  FROM teaching_usage u
	  JOIN teaching t ON t.id = u.teaching_id
	 WHERE u.phase = 'injected' AND u.actor_open_id <> t.owner_open_id
	   AND u.used_at_ms >= $1
	 GROUP BY u.teaching_id, t.name
	 ORDER BY rounds DESC, users DESC, u.teaching_id ASC
	 LIMIT 5`

	qRecent = `SELECT id, name, owner_open_id, owner_name, created_at_ms
	  FROM teaching
	 WHERE status = 'active'
	 ORDER BY created_at_ms DESC, id DESC
	 LIMIT 5`

	qSnapshot = `SELECT COALESCE(to_char(MAX(day), 'YYYY-MM-DD'), '') FROM report_snapshot`
)

// Queries 暴露给测试做 EXPLAIN 断言（生产代码不要用它拼 SQL）。
func Queries() map[string]string {
	return map[string]string{
		"stock":         qStock,
		"added":         qAdded,
		"reuse_all":     qReuseAll,
		"reuse_rounds":  qReuseRounds,
		"islands":       qIslands,
		"observing":     qObserving,
		"bidirectional": qBidirectional,
		"origins":       qOrigins,
		"active_people": qActivePeople,
		"top_entries":   qTopEntries,
		"recent":        qRecent,
	}
}

// Store 生成报告。
type Store struct {
	pool *pgxpool.Pool
	now  func() int64
}

// New 构造 Store。
func New(pool *pgxpool.Pool) *Store {
	return &Store{pool: pool, now: func() int64 { return time.Now().UnixMilli() }}
}

// WithNow 注入时钟（窗口边界必须可控，否则测试不可复现）。
func (s *Store) WithNow(now func() int64) *Store {
	clone := *s
	clone.now = now
	return &clone
}

// Report 生成报告。days 为统计窗口（默认 30，上限 365）；窗口一律 UTC 日切。
func (s *Store) Report(ctx context.Context, days int) (Report, error) {
	if s.pool == nil {
		return Report{}, errors.New("连接池未初始化")
	}
	if days <= 0 {
		days = DefaultDays
	}
	if days > MaxDays {
		days = MaxDays
	}

	now := s.now()
	since := now - int64(days)*dayMs
	islandCutoff := now - 30*dayMs // 孤岛口径固定 30 天（PLAN §8 数字 5）

	rep := Report{
		OK:            true,
		Days:          days,
		TZ:            TZ,
		GeneratedAtMs: now,
		TopEntries:    []TopEntry{},
		Recent:        []RecentEntry{},
	}

	// 6 个数字
	if err := s.pool.QueryRow(ctx, qStock).Scan(&rep.Numbers.Stock); err != nil {
		return Report{}, fmt.Errorf("统计 stock 失败：%w", err)
	}
	if err := s.pool.QueryRow(ctx, qAdded, since).Scan(&rep.Numbers.Added30d); err != nil {
		return Report{}, fmt.Errorf("统计 added_30d 失败：%w", err)
	}
	if err := s.pool.QueryRow(ctx, qReuseAll).Scan(&rep.Numbers.ReuseAll); err != nil {
		return Report{}, fmt.Errorf("统计 reuse_all 失败：%w", err)
	}
	if err := s.pool.QueryRow(ctx, qReuseRounds, since).Scan(&rep.Numbers.ReuseRounds30d); err != nil {
		return Report{}, fmt.Errorf("统计 reuse_rounds_30d 失败：%w", err)
	}
	if err := s.pool.QueryRow(ctx, qIslands, islandCutoff).Scan(&rep.Numbers.Islands); err != nil {
		return Report{}, fmt.Errorf("统计 islands 失败：%w", err)
	}
	if err := s.pool.QueryRow(ctx, qObserving, islandCutoff).Scan(&rep.Numbers.Observing); err != nil {
		return Report{}, fmt.Errorf("统计 observing 失败：%w", err)
	}

	// 3 个信号
	var actors int
	if err := s.pool.QueryRow(ctx, qBidirectional).Scan(&actors); err != nil {
		return Report{}, fmt.Errorf("统计双向性失败：%w", err)
	}
	rep.Signals.ReuseBidirectional = actors >= 2
	if err := s.pool.QueryRow(ctx, qOrigins, since).Scan(&rep.Signals.OriginCount); err != nil {
		return Report{}, fmt.Errorf("统计 origin_count 失败：%w", err)
	}
	if err := s.pool.QueryRow(ctx, qActivePeople, since).Scan(&rep.Signals.ActivePeople); err != nil {
		return Report{}, fmt.Errorf("统计 active_people 失败：%w", err)
	}
	if err := s.pool.QueryRow(ctx, qRejected).Scan(&rep.Signals.UsageRejectedTotal); err != nil {
		return Report{}, fmt.Errorf("读 usage_rejected_total 失败：%w", err)
	}

	// 复用最多的条目
	rows, err := s.pool.Query(ctx, qTopEntries, since)
	if err != nil {
		return Report{}, fmt.Errorf("统计 top_entries 失败：%w", err)
	}
	for rows.Next() {
		var it TopEntry
		if err := rows.Scan(&it.ID, &it.Name, &it.Users, &it.Rounds); err != nil {
			rows.Close()
			return Report{}, fmt.Errorf("读 top_entries 失败：%w", err)
		}
		rep.TopEntries = append(rep.TopEntries, it)
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return Report{}, fmt.Errorf("读 top_entries 失败：%w", err)
	}
	rows.Close()

	// 最近发布
	rows, err = s.pool.Query(ctx, qRecent)
	if err != nil {
		return Report{}, fmt.Errorf("统计 recent 失败：%w", err)
	}
	for rows.Next() {
		var it RecentEntry
		if err := rows.Scan(&it.ID, &it.Name, &it.OwnerOpenID, &it.OwnerName, &it.AtMs); err != nil {
			rows.Close()
			return Report{}, fmt.Errorf("读 recent 失败：%w", err)
		}
		rep.Recent = append(rep.Recent, it)
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return Report{}, fmt.Errorf("读 recent 失败：%w", err)
	}
	rows.Close()

	// 月度快照（没有快照时返回空串，客户端不展示）
	if err := s.pool.QueryRow(ctx, qSnapshot).Scan(&rep.Snapshot); err != nil {
		return Report{}, fmt.Errorf("读 report_snapshot 失败：%w", err)
	}
	return rep, nil
}
