package ks

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
)

type fakeOutbox struct {
	rows              []OutboxRow
	completed         []string
	revoked           []string
	failed            []failRecord
	completeShareErr  error
	completeRevokeErr error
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
	if f.completeShareErr != nil {
		return f.completeShareErr
	}
	f.completed = append(f.completed, itemID+"->"+ksID)
	return nil
}

func (f *fakeOutbox) CompleteRevoke(_ context.Context, _, itemID string) error {
	if f.completeRevokeErr != nil {
		return f.completeRevokeErr
	}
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

func TestWorkerShareCompleteErrorIsNotSwallowed(t *testing.T) {
	server := ksServer(t, http.StatusCreated, `{"ok":true,"id":"k-9"}`)
	repo := &fakeOutbox{
		rows:             []OutboxRow{shareRow(t, "ou_a", "正文")},
		completeShareErr: errors.New("db down"),
	}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	if done := worker.Tick(context.Background(), 1000); done != 0 {
		t.Fatalf("记账失败不能算投递完成，得到 %d", done)
	}
	if len(repo.failed) != 1 {
		t.Fatalf("记账失败应退避重试，得到 %+v", repo.failed)
	}
	if repo.failed[0].Permanent || repo.failed[0].NextAt != 1000+30*1000 {
		t.Fatalf("应按可重试退避：%+v", repo.failed[0])
	}
	if len(repo.completed) != 0 {
		t.Fatalf("失败时不该记完成：%v", repo.completed)
	}
}

func TestWorkerRevokeCompleteErrorIsNotSwallowed(t *testing.T) {
	server := ksServer(t, http.StatusOK, `{"ok":true}`)
	payload, _ := json.Marshal(map[string]any{"ks_id": "k-1", "owner_open_id": "ou_a"})
	repo := &fakeOutbox{
		rows:              []OutboxRow{{ID: "ob-2", ItemID: "item-2", Op: "revoke", Payload: payload}},
		completeRevokeErr: errors.New("db down"),
	}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	if done := worker.Tick(context.Background(), 1000); done != 0 {
		t.Fatalf("记账失败不能算撤回完成，得到 %d", done)
	}
	if len(repo.failed) != 1 || repo.failed[0].Permanent {
		t.Fatalf("应退避重试：%+v", repo.failed)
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

// 同一 outbox 行重试必须带同一个幂等键，远端才能把重复投递认出来。
func TestWorkerRetriesWithSameIdempotencyKey(t *testing.T) {
	var keys []string
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		keys = append(keys, r.Header.Get("X-KS-Client-Req-Id"))
		calls++
		w.Header().Set("Content-Type", "application/json")
		if calls == 1 {
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"ok":false,"error":{"code":"internal","message":"boom"}}`))
			return
		}
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"ok":true,"id":"k-9"}`))
	}))
	t.Cleanup(server.Close)
	repo := &fakeOutbox{rows: []OutboxRow{shareRow(t, "ou_a", "正文")}}
	worker := &Worker{Repo: repo, Client: New(server.URL, "kb")}
	worker.Tick(context.Background(), 1000)
	worker.Tick(context.Background(), 2000)
	if len(keys) != 2 || keys[0] != "ob-1" || keys[1] != "ob-1" {
		t.Fatalf("重试的幂等键应保持不变，得到 %v", keys)
	}
	if len(repo.completed) != 1 {
		t.Fatalf("第二次应完成：%v", repo.completed)
	}
}
