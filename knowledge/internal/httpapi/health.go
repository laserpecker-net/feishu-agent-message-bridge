package httpapi

import (
	"context"
	"net/http"
	"time"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/buildinfo"
	"feishu.local/knowledge/internal/schema"
)

// healthResponse 是 `GET /healthz` 的响应体（KS-SPEC.md §5.1）。
// 字段顺序即输出顺序，方便人读与断言之。
type healthResponse struct {
	OK                 bool   `json:"ok"`
	Version            string `json:"version"`
	API                string `json:"api"`
	CodeHash           string `json:"code_hash"`
	NormImplHash       string `json:"norm_impl_hash"`
	Rev                int64  `json:"rev"`
	HashAlgo           string `json:"hash_algo"`
	Schema             int    `json:"schema"`
	CompanyEntries     int64  `json:"company_entries"`
	AllowedOpenIDs     int    `json:"allowed_open_ids"`
	YouAllowed         *bool  `json:"you_allowed,omitempty"`
	DBOK               bool   `json:"db_ok"`
	UptimeS            int64  `json:"uptime_s"`
	UsageRejectedTotal int64  `json:"usage_rejected_total"`
}

const (
	// healthzDBTimeout 是 healthz 里查 DB 的上限：探针不能被 DB 卡住（KS-SPEC.md §8"健康不依赖网络"）
	healthzDBTimeout = 1 * time.Second
	// meta 键（KS-SPEC.md §3）
	metaKeyRev           = "rev"
	metaKeySchema        = "schema"
	metaKeyUsageRejected = "usage_rejected_total"
)

// healthz 是匿名端点（KS-SPEC.md §5.1）：不查飞书、不依赖网络；PG 挂了也要 200 + db_ok:false。
//
// 可选请求头 X-KS-Open-Id：带上时多返回一个 you_allowed（只回答"我自己还在不在名单里"，
// 不泄漏名单内容）；不带则该字段省略。
func (h *Handler) healthz(w http.ResponseWriter, r *http.Request) {
	resp := healthResponse{
		OK:             true,
		Version:        h.deps.Version,
		API:            buildinfo.APIVersion,
		CodeHash:       h.deps.CodeHash,
		NormImplHash:   h.deps.NormImplHash,
		HashAlgo:       h.deps.HashAlgo,
		Schema:         schema.Version,
		AllowedOpenIDs: h.deps.Auth.Whitelist().AllowedCount(),
		UptimeS:        int64(h.now().Sub(h.startedAt) / time.Second),
	}

	// you_allowed 只在带了 X-KS-Open-Id 时出现。格式不对 → false（healthz 不做 401，它不是业务端点）。
	if openID := r.Header.Get(auth.HeaderOpenID); openID != "" {
		allowed := h.deps.Auth.AllowedOpenID(openID)
		resp.YouAllowed = &allowed
	}

	if h.deps.DB != nil {
		ctx, cancel := context.WithTimeout(r.Context(), healthzDBTimeout)
		stats, err := h.readStats(ctx)
		cancel()
		switch {
		case err != nil:
			// db_ok=false 但 HTTP 仍 200：客户端据 db_ok 决定降级，不要让它以为"KS 进程挂了"
			resp.DBOK = false
			h.log.Warn("healthz: DB 不可用", "req_id", ReqID(r.Context()), "err", err.Error())
		default:
			resp.DBOK = true
			resp.Rev = stats.rev
			resp.Schema = stats.schema
			resp.CompanyEntries = stats.entries
			resp.UsageRejectedTotal = stats.rejected
		}
	}

	writeJSON(w, http.StatusOK, resp)
}

type healthStats struct {
	rev      int64
	schema   int
	entries  int64
	rejected int64
}

// readStats 读 healthz 需要的四个数：ks_meta 的 rev/schema/usage_rejected_total + 可见条目数。
func (h *Handler) readStats(ctx context.Context) (healthStats, error) {
	var stats healthStats

	rows, err := h.deps.DB.Query(ctx,
		`SELECT key, value FROM ks_meta WHERE key = ANY($1)`,
		[]string{metaKeyRev, metaKeySchema, metaKeyUsageRejected})
	if err != nil {
		return stats, err
	}
	defer rows.Close()

	for rows.Next() {
		var key, value string
		if err := rows.Scan(&key, &value); err != nil {
			return stats, err
		}
		switch key {
		case metaKeyRev:
			stats.rev = parseMetaInt(value)
		case metaKeySchema:
			stats.schema = int(parseMetaInt(value))
		case metaKeyUsageRejected:
			stats.rejected = parseMetaInt(value)
		}
	}
	if err := rows.Err(); err != nil {
		return stats, err
	}

	// 条目数按"本部署允许的 scope"算（KS_SCOPES），不在这里写 scope 字面量：
	// handler 里不允许出现范围判断（KS-SPEC.md §4.4）。
	if err := h.deps.DB.QueryRow(ctx,
		`SELECT count(*) FROM teaching WHERE status = 'active' AND scope = ANY($1)`,
		h.deps.Scopes).Scan(&stats.entries); err != nil {
		return stats, err
	}
	return stats, nil
}

// parseMetaInt 宽容解析 ks_meta 里的整数值：坏了就返回 0（healthz 不该因为一个数字崩掉）。
func parseMetaInt(raw string) int64 {
	var v int64
	for _, ch := range raw {
		if ch < '0' || ch > '9' {
			return 0
		}
		v = v*10 + int64(ch-'0')
		if v < 0 { // 溢出保护
			return 0
		}
	}
	return v
}
