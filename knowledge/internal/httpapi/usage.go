package httpapi

import (
	"errors"
	"net/http"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/usage"
)

// usageRequest 是 `POST /v1/usage` 的请求体（KS-SPEC.md §5.3）。
// 身份字段（origin/actor_open_id）由服务端派生，body 里出现会被 decodeBody 拒成 400。
type usageRequest struct {
	Phase  string              `json:"phase"`
	Events []usageEventRequest `json:"events"`
}

type usageEventRequest struct {
	EventRef    string   `json:"event_ref"`
	TeachingIDs []string `json:"teaching_ids"`
}

// usage 整体替换注入集合：每个 event_ref 一个事务，幂等、可重放（KS-SPEC.md §5.3）。
//
// 语义：`teaching_ids=[]` = 清空；不可见/已撤回/不存在的 id 静默丢弃并计入 rejected；
// 响应只看 `applied`（观测用），客户端以 HTTP 200 作为"可以从 pending 删掉"的依据。
func (h *Handler) usage(w http.ResponseWriter, r *http.Request, actor auth.Actor) {
	if h.deps.Usage == nil {
		writeError(w, r, h.log, ErrUnavailable)
		return
	}

	var req usageRequest
	if err := h.decodeBody(r, &req); err != nil {
		writeError(w, r, h.log, err)
		return
	}

	events := make([]usage.Event, 0, len(req.Events))
	for _, ev := range req.Events {
		events = append(events, usage.Event{EventRef: ev.EventRef, TeachingIDs: ev.TeachingIDs})
	}

	res, err := h.deps.Usage.Replace(r.Context(), usage.ReplaceInput{
		Phase:  req.Phase,
		Events: events,
		Actor:  actor,
	})
	if err != nil {
		if errors.Is(err, usage.ErrInvalid) {
			writeError(w, r, h.log, InvalidField(err))
			return
		}
		writeError(w, r, h.log, err) // 未识别错误 → 500 internal（不回显细节）
		return
	}

	writeJSON(w, http.StatusOK, map[string]any{
		"ok":       true,
		"applied":  res.Applied,
		"rejected": res.Rejected,
	})
}
