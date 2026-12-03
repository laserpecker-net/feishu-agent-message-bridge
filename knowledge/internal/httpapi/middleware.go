package httpapi

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"feishu.local/knowledge/internal/auth"
)

// middleware 是中间件的标准形状。
type middleware func(http.Handler) http.Handler

// chain 按"外 → 内"的顺序装配：chain(mux, a, b) 的执行顺序是 a → b → mux。
func chain(h http.Handler, mw ...middleware) http.Handler {
	for i := len(mw) - 1; i >= 0; i-- {
		h = mw[i](h)
	}
	return h
}

// maxBodyBytes 是请求体上限（KS-SPEC.md §5）：超出 → 413 too_large。
const maxBodyBytes = 64 << 10

// reqID 生成服务端请求号：响应头 X-KS-Req-Id + ctx，供两端日志对齐。
// 顺便把客户端请求号 X-KS-Client-Req-Id 记进 ctx（仅日志，不校验不落库）。
func (h *Handler) reqID(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := context.WithValue(r.Context(), reqIDKey{}, newReqID())
		ctx = auth.WithClientReqID(ctx, r)
		w.Header().Set("X-KS-Req-Id", ReqID(ctx))
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func newReqID() string {
	var buf [8]byte
	if _, err := rand.Read(buf[:]); err != nil {
		// 随机源不可用：退化成时间戳。仍然要能排查，不能变成空串。
		return strconv.FormatInt(time.Now().UnixNano(), 16)
	}
	return hex.EncodeToString(buf[:])
}

// recoverer 把 panic 兜成 500 internal：进程不崩，日志带 req_id（不回显细节给客户端）。
func (h *Handler) recoverer(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rec := newStatusRecorder(w)
		defer func() {
			if p := recover(); p != nil {
				h.log.Error("panic",
					"req_id", ReqID(r.Context()), "method", r.Method, "path", r.URL.Path,
					"panic", fmt.Sprint(p))
				// 已经开始写响应时不再重复写头（superfluous WriteHeader）
				if !rec.wroteHeader {
					writeError(w, r, h.log, ErrInternal)
				}
			}
		}()
		next.ServeHTTP(rec, r)
	})
}

// accessLog 输出 JSON 一行一条（KS-SPEC.md §8）：ts/level/msg/req_id/method/path/status/dur_ms/origin，
// **不含 body / text / 身份头原值**。
func (h *Handler) accessLog(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := h.now()
		rec := newStatusRecorder(w)
		next.ServeHTTP(rec, r)

		origin := ""
		if actor, ok := auth.ActorFrom(r.Context()); ok {
			origin = actor.Origin
		}
		level := "INFO"
		if rec.status >= 500 || rec.status == 0 {
			level = "ERROR"
		} else if rec.status >= 400 {
			level = "WARN"
		}
		h.log.Info("http",
			"level_hint", level,
			"req_id", ReqID(r.Context()),
			"client_req_id", auth.ClientReqID(r.Context()),
			"method", r.Method,
			"path", r.URL.Path,
			"status", rec.status,
			"dur_ms", h.now().Sub(start).Milliseconds(),
			"origin", origin,
		)
	})
}

// limitBody 双保险：Content-Length 已经超限就直接 413；否则用 MaxBytesReader 兜住
// 分块传输 / 谎报长度的情况（handler 读到超限时会拿到 *http.MaxBytesError）。
func (h *Handler) limitBody(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.ContentLength > maxBodyBytes {
			writeError(w, r, h.log, ErrTooLarge)
			return
		}
		if r.Body != nil {
			r.Body = http.MaxBytesReader(w, r.Body, maxBodyBytes)
		}
		next.ServeHTTP(w, r)
	})
}

// rateLimit 按 open_id 令牌桶限流（默认 20 req/s，burst 40）→ 429 rate_limited。
// 没有 X-KS-Open-Id 的请求（例如 /healthz 匿名探针）不按身份限流：
// 它们本来就会被业务端点以 401 拒掉，而探针被限流会让运维误判"服务挂了"。
func (h *Handler) rateLimit(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := strings.TrimSpace(r.Header.Get(auth.HeaderOpenID))
		if key == "" {
			next.ServeHTTP(w, r)
			return
		}
		if !h.limiter.allow(key) {
			writeError(w, r, h.log, ErrRateLimited)
			return
		}
		next.ServeHTTP(w, r)
	})
}

// statusRecorder 记录状态码与是否已经写过响应头。
type statusRecorder struct {
	http.ResponseWriter
	status      int
	wroteHeader bool
}

func newStatusRecorder(w http.ResponseWriter) *statusRecorder {
	return &statusRecorder{ResponseWriter: w, status: http.StatusOK}
}

func (r *statusRecorder) WriteHeader(status int) {
	r.status = status
	r.wroteHeader = true
	r.ResponseWriter.WriteHeader(status)
}

func (r *statusRecorder) Write(p []byte) (int, error) {
	r.wroteHeader = true
	return r.ResponseWriter.Write(p)
}
