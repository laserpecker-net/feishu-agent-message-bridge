package httpapi

import (
	"net/http"
	"strconv"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/policy"
)

// report 返回「6 个数字 + 3 个信号」（KS-SPEC.md §5.8）。
//
// 授权：团队透明（v1 恒真），但判定必须走 `internal/policy`——handler 里不写角色/范围判断。
func (h *Handler) report(w http.ResponseWriter, r *http.Request, actor auth.Actor) {
	if h.deps.Metrics == nil {
		writeError(w, r, h.log, ErrUnavailable)
		return
	}
	if !policy.Allowed(policy.ActionReport, actor, policy.Subject{}) {
		writeError(w, r, h.log, ErrNotAllowedForbidden)
		return
	}

	days := metrics.DefaultDays
	if raw := r.URL.Query().Get("days"); raw != "" {
		parsed, err := strconv.Atoi(raw)
		if err != nil || parsed < 1 {
			writeError(w, r, h.log, InvalidField(errDays))
			return
		}
		days = parsed
	}

	rep, err := h.deps.Metrics.Report(r.Context(), days)
	if err != nil {
		writeError(w, r, h.log, err) // 未识别错误 → 500 internal（不回显细节）
		return
	}
	writeJSON(w, http.StatusOK, rep)
}
