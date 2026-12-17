package auth

import (
	"context"
	"crypto/subtle"
	"net/http"
)

// Cookie 与请求头名。
const (
	CookieSession = "kb_session"
	CookieCSRF    = "kb_csrf"
	HeaderCSRF    = "X-CSRF-Token"
)

// Authenticator 把"会话 + CSRF"包装成 HTTP 中间件。
type Authenticator struct {
	Sessions *Sessions
	// SecureCookie 生产为 true（HTTPS）；本地 http 联调可关。
	SecureCookie bool
}

// WithSession 要求已登录，并把 openID 交给内部 handler；否则 401 JSON。
func (a *Authenticator) WithSession(next func(http.ResponseWriter, *http.Request, string)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		cookie, err := r.Cookie(CookieSession)
		if err != nil || cookie.Value == "" {
			writeAuthError(w, http.StatusUnauthorized, "login_required", "请先用飞书登录")
			return
		}
		openID, err := a.Sessions.Resolve(r.Context(), cookie.Value)
		if err != nil {
			clearCookie(w, CookieSession, a.SecureCookie)
			writeAuthError(w, http.StatusUnauthorized, "session_expired", "登录已过期，请重新登录")
			return
		}
		next(w, r, openID)
	}
}

// WithCSRF 在会话之上再校验一次双提交 token（cookie 与请求头必须一致且等于派生值）。
func (a *Authenticator) WithCSRF(next func(http.ResponseWriter, *http.Request, string)) http.HandlerFunc {
	return a.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		sessionCookie, err := r.Cookie(CookieSession)
		if err != nil {
			writeAuthError(w, http.StatusForbidden, "csrf_failed", "缺少会话")
			return
		}
		csrfCookie, err := r.Cookie(CookieCSRF)
		header := r.Header.Get(HeaderCSRF)
		if err != nil || header == "" {
			writeAuthError(w, http.StatusForbidden, "csrf_failed", "缺少 CSRF token")
			return
		}
		expected := a.Sessions.CSRF(sessionCookie.Value)
		if subtle.ConstantTimeCompare([]byte(expected), []byte(csrfCookie.Value)) != 1 ||
			subtle.ConstantTimeCompare([]byte(expected), []byte(header)) != 1 {
			writeAuthError(w, http.StatusForbidden, "csrf_failed", "CSRF token 不匹配")
			return
		}
		next(w, r, openID)
	})
}

// StartSession 建会话并写两个 cookie。
func (a *Authenticator) StartSession(ctx context.Context, w http.ResponseWriter, openID, userAgent string) error {
	sid, csrf, err := a.Sessions.Create(ctx, openID, userAgent)
	if err != nil {
		return err
	}
	http.SetCookie(w, &http.Cookie{
		Name: CookieSession, Value: sid, Path: "/", HttpOnly: true,
		Secure: a.SecureCookie, SameSite: http.SameSiteLaxMode,
		MaxAge: int(a.Sessions.TTL.Seconds()),
	})
	// CSRF cookie 必须能被前端 JS 读到（它要放在请求头里），所以不设 HttpOnly。
	http.SetCookie(w, &http.Cookie{
		Name: CookieCSRF, Value: csrf, Path: "/", HttpOnly: false,
		Secure: a.SecureCookie, SameSite: http.SameSiteLaxMode,
		MaxAge: int(a.Sessions.TTL.Seconds()),
	})
	return nil
}

// EndSession 注销并清 cookie。
func (a *Authenticator) EndSession(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	if cookie, err := r.Cookie(CookieSession); err == nil {
		_ = a.Sessions.Drop(ctx, cookie.Value)
	}
	clearCookie(w, CookieSession, a.SecureCookie)
	clearCookie(w, CookieCSRF, a.SecureCookie)
}

func clearCookie(w http.ResponseWriter, name string, secure bool) {
	http.SetCookie(w, &http.Cookie{
		Name: name, Value: "", Path: "/", MaxAge: -1,
		HttpOnly: name == CookieSession, Secure: secure, SameSite: http.SameSiteLaxMode,
	})
}

func writeAuthError(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = w.Write([]byte(`{"ok":false,"error":{"code":"` + code + `","message":"` + message + `"}}`))
}
