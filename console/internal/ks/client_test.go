package ks

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestConformanceCorpus(t *testing.T) {
	path := filepath.Join("..", "..", "..", "tests", "corpus", "token_conformance.jsonl")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("读语料 %s：%v", path, err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) < 100 {
		t.Fatalf("语料只有 %d 行，路径或文件不对", len(lines))
	}
	for index, line := range lines {
		var row struct {
			Text       string `json:"text"`
			Normalized string `json:"normalized"`
			SHA256     string `json:"sha256"`
		}
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatalf("第 %d 行不是合法 JSON：%v", index+1, err)
		}
		if got := Normalize(row.Text); got != row.Normalized {
			t.Fatalf("第 %d 行 normalize 不一致\n输入=%q\n期望=%q\n实际=%q", index+1, row.Text, row.Normalized, got)
		}
		if got := TextHash(row.Text); got != row.SHA256 {
			t.Fatalf("第 %d 行 text_hash 不一致：期望 %s 实际 %s", index+1, row.SHA256, got)
		}
	}
}

func fakeKS(t *testing.T, status int, body string) *httptest.Server {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 身份必须只在请求头里
		if r.Header.Get("X-KS-Open-Id") == "" || r.Header.Get("X-KS-Label") != "kb" {
			t.Errorf("缺身份头：%v", r.Header)
		}
		if r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/v1/teachings") {
			var payload map[string]any
			if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
				t.Errorf("请求体不是 JSON：%v", err)
			}
			if _, has := payload["open_id"]; has {
				t.Error("请求体里不许带身份字段")
			}
			if _, has := payload["owner_open_id"]; has {
				t.Error("请求体里不许带 owner 字段")
			}
			if payload["text"] == "" {
				t.Error("请求体缺 text")
			}
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
	t.Cleanup(server.Close)
	return server
}

func TestShareSuccessAndDeduped(t *testing.T) {
	server := fakeKS(t, http.StatusCreated, `{"ok":true,"id":"k-1"}`)
	client := New(server.URL, "kb")
	result := client.Share(context.Background(), ShareRequest{
		Owner: "ou_a", Kind: "fact", Text: "正文", Name: "名字", Expose: "say",
	})
	if !result.OK() || result.ID != "k-1" {
		t.Fatalf("结果不对：%+v", result)
	}

	serverDeduped := fakeKS(t, http.StatusOK, `{"ok":true,"id":"k-1","deduped":true}`)
	client = New(serverDeduped.URL, "kb")
	result = client.Share(context.Background(), ShareRequest{Owner: "ou_a", Kind: "fact", Text: "正文"})
	if !result.OK() || !result.Deduped || result.ID != "k-1" {
		t.Fatalf("去重结果不对：%+v", result)
	}
}

func TestShareErrorClassification(t *testing.T) {
	cases := []struct {
		status    int
		wantStop  bool
		wantRetry bool
	}{
		{http.StatusBadRequest, false, false},
		{http.StatusRequestEntityTooLarge, false, false},
		{http.StatusUnauthorized, true, false},
		{http.StatusForbidden, true, false},
		{http.StatusTooManyRequests, false, true},
		{http.StatusInternalServerError, false, true},
		{http.StatusServiceUnavailable, false, true},
	}
	for _, tc := range cases {
		server := fakeKS(t, tc.status, `{"ok":false,"error":{"code":"x","message":"m"}}`)
		client := New(server.URL, "kb")
		result := client.Share(context.Background(), ShareRequest{Owner: "ou_a", Kind: "fact", Text: "t"})
		if result.OK() {
			t.Fatalf("%d 不该算成功", tc.status)
		}
		if result.Stop != tc.wantStop || result.Retryable != tc.wantRetry {
			t.Fatalf("%d 分类不对：stop=%v retry=%v", tc.status, result.Stop, result.Retryable)
		}
		if result.ErrorCode != "x" || result.Detail != "m" {
			t.Fatalf("%d 错误信息没带出来：%+v", tc.status, result)
		}
	}
}

func TestReportSuccessIsOK(t *testing.T) {
	server := fakeKS(t, http.StatusOK, `{"ok":true,"days":30,"numbers":{"stock":3}}`)
	client := New(server.URL, "kb")
	payload, result := client.Report(context.Background(), "ou_a", 30)
	if !result.OK() {
		t.Fatalf("报告 200 应算成功：%+v", result)
	}
	if payload == nil || payload["numbers"] == nil {
		t.Fatalf("报告内容没解析出来：%+v", payload)
	}
}

func TestRevokeNotFoundIsOK(t *testing.T) {
	server := fakeKS(t, http.StatusNotFound, `{"ok":false,"error":{"code":"not_found","message":"no"}}`)
	client := New(server.URL, "kb")
	result := client.Revoke(context.Background(), "ou_a", "k-1", "ob-1")
	if result.Status != http.StatusNotFound || result.Stop || result.Retryable {
		t.Fatalf("404 撤回应视为已撤回：%+v", result)
	}
}

func TestTransportErrorIsRetryable(t *testing.T) {
	client := New("http://127.0.0.1:1", "kb")
	result := client.Share(context.Background(), ShareRequest{Owner: "ou_a", Kind: "fact", Text: "t"})
	if !result.Retryable || result.Stop {
		t.Fatalf("连不上应可重试：%+v", result)
	}
}
