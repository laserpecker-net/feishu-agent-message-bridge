package httpapi

import (
	"errors"
	"net/http"
	"strconv"
	"strings"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/policy"
	"feishu.local/knowledge/internal/teaching"
)

// 教材写接口（KS-SPEC.md §5.4/§5.5/§5.6）。
//
// 身份只认请求头（body 里的身份字段已被 decodeBody 拒成 400 identity_in_body）；
// owner 强制 = 请求头的 open_id，owner_name 取白名单该行——不能替别人署名。

type createTeachingRequest struct {
	Scope      string         `json:"scope"`
	Kind       string         `json:"kind"`
	Expose     string         `json:"expose"`
	Name       string         `json:"name"`
	Text       string         `json:"text"`
	Confidence float64        `json:"confidence"`
	Source     map[string]any `json:"source"`
}

type createTeachingResponse struct {
	OK          bool   `json:"ok"`
	ID          string `json:"id"`
	OwnerOpenID string `json:"owner_open_id"`
	OwnerName   string `json:"owner_name"`
	Deduped     bool   `json:"deduped,omitempty"`
}

// createTeaching 创建/去重（201 新建 / 200 去重）。
func (h *Handler) createTeaching(w http.ResponseWriter, r *http.Request, actor auth.Actor) {
	if h.deps.Teaching == nil {
		writeError(w, r, h.log, ErrUnavailable)
		return
	}

	var req createTeachingRequest
	if err := h.decodeBody(r, &req); err != nil {
		writeError(w, r, h.log, err)
		return
	}

	// scope 是否在本部署允许范围内：判定在 policy（handler 不做范围判断）
	if !policy.ScopeAllowed(req.Scope, h.deps.Scopes) {
		writeError(w, r, h.log, InvalidField(errScope))
		return
	}
	// 写 = 以本人名义（v1：owner 只能是请求头的 open_id）
	if !policy.Allowed(policy.ActionWrite, actor, policy.Subject{Owner: actor.OpenID, Scope: req.Scope, Status: "active"}) {
		writeError(w, r, h.log, ErrNotAllowedForbidden)
		return
	}

	out, err := h.deps.Teaching.Create(r.Context(), teaching.CreateInput{
		Scope:      req.Scope,
		Kind:       req.Kind,
		Expose:     req.Expose,
		Name:       req.Name,
		Text:       req.Text,
		Confidence: req.Confidence,
		Source:     req.Source,
		TenantKey:  h.deps.TenantKey,
		Actor:      actor,
	})
	if err != nil {
		if errors.Is(err, teaching.ErrInvalid) {
			writeError(w, r, h.log, InvalidField(err))
			return
		}
		writeError(w, r, h.log, err)
		return
	}

	status := http.StatusCreated
	if out.Deduped {
		status = http.StatusOK
	}
	writeJSON(w, status, createTeachingResponse{
		OK:          true,
		ID:          out.ID,
		OwnerOpenID: out.OwnerOpenID,
		OwnerName:   out.OwnerName,
		Deduped:     out.Deduped,
	})
}

type revokeTeachingResponse struct {
	OK          bool   `json:"ok"`
	ID          string `json:"id"`
	RevokedAtMs int64  `json:"revoked_at_ms"`
}

// revokeTeaching 撤回（幂等：重复撤回返回同一个 revoked_at_ms；不存在 → 404）。
func (h *Handler) revokeTeaching(w http.ResponseWriter, r *http.Request, actor auth.Actor) {
	if h.deps.Teaching == nil {
		writeError(w, r, h.log, ErrUnavailable)
		return
	}
	id := r.PathValue("id")
	if !policy.Allowed(policy.ActionRevoke, actor, policy.Subject{Owner: "", Status: "active"}) {
		writeError(w, r, h.log, ErrNotAllowedForbidden)
		return
	}

	out, err := h.deps.Teaching.Revoke(r.Context(), id, actor)
	if err != nil {
		switch {
		case errors.Is(err, teaching.ErrNotFound):
			writeError(w, r, h.log, ErrNotFound)
		case errors.Is(err, teaching.ErrInvalid):
			writeError(w, r, h.log, InvalidField(err))
		default:
			writeError(w, r, h.log, err)
		}
		return
	}
	writeJSON(w, http.StatusOK, revokeTeachingResponse{OK: true, ID: out.ID, RevokedAtMs: out.RevokedAtMs})
}

type listTeachingsResponse struct {
	OK        bool                `json:"ok"`
	Teachings []teaching.ListItem `json:"teachings"`
	// NextAfter 是"下一页从这里开始"的游标（`<created_at_ms>:<id>`）：空串 = 没有下一页。
	// 以前不返回它，客户端读 `next_after` 永远是 None → 视野封顶单页 200 条，
	// 同文去重/新颖度在新库上会高估（2026-12-01 圆桌 A5）。
	NextAfter string `json:"next_after,omitempty"`
	HasMore   bool   `json:"has_more"`
}

// listTeachings 列出条目（给 `feishu-bridge teach shared list` 用，KS-SPEC.md §5.6）。
func (h *Handler) listTeachings(w http.ResponseWriter, r *http.Request, actor auth.Actor) {
	if h.deps.Teaching == nil {
		writeError(w, r, h.log, ErrUnavailable)
		return
	}
	if !policy.Visible(actor, policy.Subject{}) { // v1 恒真
		writeError(w, r, h.log, ErrNotAllowedForbidden)
		return
	}

	query := r.URL.Query()
	scope := strings.TrimSpace(query.Get("scope"))
	if scope != "" && !policy.ScopeAllowed(scope, h.deps.Scopes) {
		writeError(w, r, h.log, InvalidField(errScope))
		return
	}

	limit := teaching.DefaultListLimit
	if raw := query.Get("limit"); raw != "" {
		parsed, err := strconv.Atoi(raw)
		if err != nil || parsed < 1 {
			writeError(w, r, h.log, InvalidField(errLimit))
			return
		}
		limit = parsed
	}

	items, err := h.deps.Teaching.List(r.Context(), teaching.ListOptions{
		Scope: scope,
		Limit: limit,
		After: query.Get("after"),
	})
	if err != nil {
		if errors.Is(err, teaching.ErrInvalid) {
			writeError(w, r, h.log, InvalidField(err))
			return
		}
		writeError(w, r, h.log, err)
		return
	}
	if items == nil {
		items = []teaching.ListItem{}
	}
	resp := listTeachingsResponse{OK: true, Teachings: items}
	// 有没有下一页：**不能靠"多取一条"**（Store 会把 limit 夹到 MaxListLimit=200，正好多取不出来），
	// 而是拿最后一条的游标再探一条。2026-12-02 实测：limit=200 时 has_more 永远是 false，
	// 客户端只能看到 200 条（库里有 812 条），分页形同虚设。
	if len(items) == limit && len(items) > 0 {
		last := items[len(items)-1]
		cursor := strconv.FormatInt(last.AtMs, 10) + ":" + last.ID
		probe, probeErr := h.deps.Teaching.List(r.Context(), teaching.ListOptions{
			Scope: scope,
			Limit: 1,
			After: cursor,
		})
		if probeErr != nil {
			writeError(w, r, h.log, probeErr)
			return
		}
		if len(probe) > 0 {
			resp.HasMore = true
			resp.NextAfter = cursor
		}
	}
	writeJSON(w, http.StatusOK, resp)
}

var (
	errScope = errors.New("scope 不在本部署允许范围内（KS_SCOPES）")
	errLimit = errors.New("limit 必须是正整数（≤200）")
)
