package httpapi

import (
	"context"
	"net/http"
	"time"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/links"
	"feishu.local/console/internal/store"
)

// TaskRepo 是任务功能需要的持久化能力；*store.Store 实现它，测试用假实现。
type TaskRepo interface {
	CreateTask(ctx context.Context, owner, url, urlKind, title, parentID string, nowMS int64) (*store.Task, *store.Task, error)
	GetTask(ctx context.Context, id string) (*store.Task, error)
	ListTasks(ctx context.Context, owner, state string, limit int) ([]store.Task, error)
	SetTaskState(ctx context.Context, owner, id, next, errMsg string, itemCount int, nowMS int64) (*store.Task, error)
	ClaimTasksForMachine(ctx context.Context, owner, label string, capabilities []string, nowMS int64) ([]store.Task, error)
	RejectPendingFromTask(ctx context.Context, owner, taskID, actor string, nowMS int64) (int, error)
}

// taskStates 是界面允许筛选的状态。
var taskStates = map[string]bool{
	"queued": true, "waiting_machine": true, "running": true,
	"done": true, "failed": true, "cancelled": true,
}

// registerTaskRoutes 挂网页侧的任务接口（会话 + CSRF）。
func registerTaskRoutes(mux *http.ServeMux, deps Deps, authenticator *auth.Authenticator) {
	mux.HandleFunc("POST /api/tasks", authenticator.WithCSRF(func(w http.ResponseWriter, r *http.Request, openID string) {
		var payload struct {
			URL string `json:"url"`
		}
		if !readJSONBody(w, r, &payload) {
			return
		}
		kind, err := links.Kind(payload.URL)
		if err != nil {
			writeJSONError(w, http.StatusBadRequest, "bad_url", err.Error())
			return
		}
		task, existing, err := deps.Tasks.CreateTask(r.Context(), openID, payload.URL, kind, "",
			"", time.Now().UnixMilli())
		if err == store.ErrTaskExists {
			writeJSON(w, http.StatusConflict, map[string]any{
				"ok": false, "code": "already_imported", "existing_task": existing,
				"message": "这篇链接导过；想重来就点「重新导入」",
			})
			return
		}
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "建任务失败")
			return
		}
		writeJSON(w, http.StatusCreated, map[string]any{"ok": true, "task": task})
	}))

	mux.HandleFunc("GET /api/tasks", authenticator.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		state := r.URL.Query().Get("state")
		if state != "" && !taskStates[state] {
			writeJSONError(w, http.StatusBadRequest, "bad_state", "不认识的任务状态")
			return
		}
		list, err := deps.Tasks.ListTasks(r.Context(), openID, state, 100)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读任务失败")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "tasks": list})
	}))

	mux.HandleFunc("GET /api/tasks/{id}", authenticator.WithSession(func(w http.ResponseWriter, r *http.Request, openID string) {
		task, err := deps.Tasks.GetTask(r.Context(), r.PathValue("id"))
		if err != nil || task == nil || task.OwnerOpenID != openID {
			writeJSONError(w, http.StatusNotFound, "not_found", "没有这个任务")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "task": task})
	}))

	mux.HandleFunc("POST /api/tasks/{id}/cancel", authenticator.WithCSRF(func(w http.ResponseWriter, r *http.Request, openID string) {
		task, err := deps.Tasks.SetTaskState(r.Context(), openID, r.PathValue("id"), "cancelled", "", 0,
			time.Now().UnixMilli())
		if err != nil {
			writeJSONError(w, http.StatusConflict, "invalid_transition", "这个状态不能取消")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "task": task})
	}))

	mux.HandleFunc("POST /api/tasks/{id}/reimport", authenticator.WithCSRF(func(w http.ResponseWriter, r *http.Request, openID string) {
		old, err := deps.Tasks.GetTask(r.Context(), r.PathValue("id"))
		if err != nil || old == nil || old.OwnerOpenID != openID {
			writeJSONError(w, http.StatusNotFound, "not_found", "没有这个任务")
			return
		}
		nowMS := time.Now().UnixMilli()
		rejected, err := deps.Tasks.RejectPendingFromTask(r.Context(), openID, old.ID, openID, nowMS)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "清旧候选失败")
			return
		}
		task, _, err := deps.Tasks.CreateTask(r.Context(), openID, old.URL, old.URLKind, old.Title,
			old.ID, nowMS)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "建重导任务失败")
			return
		}
		writeJSON(w, http.StatusCreated, map[string]any{
			"ok": true, "task": task, "rejected_old": rejected,
		})
	}))
}

// registerDeviceTaskRoutes 挂机器侧的任务接口（只在**内网** handler 上）。
func registerDeviceTaskRoutes(mux *http.ServeMux, deps Deps, withDevice func(func(http.ResponseWriter, *http.Request, auth.Machine)) http.HandlerFunc) {
	mux.HandleFunc("POST /v1/tasks/{id}/status", withDevice(func(w http.ResponseWriter, r *http.Request, machine auth.Machine) {
		var payload struct {
			State     string `json:"state"`
			ItemCount int    `json:"item_count"`
			Error     string `json:"error"`
		}
		if !readJSONBody(w, r, &payload) {
			return
		}
		if !links.ValidTaskState(payload.State) {
			writeJSONError(w, http.StatusBadRequest, "bad_state", "state 只能是 running / done / failed")
			return
		}
		task, err := deps.Tasks.GetTask(r.Context(), r.PathValue("id"))
		if err != nil || task == nil || task.OwnerOpenID != machine.OpenID {
			writeJSONError(w, http.StatusNotFound, "not_found", "没有这个任务")
			return
		}
		if task.MachineLabel != "" && task.MachineLabel != machine.Label {
			writeJSONError(w, http.StatusForbidden, "not_allowed", "这个任务不是派给这台机器的")
			return
		}
		if _, err := deps.Tasks.SetTaskState(r.Context(), machine.OpenID, task.ID, payload.State,
			payload.Error, payload.ItemCount, time.Now().UnixMilli()); err != nil {
			writeJSONError(w, http.StatusConflict, "invalid_transition", "任务状态不允许这样变")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	}))
}
