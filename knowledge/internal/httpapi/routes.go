package httpapi

import (
	"net/http"

	"feishu.local/knowledge/internal/auth"
)

// New 装配路由与中间件链，返回可直接挂到 http.Server 的 handler。
//
// 中间件顺序（外 → 内）：reqID → recover → accessLog → limitBody(64 KiB) → rateLimit；
// 身份在 handler 之前（withAuth），授权判定只走 internal/policy（handler 里不做范围判断）。
//
// 端点表见 KS-SPEC.md §5：`/healthz` 匿名（仅回环），其余 `/v1/*` 都要身份头。
func New(deps Deps) http.Handler {
	h := newHandler(deps)
	mux := http.NewServeMux()
	registeredPaths := make(map[string]struct{}, 8)

	// route 注册端点，并为"同路径其它方法"补一个 JSON 405（默认 ServeMux 的 405 是纯文本，
	// 客户端拿到非 JSON 会多一条解析失败分支）。每个路径只注册一次兜底。
	route := func(method, path string, handler http.HandlerFunc) {
		mux.HandleFunc(method+" "+path, handler)
		if _, ok := registeredPaths[path]; !ok {
			registeredPaths[path] = struct{}{}
			mux.HandleFunc(path, h.methodNotAllowed)
		}
	}
	// routeAuthed 在 route 外面套身份：先 401/403，再进 handler。
	routeAuthed := func(method, path string, handler func(http.ResponseWriter, *http.Request, auth.Actor)) {
		route(method, path, h.withAuth(handler))
	}

	// 匿名探针（KS-SPEC.md §5.1）
	route(http.MethodGet, "/healthz", h.healthz)

	// 业务端点（KS-SPEC.md §5.2–§5.8）：身份 + 路由先接上，
	// handler 实体随后接入；在此之前统一返回 501 的契约 JSON，
	// 让客户端能区分"服务在、端点没实现"（501）与"服务不在"（连接失败）。
	routeAuthed(http.MethodPost, "/v1/retrieve", h.retrieve)
	routeAuthed(http.MethodPost, "/v1/usage", h.usage)
	routeAuthed(http.MethodPost, "/v1/teachings", h.createTeaching)
	routeAuthed(http.MethodPost, "/v1/teachings/{id}/revoke", h.revokeTeaching)
	routeAuthed(http.MethodGet, "/v1/teachings", h.listTeachings)
	routeAuthed(http.MethodGet, "/v1/report", h.report)

	mux.HandleFunc("/", h.notFound)

	return chain(mux, h.reqID, h.recoverer, h.accessLog, h.limitBody, h.rateLimit)
}

// withAuth 是身份中间件（KS-SPEC.md §4.1）：失败 401 unauthorized / 403 not_allowed，
// 成功把 Actor 放进 ctx（访问日志的 origin 也从这里来）。
func (h *Handler) withAuth(next func(http.ResponseWriter, *http.Request, auth.Actor)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		actor, err := h.deps.Auth.Identify(r)
		if err != nil {
			writeError(w, r, h.log, err)
			return
		}
		next(w, r.WithContext(auth.WithActor(r.Context(), actor)), actor)
	}
}

func (h *Handler) notImplemented(w http.ResponseWriter, r *http.Request, _ auth.Actor) {
	writeError(w, r, h.log, ErrNotImplemented)
}

func (h *Handler) notFound(w http.ResponseWriter, r *http.Request) {
	writeError(w, r, h.log, ErrNotFound)
}

func (h *Handler) methodNotAllowed(w http.ResponseWriter, r *http.Request) {
	writeError(w, r, h.log, ErrMethodNotAllowed)
}
