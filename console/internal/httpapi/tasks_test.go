package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"feishu.local/console/internal/store"
)

type fakeTaskRepo struct {
	tasks      map[string]*store.Task
	created    int
	rejected   int
	lastState  string
	lastCount  int
	claimCalls int
}

func newFakeTaskRepo() *fakeTaskRepo {
	return &fakeTaskRepo{tasks: map[string]*store.Task{}}
}

func (f *fakeTaskRepo) CreateTask(_ context.Context, owner, url, kind, title, parentID string, nowMS int64) (*store.Task, *store.Task, error) {
	if parentID == "" {
		for _, task := range f.tasks {
			if task.URL == url && task.State == "done" {
				return nil, task, store.ErrTaskExists
			}
		}
	}
	f.created++
	task := &store.Task{ID: "task-" + itoa(f.created), OwnerOpenID: owner, URL: url, URLKind: kind,
		Title: title, State: "queued", SubmittedMS: nowMS, ParentTaskID: parentID}
	f.tasks[task.ID] = task
	return task, nil, nil
}

func (f *fakeTaskRepo) GetTask(_ context.Context, id string) (*store.Task, error) {
	if task, ok := f.tasks[id]; ok {
		return task, nil
	}
	return nil, store.ErrNotFound
}

func (f *fakeTaskRepo) ListTasks(_ context.Context, owner, state string, _ int) ([]store.Task, error) {
	out := make([]store.Task, 0, len(f.tasks))
	for _, task := range f.tasks {
		if task.OwnerOpenID != owner {
			continue
		}
		if state != "" && task.State != state {
			continue
		}
		out = append(out, *task)
	}
	return out, nil
}

func (f *fakeTaskRepo) SetTaskState(_ context.Context, owner, id, next, errMsg string, count int, _ int64) (*store.Task, error) {
	task, ok := f.tasks[id]
	if !ok || task.OwnerOpenID != owner {
		return nil, store.ErrNotFound
	}
	f.lastState, f.lastCount = next, count
	task.State = next
	task.ItemCount = count
	task.Error = errMsg
	return task, nil
}

func (f *fakeTaskRepo) ClaimTasksForMachine(_ context.Context, owner, label string, _ []string, _ int64) ([]store.Task, error) {
	f.claimCalls++
	out := make([]store.Task, 0, len(f.tasks))
	for _, task := range f.tasks {
		if task.OwnerOpenID == owner && task.State == "queued" {
			task.State = "waiting_machine"
			out = append(out, *task)
		}
	}
	return out, nil
}

func (f *fakeTaskRepo) RejectPendingFromTask(_ context.Context, _, _ string, _ string, _ int64) (int, error) {
	f.rejected = 3
	return 3, nil
}

func taskHandler(t *testing.T, repo *fakeTaskRepo) http.Handler {
	t.Helper()
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, newFakeRepo(), feishu.URL, "ou_aaa11111 甲\n")
	deps.Tasks = repo
	deps.Items = &fakeMarker{state: "private"}
	deps.ItemsRepo = &fakeItemsRepo{}
	return New(cfg, deps)
}

func doJSON(t *testing.T, handler http.Handler, method, path, body string) *httptest.ResponseRecorder {
	t.Helper()
	session, csrf := loginCookies(t, handler)
	request := httptest.NewRequest(method, path, strings.NewReader(body))
	request.Header.Set("Content-Type", "application/json")
	request.AddCookie(&http.Cookie{Name: "kb_session", Value: session})
	request.AddCookie(&http.Cookie{Name: "kb_csrf", Value: csrf})
	request.Header.Set("X-CSRF-Token", csrf)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	return rec
}

func TestCreateTaskValidatesURL(t *testing.T) {
	handler := taskHandler(t, newFakeTaskRepo())
	if rec := doJSON(t, handler, http.MethodPost, "/api/tasks", `{"url":"ftp://x"}`); rec.Code != http.StatusBadRequest {
		t.Fatalf("非法链接应 400，得到 %d", rec.Code)
	}
	rec := doJSON(t, handler, http.MethodPost, "/api/tasks", `{"url":"https://example.com/a"}`)
	if rec.Code != http.StatusCreated {
		t.Fatalf("合法链接应 201，得到 %d：%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), `"url_kind":"web"`) {
		t.Fatalf("类型判断不对：%s", rec.Body.String())
	}
}

func TestCreateTaskDuplicateReturnsExisting(t *testing.T) {
	repo := newFakeTaskRepo()
	repo.tasks["old"] = &store.Task{ID: "old", OwnerOpenID: "ou_aaa11111", URL: "https://example.com/a", State: "done"}
	handler := taskHandler(t, repo)
	rec := doJSON(t, handler, http.MethodPost, "/api/tasks", `{"url":"https://example.com/a"}`)
	if rec.Code != http.StatusConflict {
		t.Fatalf("重复链接应 409，得到 %d", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "already_imported") {
		t.Fatalf("响应缺 already_imported：%s", rec.Body.String())
	}
}

func TestTaskDetailAndCancel(t *testing.T) {
	repo := newFakeTaskRepo()
	repo.tasks["t1"] = &store.Task{ID: "t1", OwnerOpenID: "ou_aaa11111", URL: "https://example.com/a", State: "queued"}
	handler := taskHandler(t, repo)
	rec := doJSON(t, handler, http.MethodGet, "/api/tasks/t1", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("详情应 200，得到 %d", rec.Code)
	}
	rec = doJSON(t, handler, http.MethodPost, "/api/tasks/t1/cancel", "")
	if rec.Code != http.StatusOK || repo.lastState != "cancelled" {
		t.Fatalf("取消失败：%d %q", rec.Code, repo.lastState)
	}
}

func TestReimportRejectsOldPending(t *testing.T) {
	repo := newFakeTaskRepo()
	repo.tasks["t1"] = &store.Task{ID: "t1", OwnerOpenID: "ou_aaa11111", URL: "https://example.com/a",
		URLKind: "web", State: "done"}
	handler := taskHandler(t, repo)
	rec := doJSON(t, handler, http.MethodPost, "/api/tasks/t1/reimport", "")
	if rec.Code != http.StatusCreated {
		t.Fatalf("重导应 201，得到 %d：%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), `"rejected_old":3`) {
		t.Fatalf("应清掉 3 条旧候选：%s", rec.Body.String())
	}
}

func TestDeviceTaskStatus(t *testing.T) {
	repo := newFakeTaskRepo()
	repo.tasks["t1"] = &store.Task{ID: "t1", OwnerOpenID: "ou_aaa11111", URL: "https://example.com/a",
		State: "waiting_machine", MachineLabel: "owner-mac"}
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, newFakeRepo(), feishu.URL, "ou_aaa11111 甲\n")
	deps.Tasks = repo
	deps.Devices = &fakeDeviceRepo{}
	deps.Machines = machineFile(t, "ou_aaa11111 owner-mac 甲\n")
	handler := NewDevice(cfg, deps)
	request := deviceRequest(http.MethodPost, "/v1/tasks/t1/status", `{"state":"running"}`)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusOK {
		t.Fatalf("机器回报 running 应 200，得到 %d：%s", rec.Code, rec.Body.String())
	}
	if repo.lastState != "running" {
		t.Fatalf("状态没落库：%q", repo.lastState)
	}
	// 别的机器不能改
	request = deviceRequest(http.MethodPost, "/v1/tasks/t1/status", `{"state":"done","item_count":2}`)
	request.Header.Set("X-KB-Label", "other-mac")
	// other-mac 不在名单 → 403
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("非名单机器应 403，得到 %d", rec.Code)
	}
}

var _ = errors.Is
var _ = json.Marshal
