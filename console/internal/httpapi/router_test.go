package httpapi

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"feishu.local/console/internal/config"
)

func testConfig(t *testing.T) *config.Config {
	t.Helper()
	t.Setenv("KB_DSN", "postgres:///kb")
	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	return cfg
}

func TestPublicHandlerHasNoDeviceAPI(t *testing.T) {
	handler := New(testConfig(t), Deps{})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/sync", nil))
	if rec.Code != http.StatusNotFound {
		t.Fatalf("公网入口上 /v1/sync 必须是 404（不暴露存在性），得到 %d", rec.Code)
	}
}

func TestDeviceHandlerServesHealthz(t *testing.T) {
	handler := NewDevice(testConfig(t), Deps{
		DBHealthy: func() bool { return true },
		KSHealthy: func() bool { return false },
	})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("/healthz 要 200，得到 %d", rec.Code)
	}
	if got := rec.Header().Get("Content-Type"); got != "application/json; charset=utf-8" {
		t.Fatalf("Content-Type=%q", got)
	}
	var payload healthPayload
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatalf("响应不是 JSON：%v", err)
	}
	if !payload.OK || !payload.DBOK || payload.KSOK {
		t.Fatalf("健康位不对：%+v", payload)
	}
	if payload.Version != Version || payload.Mode != "prod" {
		t.Fatalf("version/mode 不对：%+v", payload)
	}
}

func TestHealthzStaysOKWhenDepsAreDown(t *testing.T) {
	handler := New(testConfig(t), Deps{
		DBHealthy: func() bool { return false },
		KSHealthy: func() bool { return false },
	})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("依赖不健康时 /healthz 仍要 200（让监控看到哪项不健康），得到 %d", rec.Code)
	}
}

func TestHealthzRejectsNonGet(t *testing.T) {
	handler := New(testConfig(t), Deps{})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/healthz", nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("POST /healthz 要 405，得到 %d", rec.Code)
	}
}
