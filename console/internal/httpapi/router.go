package httpapi

import (
	"context"
	"net/http"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/config"
	"feishu.local/console/internal/web"
)

// Version 由构建时 -ldflags "-X feishu.local/console/internal/httpapi.Version=..." 注入。
var Version = "dev"

// Deps 是 handler 依赖。nil 表示该依赖尚未接入：依赖它的路由返回 503，不假装成功。
type Deps struct {
	DBHealthy func() bool
	KSHealthy func() bool

	Login        LoginStore
	OAuth        *auth.OAuth
	Sessions     *auth.Sessions
	Allowed      *auth.AllowedOpenIDs
	Items        ItemMarker
	ItemsRepo    ItemsRepo
	KSReport     func(ctx context.Context, owner string, days int) (map[string]any, error)
	Devices      DeviceRepo
	Machines     *auth.Machines
	Tasks        TaskRepo
	SecureCookie bool
}

func (d Deps) authenticator() *auth.Authenticator {
	return &auth.Authenticator{Sessions: d.Sessions, SecureCookie: d.SecureCookie}
}

// New 返回**公网** handler：浏览器与登录相关路由；设备 API /v1/* 在这里不存在（404）。
func New(cfg *config.Config, deps Deps) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", healthHandler(cfg, deps))
	if deps.Sessions != nil {
		registerAuthRoutes(mux, cfg, deps, deps.authenticator())
		if deps.Items != nil {
			registerItemRoutes(mux, deps, deps.authenticator())
		}
		if deps.ItemsRepo != nil {
			registerQueryRoutes(mux, deps, deps.authenticator())
		}
		if deps.Tasks != nil {
			registerTaskRoutes(mux, deps, deps.authenticator())
		}
		mux.HandleFunc("GET /api/help", deps.authenticator().WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
			sections, err := web.Help()
			if err != nil {
				writeJSONError(w, http.StatusInternalServerError, "internal", "帮助文案读不到")
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"ok": true, "sections": sections})
		}))
	}
	mux.Handle("GET /", web.StaticHandler())
	return mux
}

// NewDevice 返回**内网** handler：在公网路由之上追加设备 API（/v1/*）。
func NewDevice(cfg *config.Config, deps Deps) http.Handler {
	base := New(cfg, deps)
	inner := http.NewServeMux()
	inner.Handle("/", base)
	if deps.Devices != nil && deps.Machines != nil {
		registerDeviceRoutes(inner, deps)
		if deps.Tasks != nil {
			registerDeviceTaskRoutes(inner, deps, deps.withDevice)
		}
	}
	return inner
}
