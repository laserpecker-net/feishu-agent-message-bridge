package httpapi

import (
	"context"
	"net/http"
	"strconv"
	"time"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/items"
	"feishu.local/console/internal/store"
)

// ItemsRepo 是列表/详情/统计需要的读能力；*store.Store 实现它，测试用假实现。
type ItemsRepo interface {
	ListItems(ctx context.Context, owner, state string, beforeRev int64, limit int) ([]store.Item, error)
	GetItem(ctx context.Context, id string) (*store.Item, error)
	DecisionsForItem(ctx context.Context, itemID string) ([]store.Decision, error)
	CountStates(ctx context.Context, owner string) (map[string]int, error)
	KSLinkFor(ctx context.Context, itemID string) (*store.KSLink, error)
	OutboxDepth(ctx context.Context) (int, error)
	FailedKsLinks(ctx context.Context) (int, error)
	Machines(ctx context.Context, owner string) ([]store.MachineStatus, error)
}

const (
	defaultPageSize = 50
	maxPageSize     = 200
)

// registerQueryRoutes 挂只读接口（会话即可，不需要 CSRF）。
func registerQueryRoutes(mux *http.ServeMux, deps Deps, authenticator *auth.Authenticator) {
	mux.HandleFunc("GET /api/items", authenticator.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		state := r.URL.Query().Get("state")
		if state != "" {
			if !validState(state) {
				writeJSONError(w, http.StatusBadRequest, "bad_state", "state 只能是 pending/private/shared/rejected")
				return
			}
		}
		limit := defaultPageSize
		if raw := r.URL.Query().Get("limit"); raw != "" {
			parsed, err := strconv.Atoi(raw)
			if err != nil || parsed <= 0 {
				writeJSONError(w, http.StatusBadRequest, "bad_limit", "limit 必须是正整数")
				return
			}
			limit = parsed
			if limit > maxPageSize {
				limit = maxPageSize
			}
		}
		var beforeRev int64
		if raw := r.URL.Query().Get("cursor"); raw != "" {
			parsed, err := strconv.ParseInt(raw, 10, 64)
			if err != nil || parsed < 0 {
				writeJSONError(w, http.StatusBadRequest, "bad_cursor", "cursor 必须是 rev 数字")
				return
			}
			beforeRev = parsed
		}
		list, err := deps.ItemsRepo.ListItems(r.Context(), openID, state, beforeRev, limit)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读列表失败")
			return
		}
		var nextCursor int64
		if len(list) == limit {
			nextCursor = list[len(list)-1].Rev
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok": true, "items": list, "next_cursor": nextCursor, "count": len(list),
		})
	}))

	mux.HandleFunc("GET /api/items/{id}", authenticator.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		item, err := deps.ItemsRepo.GetItem(r.Context(), r.PathValue("id"))
		if err != nil || item == nil || item.OwnerOpenID != openID {
			writeJSONError(w, http.StatusNotFound, "not_found", "没有这条知识")
			return
		}
		decisions, err := deps.ItemsRepo.DecisionsForItem(r.Context(), item.ID)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读审计链失败")
			return
		}
		link, err := deps.ItemsRepo.KSLinkFor(r.Context(), item.ID)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读共享状态失败")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok": true, "item": item, "decisions": decisions, "ks_link": link,
		})
	}))

	mux.HandleFunc("GET /api/health", authenticator.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		depth, err := deps.ItemsRepo.OutboxDepth(r.Context())
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读投递队列失败")
			return
		}
		failed, err := deps.ItemsRepo.FailedKsLinks(r.Context())
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读投递失败数失败")
			return
		}
		machines, err := deps.ItemsRepo.Machines(r.Context(), openID)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读机器状态失败")
			return
		}
		ksOK := false
		ksError := ""
		if deps.KSReport != nil {
			probeCtx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
			defer cancel()
			if _, probeErr := deps.KSReport(probeCtx, openID, 1); probeErr != nil {
				ksError = probeErr.Error()
			} else {
				ksOK = true
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":           true,
			"ks_ok":        ksOK,
			"ks_error":     ksError,
			"outbox_depth": depth,
			"ks_failed":    failed,
			"machines":     machines,
			"now_ms":       time.Now().UnixMilli(),
		})
	}))

	mux.HandleFunc("GET /api/stats", authenticator.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		counts, err := deps.ItemsRepo.CountStates(r.Context(), openID)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "统计失败")
			return
		}
		payload := map[string]any{
			"ok": true, "counts": counts,
			"states": []string{"pending", "private", "shared", "rejected"},
		}
		if deps.KSReport != nil {
			report, err := deps.KSReport(r.Context(), openID, 30)
			if err != nil {
				payload["ks"] = map[string]any{"ok": false, "error": err.Error()}
			} else {
				payload["ks"] = report
			}
		}
		writeJSON(w, http.StatusOK, payload)
	}))
}

func validState(state string) bool {
	switch items.State(state) {
	case items.Pending, items.Private, items.Shared, items.Rejected:
		return true
	}
	return false
}
