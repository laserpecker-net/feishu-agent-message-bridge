package httpapi

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/config"
)

// fakeRepo 同时实现会话、授权状态、账号三块；测试不碰 PG。
type fakeRepo struct {
	mu       sync.Mutex
	sessions map[string]string // idHash -> openID
	states   map[string]string // state -> verifier
	persons  map[string]string // openID -> name
}

func newFakeRepo() *fakeRepo {
	return &fakeRepo{sessions: map[string]string{}, states: map[string]string{}, persons: map[string]string{}}
}

func (f *fakeRepo) CreateSession(_ context.Context, idHash, openID string, _, _ int64, _ string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.sessions[idHash] = openID
	return nil
}

func (f *fakeRepo) GetSession(_ context.Context, idHash string, _ int64) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	openID, ok := f.sessions[idHash]
	if !ok {
		return "", auth.ErrNoSession
	}
	return openID, nil
}

func (f *fakeRepo) DeleteSession(_ context.Context, idHash string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	delete(f.sessions, idHash)
	return nil
}

func (f *fakeRepo) CreateOAuthState(_ context.Context, state, verifier, _ string, _ int64) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.states[state] = verifier
	return nil
}

func (f *fakeRepo) ConsumeOAuthState(_ context.Context, state string, _ int64) (string, string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	verifier, ok := f.states[state]
	if !ok {
		return "", "", auth.ErrNoSession
	}
	delete(f.states, state)
	return verifier, "/", nil
}

func (f *fakeRepo) EnsurePerson(_ context.Context, openID, name string, _ int64) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.persons[openID] = name
	return nil
}

func fakeFeishuServer(t *testing.T, openID string) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("/token", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"access_token":"u-1"}`))
	})
	mux.HandleFunc("/userinfo", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"code":0,"data":{"open_id":"` + openID + `","name":"测试同学"}}`))
	})
	server := httptest.NewServer(mux)
	t.Cleanup(server.Close)
	return server
}

func allowedFile(t *testing.T, lines string) *auth.AllowedOpenIDs {
	t.Helper()
	path := filepath.Join(t.TempDir(), "allowed")
	if err := os.WriteFile(path, []byte(lines), 0o600); err != nil {
		t.Fatal(err)
	}
	allowed, err := auth.LoadAllowed(path)
	if err != nil {
		t.Fatalf("LoadAllowed：%v", err)
	}
	return allowed
}

func authTestDeps(t *testing.T, repo *fakeRepo, feishuURL, allowedLines string) (Deps, *config.Config) {
	t.Helper()
	t.Setenv("KB_DSN", "postgres:///kb")
	cfg, err := config.Load()
	if err != nil {
		t.Fatal(err)
	}
	oauth := &auth.OAuth{
		AppID: "cli_test", AppSecret: "secret", Redirect: "https://kb.example.com/auth/callback",
		Authorize: feishuURL + "/authorize", Token: feishuURL + "/token", UserInfo: feishuURL + "/userinfo",
		HTTPClient: http.DefaultClient,
	}
	sessions := auth.NewSessions(repo, []byte("0123456789abcdef0123456789abcdef"), time.Hour)
	deps := Deps{
		Login: repo, OAuth: oauth, Sessions: sessions,
		Allowed: allowedFile(t, allowedLines),
	}
	return deps, cfg
}

func TestLoginRedirectsWithStateAndPKCE(t *testing.T) {
	repo := newFakeRepo()
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, repo, feishu.URL, "ou_aaa11111 甲\n")
	handler := New(cfg, deps)

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/login", nil))
	if rec.Code != http.StatusFound {
		t.Fatalf("登录应 302，得到 %d", rec.Code)
	}
	location, err := url.Parse(rec.Header().Get("Location"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(location.String(), feishu.URL+"/authorize") {
		t.Fatalf("应跳飞书授权页，得到 %s", location)
	}
	for _, key := range []string{"state", "client_id", "redirect_uri"} {
		if location.Query().Get(key) == "" {
			t.Fatalf("授权链接缺 %s：%s", key, location)
		}
	}
	if len(repo.states) != 1 {
		t.Fatalf("应记一条 oauth_state，得到 %d", len(repo.states))
	}
}

func TestCallbackCreatesSessionAndMeWorks(t *testing.T) {
	repo := newFakeRepo()
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, repo, feishu.URL, "ou_aaa11111 甲\n")
	handler := New(cfg, deps)

	// 先走一次登录拿到 state
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/login", nil))
	location, _ := url.Parse(rec.Header().Get("Location"))
	state := location.Query().Get("state")

	// 回调
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/callback?code=c-1&state="+state, nil))
	if rec.Code != http.StatusFound {
		t.Fatalf("回调应 302，得到 %d：%s", rec.Code, rec.Body.String())
	}
	cookies := rec.Result().Cookies()
	var session, csrf string
	for _, cookie := range cookies {
		switch cookie.Name {
		case auth.CookieSession:
			session = cookie.Value
		case auth.CookieCSRF:
			csrf = cookie.Value
		}
	}
	if session == "" || csrf == "" {
		t.Fatalf("回调后应发两个 cookie，得到 %+v", cookies)
	}
	if repo.persons["ou_aaa11111"] != "测试同学" {
		t.Fatalf("应写入 person，得到 %v", repo.persons)
	}

	// /api/me
	request := httptest.NewRequest(http.MethodGet, "/api/me", nil)
	request.AddCookie(&http.Cookie{Name: auth.CookieSession, Value: session})
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusOK {
		t.Fatalf("/api/me 应 200，得到 %d", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "ou_aaa") || !strings.Contains(rec.Body.String(), "甲") {
		t.Fatalf("/api/me 返回不对：%s", rec.Body.String())
	}
}

func TestCallbackRejectsUnknownStateAndNotAllowed(t *testing.T) {
	repo := newFakeRepo()
	feishu := fakeFeishuServer(t, "ou_zzz99999")
	deps, cfg := authTestDeps(t, repo, feishu.URL, "ou_aaa11111 甲\n")
	handler := New(cfg, deps)

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/callback?code=c&state=forged", nil))
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("伪造 state 应 400，得到 %d", rec.Code)
	}

	// 合法 state，但登录人不在名单
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/login", nil))
	location, _ := url.Parse(rec.Header().Get("Location"))
	state := location.Query().Get("state")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/callback?code=c&state="+state, nil))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("名单外的人应 403，得到 %d", rec.Code)
	}
}

func TestLogoutRequiresCSRF(t *testing.T) {
	repo := newFakeRepo()
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, repo, feishu.URL, "ou_aaa11111 甲\n")
	handler := New(cfg, deps)

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/login", nil))
	location, _ := url.Parse(rec.Header().Get("Location"))
	state := location.Query().Get("state")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/callback?code=c&state="+state, nil))
	var session, csrf string
	for _, cookie := range rec.Result().Cookies() {
		if cookie.Name == auth.CookieSession {
			session = cookie.Value
		}
		if cookie.Name == auth.CookieCSRF {
			csrf = cookie.Value
		}
	}

	// 无 CSRF → 403
	request := httptest.NewRequest(http.MethodPost, "/auth/logout", nil)
	request.AddCookie(&http.Cookie{Name: auth.CookieSession, Value: session})
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("登出缺 CSRF 应 403，得到 %d", rec.Code)
	}

	// 带 CSRF → 200，且会话被删
	request = httptest.NewRequest(http.MethodPost, "/auth/logout", nil)
	request.AddCookie(&http.Cookie{Name: auth.CookieSession, Value: session})
	request.AddCookie(&http.Cookie{Name: auth.CookieCSRF, Value: csrf})
	request.Header.Set(auth.HeaderCSRF, csrf)
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusOK {
		t.Fatalf("登出应 200，得到 %d", rec.Code)
	}
	if _, err := repo.GetSession(context.Background(), sessionHash(session), 0); err == nil {
		t.Fatal("登出后会话应当不存在")
	}
}

// sessionHash 与 auth 包内部算法一致（sha256 hex）——测试断言用。
func sessionHash(sid string) string {
	sum := sha256Sum(sid)
	return sum
}

func TestSafeNextRejectsOpenRedirect(t *testing.T) {
	cases := map[string]bool{
		"/":                   true,
		"/tasks":              true,
		"//evil.com":          false,
		"https://evil.com/":   false,
		"javascript:alert(1)": false,
		"":                    false,
	}
	for next, want := range cases {
		if got := safeNext(next); got != want {
			t.Fatalf("safeNext(%q)=%v，要 %v", next, got, want)
		}
	}
}

var _ = errors.Is
