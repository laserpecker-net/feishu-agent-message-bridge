package httpapi

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"feishu.local/console/internal/store"
)

// fakeItemsRepo 是只读接口的假实现。
type fakeItemsRepo struct {
	items     []store.Item
	decisions []store.Decision
	link      *store.KSLink
	counts    map[string]int
	lastState string
	lastLimit int
	lastOwner string
	outbox    int
	failed    int
	machines  []store.MachineStatus
}

func (f *fakeItemsRepo) ListItems(_ context.Context, owner, state string, _ int64, limit int) ([]store.Item, error) {
	f.lastOwner, f.lastState, f.lastLimit = owner, state, limit
	out := make([]store.Item, 0, len(f.items))
	for _, item := range f.items {
		if state == "" || item.State == state {
			out = append(out, item)
		}
	}
	return out, nil
}

func (f *fakeItemsRepo) GetItem(_ context.Context, id string) (*store.Item, error) {
	for index := range f.items {
		if f.items[index].ID == id {
			return &f.items[index], nil
		}
	}
	return nil, store.ErrNotFound
}

func (f *fakeItemsRepo) DecisionsForItem(_ context.Context, _ string) ([]store.Decision, error) {
	return f.decisions, nil
}

func (f *fakeItemsRepo) CountStates(_ context.Context, _ string) (map[string]int, error) {
	return f.counts, nil
}

func (f *fakeItemsRepo) KSLinkFor(_ context.Context, _ string) (*store.KSLink, error) {
	return f.link, nil
}

func (f *fakeItemsRepo) OutboxDepth(_ context.Context) (int, error) { return f.outbox, nil }

func (f *fakeItemsRepo) FailedKsLinks(_ context.Context) (int, error) { return f.failed, nil }

func (f *fakeItemsRepo) Machines(_ context.Context, _ string) ([]store.MachineStatus, error) {
	return f.machines, nil
}

func queryHandler(t *testing.T, repo *fakeItemsRepo) http.Handler {
	t.Helper()
	marker := &fakeMarker{state: "private"}
	repoHolder := newFakeRepo()
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, repoHolder, feishu.URL, "ou_aaa11111 甲\n")
	deps.Items = marker
	deps.ItemsRepo = repo
	return New(cfg, deps)
}

func withSession(t *testing.T, handler http.Handler, path string) *httptest.ResponseRecorder {
	t.Helper()
	session, _ := loginCookies(t, handler)
	request := httptest.NewRequest(http.MethodGet, path, nil)
	request.AddCookie(&http.Cookie{Name: "kb_session", Value: session})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	return rec
}

func TestListItemsFiltersAndPaginates(t *testing.T) {
	repo := &fakeItemsRepo{items: []store.Item{
		{ID: "1", OwnerOpenID: "ou_aaa11111", State: "private", Rev: 3},
		{ID: "2", OwnerOpenID: "ou_aaa11111", State: "shared", Rev: 2},
		{ID: "3", OwnerOpenID: "ou_aaa11111", State: "pending", Rev: 1},
	}}
	handler := queryHandler(t, repo)
	rec := withSession(t, handler, "/api/items?state=private&limit=10")
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", rec.Code)
	}
	var payload struct {
		Items []store.Item `json:"items"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if len(payload.Items) != 1 || payload.Items[0].ID != "1" {
		t.Fatalf("过滤不对：%+v", payload.Items)
	}
	if repo.lastOwner != "ou_aaa11111" || repo.lastState != "private" || repo.lastLimit != 10 {
		t.Fatalf("查询参数不对：%+v", repo)
	}
}

func TestListItemRejectsBadState(t *testing.T) {
	handler := queryHandler(t, &fakeItemsRepo{})
	rec := withSession(t, handler, "/api/items?state=whatever")
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("非法 state 应 400，得到 %d", rec.Code)
	}
}

func TestGetItemOwnership(t *testing.T) {
	repo := &fakeItemsRepo{
		items: []store.Item{
			{ID: "mine", OwnerOpenID: "ou_aaa11111", State: "private"},
			{ID: "other", OwnerOpenID: "ou_zzz99999", State: "private"},
		},
		decisions: []store.Decision{{Action: "confirm_private"}},
		link:      &store.KSLink{State: "ok", KSID: "k-1"},
	}
	handler := queryHandler(t, repo)
	if rec := withSession(t, handler, "/api/items/mine"); rec.Code != http.StatusOK {
		t.Fatalf("自己的条目应 200，得到 %d", rec.Code)
	}
	if rec := withSession(t, handler, "/api/items/other"); rec.Code != http.StatusNotFound {
		t.Fatalf("别人的条目应 404，得到 %d", rec.Code)
	}
}

func TestHealthReportsQueueAndMachines(t *testing.T) {
	repo := &fakeItemsRepo{outbox: 3, failed: 1, machines: []store.MachineStatus{
		{Label: "owner-mac", LastSyncMS: 123, LastRev: 9},
	}}
	handler := queryHandler(t, repo)
	rec := withSession(t, handler, "/api/health")
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", rec.Code)
	}
	body := rec.Body.String()
	for _, want := range []string{`"outbox_depth":3`, `"ks_failed":1`, `"owner-mac"`, `"ks_ok":false`} {
		if !strings.Contains(body, want) {
			t.Fatalf("健康响应缺 %s：%s", want, body)
		}
	}
}

func TestStatsReportsCounts(t *testing.T) {
	repo := &fakeItemsRepo{counts: map[string]int{"private": 3, "shared": 1}}
	handler := queryHandler(t, repo)
	rec := withSession(t, handler, "/api/stats")
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), `"private":3`) {
		t.Fatalf("统计没带出来：%s", rec.Body.String())
	}
}
