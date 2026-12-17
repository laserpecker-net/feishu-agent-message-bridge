package ks

import (
	"context"
	"encoding/json"
	"log/slog"
	"time"
)

// OutboxRepo 是 worker 需要的持久化能力；*store.Store 实现它，测试用内存实现。
type OutboxRepo interface {
	DueOutbox(ctx context.Context, nowMS int64, limit int) ([]OutboxRow, error)
	CompleteShare(ctx context.Context, outboxID, itemID, ksID string, nowMS int64) error
	CompleteRevoke(ctx context.Context, outboxID, itemID string) error
	FailOutbox(ctx context.Context, outboxID, itemID, lastError string,
		attempts, nextAtMS int64, permanent bool) error
}

// OutboxRow 与 store.OutboxRow 同构（避免 worker 依赖 store 的具体类型）。
type OutboxRow struct {
	ID       string
	ItemID   string
	Op       string
	Payload  json.RawMessage
	Attempts int
}

var backoffS = []int64{30, 60, 120, 300}

// stopPause 是 401/403 后的暂停时长：401（配置错）停 24h，403（没登记/没权限）停 15min。
const (
	stopPause401 = 24 * time.Hour
	stopPause403 = 15 * time.Minute
)

// Worker 负责把"点过共享/撤回"的意图真正投到 KS。
//
// 它只在后台跑，不参与 HTTP 请求；失败按 backoffS 退避，401/403 暂停（要人去修配置/加名单）。
type Worker struct {
	Repo   OutboxRepo
	Client *Client
	Logger *slog.Logger
	Now    func() int64
	// Paused 为真时本轮不投（由 401/403 设置），到 resetAtMS 自动恢复。
	Paused    bool
	resetAtMS int64
}

// Tick 处理一轮到期任务，返回本轮成功投递数。
func (w *Worker) Tick(ctx context.Context, nowMS int64) int {
	if w.Paused {
		return 0
	}
	logger := w.logger()
	rows, err := w.Repo.DueOutbox(ctx, nowMS, 20)
	if err != nil {
		logger.Warn("取投递任务失败", "err", err)
		return 0
	}
	done := 0
	for _, row := range rows {
		result := w.execute(ctx, row)
		switch {
		case row.Op == "share" && result.OK():
			_ = w.Repo.CompleteShare(ctx, row.ID, row.ItemID, result.ID, nowMS)
			done++
			logger.Info("共享已投递", "item", row.ItemID, "ks_id", result.ID, "deduped", result.Deduped)
		case row.Op == "revoke" && (result.OK() || result.Status == 404):
			_ = w.Repo.CompleteRevoke(ctx, row.ID, row.ItemID)
			done++
			logger.Info("共享已撤回", "item", row.ItemID, "status", result.Status)
		case result.Stop:
			// 401/403：配置问题，重试没用，暂停整个投递（出队会让"共享中"永远卡住）。
			pause := stopPause403
			if result.Status == 401 {
				pause = stopPause401
			}
			attempts := int64(row.Attempts) + 1
			next := nowMS + pause.Milliseconds()
			_ = w.Repo.FailOutbox(ctx, row.ID, row.ItemID, result.ErrorCode, attempts, next, false)
			w.Paused = true
			w.resetAtMS = next
			logger.Error("KS 拒绝写入，暂停投递", "status", result.Status, "detail", result.Detail, "resume_at_ms", next)
			return done
		case result.Retryable:
			attempts := int64(row.Attempts) + 1
			delay := backoffS[minInt(int(attempts)-1, len(backoffS)-1)]
			next := nowMS + delay*1000
			_ = w.Repo.FailOutbox(ctx, row.ID, row.ItemID, result.ErrorCode, attempts, next, false)
			logger.Warn("投递失败，稍后重试", "item", row.ItemID, "op", row.Op, "code", result.ErrorCode, "delay_s", delay)
		default:
			// 400/413 等：payload 有问题，重试也不会成功 → 标 failed 出队，让人在界面看到。
			attempts := int64(row.Attempts) + 1
			_ = w.Repo.FailOutbox(ctx, row.ID, row.ItemID, result.ErrorCode, attempts, nowMS, true)
			logger.Error("投递被 KS 拒绝（不重试）", "item", row.ItemID, "op", row.Op, "code", result.ErrorCode, "detail", result.Detail)
		}
	}
	return done
}

// Run 常驻循环，直到 ctx 取消。
func (w *Worker) Run(ctx context.Context, interval time.Duration) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			if w.Paused && now.UnixMilli() >= w.resetAtMS {
				w.Paused = false
				w.logger().Info("暂停结束，恢复投递")
			}
			w.Tick(ctx, now.UnixMilli())
		}
	}
}

func (w *Worker) execute(ctx context.Context, row OutboxRow) Result {
	switch row.Op {
	case "share":
		var payload struct {
			OwnerOpenID string `json:"owner_open_id"`
			Kind        string `json:"kind"`
			Text        string `json:"text"`
			Name        string `json:"name"`
			Expose      string `json:"expose"`
		}
		if err := json.Unmarshal(row.Payload, &payload); err != nil {
			return Result{ErrorCode: "bad_payload", Detail: err.Error()}
		}
		return w.Client.Share(ctx, ShareRequest{
			Owner: payload.OwnerOpenID, Kind: payload.Kind, Text: payload.Text,
			Name: payload.Name, Expose: payload.Expose,
		})
	case "revoke":
		var payload struct {
			KsID        string `json:"ks_id"`
			OwnerOpenID string `json:"owner_open_id"`
		}
		if err := json.Unmarshal(row.Payload, &payload); err != nil || payload.KsID == "" {
			return Result{ErrorCode: "bad_payload"}
		}
		return w.Client.Revoke(ctx, payload.OwnerOpenID, payload.KsID)
	default:
		return Result{ErrorCode: "unknown_op"}
	}
}

func (w *Worker) logger() *slog.Logger {
	if w.Logger != nil {
		return w.Logger
	}
	return slog.Default()
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}
