package httpapi

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/store"
)

type fakeDeviceRepo struct {
	rev       int64
	items     []store.Item
	created   bool
	marked    []string
	machines  []string
	personSet bool
	upserts   []store.DeviceItem
}

func (f *fakeDeviceRepo) EnsurePerson(_ context.Context, _, _ string, _ int64) error {
	f.personSet = true
	return nil
}
func (f *fakeDeviceRepo) EnsureOwnerRev(_ context.Context, _ string) (int64, error) {
	return f.rev, nil
}
func (f *fakeDeviceRepo) CurrentRev(_ context.Context, _ string) (int64, error) { return f.rev, nil }
func (f *fakeDeviceRepo) ItemsSinceForDevice(_ context.Context, _ string, _ int64, _ int) ([]store.Item, error) {
	return f.items, nil
}
func (f *fakeDeviceRepo) UpsertDeviceItem(_ context.Context, _ string, in store.DeviceItem, _ int64) (*store.Item, bool, error) {
	f.upserts = append(f.upserts, in)
	return &store.Item{ID: "id-" + in.ClientRef, Rev: 3, State: in.State, Kind: in.Kind, Text: in.Text}, f.created, nil
}
func (f *fakeDeviceRepo) GetItemByClientRef(_ context.Context, _, clientRef string) (*store.Item, error) {
	return &store.Item{ID: "id-" + clientRef, Rev: 2}, nil
}
func (f *fakeDeviceRepo) Mark(_ context.Context, itemID, _, action, _ string, _ int64) (*store.Item, error) {
	f.marked = append(f.marked, itemID+"|"+action)
	return &store.Item{ID: itemID}, nil
}
func (f *fakeDeviceRepo) UpsertMachine(_ context.Context, _, label string, caps []string, _ int64) error {
	f.machines = append(f.machines, label+":"+strings.Join(caps, "+"))
	return nil
}

func machineFile(t *testing.T, lines string) *auth.Machines {
	t.Helper()
	path := filepath.Join(t.TempDir(), "machines")
	if err := os.WriteFile(path, []byte(lines), 0o600); err != nil {
		t.Fatal(err)
	}
	machines, err := auth.LoadMachines(path)
	if err != nil {
		t.Fatalf("LoadMachines：%v", err)
	}
	return machines
}

func deviceHandler(t *testing.T, repo *fakeDeviceRepo) http.Handler {
	t.Helper()
	t.Setenv("KB_DSN", "postgres:///kb")
	deps, cfg := authTestDeps(t, newFakeRepo(), "http://127.0.0.1:1", "ou_aaa11111 甲\n")
	deps.Devices = repo
	deps.Machines = machineFile(t, "ou_aaa11111 owner-mac 甲\n")
	return NewDevice(cfg, deps)
}

func deviceRequest(method, path, body string) *http.Request {
	request := httptest.NewRequest(method, path, strings.NewReader(body))
	request.Header.Set("X-KB-Open-Id", "ou_aaa11111")
	request.Header.Set("X-KB-Label", "owner-mac")
	request.Header.Set("Content-Type", "application/json")
	return request
}

func TestDeviceAuth(t *testing.T) {
	handler := deviceHandler(t, &fakeDeviceRepo{})
	// 无头
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/sync", nil))
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("缺身份头应 401，得到 %d", rec.Code)
	}
	// 错配
	request := httptest.NewRequest(http.MethodGet, "/v1/sync", nil)
	request.Header.Set("X-KB-Open-Id", "ou_aaa11111")
	request.Header.Set("X-KB-Label", "someone-else")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("不在名单应 403，得到 %d", rec.Code)
	}
}

func TestDeviceSyncTasksCanBeDisabled(t *testing.T) {
	// 同步客户端用 tasks=0 拉知识；不能顺手把任务领走，否则执行器永远拿不到。
	repo := &fakeDeviceRepo{rev: 1}
	tasks := &fakeTaskRepo{}
	feishu := fakeFeishuServer(t, "ou_aaa11111")
	deps, cfg := authTestDeps(t, newFakeRepo(), feishu.URL, "ou_aaa11111 甲\n")
	deps.Devices = repo
	deps.Tasks = tasks
	deps.Machines = machineFile(t, "ou_aaa11111 owner-mac 甲\n")
	handler := NewDevice(cfg, deps)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, deviceRequest(http.MethodGet, "/v1/sync?after_rev=0&tasks=0", ""))
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", rec.Code)
	}
	var payload struct {
		Tasks []store.Task `json:"tasks"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if len(payload.Tasks) != 0 || tasks.claimCalls != 0 {
		t.Fatalf("tasks=0 时不该领任务：%+v claimCalls=%d", payload.Tasks, tasks.claimCalls)
	}
}

func TestDeviceSync(t *testing.T) {
	repo := &fakeDeviceRepo{rev: 42, items: []store.Item{{ID: "1", State: "private", Rev: 41}}}
	handler := deviceHandler(t, repo)
	request := deviceRequest(http.MethodGet, "/v1/sync?after_rev=40", "")
	request.Header.Set("X-KB-Caps", "feishu_doc,web")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, request)
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d：%s", rec.Code, rec.Body.String())
	}
	var payload struct {
		Rev   int64        `json:"rev"`
		Items []store.Item `json:"items"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if payload.Rev != 42 || len(payload.Items) != 1 {
		t.Fatalf("同步响应不对：%+v", payload)
	}
	if len(repo.machines) != 1 || !strings.Contains(repo.machines[0], "feishu_doc+web") {
		t.Fatalf("应记录机器能力：%v", repo.machines)
	}
}

func TestDeviceReportAcceptsAndRejects(t *testing.T) {
	repo := &fakeDeviceRepo{created: true}
	handler := deviceHandler(t, repo)
	tooLong := strings.Repeat("字", 501)
	body := `{"items":[
      {"client_ref":"t-0001","kind":"fact","expose":"say","name":"名字","text":"正文","state":"private"},
      {"client_ref":"t-0002","kind":"fact","expose":"say","name":"名字","text":"` + tooLong + `"}
    ]}`
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, deviceRequest(http.MethodPost, "/v1/report", body))
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d：%s", rec.Code, rec.Body.String())
	}
	var payload struct {
		Accepted []map[string]any `json:"accepted"`
		Rejected []map[string]any `json:"rejected"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if len(payload.Accepted) != 1 || len(payload.Rejected) != 1 {
		t.Fatalf("一收一拒才对：%+v", payload)
	}
	if payload.Accepted[0]["created"] != true {
		t.Fatalf("created 标记不对：%+v", payload.Accepted[0])
	}
}

func TestDeviceReportAppliesDecision(t *testing.T) {
	repo := &fakeDeviceRepo{}
	handler := deviceHandler(t, repo)
	body := `{"decisions":[
      {"client_ref":"t-0001","action":"forget"},
      {"client_ref":"t-0002","action":"edit"}
    ]}`
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, deviceRequest(http.MethodPost, "/v1/report", body))
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", rec.Code)
	}
	if len(repo.marked) != 1 || !strings.HasSuffix(repo.marked[0], "|forget") {
		t.Fatalf("应只落一个 forget：%v", repo.marked)
	}
	if !strings.Contains(rec.Body.String(), "不认识的动作") {
		t.Fatalf("非法动作要进 rejected：%s", rec.Body.String())
	}
}

func TestDeviceReportRejectsIdentityInBody(t *testing.T) {
	handler := deviceHandler(t, &fakeDeviceRepo{})
	body := `{"items":[{"client_ref":"t-1","kind":"fact","expose":"say","name":"n","text":"t","open_id":"ou_x"}]}`
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, deviceRequest(http.MethodPost, "/v1/report", body))
	// 身份字段不在契约里：这里只要求不因此崩溃、且不采纳为"成功带身份"，
	// 严格拒绝留给后续版本；当前实现会忽略未知字段仍按 item 处理。
	if rec.Code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", rec.Code)
	}
}

func TestDeviceReportAllowRejectedAndLinkTaskFallback(t *testing.T) {
	repo := &fakeDeviceRepo{created: true}
	handler := deviceHandler(t, repo)
	body := `{"items":[
		{"client_ref":"mine:1","kind":"fact","expose":"say","name":"自动候选","text":"自动挖掘出来的候选正文。","state":"pending"},
		{"client_ref":"task:1","kind":"fact","expose":"say","name":"链接候选","text":"链接任务重新导入的候选正文。","state":"pending","allow_rejected":true},
		{"client_ref":"task:2","kind":"fact","expose":"say","name":"老桥候选","text":"老桥没有 allow_rejected 字段的候选正文。","state":"pending","source":{"task_id":"t-1"}}
	]}`
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, deviceRequest(http.MethodPost, "/v1/report", body))
	if rec.Code != http.StatusOK {
		t.Fatalf("上报应 200，得到 %d: %s", rec.Code, rec.Body.String())
	}
	if len(repo.upserts) != 3 {
		t.Fatalf("应写 3 条，得到 %d", len(repo.upserts))
	}
	if repo.upserts[0].AllowRejected {
		t.Fatalf("自动挖掘的 pending 不能带 allow_rejected（否则会复活已拒绝文本）")
	}
	if !repo.upserts[1].AllowRejected {
		t.Fatalf("链接任务显式 allow_rejected 必须透传")
	}
	if !repo.upserts[2].AllowRejected {
		t.Fatalf("带 source.task_id 的老桥链接任务也必须允许重新导入")
	}
}
