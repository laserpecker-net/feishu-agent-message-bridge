package ks

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

type fakeOutbox struct {
	rows      []OutboxRow
	completed []string
	revoked   []string
	failed    []failRecord
}

type failRecord struct {
	OutboxID  string
	ItemID    string
	Attempts  int64
	NextAt    int64
	Permanent bool
	LastError string
}

func (f *fakeOutbox) DueOutbox(_ context.Context, _ int64, _ int) ([]OutboxRow, error) {
	return f.rows, nil
}

func (f *fakeOutbox) CompleteShare(_ context.Context, _, itemID, ksID string, _ int64) error {
	f.completed = append(f.completed, itemID+"->"+ksID)
	return nil
}

func (f *fakeOutbox) CompleteRevoke(_ context.Context, _, itemID string) error {
	f.revoked = append(f.revoked, itemID)
	return nil
}

func (f *fakeOutbox) FailOutbox(_ context.Context, outboxID, itemID, lastError string,
	attempts, nextAtMS int64, permanent bool) error {
	f.failed = append(f.failed, failRecord{outboxID, itemID, attempts, nextAtMS, permanent, lastError})
	return nil
}

func shareRow(t *testing.T, owner, text string) OutboxRow {
	t.Helper()
	payload, _ := json.Marshal(map[string]any{
		"owner_open_id": owner, "kind": "fact", "text": text, "name": "名字", "expose": "say",
	})
	return OutboxRow{ID: "ob-1", ItemID: "item-1", Op: "share", Payload: payload}
}

func ksServer(t *testing.T, status int, body string) *httptest.Server {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-KS-Open-Id") == "" {
			t.Error("缺 X-KS-Open-Id")
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
	t.Cleanup(server.Close)
	return server
}

func TestWorkerShareSuccess(t *testing.T) {
	server := ksServer(t, http.StatusCreated, `{"ok":true,"id":"k-9"}`)
	repo := &fakeOutbox{rows: []OutboxRow{shareRow(t, "ou_a", "正文")}}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	if done := worker.Tick(context.Background(), 1000); done != 1 {
		t.Fatalf("应成功投递 1 条，得到 %d", done)
	}
	if len(repo.completed) != 1 || repo.completed[0] != "item-1->k-9" {
		t.Fatalf("完成记录不对：%v", repo.completed)
	}
}

func TestWorkerRetryableBackoff(t *testing.T) {
	server := ksServer(t, http.StatusInternalServerError, `{"ok":false,"error":{"code":"internal","message":"boom"}}`)
	repo := &fakeOutbox{rows: []OutboxRow{shareRow(t, "ou_a", "正文")}}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	worker.Tick(context.Background(), 1000)
	if len(repo.failed) != 1 {
		t.Fatalf("应记一次失败：%v", repo.failed)
	}
	record := repo.failed[0]
	if record.Permanent {
		t.Fatal("5xx 不该判永久失败")
	}
	if record.NextAt != 1000+30*1000 {
		t.Fatalf("首次重试应 30 秒后，得到 %d", record.NextAt)
	}
}

func TestWorkerPermanentFailure(t *testing.T) {
	server := ksServer(t, http.StatusBadRequest, `{"ok":false,"error":{"code":"invalid_field","message":"太长"}}`)
	repo := &fakeOutbox{rows: []OutboxRow{shareRow(t, "ou_a", "正文")}}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	worker.Tick(context.Background(), 1000)
	if len(repo.failed) != 1 || !repo.failed[0].Permanent {
		t.Fatalf("400 应判永久失败：%+v", repo.failed)
	}
}

func TestWorkerStopsOnForbidden(t *testing.T) {
	server := ksServer(t, http.StatusForbidden, `{"ok":false,"error":{"code":"not_allowed","message":"不在白名单"}}`)
	repo := &fakeOutbox{rows: []OutboxRow{shareRow(t, "ou_a", "正文")}}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	worker.Tick(context.Background(), 1000)
	if !worker.Paused {
		t.Fatal("403 应暂停投递")
	}
	if worker.resetAtMS != 1000+int64(15*60*1000) {
		t.Fatalf("403 应停 15 分钟，得到 %d", worker.resetAtMS)
	}
	// 暂停后不再处理
	if done := worker.Tick(context.Background(), 2000); done != 0 {
		t.Fatalf("暂停期间不该投递，得到 %d", done)
	}
}

func TestWorkerRevokeNotFoundCountsAsDone(t *testing.T) {
	server := ksServer(t, http.StatusNotFound, `{"ok":false,"error":{"code":"not_found","message":"no"}}`)
	payload, _ := json.Marshal(map[string]any{"ks_id": "k-1", "owner_open_id": "ou_a"})
	repo := &fakeOutbox{rows: []OutboxRow{{ID: "ob-2", ItemID: "item-2", Op: "revoke", Payload: payload}}}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	if done := worker.Tick(context.Background(), 1000); done != 1 {
		t.Fatalf("404 撤回应算完成，得到 %d", done)
	}
	if len(repo.revoked) != 1 {
		t.Fatalf("应记撤回完成：%v", repo.revoked)
	}
}
