package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"time"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/items"
	"feishu.local/console/internal/store"
)

// 请求体上限与批量上限（批量是防误操作，不是知识库容量限制）。
const (
	maxJSONBody = 64 * 1024
	// 设备接口一次最多 500 条，正文各 ≤500 字：留 2 MiB 余量（bootstrap 会整批灌入）。
	maxDeviceJSONBody = 2 * 1024 * 1024
	maxBatchItems     = 50
)

// ItemMarker 是标记动作需要的持久化能力；*store.Store 实现它，测试用假实现。
type ItemMarker interface {
	Mark(ctx context.Context, itemID, actor, action, note string, nowMS int64) (*store.Item, error)
}

type markRequest struct {
	Action string `json:"action"`
	Note   string `json:"note"`
}

type batchRequest struct {
	IDs    []string `json:"ids"`
	Action string   `json:"action"`
	Note   string   `json:"note"`
}

// registerItemRoutes 挂标记接口（会话 + CSRF 双门）。
func registerItemRoutes(mux *http.ServeMux, deps Deps, authenticator *auth.Authenticator) {
	mux.HandleFunc("POST /api/items/{id}/mark", authenticator.WithCSRF(func(w http.ResponseWriter, r *http.Request, openID string) {
		var payload markRequest
		if !readJSONBody(w, r, &payload) {
			return
		}
		if _, err := items.ParseAction(payload.Action); err != nil {
			writeJSONError(w, http.StatusBadRequest, "unknown_action", "不认识的动作")
			return
		}
		item, err := deps.Items.Mark(r.Context(), r.PathValue("id"), openID, payload.Action, payload.Note,
			time.Now().UnixMilli())
		if err != nil {
			writeMarkError(w, err)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "item": item})
	}))

	mux.HandleFunc("POST /api/items/batch", authenticator.WithCSRF(func(w http.ResponseWriter, r *http.Request, openID string) {
		var payload batchRequest
		if !readJSONBody(w, r, &payload) {
			return
		}
		if len(payload.IDs) == 0 {
			writeJSONError(w, http.StatusBadRequest, "bad_request", "ids 不能为空")
			return
		}
		if _, err := items.ParseAction(payload.Action); err != nil {
			writeJSONError(w, http.StatusBadRequest, "unknown_action", "不认识的动作")
			return
		}
		if len(payload.IDs) > maxBatchItems {
			writeJSONError(w, http.StatusBadRequest, "too_many",
				"一次最多 "+itoa(maxBatchItems)+" 条；分批点，别一次改太多")
			return
		}
		results := make([]map[string]any, 0, len(payload.IDs))
		for _, id := range payload.IDs {
			item, err := deps.Items.Mark(r.Context(), id, openID, payload.Action, payload.Note,
				time.Now().UnixMilli())
			if err != nil {
				results = append(results, map[string]any{"id": id, "ok": false, "error": markErrorCode(err)})
				continue
			}
			results = append(results, map[string]any{"id": id, "ok": true, "state": item.State, "rev": item.Rev})
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "results": results})
	}))
}

// readJSONBody 是写接口的三道门：Content-Type、体积、合法 JSON。
func readJSONBody(w http.ResponseWriter, r *http.Request, dst any) bool {
	return readJSONBodyLimit(w, r, dst, maxJSONBody)
}

// readJSONBodyLimit 与 readJSONBody 相同，但可指定体积上限（设备接口要走大批量）。
// 超限返回 413（不是 400）——客户端要能区分"太大"和"格式错"。
func readJSONBodyLimit(w http.ResponseWriter, r *http.Request, dst any, limit int) bool {
	if contentType := r.Header.Get("Content-Type"); contentType != "" &&
		!hasJSONPrefix(contentType) {
		writeJSONError(w, http.StatusUnsupportedMediaType, "bad_content_type", "只收 application/json")
		return false
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, int64(limit)+1))
	if err != nil {
		writeJSONError(w, http.StatusBadRequest, "bad_request", "读请求体失败")
		return false
	}
	if len(raw) > limit {
		writeJSONError(w, http.StatusRequestEntityTooLarge, "too_large",
			"请求体超过 "+itoa(limit/1024)+" KiB，请分批上报")
		return false
	}
	if err := json.Unmarshal(raw, dst); err != nil {
		writeJSONError(w, http.StatusBadRequest, "bad_request", "请求体不是合法 JSON")
		return false
	}
	return true
}

func writeMarkError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, items.ErrUnknownAction):
		writeJSONError(w, http.StatusBadRequest, "unknown_action", "不认识的动作")
	case errors.Is(err, items.ErrInvalidTransition):
		writeJSONError(w, http.StatusConflict, "invalid_transition", "当前状态不允许这个动作（可能已经点过了）")
	case errors.Is(err, store.ErrNotFound):
		writeJSONError(w, http.StatusNotFound, "not_found", "没有这条知识")
	default:
		writeJSONError(w, http.StatusInternalServerError, "internal", "标记失败："+err.Error())
	}
}

func markErrorCode(err error) string {
	switch {
	case errors.Is(err, items.ErrUnknownAction):
		return "unknown_action"
	case errors.Is(err, items.ErrInvalidTransition):
		return "invalid_transition"
	case errors.Is(err, store.ErrNotFound):
		return "not_found"
	default:
		return "internal"
	}
}

func hasJSONPrefix(contentType string) bool {
	for i := 0; i+len("application/json") <= len(contentType); i++ {
		if contentType[i:i+len("application/json")] == "application/json" {
			return true
		}
	}
	return false
}
