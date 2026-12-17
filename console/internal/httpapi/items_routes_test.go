package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/items"
	"feishu.local/console/internal/store"
)

// fakeMarker 记录调用并按预设返回；不碰 PG。
type fakeMarker struct {
	calls []string
	err   error
	state string
}

func (f *fakeMarker) Mark(_ context.Context, itemID, actor, action, _ string, _ int64) (*store.Item, error) {
	f.calls = append(f.calls, itemID+"|"+actor+"|"+action)
	if f.err != nil {
		return nil, f.err
	}
	return &store.Item{ID: itemID, OwnerOpenID: actor, State: f.state, Rev: 7}, nil
}

// loginCookies 走一遍真实登录流程，拿到会话与 CSRF cookie。
func loginCookies(t *testing.T, handler http.Handler) (string, string) {
	t.Helper()
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/login", nil))
	location, err := url.Parse(rec.Header().Get("Location"))
	if err != nil {
		t.Fatal(err)
	}
	state := location.Query().Get("state")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/auth/callback?code=c&state="+state, nil))
	var session, csrf string
	for _, cookie := range rec.Result().Cookies() {
		switch cookie.Name {
		case auth.CookieSession:
			session = cookie.Value
		case auth.CookieCSRF:
			csrf = cookie.Value
		}
	}
	if session == "" || csrf == "" {
		t.Fatalf("登录没拿到 cookie")
	}
	return session, csrf
}

func markHandler(t *testing.T, marker *fakeMarker) http.Handler {
	t.Helper()
	repo := newFakeRepo()
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, repo, feishu.URL, "ou_aaa11111 甲\n")
	deps.Items = marker
	return New(cfg, deps)
}

func doMark(t *testing.T, handler http.Handler, session, csrf, body string) *httptest.ResponseRecorder {
	t.Helper()
	request := httptest.NewRequest(http.MethodPost, "/api/items/abc/mark", strings.NewReader(body))
	request.Header.Set("Content-Type", "application/json")
	request.AddCookie(&http.Cookie{Name: auth.CookieSession, Value: session})
	request.AddCookie(&http.Cookie{Name: auth.CookieCSRF, Value: csrf})
	request.Header.Set(auth.HeaderCSRF, csrf)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	return rec
}

func TestMarkSuccess(t *testing.T) {
	marker := &fakeMarker{state: "private"}
	handler := markHandler(t, marker)
	repo := newFakeRepo()
	_ = repo
	session, csrf := loginCookies(t, handler)
	rec := doMark(t, handler, session, csrf, `{"action":"confirm_private"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d：%s", rec.Code, rec.Body.String())
	}
	if len(marker.calls) != 1 || !strings.HasSuffix(marker.calls[0], "|confirm_private") {
		t.Fatalf("调用记录不对：%v", marker.calls)
	}
	var payload struct {
		OK   bool       `json:"ok"`
		Item store.Item `json:"item"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if !payload.OK || payload.Item.State != "private" {
		t.Fatalf("响应不对：%s", rec.Body.String())
	}
}

func TestMarkUnknownAction(t *testing.T) {
	handler := markHandler(t, &fakeMarker{state: "private"})
	session, csrf := loginCookies(t, handler)
	rec := doMark(t, handler, session, csrf, `{"action":"edit"}`)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("未知动作应 400，得到 %d", rec.Code)
	}
}

func TestMarkInvalidTransition(t *testing.T) {
	handler := markHandler(t, &fakeMarker{err: items.ErrInvalidTransition})
	session, csrf := loginCookies(t, handler)
	rec := doMark(t, handler, session, csrf, `{"action":"unshare"}`)
	if rec.Code != http.StatusConflict {
		t.Fatalf("非法迁移应 409，得到 %d", rec.Code)
	}
}

func TestMarkNotFound(t *testing.T) {
	handler := markHandler(t, &fakeMarker{err: store.ErrNotFound})
	session, csrf := loginCookies(t, handler)
	rec := doMark(t, handler, session, csrf, `{"action":"confirm_private"}`)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("别人的条目应 404，得到 %d", rec.Code)
	}
}

func TestMarkRequiresSessionAndCSRF(t *testing.T) {
	handler := markHandler(t, &fakeMarker{state: "private"})
	// 无会话
	rec := httptest.NewRecorder()
	request := httptest.NewRequest(http.MethodPost, "/api/items/abc/mark", strings.NewReader(`{"action":"reject"}`))
	request.Header.Set("Content-Type", "application/json")
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("无会话应 401，得到 %d", rec.Code)
	}
	// 有会话无 CSRF
	session, _ := loginCookies(t, handler)
	rec = httptest.NewRecorder()
	request = httptest.NewRequest(http.MethodPost, "/api/items/abc/mark", strings.NewReader(`{"action":"reject"}`))
	request.Header.Set("Content-Type", "application/json")
	request.AddCookie(&http.Cookie{Name: auth.CookieSession, Value: session})
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("缺 CSRF 应 403，得到 %d", rec.Code)
	}
}

func TestBatchLimit(t *testing.T) {
	handler := markHandler(t, &fakeMarker{state: "rejected"})
	session, csrf := loginCookies(t, handler)
	ids := make([]string, 51)
	for i := range ids {
		ids[i] = "id-" + itoa(i)
	}
	body, _ := json.Marshal(map[string]any{"ids": ids, "action": "reject"})
	request := httptest.NewRequest(http.MethodPost, "/api/items/batch", strings.NewReader(string(body)))
	request.Header.Set("Content-Type", "application/json")
	request.AddCookie(&http.Cookie{Name: auth.CookieSession, Value: session})
	request.AddCookie(&http.Cookie{Name: auth.CookieCSRF, Value: csrf})
	request.Header.Set(auth.HeaderCSRF, csrf)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("51 条应 400，得到 %d", rec.Code)
	}
}

func TestBatchPartialResults(t *testing.T) {
	handler := markHandler(t, &fakeMarker{state: "rejected"})
	session, csrf := loginCookies(t, handler)
	body := `{"ids":["a","b"],"action":"reject"}`
	request := httptest.NewRequest(http.MethodPost, "/api/items/batch", strings.NewReader(body))
	request.Header.Set("Content-Type", "application/json")
	request.AddCookie(&http.Cookie{Name: auth.CookieSession, Value: session})
	request.AddCookie(&http.Cookie{Name: auth.CookieCSRF, Value: csrf})
	request.Header.Set(auth.HeaderCSRF, csrf)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusOK {
		t.Fatalf("批量应 200，得到 %d", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), `"ok":true`) {
		t.Fatalf("响应缺 ok：%s", rec.Body.String())
	}
}

var _ = errors.Is
var _ = time.Now
