package httpapi

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/url"
	"time"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/config"
)

// stateTTL 是一次登录跳转的有效期（飞书授权码本身 5 分钟）。
const stateTTL = 10 * time.Minute

// LoginStore 是登录流程需要的持久化能力；*store.Store 实现它，测试用内存实现。
type LoginStore interface {
	CreateOAuthState(ctx context.Context, state, verifier, nextURL string, expiresMS int64) error
	ConsumeOAuthState(ctx context.Context, state string, nowMS int64) (string, string, error)
	EnsurePerson(ctx context.Context, openID, name string, nowMS int64) error
}

func randomToken(bytes int) (string, error) {
	buf := make([]byte, bytes)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(buf), nil
}

// registerAuthRoutes 挂登录相关路由。deps 缺依赖时返回 503（不静默假成功）。
func registerAuthRoutes(mux *http.ServeMux, cfg *config.Config, deps Deps, authenticator *auth.Authenticator) {
	mux.HandleFunc("GET /auth/login", func(w http.ResponseWriter, r *http.Request) {
		if deps.Login == nil || deps.OAuth == nil {
			writeJSONError(w, http.StatusServiceUnavailable, "not_configured", "登录尚未配置（缺 OAuth 或数据库）")
			return
		}
		state, err := randomToken(24)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "生成 state 失败")
			return
		}
		// 不使用 PKCE（见 auth.OAuth.AuthorizeURL 的说明）：verifier 留空。
		verifier := ""
		next := r.URL.Query().Get("next")
		if !safeNext(next) {
			next = "/"
		}
		expires := time.Now().Add(stateTTL).UnixMilli()
		if err := deps.Login.CreateOAuthState(r.Context(), state, verifier, next, expires); err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "记授权状态失败："+err.Error())
			return
		}
		_ = verifier
		http.Redirect(w, r, deps.OAuth.AuthorizeURL(state), http.StatusFound)
	})

	mux.HandleFunc("GET /auth/callback", func(w http.ResponseWriter, r *http.Request) {
		if deps.Login == nil || deps.OAuth == nil {
			writeJSONError(w, http.StatusServiceUnavailable, "not_configured", "登录尚未配置")
			return
		}
		code := r.URL.Query().Get("code")
		state := r.URL.Query().Get("state")
		if code == "" || state == "" {
			writeJSONError(w, http.StatusBadRequest, "bad_request", "回调缺 code 或 state")
			return
		}
		verifier, next, err := deps.Login.ConsumeOAuthState(r.Context(), state, time.Now().UnixMilli())
		if err != nil {
			// 一次性：重放/伪造/过期都落这里。
			writeJSONError(w, http.StatusBadRequest, "bad_state", "登录状态无效或已过期，请重新登录")
			return
		}
		identity, err := deps.OAuth.Exchange(r.Context(), code, verifier)
		if err != nil {
			writeJSONError(w, http.StatusBadGateway, "oauth_failed", "飞书登录失败："+err.Error())
			return
		}
		if deps.Allowed == nil {
			slog.Error("登录被拒：没有允许名单", "open_id", identity.OpenID)
			writeJSONError(w, http.StatusForbidden, "not_allowed", "服务端未配置允许名单")
			return
		}
		ownerOpenID, ok := deps.Allowed.Resolve(identity.OpenID)
		if !ok {
			// open_id 按应用隔离：控制台这个应用看到的 open_id 与桥那个应用不是同一个。
			slog.Info("登录被拒：不在允许名单", "open_id", identity.OpenID, "name", identity.Name)
			writeJSONError(w, http.StatusForbidden, "not_allowed",
				"你的飞书账号不在允许名单里（找管理员在允许名单文件里加一行你的 open_id）")
			return
		}
		// 会话与数据都绑到"数据归属 open_id"：机器上报、写 KS 用的都是它。
		if err := deps.Login.EnsurePerson(r.Context(), ownerOpenID, nameOf(identity, deps.Allowed, ownerOpenID), time.Now().UnixMilli()); err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "记录账号失败")
			return
		}
		if err := authenticator.StartSession(r.Context(), w, ownerOpenID, r.UserAgent()); err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "建会话失败")
			return
		}
		if !safeNext(next) {
			next = "/"
		}
		http.Redirect(w, r, next, http.StatusFound)
	})

	mux.HandleFunc("POST /auth/logout", authenticator.WithCSRF(func(w http.ResponseWriter, r *http.Request, openID string) {
		authenticator.EndSession(r.Context(), w, r)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	}))

	mux.HandleFunc("GET /api/me", authenticator.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		name := ""
		if deps.Allowed != nil {
			name = deps.Allowed.Name(openID)
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":      true,
			"open_id": maskOpenID(openID),
			"name":    name,
			"mode":    cfg.Mode,
		})
	}))
}

// nameOf 优先用飞书返回的姓名，其次名单里的姓名。
func nameOf(identity auth.Identity, allowed *auth.AllowedOpenIDs, ownerOpenID string) string {
	if identity.Name != "" {
		return identity.Name
	}
	return allowed.Name(ownerOpenID)
}

// safeNext 只允许站内相对路径，挡开放重定向。
func safeNext(next string) bool {
	if next == "" {
		return false
	}
	parsed, err := url.Parse(next)
	if err != nil {
		return false
	}
	return parsed.Scheme == "" && parsed.Host == "" && parsed.Path != "" &&
		len(parsed.Path) > 0 && parsed.Path[0] == '/' && len(next) <= 200
}

// maskOpenID 给界面显示用：ou_ab…cd。
func maskOpenID(openID string) string {
	if len(openID) <= 10 {
		return openID
	}
	return openID[:6] + "…" + openID[len(openID)-4:]
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func writeJSONError(w http.ResponseWriter, status int, code, message string) {
	writeJSON(w, status, map[string]any{
		"ok":    false,
		"error": map[string]string{"code": code, "message": message},
	})
}
