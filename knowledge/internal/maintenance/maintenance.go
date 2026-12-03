// Package maintenance 实现进程内的维护作业（KS-SPEC.md §8.1）。
//
// 与请求共用同一个 PG 连接池，所以每批必须短：单批目标 <50 ms、批间 sleep 20 ms；
// 每一步失败只记日志、不中断后续步骤（否则一个坏批次会让后面的清理永远不跑）。
package maintenance

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/teaching"
)

// 契约常量（KS-SPEC.md §3/§8.1）。
const (
	// UsageBatchSize 是单批删除行数（循环到 RowsAffected < 5000）。
	UsageBatchSize = 5000
	// BatchSleep 是批间休眠，把 IO 让给在线请求。
	BatchSleep = 20 * time.Millisecond
	// UsageRetentionDays 是 teaching_usage 保留期（400 天）。
	UsageRetentionDays = 400
)

// Store 执行维护作业。
type Store struct {
	pool   *pgxpool.Pool
	logger *slog.Logger
	now    func() int64
	sleep  func(context.Context, time.Duration) error
}

// New 构造 Store。
func New(pool *pgxpool.Pool, logger *slog.Logger) *Store {
	return &Store{
		pool:   pool,
		logger: logger,
		now:    func() int64 { return time.Now().UnixMilli() },
		sleep:  sleepCtx,
	}
}

// WithNow 注入时钟；WithSleep 注入批间休眠（测试里不真的睡）。
func (s *Store) WithNow(now func() int64) *Store { clone := *s; clone.now = now; return &clone }
func (s *Store) WithSleep(fn func(context.Context, time.Duration) error) *Store {
	clone := *s
	clone.sleep = fn
	return &clone
}

// Result 是一次日作业的可观测结果。
type Result struct {
	UsageDeleted  int64   `json:"usage_deleted"`
	UsageBatches  int     `json:"usage_batches"`
	BodiesCleared int64   `json:"bodies_cleared"`
	OrphanTokens  int64   `json:"orphan_tokens"`
	SnapshotDay   string  `json:"snapshot_day,omitempty"`
	BatchMsMax    int64   `json:"batch_ms_max"`
	BatchMs       []int64 `json:"batch_ms,omitempty"`
}

// PurgeUsage 分批删除过期 usage（KS-SPEC.md §8.1 ②）。
//
// 用 `ctid IN (SELECT ctid … ORDER BY used_at_ms LIMIT 5000)`：PG 没有 SQLite 的
// rowid/`changes()`，ctid 是分批删除的标准写法；批量小、能走 (used_at_ms, actor_open_id) 索引。
func (s *Store) PurgeUsage(ctx context.Context, beforeMs int64) (Result, error) {
	var res Result
	if s.pool == nil {
		return res, fmt.Errorf("连接池未初始化")
	}
	for {
		start := time.Now()
		var deleted int64
		err := pgxTx(ctx, s.pool, func(tx pgx.Tx) error {
			tag, err := tx.Exec(ctx, `
				DELETE FROM teaching_usage
				 WHERE ctid IN (SELECT ctid FROM teaching_usage
				                 WHERE used_at_ms < $1
				                 ORDER BY used_at_ms
				                 LIMIT $2)`, beforeMs, UsageBatchSize)
			if err != nil {
				return err
			}
			deleted = tag.RowsAffected()
			return nil
		})
		if err != nil {
			return res, fmt.Errorf("分批清理 usage 失败：%w", err)
		}

		batchMs := time.Since(start).Milliseconds()
		res.UsageBatches++
		res.BatchMs = append(res.BatchMs, batchMs)
		if batchMs > res.BatchMsMax {
			res.BatchMsMax = batchMs
		}
		res.UsageDeleted += deleted

		if s.logger != nil {
			s.logger.Info("maintenance", "step", "usage_purge", "deleted", deleted, "batch_ms", batchMs)
		}
		if deleted < UsageBatchSize {
			return res, nil
		}
		if err := s.sleep(ctx, BatchSleep); err != nil {
			return res, err
		}
	}
}

// PurgeRevokedBodies 清理撤回满 90 天的正文（KS-SPEC.md §8.1 ③）：
// 留 text_hash 与 status，便于审计"曾经存在过这条"；同时删掉它的倒排行。
func (s *Store) PurgeRevokedBodies(ctx context.Context, nowMs int64) (int64, error) {
	if s.pool == nil {
		return 0, fmt.Errorf("连接池未初始化")
	}
	var cleared int64
	err := pgxTx(ctx, s.pool, func(tx pgx.Tx) error {
		// 先取要清的 id（后面 audit 与倒排删除都用它；也避免"UPDATE 完不知道清了哪些"）
		rows, err := tx.Query(ctx, `
			SELECT id FROM teaching
			 WHERE status = 'revoked' AND purge_after_ms IS NOT NULL AND purge_after_ms <= $1
			 ORDER BY purge_after_ms
			 LIMIT 5000`, nowMs)
		if err != nil {
			return err
		}
		ids := make([]string, 0, 64)
		for rows.Next() {
			var id string
			if err := rows.Scan(&id); err != nil {
				rows.Close()
				return err
			}
			ids = append(ids, id)
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return err
		}
		rows.Close()
		if len(ids) == 0 {
			return nil
		}

		tag, err := tx.Exec(ctx, `
			UPDATE teaching SET text = '', purge_after_ms = NULL
			 WHERE id = ANY($1) AND status = 'revoked'`, ids)
		if err != nil {
			return err
		}
		cleared = tag.RowsAffected()

		if _, err := tx.Exec(ctx, `
			DELETE FROM teaching_token WHERE teaching_id IN
			  (SELECT id FROM teaching WHERE status = 'revoked' AND text = '')`); err != nil {
			return err
		}

		for _, id := range ids {
			if err := teaching.WriteAudit(ctx, tx, teaching.AuditEntry{
				AtMs: nowMs, Action: "purge", TargetID: id,
				Detail: map[string]any{"step": "purge_body"},
			}); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return 0, fmt.Errorf("清理撤回正文失败：%w", err)
	}
	return cleared, nil
}

// OrphanTokens 是倒排孤儿巡检（KS-SPEC.md §8.1 ④，必须 = 0）。
func (s *Store) OrphanTokens(ctx context.Context) (int64, error) {
	if s.pool == nil {
		return 0, fmt.Errorf("连接池未初始化")
	}
	var n int64
	if err := s.pool.QueryRow(ctx, `
		SELECT COUNT(*) FROM teaching_token t
		 LEFT JOIN teaching g ON g.id = t.teaching_id
		 WHERE g.id IS NULL`).Scan(&n); err != nil {
		return 0, fmt.Errorf("孤儿倒排巡检失败：%w", err)
	}
	return n, nil
}

// Snapshot 写月度快照（jsonb，含 "v":1；同日 upsert 幂等）。
func (s *Store) Snapshot(ctx context.Context, day time.Time, report metrics.Report) error {
	if s.pool == nil {
		return fmt.Errorf("连接池未初始化")
	}
	payload, err := json.Marshal(struct {
		V int `json:"v"`
		metrics.Report
	}{V: 1, Report: report})
	if err != nil {
		return fmt.Errorf("序列化快照失败：%w", err)
	}
	dayStr := day.UTC().Format("2006-01-02")
	if _, err := s.pool.Exec(ctx, `
		INSERT INTO report_snapshot(day, metrics_json, computed_at_ms)
		VALUES ($1::date, $2::jsonb, $3)
		ON CONFLICT (day) DO UPDATE
		  SET metrics_json = EXCLUDED.metrics_json, computed_at_ms = EXCLUDED.computed_at_ms`,
		dayStr, payload, s.now()); err != nil {
		return fmt.Errorf("写快照失败：%w", err)
	}
	return nil
}

// VacuumAnalyze 更新统计信息（SPEC §8.1 ⑤）。VACUUM 不能跑在事务里，所以直接 Exec。
func (s *Store) VacuumAnalyze(ctx context.Context) error {
	if s.pool == nil {
		return fmt.Errorf("连接池未初始化")
	}
	if _, err := s.pool.Exec(ctx, `VACUUM (ANALYZE)`); err != nil {
		return fmt.Errorf("VACUUM (ANALYZE) 失败：%w", err)
	}
	return nil
}

// Daily 是 03:00 的日作业：分批清 usage → 清撤回正文 → 孤儿巡检 → 月度快照 → VACUUM。
// 每一步失败只记日志、继续下一步（一次故障不该让后面全部停摆）。
func (s *Store) Daily(ctx context.Context, reportFunc func(context.Context) (metrics.Report, error)) (Result, error) {
	var res Result
	if s.pool == nil {
		return res, fmt.Errorf("连接池未初始化")
	}
	now := s.now()
	failures := 0

	usageRes, err := s.PurgeUsage(ctx, now-UsageRetentionDays*86400000)
	res.UsageDeleted, res.UsageBatches, res.BatchMs, res.BatchMsMax = usageRes.UsageDeleted, usageRes.UsageBatches, usageRes.BatchMs, usageRes.BatchMsMax
	if err != nil {
		failures++
		s.logError("usage_purge", err)
	}

	if cleared, err := s.PurgeRevokedBodies(ctx, now); err != nil {
		failures++
		s.logError("purge_body", err)
	} else {
		res.BodiesCleared = cleared
		if s.logger != nil {
			s.logger.Info("maintenance", "step", "purge_body", "cleared", cleared)
		}
	}

	if n, err := s.OrphanTokens(ctx); err != nil {
		failures++
		s.logError("orphan_tokens", err)
	} else {
		res.OrphanTokens = n
		if s.logger != nil {
			s.logger.Info("maintenance", "step", "orphan_tokens", "count", n)
		}
		if n != 0 && s.logger != nil {
			s.logger.Warn("倒排孤儿巡检不为 0（应为 0）", "count", n)
		}
	}

	// 月度快照：每月 1 日写上月最后一天（同日 upsert 幂等）
	day := time.UnixMilli(now).UTC()
	if day.Day() == 1 && reportFunc != nil {
		if rep, err := reportFunc(ctx); err != nil {
			failures++
			s.logError("snapshot_report", err)
		} else {
			snapshotDay := day.AddDate(0, 0, -1)
			if err := s.Snapshot(ctx, snapshotDay, rep); err != nil {
				failures++
				s.logError("snapshot", err)
			} else {
				res.SnapshotDay = snapshotDay.Format("2006-01-02")
				if s.logger != nil {
					s.logger.Info("maintenance", "step", "snapshot", "day", res.SnapshotDay)
				}
			}
		}
	}

	if err := s.VacuumAnalyze(ctx); err != nil {
		failures++
		s.logError("vacuum", err)
	}

	if failures > 0 {
		return res, fmt.Errorf("维护作业有 %d 步失败（其余步骤已执行，详见日志）", failures)
	}
	return res, nil
}

func (s *Store) logError(step string, err error) {
	if s.logger != nil {
		s.logger.Error("maintenance", "step", step, "err", err.Error())
	}
}

func sleepCtx(ctx context.Context, d time.Duration) error {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

// pgxTx 是包里最小事务助手（不 import internal/db 是为了让维护作业能独立测试）。
func pgxTx(ctx context.Context, pool *pgxpool.Pool, fn func(pgx.Tx) error) error {
	tx, err := pool.Begin(ctx)
	if err != nil {
		return err
	}
	if err := fn(tx); err != nil {
		_ = tx.Rollback(context.WithoutCancel(ctx))
		return err
	}
	return tx.Commit(ctx)
}
