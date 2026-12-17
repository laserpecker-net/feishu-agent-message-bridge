package httpapi

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestIndexPageHasTabs(t *testing.T) {
	handler := New(testConfig(t), Deps{})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("首页应 200，得到 %d", rec.Code)
	}
	body := rec.Body.String()
	for _, want := range []string{"待确认", "已确认·私有", "已确认·共享", "不入库", "帮助"} {
		if !strings.Contains(body, want) {
			t.Fatalf("首页缺栏目 %q", want)
		}
	}
}

func TestStaticAssetsAndMissingFile(t *testing.T) {
	handler := New(testConfig(t), Deps{})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/style.css", nil))
	if rec.Code != http.StatusOK || !strings.Contains(rec.Header().Get("Content-Type"), "css") {
		t.Fatalf("style.css 应 200 text/css，得到 %d %q", rec.Code, rec.Header().Get("Content-Type"))
	}
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/nope.txt", nil))
	if rec.Code != http.StatusNotFound {
		t.Fatalf("缺失静态文件要 404（不回退首页），得到 %d", rec.Code)
	}
}

func TestHelpEndpointRequiresSessionAndReturnsSections(t *testing.T) {
	handler := queryHandler(t, &fakeItemsRepo{})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/help", nil))
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("未登录读帮助应 401，得到 %d", rec.Code)
	}
	rec = withSession(t, handler, "/api/help")
	if rec.Code != http.StatusOK {
		t.Fatalf("登录后应 200，得到 %d", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "怎么教它") {
		t.Fatalf("帮助里应包含「怎么教它」：%s", rec.Body.String())
	}
}
