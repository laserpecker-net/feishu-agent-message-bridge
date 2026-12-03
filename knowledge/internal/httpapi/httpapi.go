// Package httpapi 是 KS 的 HTTP 层（KS-IMPLEMENTATION.md §6、KS-SPEC.md §5）。
//
// 结构：路由只做"方法 + 路径 → handler"；身份在 internal/auth；授权在 internal/policy；
// 错误只经本包的 APIError 出口（**绝不回显请求体或身份头**）。
package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/search"
	"feishu.local/knowledge/internal/teaching"
	"feishu.local/knowledge/internal/usage"
)

// Deps 是 HTTP 层需要的外部依赖。全部通过这个结构注入，便于 httptest 与"PG 挂了"场景。
type Deps struct {
	Version      string   // 产品版本，-ldflags 注入
	CodeHash     string   // 二进制 sha256 前 8 位（buildinfo.CodeHash 启动时算一次）
	NormImplHash string   // 一致性语料的 text→tokens 全量 sha256（textnorm.ImplHash）
	HashAlgo     string   // 归一化算法版本，例如 nfkc-v1
	Scopes       []string // 本部署允许的 scope（KS_SCOPES）
	TenantKey    string   // KS_TENANT_KEY：仅落库备用（KS-SPEC.md §3）

	Auth   *auth.Authenticator
	DB     *pgxpool.Pool
	Logger *slog.Logger

	// 下表各模块为 nil 时，对应端点回 503（服务在、模块未接）——
	// 这样客户端能把"端点没接"和"服务不在"分开处理。
	Usage    *usage.Store
	Metrics  *metrics.Store
	Teaching *teaching.Store
	Searcher *search.Searcher

	RateLimit int              // 每个 open_id 每秒请求数（默认 20）
	RateBurst int              // 令牌桶容量（默认 2*RateLimit = 40）
	Now       func() time.Time // 可注入时钟（测试限流/uptime 用）；nil 表示 time.Now
}

// Handler 持有 HTTP 层状态（启动时间、限流器）。
type Handler struct {
	deps      Deps
	log       *slog.Logger
	startedAt time.Time
	limiter   *rateLimiter
	now       func() time.Time
}

func newHandler(deps Deps) *Handler {
	log := deps.Logger
	if log == nil {
		log = slog.New(slog.NewJSONHandler(discardWriter{}, nil))
	}
	now := deps.Now
	if now == nil {
		now = time.Now
	}
	rate, burst := deps.RateLimit, deps.RateBurst
	if rate <= 0 {
		rate = 20
	}
	if burst <= 0 {
		burst = 2 * rate // KS-SPEC.md §5.0：20 req/s，burst 40
	}
	if deps.HashAlgo == "" {
		deps.HashAlgo = schema.HashAlgo // 单一来源：schema 包定义 hash_algo
	}
	if deps.Auth == nil {
		// 没有身份组件 = 空名单（所有 /v1/* 403），而不是挂掉或"默认放行"
		deps.Auth = auth.New(nil, log)
	}
	return &Handler{
		deps:      deps,
		log:       log,
		startedAt: now(),
		limiter:   newRateLimiter(float64(rate), float64(burst), now),
		now:       now,
	}
}

// ---------- 统一出口 ----------

// writeJSON 是所有成功响应的唯一出口。
func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	if body == nil {
		return
	}
	_ = json.NewEncoder(w).Encode(body)
}

// writeError 是所有错误响应的唯一出口：只回 code/message，绝不回显 body 或身份头。
func writeError(w http.ResponseWriter, r *http.Request, log *slog.Logger, err error) {
	apiErr := AsAPIError(err)
	if apiErr.Status >= 500 {
		log.Error("request failed", "req_id", ReqID(r.Context()), "method", r.Method, "path", r.URL.Path,
			"status", apiErr.Status, "code", apiErr.Code, "err", err.Error())
	}
	body := map[string]any{
		"ok": false,
		"error": map[string]string{
			"code":    apiErr.Code,
			"message": apiErr.Message,
		},
	}
	writeJSON(w, apiErr.Status, body)
}

// APIError 是 HTTP 层唯一的错误类型（KS-SPEC.md §5.0 的错误码表）。
type APIError struct {
	Status  int
	Code    string
	Message string
}

func (e *APIError) Error() string { return e.Code + ": " + e.Message }

// 常用错误。
var (
	ErrBadRequest          = &APIError{Status: http.StatusBadRequest, Code: "bad_request", Message: "请求不合法"}
	ErrTooLarge            = &APIError{Status: http.StatusRequestEntityTooLarge, Code: "too_large", Message: "请求体超过 64 KiB"}
	ErrRateLimited         = &APIError{Status: http.StatusTooManyRequests, Code: "rate_limited", Message: "请求过于频繁"}
	ErrNotFound            = &APIError{Status: http.StatusNotFound, Code: "not_found", Message: "不存在或不可见"}
	ErrNotImplemented      = &APIError{Status: http.StatusNotImplemented, Code: "not_implemented", Message: "该端点尚未接入实现"}
	ErrMethodNotAllowed    = &APIError{Status: http.StatusMethodNotAllowed, Code: "method_not_allowed", Message: "该端点不支持这个 HTTP 方法"}
	ErrNotAllowedForbidden = &APIError{Status: http.StatusForbidden, Code: "not_allowed", Message: "无权访问"}
	ErrUnavailable         = &APIError{Status: http.StatusServiceUnavailable, Code: "unavailable", Message: "服务暂不可用"}
	ErrInternal            = &APIError{Status: http.StatusInternalServerError, Code: "internal", Message: "服务内部错误"}
)

// InvalidField 把"字段校验失败"包成 400 invalid_field（KS-SPEC.md §5.0）。
// 只回显校验说明，不回显原始正文。
func InvalidField(err error) *APIError {
	return &APIError{Status: http.StatusBadRequest, Code: "invalid_field", Message: err.Error()}
}

// AsAPIError 把任意错误归一成 APIError：身份层错误按 §4.1 映射，未识别的都算 500（不回显细节）。
func AsAPIError(err error) *APIError {
	var apiErr *APIError
	if errors.As(err, &apiErr) {
		return apiErr
	}
	if status, code := auth.StatusOf(err); status != 0 {
		return &APIError{Status: status, Code: code, Message: err.Error()}
	}
	return ErrInternal
}

// ---------- 上下文 ----------

type reqIDKey struct{}

// ReqID 取服务端生成的请求号（用于两端日志对齐）。
func ReqID(ctx context.Context) string {
	if ctx == nil {
		return ""
	}
	id, _ := ctx.Value(reqIDKey{}).(string)
	return id
}

type discardWriter struct{}

func (discardWriter) Write(p []byte) (int, error) { return len(p), nil }
