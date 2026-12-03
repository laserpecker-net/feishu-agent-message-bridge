package httpapi

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"feishu.local/knowledge/internal/auth"
)

// okHandler 是"业务成功"的最小替身。
func okHandler(t *testing.T) http.Handler {
	t.Helper()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})
}

func errorCode(t *testing.T, rec *httptest.ResponseRecorder) string {
	t.Helper()
	var body struct {
		OK    bool `json:"ok"`
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("响应不是契约 JSON：%v（body=%s）", err, rec.Body.String())
	}
	if body.OK {
		t.Fatalf("错误响应里 ok 应为 false：%s", rec.Body.String())
	}
	return body.Error.Code
}

func TestRecovererTurnsPanicInto500(t *testing.T) {
	logger, logs := testLogger()
	deps := baseDeps(t)
	deps.Logger = logger
	h := newHandler(deps)

	handler := chain(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		panic("boom")
	}), h.reqID, h.recoverer, h.accessLog)

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/panic", nil))

	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("panic 应转成 500，实际 %d", rec.Code)
	}
	if code := errorCode(t, rec); code != "internal" {
		t.Errorf("code = %q，期望 internal", code)
	}
	if !strings.Contains(logs.String(), "panic") {
		t.Errorf("日志里应有 panic 记录：%s", logs.String())
	}
	// 不能把 panic 细节回显给客户端
	if strings.Contains(rec.Body.String(), "boom") {
		t.Errorf("响应体不应回显 panic 内容：%s", rec.Body.String())
	}
}

func TestLimitBodyRejectsByContentLength(t *testing.T) {
	h := newHandler(baseDeps(t))
	handler := chain(okHandler(t), h.limitBody)

	body := bytes.Repeat([]byte("x"), maxBodyBytes+1)
	req := httptest.NewRequest(http.MethodPost, "/v1/teachings", bytes.NewReader(body))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("超过 64 KiB 应 413，实际 %d", rec.Code)
	}
	if code := errorCode(t, rec); code != "too_large" {
		t.Errorf("code = %q，期望 too_large", code)
	}
}

// 谎报/分块传输：Content-Length 看不出来，靠 MaxBytesReader 在读取时兜住。
func TestDecodeBodyRejectsOversizeStream(t *testing.T) {
	h := newHandler(baseDeps(t))
	handler := chain(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var dst map[string]any
		if err := h.decodeBody(r, &dst); err != nil {
			writeError(w, r, h.log, err)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	}), h.limitBody)

	body := append([]byte(`{"text":"`), bytes.Repeat([]byte("x"), maxBodyBytes)...)
	body = append(body, []byte(`"}`)...)
	req := httptest.NewRequest(http.MethodPost, "/v1/teachings", bytes.NewReader(body))
	req.ContentLength = -1 // 模拟分块传输：只看头看不出来
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("流式超限应 413，实际 %d：%s", rec.Code, rec.Body.String())
	}
	if code := errorCode(t, rec); code != "too_large" {
		t.Errorf("code = %q，期望 too_large", code)
	}
}

func TestDecodeBodyErrors(t *testing.T) {
	h := newHandler(baseDeps(t))
	serve := func(body []byte) *httptest.ResponseRecorder {
		handler := chain(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var dst map[string]any
			if err := h.decodeBody(r, &dst); err != nil {
				writeError(w, r, h.log, err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"ok": true, "got": dst})
		}), h.limitBody)
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/teachings", bytes.NewReader(body)))
		return rec
	}

	t.Run("坏 JSON", func(t *testing.T) {
		rec := serve([]byte(`{not json`))
		if rec.Code != http.StatusBadRequest || errorCode(t, rec) != "bad_request" {
			t.Fatalf("坏 JSON → 400 bad_request，实际 %d %s", rec.Code, rec.Body.String())
		}
	})

	t.Run("空 body", func(t *testing.T) {
		rec := serve(nil)
		if rec.Code != http.StatusBadRequest || errorCode(t, rec) != "bad_request" {
			t.Fatalf("空 body → 400 bad_request，实际 %d %s", rec.Code, rec.Body.String())
		}
	})

	t.Run("身份字段进 body", func(t *testing.T) {
		rec := serve([]byte(`{"scope":"company","open_id":"ou_test0000000000000000000000000001"}`))
		if rec.Code != http.StatusBadRequest || errorCode(t, rec) != "identity_in_body" {
			t.Fatalf("body 带身份 → 400 identity_in_body，实际 %d %s", rec.Code, rec.Body.String())
		}
	})

	t.Run("owner_name 只警告不拒绝", func(t *testing.T) {
		logger, logs := testLogger()
		deps := baseDeps(t)
		deps.Logger = logger
		hh := newHandler(deps)
		handler := chain(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var dst map[string]any
			if err := hh.decodeBody(r, &dst); err != nil {
				writeError(w, r, hh.log, err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		}))
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/teachings",
			bytes.NewReader([]byte(`{"owner_name":"主人","text":"x"}`))))
		if rec.Code != http.StatusOK {
			t.Fatalf("owner_name 不应导致失败，实际 %d：%s", rec.Code, rec.Body.String())
		}
		if !strings.Contains(logs.String(), "owner_name") {
			t.Errorf("owner_name 应记 warn：%s", logs.String())
		}
	})

	t.Run("未知字段忽略", func(t *testing.T) {
		rec := serve([]byte(`{"text":"x","something_new":"y"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("未知字段应被忽略，实际 %d：%s", rec.Code, rec.Body.String())
		}
	})
}

// 关键纪律：错误响应不能回显请求体 / 身份头。
func TestErrorsDoNotEchoSecrets(t *testing.T) {
	h := newHandler(baseDeps(t))
	body := []byte(`{"text":"这是不该被回显的正文","open_id":"ou_test0000000000000000000000000001"}`)
	req := httptest.NewRequest(http.MethodPost, "/v1/teachings", bytes.NewReader(body))
	req.Header.Set(auth.HeaderLabel, "owner-mac")
	rec := httptest.NewRecorder()
	req.Header.Set(auth.HeaderOpenID, ownerOpenID)

	handler := chain(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var dst map[string]any
		if err := h.decodeBody(r, &dst); err != nil {
			writeError(w, r, h.log, err)
			return
		}
	}), h.limitBody)
	handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("状态 = %d", rec.Code)
	}
	for _, leaked := range []string{"这是不该被回显的正文", ownerOpenID, "owner-mac"} {
		if strings.Contains(rec.Body.String(), leaked) {
			t.Errorf("响应体回显了 %q：%s", leaked, rec.Body.String())
		}
	}
}

func TestAsAPIErrorMapping(t *testing.T) {
	cases := []struct {
		name       string
		err        error
		wantStatus int
		wantCode   string
	}{
		{"auth 401", errors.Join(auth.ErrUnauthorized, errors.New("缺头")), http.StatusUnauthorized, "unauthorized"},
		{"auth 403", auth.ErrNotAllowed, http.StatusForbidden, "not_allowed"},
		{"body 身份", auth.ErrIdentityInBody, http.StatusBadRequest, "identity_in_body"},
		{"already APIError", ErrTooLarge, http.StatusRequestEntityTooLarge, "too_large"},
		{"未知错误", errors.New("数据库炸了"), http.StatusInternalServerError, "internal"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := AsAPIError(c.err)
			if got.Status != c.wantStatus || got.Code != c.wantCode {
				t.Errorf("AsAPIError = (%d,%q)，期望 (%d,%q)", got.Status, got.Code, c.wantStatus, c.wantCode)
			}
		})
	}
	// 未知错误不回显原始细节
	if msg := AsAPIError(errors.New("secret detail xyz")).Message; strings.Contains(msg, "secret") {
		t.Errorf("500 的 message 不应回显内部细节：%q", msg)
	}
}

func TestReqIDInContextAndClientReqID(t *testing.T) {
	h := newHandler(baseDeps(t))
	var serverReqID, clientReqID string

	handler := chain(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		serverReqID = ReqID(r.Context())
		clientReqID = auth.ClientReqID(r.Context())
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	}), h.reqID, h.accessLog)

	req := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	req.Header.Set(auth.HeaderClientReqID, "cli-abc-123")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	if serverReqID == "" {
		t.Error("ctx 里没有服务端 req_id")
	}
	if clientReqID != "cli-abc-123" {
		t.Errorf("ctx 里客户端请求号 = %q，期望 cli-abc-123", clientReqID)
	}
}

func TestAccessLogHasNoBodyText(t *testing.T) {
	logger, logs := testLogger()
	deps := baseDeps(t)
	deps.Logger = logger
	h := newHandler(deps)

	handler := chain(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	}), h.reqID, h.accessLog)

	body := []byte(`{"text":"正文不该进日志"}`)
	req := httptest.NewRequest(http.MethodPost, "/v1/teachings", bytes.NewReader(body))
	handler.ServeHTTP(httptest.NewRecorder(), req)

	out := logs.String()
	if strings.Contains(out, "正文不该进日志") {
		t.Errorf("访问日志里出现了正文：%s", out)
	}
	for _, field := range []string{"req_id", "method", "path", "status", "dur_ms"} {
		if !strings.Contains(out, field) {
			t.Errorf("访问日志缺字段 %q：%s", field, out)
		}
	}
}

func TestRateLimiterBucketPrune(t *testing.T) {
	clock := newFakeClock()
	l := newRateLimiter(20, 40, clock.Now)
	l.pruneAt = 8
	l.idleLimit = time.Minute

	for i := 0; i < 8; i++ {
		if !l.allow(string(rune('a' + i))) {
			t.Fatalf("新桶第一次应放行")
		}
	}
	clock.Advance(2 * time.Minute)
	l.allow("z") // 触发清理
	if n := len(l.buckets); n > 8 {
		t.Errorf("过期桶应被清理，剩余 %d", n)
	}
}

func TestRateLimiterEmptyKeyAlwaysAllowed(t *testing.T) {
	l := newRateLimiter(1, 1, newFakeClock().Now)
	for i := 0; i < 10; i++ {
		if !l.allow("") {
			t.Fatal("空 key（匿名）不应被限流")
		}
	}
}
