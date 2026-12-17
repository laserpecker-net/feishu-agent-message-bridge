package auth

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"
)

type memSessions struct {
	mu sync.Mutex
	m  map[string]struct {
		openID  string
		expires int64
	}
}

func newMemSessions() *memSessions {
	return &memSessions{m: map[string]struct {
		openID  string
		expires int64
	}{}}
}

func (m *memSessions) CreateSession(_ context.Context, idHash, openID string, _, expiresMS int64, _ string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.m[idHash] = struct {
		openID  string
		expires int64
	}{openID, expiresMS}
	return nil
}

func (m *memSessions) GetSession(_ context.Context, idHash string, nowMS int64) (string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	row, ok := m.m[idHash]
	if !ok || row.expires <= nowMS {
		return "", ErrNoSession
	}
	return row.openID, nil
}

func (m *memSessions) DeleteSession(_ context.Context, idHash string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.m, idHash)
	return nil
}

func newTestSessions(repo SessionRepo) *Sessions {
	return NewSessions(repo, []byte("0123456789abcdef0123456789abcdef"), 7*24*time.Hour)
}

func TestSessionCreateResolveDrop(t *testing.T) {
	ctx := context.Background()
	sessions := newTestSessions(newMemSessions())
	sid, csrf, err := sessions.Create(ctx, "ou_a", "ua")
	if err != nil {
		t.Fatalf("Create：%v", err)
	}
	if sid == "" || csrf == "" || csrf == sid {
		t.Fatalf("sid/csrf 不合理：%q %q", sid, csrf)
	}
	if got := sessions.CSRF(sid); got != csrf {
		t.Fatalf("CSRF 派生不稳定：%q != %q", got, csrf)
	}
	openID, err := sessions.Resolve(ctx, sid)
	if err != nil || openID != "ou_a" {
		t.Fatalf("Resolve=%q,%v", openID, err)
	}
	if err := sessions.Drop(ctx, sid); err != nil {
		t.Fatalf("Drop：%v", err)
	}
	if _, err := sessions.Resolve(ctx, sid); !errors.Is(err, ErrNoSession) {
		t.Fatalf("注销后应 ErrNoSession，得到 %v", err)
	}
}

func TestSessionExpiry(t *testing.T) {
	ctx := context.Background()
	repo := newMemSessions()
	sessions := newTestSessions(repo)
	now := time.Now().UnixMilli()
	sessions.Now = func() int64 { return now }
	sid, _, err := sessions.Create(ctx, "ou_a", "")
	if err != nil {
		t.Fatal(err)
	}
	sessions.Now = func() int64 { return now + 8*24*3600*1000 }
	if _, err := sessions.Resolve(ctx, sid); !errors.Is(err, ErrNoSession) {
		t.Fatalf("过期会话必须 ErrNoSession，得到 %v", err)
	}
}

func TestMiddlewareRequiresSessionAndCSRF(t *testing.T) {
	ctx := context.Background()
	sessions := newTestSessions(newMemSessions())
	authenticator := &Authenticator{Sessions: sessions}
	sid, csrf, err := sessions.Create(ctx, "ou_a", "")
	if err != nil {
		t.Fatal(err)
	}
	handler := authenticator.WithCSRF(func(w http.ResponseWriter, r *http.Request, openID string) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(openID))
	})

	// 没有 cookie → 401
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/me", nil))
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("无会话应 401，得到 %d", rec.Code)
	}

	// 有会话、无 CSRF → 403
	request := httptest.NewRequest(http.MethodPost, "/api/x", nil)
	request.AddCookie(&http.Cookie{Name: CookieSession, Value: sid})
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("缺 CSRF 应 403，得到 %d", rec.Code)
	}

	// CSRF 对不上 → 403
	request = httptest.NewRequest(http.MethodPost, "/api/x", nil)
	request.AddCookie(&http.Cookie{Name: CookieSession, Value: sid})
	request.AddCookie(&http.Cookie{Name: CookieCSRF, Value: "wrong"})
	request.Header.Set(HeaderCSRF, "wrong")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("CSRF 不匹配应 403，得到 %d", rec.Code)
	}

	// 正确 → 200 且拿到 open_id
	request = httptest.NewRequest(http.MethodPost, "/api/x", nil)
	request.AddCookie(&http.Cookie{Name: CookieSession, Value: sid})
	request.AddCookie(&http.Cookie{Name: CookieCSRF, Value: csrf})
	request.Header.Set(HeaderCSRF, csrf)
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusOK || rec.Body.String() != "ou_a" {
		t.Fatalf("正确请求应放行，得到 %d %q", rec.Code, rec.Body.String())
	}
}

func TestWhitelistLoadAndReload(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "allowed")
	if err := os.WriteFile(path, []byte("# 注释\nou_aaa11111 owner-mac 甲\n\nou_bbb22222 乙\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	allowed, err := LoadAllowed(path)
	if err != nil {
		t.Fatalf("LoadAllowed：%v", err)
	}
	if !allowed.Contains("ou_aaa11111") || !allowed.Contains("ou_bbb22222") || allowed.Contains("ou_ccc") {
		t.Fatalf("名单判定不对：len=%d", allowed.Len())
	}
	if allowed.Name("ou_aaa11111") != "甲" {
		t.Fatalf("姓名解析不对：%q", allowed.Name("ou_aaa11111"))
	}

	// 坏文件：保留旧名单
	if err := os.WriteFile(path, []byte("completely broken\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := allowed.Reload(); err == nil {
		t.Fatal("坏文件应当报错")
	}
	if !allowed.Contains("ou_aaa11111") {
		t.Fatal("坏文件时必须保留旧名单")
	}

	// 删掉某人：立即失效
	if err := os.WriteFile(path, []byte("ou_bbb22222 乙\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := allowed.Reload(); err != nil {
		t.Fatalf("Reload：%v", err)
	}
	if allowed.Contains("ou_aaa11111") || !allowed.Contains("ou_bbb22222") {
		t.Fatal("移除后应立刻失效")
	}
}

func TestWhitelistMissingFileFailsClosed(t *testing.T) {
	if _, err := LoadAllowed(filepath.Join(t.TempDir(), "nope")); err == nil {
		t.Fatal("名单文件缺失时必须报错，不能当成空名单")
	}
}
