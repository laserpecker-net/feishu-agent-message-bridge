package httpapi

import (
	"net/http"
	"strings"
	"testing"

	"feishu.local/knowledge/internal/auth"
)

// 端点形状（KS-SPEC.md §5）：/healthz 匿名；其余 /v1/* 必须先过身份，
// handler 实体未接入时统一 501 的契约 JSON（不是纯文本、不是 404）。
func TestRoutesRequireIdentity(t *testing.T) {
	h := New(baseDeps(t))

	endpoints := []struct{ method, path string }{
		{http.MethodPost, "/v1/retrieve"},
		{http.MethodPost, "/v1/usage"},
		{http.MethodPost, "/v1/teachings"},
		{http.MethodPost, "/v1/teachings/k-test-id/revoke"},
		{http.MethodGet, "/v1/teachings"},
		{http.MethodGet, "/v1/report"},
	}
	for _, ep := range endpoints {
		t.Run(ep.method+" "+ep.path, func(t *testing.T) {
			// 1) 不带身份头 → 401
			rec := doRequest(t, h, ep.method, ep.path, nil, nil)
			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("无身份头 = %d，期望 401", rec.Code)
			}
			if code := errorCode(t, rec); code != "unauthorized" {
				t.Errorf("错误码 = %q，期望 unauthorized", code)
			}
			if rec.Header().Get("X-KS-Req-Id") == "" {
				t.Error("401 也要带 X-KS-Req-Id（两端日志对齐）")
			}

			// 2) 白名单外的身份 → 403
			rec = doRequest(t, h, ep.method, ep.path, nil, map[string]string{
				auth.HeaderOpenID: "ou_test0000000000000000000000000009",
				auth.HeaderLabel:  "stranger-mac",
			})
			if rec.Code != http.StatusForbidden {
				t.Fatalf("名单外身份 = %d，期望 403", rec.Code)
			}
			if code := errorCode(t, rec); code != "not_allowed" {
				t.Errorf("错误码 = %q，期望 not_allowed", code)
			}

			// 3) 合法身份：依赖未注入时是 503（服务在、模块未接），且必须是契约 JSON
			rec = doRequest(t, h, ep.method, ep.path, []byte(`{}`), map[string]string{
				auth.HeaderOpenID: ownerOpenID,
				auth.HeaderLabel:  "owner-mac",
			})
			if rec.Code != http.StatusServiceUnavailable {
				t.Fatalf("合法身份（依赖未注入）= %d，期望 503（body=%s）", rec.Code, rec.Body.String())
			}
			if code := errorCode(t, rec); code != "unavailable" {
				t.Errorf("错误码 = %q，期望 unavailable", code)
			}
			if !strings.HasPrefix(rec.Header().Get("Content-Type"), "application/json") {
				t.Errorf("错误响应必须是 JSON 契约（客户端按 error.code 分类）")
			}
		})
	}
}

func TestRoutesMethodNotAllowed(t *testing.T) {
	h := New(baseDeps(t))

	// GET /v1/retrieve 只允许 POST
	rec := doRequest(t, h, http.MethodGet, "/v1/retrieve", nil, map[string]string{
		auth.HeaderOpenID: ownerOpenID,
		auth.HeaderLabel:  "owner-mac",
	})
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("错误方法 = %d，期望 405", rec.Code)
	}
	if code := errorCode(t, rec); code != "method_not_allowed" {
		t.Errorf("错误码 = %q，期望 method_not_allowed（默认 ServeMux 会回纯文本）", code)
	}

	// POST /healthz 同理
	rec = doRequest(t, h, http.MethodPost, "/healthz", nil, nil)
	if rec.Code != http.StatusMethodNotAllowed {
		t.Errorf("POST /healthz = %d，期望 405", rec.Code)
	}
}

func TestRoutesUnknownPathIsJSON404(t *testing.T) {
	rec := doRequest(t, New(baseDeps(t)), http.MethodGet, "/v1/unknown", nil, nil)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("未知路径 = %d，期望 404", rec.Code)
	}
	if code := errorCode(t, rec); code != "not_found" {
		t.Errorf("错误码 = %q，期望 not_found", code)
	}
}

// 健康探针不需要身份（客户端 probe 就是匿名 GET /healthz，KS-SPEC.md §5.1）。
func TestHealthzStillAnonymous(t *testing.T) {
	rec := doRequest(t, New(baseDeps(t)), http.MethodGet, "/healthz", nil, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("/healthz = %d，期望 200", rec.Code)
	}
}
