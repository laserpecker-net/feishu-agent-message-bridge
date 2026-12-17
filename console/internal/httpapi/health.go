package httpapi

import (
	"encoding/json"
	"net/http"

	"feishu.local/console/internal/config"
)

// healthPayload 是 /healthz 的响应。字段名是契约的一部分（部署与监控按它判定）。
type healthPayload struct {
	OK      bool   `json:"ok"`
	Version string `json:"version"`
	DBOK    bool   `json:"db_ok"`
	KSOK    bool   `json:"ks_ok"`
	Mode    string `json:"mode"`
}

// healthHandler 恒返回 200：数据库或 KS 挂了也要能看见"哪一项不健康"，
// 而不是让监控只看到连接失败（与 KS 的 /healthz 同一取向）。
func healthHandler(cfg *config.Config, deps Deps) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		payload := healthPayload{
			OK:      true,
			Version: Version,
			Mode:    cfg.Mode,
		}
		if deps.DBHealthy != nil {
			payload.DBOK = deps.DBHealthy()
		}
		if deps.KSHealthy != nil {
			payload.KSOK = deps.KSHealthy()
		}
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(payload)
	}
}
