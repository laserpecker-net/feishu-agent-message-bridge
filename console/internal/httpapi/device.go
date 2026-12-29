package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5/pgconn"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/items"
	"feishu.local/console/internal/ks"
	"feishu.local/console/internal/store"
)

// 设备接口的请求上限：一次最多 500 条（首次灌入与常规上报同一上限）。
const maxDeviceItems = 500

// DeviceRepo 是设备接口需要的持久化能力；*store.Store 实现它，测试用假实现。
type DeviceRepo interface {
	EnsurePerson(ctx context.Context, openID, name string, nowMS int64) error
	EnsureOwnerRev(ctx context.Context, openID string) (int64, error)
	CurrentRev(ctx context.Context, owner string) (int64, error)
	ItemsSinceForDevice(ctx context.Context, owner string, afterRev int64, limit int) ([]store.Item, error)
	UpsertDeviceItem(ctx context.Context, owner string, in store.DeviceItem, nowMS int64) (*store.Item, bool, error)
	GetItemByClientRef(ctx context.Context, owner, clientRef string) (*store.Item, error)
	GetItemForOwner(ctx context.Context, owner, itemID string) (*store.Item, error)
	Mark(ctx context.Context, itemID, actor, action, note string, nowMS int64) (*store.Item, error)
	UpsertMachine(ctx context.Context, owner, label string, capabilities []string, nowMS int64) error
}

var validKinds = map[string]bool{
	"principle": true, "style": true, "feedback": true, "fact": true, "pointer": true, "lesson": true,
}

// registerDeviceRoutes 只挂在**内网** handler 上：公网入口根本不存在这些路径。
// withDevice 校验机器身份（自报 open_id+label，命中机器名单）。
func (d Deps) withDevice(next func(http.ResponseWriter, *http.Request, auth.Machine)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		openID := r.Header.Get("X-KB-Open-Id")
		label := r.Header.Get("X-KB-Label")
		if openID == "" || label == "" {
			writeJSONError(w, http.StatusUnauthorized, "unauthorized", "缺 X-KB-Open-Id / X-KB-Label")
			return
		}
		machine, ok := d.Machines.Lookup(openID, label)
		if !ok {
			writeJSONError(w, http.StatusForbidden, "not_allowed", "这台机器不在名单里（找管理员加一行）")
			return
		}
		next(w, r, machine)
	}
}

// sourceHasTaskID：链接任务产出的候选 source 里带 task_id；即使老 bridge 没传
// allow_rejected，也要让「重新导入」能重新提出被拒绝过的同一段文本。
// 自动挖掘的 source 是 origin=miner，没有 task_id。
func sourceHasTaskID(source json.RawMessage) bool {
	if len(source) == 0 {
		return false
	}
	var payload map[string]any
	if err := json.Unmarshal(source, &payload); err != nil {
		return false
	}
	_, ok := payload["task_id"]
	return ok
}

func registerDeviceRoutes(mux *http.ServeMux, deps Deps) {

	mux.HandleFunc("GET /v1/sync", deps.withDevice(func(w http.ResponseWriter, r *http.Request, machine auth.Machine) {
		afterRev := int64(0)
		if raw := r.URL.Query().Get("after_rev"); raw != "" {
			parsed, err := strconv.ParseInt(raw, 10, 64)
			if err != nil || parsed < 0 {
				writeJSONError(w, http.StatusBadRequest, "bad_request", "after_rev 必须是非负整数")
				return
			}
			afterRev = parsed
		}
		limit := 500
		if raw := r.URL.Query().Get("limit"); raw != "" {
			parsed, err := strconv.Atoi(raw)
			if err != nil || parsed <= 0 {
				writeJSONError(w, http.StatusBadRequest, "bad_request", "limit 必须是正整数")
				return
			}
			limit = parsed
			if limit > maxDeviceItems {
				limit = maxDeviceItems
			}
		}
		nowMS := time.Now().UnixMilli()
		if err := deps.Devices.EnsurePerson(r.Context(), machine.OpenID, machine.Name, nowMS); err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "记录账号失败")
			return
		}
		if err := deps.Devices.UpsertMachine(r.Context(), machine.OpenID, machine.Label,
			parseCapabilities(r.Header.Get("X-KB-Caps")), nowMS); err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "记录机器失败")
			return
		}
		current, err := deps.Devices.CurrentRev(r.Context(), machine.OpenID)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读 rev 失败")
			return
		}
		list, err := deps.Devices.ItemsSinceForDevice(r.Context(), machine.OpenID, afterRev, limit)
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "读增量失败")
			return
		}
		var tasks []store.Task
		// tasks=0：只同步知识、不领任务。同步客户端每个 tick 都会拉一次，
		// 如果顺手领任务，真正处理任务的执行器就再也拿不到它了（2026-12-08 的串扰 bug）。
		wantTasks := r.URL.Query().Get("tasks") != "0"
		if deps.Tasks != nil && wantTasks {
			claimed, err := deps.Tasks.ClaimTasksForMachine(r.Context(), machine.OpenID, machine.Label,
				parseCapabilities(r.Header.Get("X-KB-Caps")), nowMS)
			if err == nil {
				tasks = claimed
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok": true, "rev": current, "items": list, "tasks": tasks,
			"has_more": len(list) == limit,
		})
	}))

	report := func(w http.ResponseWriter, r *http.Request, machine auth.Machine) {
		var payload struct {
			Items []struct {
				ClientRef     string          `json:"client_ref"`
				Kind          string          `json:"kind"`
				Expose        string          `json:"expose"`
				Name          string          `json:"name"`
				Text          string          `json:"text"`
				State         string          `json:"state"`
				Source        json.RawMessage `json:"source"`
				AllowRejected bool            `json:"allow_rejected"`
			} `json:"items"`
			Decisions []struct {
				ClientRef string `json:"client_ref"`
				// ServerID 是控制台返回的服务端条目 id；新客户端可以直接用它做决策。
				// 一旦提供，就只按它查并校验归属，绝不回退到 client_ref。
				ServerID string `json:"server_id"`
				Action   string `json:"action"`
			} `json:"decisions"`
		}
		if !readJSONBodyLimit(w, r, &payload, maxDeviceJSONBody) {
			return
		}
		if len(payload.Items)+len(payload.Decisions) > maxDeviceItems {
			writeJSONError(w, http.StatusRequestEntityTooLarge, "too_large", "一次最多 500 条，分批上报")
			return
		}
		nowMS := time.Now().UnixMilli()
		if err := deps.Devices.EnsurePerson(r.Context(), machine.OpenID, machine.Name, nowMS); err != nil {
			writeJSONError(w, http.StatusInternalServerError, "internal", "记录账号失败")
			return
		}
		accepted := make([]map[string]any, 0, len(payload.Items))
		rejected := make([]map[string]any, 0)
		for _, in := range payload.Items {
			untruncated := ks.NormalizeUntruncated(in.Text)
			text := ks.Normalize(in.Text)
			if reason := validateDeviceItem(in.Kind, in.Expose, in.Name, untruncated, text, in.State); reason != "" {
				rejected = append(rejected, map[string]any{"client_ref": in.ClientRef, "reason": reason, "retryable": false})
				continue
			}
			state := "private"
			if in.State == "pending" {
				state = "pending"
			}
			item, created, err := deps.Devices.UpsertDeviceItem(r.Context(), machine.OpenID, store.DeviceItem{
				ClientRef: in.ClientRef, Kind: in.Kind, Expose: in.Expose, Name: in.Name,
				Text: text, TextHash: ks.TextHash(in.Text), State: state,
				SourceJSON: in.Source, Origin: machine.Label,
				AllowRejected: in.AllowRejected || sourceHasTaskID(in.Source),
			}, nowMS)
			if err != nil {
				conflict := errors.Is(err, store.ErrReferenceConflict)
				reason := "写入失败"
				if conflict {
					reason = store.ErrReferenceConflict.Error()
				}
				rejected = append(rejected, map[string]any{"client_ref": in.ClientRef, "reason": reason, "retryable": !conflict})
				continue
			}
			accepted = append(accepted, map[string]any{
				"client_ref": in.ClientRef, "id": item.ID, "rev": item.Rev, "created": created,
			})
		}
		for _, decision := range payload.Decisions {
			// retryable=true 表示系统暂时失败，客户端应原样重试；终态拒绝才丢弃这条决策。
			reject := func(reason string, retryable bool) {
				entry := map[string]any{"client_ref": decision.ClientRef, "reason": reason}
				if decision.ServerID != "" {
					entry["server_id"] = decision.ServerID
				}
				if retryable {
					entry["retryable"] = true
				}
				rejected = append(rejected, entry)
			}
			if _, err := items.ParseAction(decision.Action); err != nil {
				reject("不认识的动作", false)
				continue
			}
			var item *store.Item
			var err error
			switch {
			case decision.ServerID != "":
				// server_id 优先且唯一：找不到/不属于当前用户都直接拒绝，不回退 client_ref。
				item, err = deps.Devices.GetItemForOwner(r.Context(), machine.OpenID, decision.ServerID)
			case decision.ClientRef != "":
				item, err = deps.Devices.GetItemByClientRef(r.Context(), machine.OpenID, decision.ClientRef)
			default:
				reject("缺 client_ref 或 server_id", false)
				continue
			}
			if err != nil {
				reason, retryable := lookupFailureReason(err)
				reject(reason, retryable)
				continue
			}
			if _, err := deps.Devices.Mark(r.Context(), item.ID, machine.OpenID, decision.Action, "", nowMS); err != nil {
				reason, retryable := markFailureReason(err)
				reject(reason, retryable)
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok": true, "accepted": accepted, "rejected": rejected,
		})
	}

	mux.HandleFunc("POST /v1/report", deps.withDevice(report))
	mux.HandleFunc("POST /v1/bootstrap", deps.withDevice(report))
}

// lookupFailureReason 把"查目标条目"的失败分成三类：
// 不存在（含不属于本人）、server_id 不是合法 UUID、以及可重试的系统失败。
func lookupFailureReason(err error) (string, bool) {
	switch {
	case errors.Is(err, store.ErrNotFound):
		return "找不到这条", false
	case isInvalidUUID(err):
		return "server_id 不是合法 UUID", false
	default:
		return "系统繁忙，稍后重试", true
	}
}

// markFailureReason：状态机拒绝是终态；数据库/未知错误必须让客户端重试，不能报成"状态不允许"。
func markFailureReason(err error) (string, bool) {
	switch {
	case errors.Is(err, items.ErrInvalidTransition):
		return "状态不允许", false
	case errors.Is(err, items.ErrUnknownAction):
		return "不认识的动作", false
	case errors.Is(err, store.ErrNotFound):
		return "找不到这条", false
	default:
		return "系统繁忙，稍后重试", true
	}
}

// isInvalidUUID 识别 PostgreSQL 的 22P02（server_id 传了非 UUID 文本）。
func isInvalidUUID(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && pgErr.Code == "22P02"
}

func validateDeviceItem(kind, expose, name, untruncated, text, state string) string {
	if !validKinds[kind] {
		return "kind 不认识"
	}
	if expose != "say" && expose != "know" {
		return "expose 只能是 say / know"
	}
	if text == "" {
		return "正文为空"
	}
	// 用**未截断**的归一化结果判长度：否则 600 字的正文会被静默截成 500 字入库。
	if utf8.RuneCountInString(untruncated) > 500 {
		return "正文超过 500 字（归一化后）"
	}
	if utf8.RuneCountInString(name) > 16 {
		return "名字超过 16 字"
	}
	if state != "" && state != "private" && state != "pending" {
		return "state 只能是 private / pending"
	}
	return ""
}

func parseCapabilities(raw string) []string {
	out := make([]string, 0, 2)
	for _, part := range strings.Split(raw, ",") {
		if trimmed := strings.TrimSpace(part); trimmed != "" {
			out = append(out, trimmed)
		}
	}
	return out
}
