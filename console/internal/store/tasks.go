package store

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"strings"

	"github.com/jackc/pgx/v5"
)

// Task 是一条"知识库外部链接任务"。
type Task struct {
	ID           string `json:"id"`
	OwnerOpenID  string `json:"owner_open_id"`
	URL          string `json:"url"`
	URLKind      string `json:"url_kind"`
	Title        string `json:"title"`
	State        string `json:"state"`
	MachineLabel string `json:"machine_label"`
	BatchKey     string `json:"batch_key"`
	SubmittedMS  int64  `json:"submitted_ms"`
	StartedMS    int64  `json:"started_ms,omitempty"`
	FinishedMS   int64  `json:"finished_ms,omitempty"`
	ItemCount    int    `json:"item_count"`
	Error        string `json:"error,omitempty"`
	ParentTaskID string `json:"parent_task_id,omitempty"`
}

// ErrTaskExists 表示同一链接已经有完成的导入（要用户决定是否重新导入）。
var ErrTaskExists = errors.New("task exists")

const taskColumns = `id::text, owner_open_id, url, url_kind, title, state, machine_label,
    batch_key, submitted_ms, COALESCE(started_ms, 0), COALESCE(finished_ms, 0),
    item_count, error, COALESCE(parent_task_id::text, '')`

func scanTask(row pgx.Row) (*Task, error) {
	var task Task
	err := row.Scan(&task.ID, &task.OwnerOpenID, &task.URL, &task.URLKind, &task.Title, &task.State,
		&task.MachineLabel, &task.BatchKey, &task.SubmittedMS, &task.StartedMS, &task.FinishedMS,
		&task.ItemCount, &task.Error, &task.ParentTaskID)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &task, nil
}

// BatchKey 是"同一篇链接"的识别键（去空白、小写化的网址哈希）。
func BatchKey(url string) string {
	sum := sha256.Sum256([]byte(strings.ToLower(strings.TrimSpace(url))))
	return hex.EncodeToString(sum[:12])
}

// CreateTask 新建任务；同一 batch_key 已有 done 任务时返回 ErrTaskExists（不带新任务）。
func (s *Store) CreateTask(ctx context.Context, owner, url, urlKind, title, parentID string, nowMS int64) (*Task, *Task, error) {
	batchKey := BatchKey(url)
	var existingID string
	// 重新导入（parentID 非空）是用户显式要求，跳过"导过了"判重。
	if parentID == "" {
		err := s.pool.QueryRow(ctx,
			`SELECT id::text FROM task WHERE owner_open_id = $1 AND batch_key = $2 AND state = 'done'
             ORDER BY finished_ms DESC LIMIT 1`, owner, batchKey).Scan(&existingID)
		if err == nil {
			existing, getErr := s.GetTask(ctx, existingID)
			if getErr != nil {
				return nil, nil, getErr
			}
			return nil, existing, ErrTaskExists
		}
		if !errors.Is(err, pgx.ErrNoRows) {
			return nil, nil, fmt.Errorf("查重复任务：%w", err)
		}
	}
	var parent any
	if parentID != "" {
		parent = parentID
	}
	row := s.pool.QueryRow(ctx,
		`INSERT INTO task (id, owner_open_id, url, url_kind, title, state, batch_key,
                           submitted_ms, parent_task_id)
         VALUES (gen_random_uuid(), $1, $2, $3, $4, 'queued', $5, $6, $7)
         RETURNING `+taskColumns,
		owner, url, urlKind, title, batchKey, nowMS, parent)
	task, err := scanTask(row)
	if err != nil {
		return nil, nil, fmt.Errorf("建任务：%w", err)
	}
	_, _ = s.pool.Exec(ctx,
		`INSERT INTO task_event (task_id, at_ms, kind, detail) VALUES ($1::uuid, $2, 'submitted', '')`,
		task.ID, nowMS)
	return task, nil, nil
}

// GetTask 读一条任务（带 owner 校验由调用方做）。
func (s *Store) GetTask(ctx context.Context, id string) (*Task, error) {
	return scanTask(s.pool.QueryRow(ctx, `SELECT `+taskColumns+` FROM task WHERE id = $1::uuid`, id))
}

// ListTasks 按提交时间倒序列出该人的任务。
func (s *Store) ListTasks(ctx context.Context, owner, state string, limit int) ([]Task, error) {
	if limit <= 0 || limit > 200 {
		limit = 50
	}
	sql := `SELECT ` + taskColumns + ` FROM task WHERE owner_open_id = $1`
	args := []any{owner}
	if state != "" {
		sql += ` AND state = $2`
		args = append(args, state)
	}
	sql += fmt.Sprintf(` ORDER BY submitted_ms DESC LIMIT $%d`, len(args)+1)
	args = append(args, limit)
	rows, err := s.pool.Query(ctx, sql, args...)
	if err != nil {
		return nil, fmt.Errorf("列任务：%w", err)
	}
	defer rows.Close()
	out := make([]Task, 0, limit)
	for rows.Next() {
		task, err := scanTask(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, *task)
	}
	return out, rows.Err()
}

// ClaimTasksForMachine 把任务**原子地**交给这台机器：领走时写 started_ms，
// 同一任务不会被同一台机器重复领（2026-12-08：重复领会让一次任务被抽两遍、后一次超时把状态改成 failed）。
// 机器崩溃留下的僵尸（running 超过 10 分钟）会被重新领走。
func (s *Store) ClaimTasksForMachine(ctx context.Context, owner, label string, capabilities []string, nowMS int64) ([]Task, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return nil, fmt.Errorf("开领任务事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	rows, err := tx.Query(ctx,
		`SELECT `+taskColumns+` FROM task
         WHERE owner_open_id = $1
           AND (
                 state = 'queued'
              OR (state = 'waiting_machine' AND started_ms IS NULL)
              OR (state = 'running' AND COALESCE(started_ms, 0) < $3)
           )
           AND (machine_label = $2 OR machine_label = '')
         ORDER BY submitted_ms ASC LIMIT 10
         FOR UPDATE SKIP LOCKED`, owner, label, nowMS-int64(staleClaimMS))
	if err != nil {
		return nil, fmt.Errorf("选任务：%w", err)
	}
	tasks := make([]Task, 0, 4)
	for rows.Next() {
		task, scanErr := scanTask(rows)
		if scanErr != nil {
			rows.Close()
			return nil, scanErr
		}
		if task.MachineLabel == "" && !capableOf(capabilities, task.URLKind) {
			continue // 这台机器读不了这种链接，留给别的机器
		}
		tasks = append(tasks, *task)
	}
	rows.Close()
	for index := range tasks {
		if _, err := tx.Exec(ctx,
			`UPDATE task SET state = 'waiting_machine', machine_label = $2, started_ms = $3
             WHERE id = $1::uuid`, tasks[index].ID, label, nowMS); err != nil {
			return nil, fmt.Errorf("指派任务：%w", err)
		}
		if _, err := tx.Exec(ctx,
			`INSERT INTO task_event (task_id, at_ms, kind, detail) VALUES ($1::uuid, $2, 'claimed', $3)`,
			tasks[index].ID, nowMS, label); err != nil {
			return nil, fmt.Errorf("记领任务事件：%w", err)
		}
		tasks[index].State = "waiting_machine"
		tasks[index].MachineLabel = label
		tasks[index].StartedMS = nowMS
	}
	if err := tx.Commit(ctx); err != nil {
		return nil, fmt.Errorf("提交领任务事务：%w", err)
	}
	return tasks, nil
}

func capableOf(capabilities []string, kind string) bool {
	if len(capabilities) == 0 {
		return false
	}
	for _, capability := range capabilities {
		if capability == kind || capability == "all" {
			return true
		}
	}
	return false
}

// staleClaimMS：被领走超过这么久的任务视为"机器可能崩了"，允许重新领。
const staleClaimMS = 10 * 60 * 1000

// TaskStateError 表示状态迁移不合法。
var TaskStateError = errors.New("invalid task transition")

// SetTaskState 推进任务状态（running / done / failed / cancelled）。
func (s *Store) SetTaskState(ctx context.Context, owner, id, next, errMsg string, itemCount int, nowMS int64) (*Task, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return nil, err
	}
	defer func() { _ = tx.Rollback(ctx) }()
	task, err := scanTask(tx.QueryRow(ctx,
		`SELECT `+taskColumns+` FROM task WHERE id = $1::uuid AND owner_open_id = $2 FOR UPDATE`, id, owner))
	if err != nil {
		return nil, err
	}
	if !legalTaskTransition(task.State, next) {
		return nil, TaskStateError
	}
	started := task.StartedMS
	finished := task.FinishedMS
	switch next {
	case "running":
		started = nowMS
	case "done", "failed", "cancelled":
		finished = nowMS
	}
	if _, err := tx.Exec(ctx,
		`UPDATE task SET state = $2, started_ms = $3, finished_ms = $4, error = $5, item_count = $6
         WHERE id = $1::uuid`, id, next, started, finished, errMsg, itemCount); err != nil {
		return nil, fmt.Errorf("改任务状态：%w", err)
	}
	if _, err := tx.Exec(ctx,
		`INSERT INTO task_event (task_id, at_ms, kind, detail) VALUES ($1::uuid, $2, $3, $4)`,
		id, nowMS, next, errMsg); err != nil {
		return nil, fmt.Errorf("写任务事件：%w", err)
	}
	if err := tx.Commit(ctx); err != nil {
		return nil, err
	}
	task.State = next
	task.StartedMS = started
	task.FinishedMS = finished
	task.ItemCount = itemCount
	task.Error = errMsg
	return task, nil
}

func legalTaskTransition(current, next string) bool {
	switch next {
	case "running":
		return current == "queued" || current == "waiting_machine"
	case "done", "failed":
		return current == "running"
	case "cancelled":
		return current == "queued" || current == "waiting_machine"
	}
	return false
}

// RejectPendingFromTask 把某次任务产出的、仍在待确认的条目标成不入库（重新导入用）。
func (s *Store) RejectPendingFromTask(ctx context.Context, owner, taskID, actor string, nowMS int64) (int, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return 0, err
	}
	defer func() { _ = tx.Rollback(ctx) }()
	rows, err := tx.Query(ctx,
		`SELECT id::text FROM item
         WHERE owner_open_id = $1 AND state = 'pending'
           AND source_json->>'task_id' = $2
         FOR UPDATE`, owner, taskID)
	if err != nil {
		return 0, fmt.Errorf("查旧候选：%w", err)
	}
	var ids []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return 0, err
		}
		ids = append(ids, id)
	}
	rows.Close()
	for _, id := range ids {
		var rev int64
		if err := tx.QueryRow(ctx,
			`UPDATE owner_rev SET rev = rev + 1 WHERE open_id = $1 RETURNING rev`, owner).Scan(&rev); err != nil {
			return 0, err
		}
		if _, err := tx.Exec(ctx,
			`UPDATE item SET state = 'rejected', rev = $2, updated_ms = $3 WHERE id = $1::uuid`,
			id, rev, nowMS); err != nil {
			return 0, err
		}
		if _, err := tx.Exec(ctx,
			`INSERT INTO decision (id, item_id, actor_open_id, action, before_state, after_state, note, at_ms)
             VALUES (gen_random_uuid(), $1::uuid, $2, 'reimport', 'pending', 'rejected', '', $3)`,
			id, actor, nowMS); err != nil {
			return 0, err
		}
	}
	if err := tx.Commit(ctx); err != nil {
		return 0, err
	}
	return len(ids), nil
}
