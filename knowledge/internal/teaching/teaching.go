// Package teaching 实现教材的创建 / 去重 / 撤回 / 列举（KS-SPEC.md §5.4/§5.5/§5.6/§7、KS-CORE-DESIGN.md §2）。
//
// 并发安全的核心不是"应用层加锁"，而是一条**部分唯一索引 + ON CONFLICT**：
//
//	teaching_scope_hash ON teaching(scope, text_hash) WHERE status = 'active'
//
// 它同时承担"同文去重"与"创建并发互斥"。命中冲突时**必须**在同一个事务里回查：
// 查到 → 合并来源并返回 deduped；查不到 → 回滚 + 报错（说明索引/纪律被绕过，绝不静默丢条）。
package teaching

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/db"
	"feishu.local/knowledge/internal/textnorm"
)

// 契约常量（KS-SPEC.md §3/§5.4）。
const (
	MaxTextRunes        = 500
	MaxNameRunes        = 16
	MaxSourceTitleRunes = 40
	MaxSourceURLRunes   = 512
	MaxMergedSources    = 8

	// PurgeAfterMs 是撤回后清正文的保留期：90 天（KS-SPEC.md §5.5）。
	PurgeAfterMs = int64(90 * 24 * 60 * 60 * 1000)

	DefaultListLimit = 50
	MaxListLimit     = 200
)

// AllowedKinds / AllowedExposes 与 SPEC §3 的 CHECK 约束一致（这里先挡一道，
// 让错误变成 400 invalid_field 而不是 500 的 CHECK 违规）。
var (
	AllowedKinds   = []string{"principle", "style", "feedback", "fact", "pointer", "lesson"}
	AllowedExposes = []string{"say", "know"}
)

// 错误分类（httpapi 负责映射成 §5.0 的 HTTP 码）。
var (
	ErrInvalid      = errors.New("invalid_field")                 // 400
	ErrNotFound     = errors.New("not_found")                     // 404
	ErrDedupeMiss   = errors.New("dedupe miss after ON CONFLICT") // 500：纪律被绕过
	ErrInconsistent = errors.New("inconsistent state")            // 500
)

// Store 是教材存储。
type Store struct {
	pool  *pgxpool.Pool
	now   func() int64
	newID func() string
}

// New 构造 Store。
func New(pool *pgxpool.Pool) *Store {
	return &Store{
		pool:  pool,
		now:   func() int64 { return time.Now().UnixMilli() },
		newID: newTeachingID,
	}
}

// WithNow 注入时钟（测试要断言 revoked_at_ms 幂等与 purge_after_ms）。
func (s *Store) WithNow(now func() int64) *Store {
	clone := *s
	clone.now = now
	return &clone
}

// CreateInput 是创建请求（身份字段来自请求头派生的 Actor，客户端给不了）。
type CreateInput struct {
	Scope      string
	Kind       string
	Expose     string
	Name       string
	Text       string
	Confidence float64
	Source     map[string]any
	TenantKey  string
	Actor      auth.Actor
}

// CreateResult 是创建响应（201 新建 / 200 去重）。
type CreateResult struct {
	ID          string
	OwnerOpenID string
	OwnerName   string
	Deduped     bool
}

// Create 创建一条教材；同 `(scope, text_hash)` 已存在 active 条目时返回既有条目并合并来源。
//
// 不变量（KS-SPEC.md §7）：
//   - 新建：插行 → 插倒排 → bump rev → audit(create)；
//   - 去重：只合并 source_json + audit(dedupe)，**不 bump rev**（内容没变）；
//   - 冲突但回查不到：回滚 + 500（不允许静默丢条）。
func (s *Store) Create(ctx context.Context, in CreateInput) (CreateResult, error) {
	if s.pool == nil {
		return CreateResult{}, errors.New("连接池未初始化")
	}
	cleaned, err := s.validateCreate(in)
	if err != nil {
		return CreateResult{}, err
	}

	var out CreateResult
	err = db.Tx(ctx, s.pool, func(tx pgx.Tx) error {
		now := s.now()
		id := s.newID()

		tag, err := tx.Exec(ctx, `
			INSERT INTO teaching(id, scope, owner_open_id, owner_name, tenant_key, kind, expose, name, text,
			                     confidence, status, text_hash, source_json, created_at_ms, updated_at_ms, created_by)
			VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'active',$11,$12::jsonb,$13,$13,$3)
			ON CONFLICT (scope, text_hash) WHERE status = 'active' DO NOTHING`,
			id, cleaned.Scope, cleaned.Actor.OpenID, cleaned.Actor.Name, cleaned.TenantKey,
			cleaned.Kind, cleaned.Expose, cleaned.Name, cleaned.Text, cleaned.Confidence,
			cleaned.TextHash, cleaned.SourceJSON, now)
		if err != nil {
			return fmt.Errorf("插入教材失败：%w", err)
		}

		if tag.RowsAffected() == 1 {
			// 新建：倒排 + 语料版本 +1 + 审计
			if err := insertTokens(ctx, tx, id, cleaned.IndexTokens); err != nil {
				return err
			}
			if err := bumpRev(ctx, tx); err != nil {
				return err
			}
			if err := writeAudit(ctx, tx, AuditEntry{
				AtMs: now, Origin: cleaned.Actor.Origin, ActorOpenID: cleaned.Actor.OpenID, ActorName: cleaned.Actor.Name,
				Action: "create", TargetID: id,
				Detail: map[string]any{"scope": cleaned.Scope, "kind": cleaned.Kind, "expose": cleaned.Expose,
					"text_hash": cleaned.TextHash},
			}); err != nil {
				return err
			}
			out = CreateResult{ID: id, OwnerOpenID: cleaned.Actor.OpenID, OwnerName: cleaned.Actor.Name}
			return nil
		}

		// 冲突：同事务回查（PG 的 ON CONFLICT 会等对端提交，Read Committed 下回查能看到那条）
		var existingID, ownerOpenID, ownerName string
		var sourceJSON []byte
		err = tx.QueryRow(ctx, `
			SELECT id, owner_open_id, owner_name, source_json
			  FROM teaching
			 WHERE scope = $1 AND text_hash = $2 AND status = 'active'`,
			cleaned.Scope, cleaned.TextHash).Scan(&existingID, &ownerOpenID, &ownerName, &sourceJSON)
		if errors.Is(err, pgx.ErrNoRows) {
			return fmt.Errorf("%w：scope=%s text_hash=%s（部分唯一索引与回查不一致，不能静默丢条）",
				ErrDedupeMiss, cleaned.Scope, cleaned.TextHash)
		}
		if err != nil {
			return fmt.Errorf("回查既有条目失败：%w", err)
		}

		mergedJSON, changed, err := mergeSource(sourceJSON, cleaned.Source)
		if err != nil {
			return err
		}
		if changed {
			if _, err := tx.Exec(ctx, `UPDATE teaching SET source_json = $1::jsonb WHERE id = $2`, mergedJSON, existingID); err != nil {
				return fmt.Errorf("合并 source_json 失败：%w", err)
			}
		}
		// 去重不 bump rev：内容未变，bump 会让将来的客户端缓存被每次重试打掉
		if err := writeAudit(ctx, tx, AuditEntry{
			AtMs: now, Origin: cleaned.Actor.Origin, ActorOpenID: cleaned.Actor.OpenID, ActorName: cleaned.Actor.Name,
			Action: "dedupe", TargetID: existingID,
			Detail: map[string]any{"scope": cleaned.Scope, "text_hash": cleaned.TextHash, "source_merged": changed},
		}); err != nil {
			return err
		}
		out = CreateResult{ID: existingID, OwnerOpenID: ownerOpenID, OwnerName: ownerName, Deduped: true}
		return nil
	})
	if err != nil {
		return CreateResult{}, err
	}
	return out, nil
}

// RevokeResult 是撤回响应。
type RevokeResult struct {
	ID          string
	RevokedAtMs int64
}

// Revoke 撤回一条教材（幂等）。v1：白名单内任一人可撤任一条（平级纠错权）。
//
// 正确性来自 `status` 过滤（检索只认 active）；删倒排是存储/召回优化。
// 重复撤回返回**同一个** revoked_at_ms，且不 bump rev、不重复写 audit。
func (s *Store) Revoke(ctx context.Context, id string, actor auth.Actor) (RevokeResult, error) {
	if s.pool == nil {
		return RevokeResult{}, errors.New("连接池未初始化")
	}
	if strings.TrimSpace(id) == "" {
		return RevokeResult{}, fmt.Errorf("%w：id 不能为空", ErrInvalid)
	}

	var out RevokeResult
	err := db.Tx(ctx, s.pool, func(tx pgx.Tx) error {
		now := s.now()
		tag, err := tx.Exec(ctx, `
			UPDATE teaching
			   SET status = 'revoked', revoked_at_ms = $1, purge_after_ms = $2, updated_at_ms = $1
			 WHERE id = $3 AND status = 'active'`, now, now+PurgeAfterMs, id)
		if err != nil {
			return fmt.Errorf("撤回失败：%w", err)
		}

		if tag.RowsAffected() == 1 {
			if _, err := tx.Exec(ctx, `DELETE FROM teaching_token WHERE teaching_id = $1`, id); err != nil {
				return fmt.Errorf("清理倒排失败：%w", err)
			}
			if err := bumpRev(ctx, tx); err != nil {
				return err
			}
			if err := writeAudit(ctx, tx, AuditEntry{
				AtMs: now, Origin: actor.Origin, ActorOpenID: actor.OpenID, ActorName: actor.Name,
				Action: "revoke", TargetID: id,
				Detail: map[string]any{"revoked_at_ms": now},
			}); err != nil {
				return err
			}
			out = RevokeResult{ID: id, RevokedAtMs: now}
			return nil
		}

		// 0 行：要么已经是 revoked（幂等），要么不存在（404）
		var status string
		var revokedAt *int64
		err = tx.QueryRow(ctx, `SELECT status, revoked_at_ms FROM teaching WHERE id = $1`, id).Scan(&status, &revokedAt)
		if errors.Is(err, pgx.ErrNoRows) {
			return fmt.Errorf("%w：%s", ErrNotFound, id)
		}
		if err != nil {
			return fmt.Errorf("查询条目失败：%w", err)
		}
		if status == "revoked" && revokedAt != nil {
			out = RevokeResult{ID: id, RevokedAtMs: *revokedAt}
			return nil
		}
		return fmt.Errorf("%w：%s 处于 %q 状态，无法撤回", ErrInconsistent, id, status)
	})
	if err != nil {
		return RevokeResult{}, err
	}
	return out, nil
}

// ListOptions 是列举参数（KS-SPEC.md §5.6）。
type ListOptions struct {
	Scope string
	Limit int
	After string // 游标：created_at_ms（十进制）| "ms:id" | id
}

// ListItem 是列举响应的一条。
type ListItem struct {
	ID          string         `json:"id"`
	Scope       string         `json:"scope"`
	Kind        string         `json:"kind"`
	Expose      string         `json:"expose"`
	Name        string         `json:"name"`
	Text        string         `json:"text"`
	AtMs        int64          `json:"at_ms"`
	Confidence  float64        `json:"confidence"`
	Source      map[string]any `json:"source,omitempty"`
	Status      string         `json:"status"`
	OwnerOpenID string         `json:"owner_open_id"`
}

// List 按 `created_at_ms DESC, id DESC` 列举**当前可用的条目**（status='active'）。
//
// 为什么只列 active：`feishu-bridge teach shared list` 的语义是"公司库里现在能用的条目"，
// 它必须与 `/healthz.company_entries`、检索结果三者一致；撤回的条目已经不可检索，
// 再出现在列表里只会让人以为它还在（线上 2026-11-27 实测泄漏过一条 revoked 验收条目）。
// 历史审计看 `teaching_audit`，不看列表。
func (s *Store) List(ctx context.Context, opts ListOptions) ([]ListItem, error) {
	if s.pool == nil {
		return nil, errors.New("连接池未初始化")
	}
	limit := opts.Limit
	if limit <= 0 {
		limit = DefaultListLimit
	}
	if limit > MaxListLimit {
		limit = MaxListLimit
	}

	afterMs, afterID, err := s.resolveCursor(ctx, opts.After)
	if err != nil {
		return nil, err
	}

	rows, err := s.pool.Query(ctx, `
		SELECT id, scope, kind, expose, name, text, created_at_ms, confidence, source_json, status, owner_open_id
		  FROM teaching
		 WHERE status = 'active'
		   AND ($1 = '' OR scope = $1)
		   AND ($2::bigint = 0 OR (created_at_ms, id) < ($2::bigint, $3::text))
		 ORDER BY created_at_ms DESC, id DESC
		 LIMIT $4`, opts.Scope, afterMs, afterID, limit)
	if err != nil {
		return nil, fmt.Errorf("列举失败：%w", err)
	}
	defer rows.Close()

	out := make([]ListItem, 0, limit)
	for rows.Next() {
		var it ListItem
		var source []byte
		if err := rows.Scan(&it.ID, &it.Scope, &it.Kind, &it.Expose, &it.Name, &it.Text,
			&it.AtMs, &it.Confidence, &source, &it.Status, &it.OwnerOpenID); err != nil {
			return nil, fmt.Errorf("读列举结果失败：%w", err)
		}
		if len(source) > 0 {
			var obj map[string]any
			if err := json.Unmarshal(source, &obj); err == nil && len(obj) > 0 {
				it.Source = obj
			}
		}
		out = append(out, it)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("读列举结果失败：%w", err)
	}
	return out, nil
}

// ---------- 校验与规范化 ----------

type cleanedCreate struct {
	Scope       string
	Kind        string
	Expose      string
	Name        string
	Text        string
	Confidence  float64
	SourceJSON  []byte
	Source      map[string]any
	TextHash    string
	IndexTokens []string
	TenantKey   string
	Actor       auth.Actor
}

// validateCreate 做字段校验与**存储前**清洗（SPEC §5.4：清洗在存储前执行，不只渲染时）。
func (s *Store) validateCreate(in CreateInput) (cleanedCreate, error) {
	out := cleanedCreate{Actor: in.Actor, TenantKey: in.TenantKey}

	out.Scope = strings.TrimSpace(in.Scope)
	if out.Scope == "" {
		return out, fmt.Errorf("%w：scope 不能为空", ErrInvalid)
	}
	out.Kind = strings.TrimSpace(in.Kind)
	if !contains(AllowedKinds, out.Kind) {
		return out, fmt.Errorf("%w：kind=%q 非法（允许 %s）", ErrInvalid, in.Kind, strings.Join(AllowedKinds, "/"))
	}
	out.Expose = strings.TrimSpace(in.Expose)
	if !contains(AllowedExposes, out.Expose) {
		return out, fmt.Errorf("%w：expose=%q 非法（允许 say/know）", ErrInvalid, in.Expose)
	}

	out.Name = textnorm.Normalize(in.Name)
	if n := utf8.RuneCountInString(out.Name); n < 1 || n > MaxNameRunes {
		return out, fmt.Errorf("%w：name 长度 %d 超范围（normalize 后 1..%d）", ErrInvalid, n, MaxNameRunes)
	}

	var rawTextRunes int
	out.Text, rawTextRunes = textnorm.NormalizeLen(in.Text)
	if rawTextRunes > MaxTextRunes {
		return out, fmt.Errorf("%w：text 长度 %d 超过 %d（normalize 后截断前计数，不静默截断）",
			ErrInvalid, rawTextRunes, MaxTextRunes)
	}
	if n := utf8.RuneCountInString(out.Text); n < 1 {
		return out, fmt.Errorf("%w：text 不能为空（normalize 后为空）", ErrInvalid)
	}

	if in.Confidence < 0 || in.Confidence > 1 {
		return out, fmt.Errorf("%w：confidence=%v 必须在 [0,1]", ErrInvalid, in.Confidence)
	}
	out.Confidence = in.Confidence

	sourceJSON, err := validateSource(in.Source)
	if err != nil {
		return out, err
	}
	out.SourceJSON = sourceJSON
	out.Source = in.Source

	out.TextHash = textnorm.TextHash(out.Text)
	out.IndexTokens = textnorm.IndexTokens(out.Text)
	return out, nil
}

// validateSource 校验 source 对象：title ≤40、url ≤512 且 http(s)。
func validateSource(source map[string]any) ([]byte, error) {
	if len(source) == 0 {
		return []byte("{}"), nil
	}
	if title, ok := source["title"]; ok {
		str, isStr := title.(string)
		if !isStr {
			return nil, fmt.Errorf("%w：source.title 必须是字符串", ErrInvalid)
		}
		if n := utf8.RuneCountInString(str); n > MaxSourceTitleRunes {
			return nil, fmt.Errorf("%w：source.title 长度 %d 超过 %d", ErrInvalid, n, MaxSourceTitleRunes)
		}
	}
	if rawURL, ok := source["url"]; ok {
		str, isStr := rawURL.(string)
		if !isStr {
			return nil, fmt.Errorf("%w：source.url 必须是字符串", ErrInvalid)
		}
		if n := utf8.RuneCountInString(str); n > MaxSourceURLRunes {
			return nil, fmt.Errorf("%w：source.url 长度 %d 超过 %d", ErrInvalid, n, MaxSourceURLRunes)
		}
		if str != "" {
			parsed, err := url.Parse(str)
			if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" {
				return nil, fmt.Errorf("%w：source.url 必须是 http(s) URL", ErrInvalid)
			}
		}
	}
	encoded, err := json.Marshal(source)
	if err != nil {
		return nil, fmt.Errorf("%w：source 不是合法 JSON 对象：%v", ErrInvalid, err)
	}
	return encoded, nil
}

// mergeSource 把新来源合并进既有 source_json（≤8 条），返回合并后的 JSON 与是否发生变化。
//
// 结构约定：`source_json` 顶层就是**第一条**来源（保持 `/v1/retrieve` 响应里 `source` 是对象的形状）；
// 后续来源追加进 `sources` 数组（最多 8 条，重复不加）。正文始终保留最早那条（SPEC §6.5）。
func mergeSource(existingJSON []byte, incoming map[string]any) ([]byte, bool, error) {
	var existing map[string]any
	if len(existingJSON) > 0 {
		if err := json.Unmarshal(existingJSON, &existing); err != nil {
			return nil, false, fmt.Errorf("%w：既有 source_json 不是 JSON 对象：%v", ErrInconsistent, err)
		}
	}
	if existing == nil {
		existing = map[string]any{}
	}
	if len(incoming) == 0 {
		return existingJSON, false, nil
	}

	var mergedList []any
	if raw, ok := existing["sources"]; ok {
		if list, ok := raw.([]any); ok {
			mergedList = list
		}
	}

	if len(mergedList) >= MaxMergedSources {
		return existingJSON, false, nil // 已经够多，不再追加（不是错误）
	}

	// 重复来源不加（同 kind+ref+url+title 视为同一条）
	incomingJSON, err := json.Marshal(incoming)
	if err != nil {
		return nil, false, fmt.Errorf("%w：新来源不是合法 JSON：%v", ErrInvalid, err)
	}
	if len(existing) > 0 && sameSourceObject(existing, incomingJSON) {
		return existingJSON, false, nil
	}
	for _, item := range mergedList {
		if itemJSON, err := json.Marshal(item); err == nil && string(itemJSON) == string(incomingJSON) {
			return existingJSON, false, nil
		}
	}

	mergedList = append(mergedList, incoming)
	existing["sources"] = mergedList
	encoded, err := json.Marshal(existing)
	if err != nil {
		return nil, false, fmt.Errorf("%w：合并 source_json 失败：%v", ErrInconsistent, err)
	}
	return encoded, true, nil
}

// sameSourceObject 判断 incoming 是否与既有顶层来源完全相同（忽略 sources 键）。
func sameSourceObject(existing map[string]any, incomingJSON []byte) bool {
	clone := make(map[string]any, len(existing)+1)
	for k, v := range existing {
		if k == "sources" {
			continue
		}
		clone[k] = v
	}
	cloneJSON, err := json.Marshal(clone)
	if err != nil {
		return false
	}
	return string(cloneJSON) == string(incomingJSON)
}

// ---------- 事务内小工具 ----------

// insertTokens 批量写倒排（一条 SQL，不在应用层循环 Exec）。
func insertTokens(ctx context.Context, tx pgx.Tx, teachingID string, tokens []string) error {
	if len(tokens) == 0 {
		return nil
	}
	if _, err := tx.Exec(ctx, `
		INSERT INTO teaching_token(token, teaching_id)
		SELECT unnest($1::text[]), $2::text
		ON CONFLICT DO NOTHING`, tokens, teachingID); err != nil {
		return fmt.Errorf("写倒排失败：%w", err)
	}
	return nil
}

// bumpRev 只允许在语料写事务（create / revoke / purge）里调用（KS-SPEC.md §7）。
func bumpRev(ctx context.Context, tx pgx.Tx) error {
	tag, err := tx.Exec(ctx, `UPDATE ks_meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'rev'`)
	if err != nil {
		return fmt.Errorf("bump rev 失败：%w", err)
	}
	if tag.RowsAffected() != 1 {
		return fmt.Errorf("%w：ks_meta.rev 不存在，无法 bump 语料版本", ErrInconsistent)
	}
	return nil
}

// AuditEntry 是 teaching_audit 的一行（SPEC §3）。
type AuditEntry struct {
	AtMs        int64
	Origin      string
	ActorOpenID string
	ActorName   string
	Action      string // create|dedupe|revoke|purge
	TargetID    string
	Detail      map[string]any
}

// WriteAudit 写审计（导出给维护作业复用；v1 只有本包与 purge 会写）。
func WriteAudit(ctx context.Context, tx pgx.Tx, e AuditEntry) error { return writeAudit(ctx, tx, e) }

func writeAudit(ctx context.Context, tx pgx.Tx, e AuditEntry) error {
	detail := e.Detail
	if detail == nil {
		detail = map[string]any{}
	}
	encoded, err := json.Marshal(detail)
	if err != nil {
		return fmt.Errorf("audit detail 序列化失败：%w", err)
	}
	if _, err := tx.Exec(ctx, `
		INSERT INTO teaching_audit(at_ms, origin, actor_open_id, actor_name, action, target_id, detail_json)
		VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb)`,
		e.AtMs, e.Origin, e.ActorOpenID, e.ActorName, e.Action, e.TargetID, encoded); err != nil {
		return fmt.Errorf("写审计失败：%w", err)
	}
	return nil
}

// resolveCursor 解析列举游标：""（首页）| "ms" | "ms:id" | 纯 id。
func (s *Store) resolveCursor(ctx context.Context, after string) (int64, string, error) {
	after = strings.TrimSpace(after)
	if after == "" {
		return 0, "", nil
	}
	if ms, id, found := strings.Cut(after, ":"); found {
		var afterMs int64
		if _, err := fmt.Sscan(ms, &afterMs); err != nil {
			return 0, "", fmt.Errorf("%w：after 游标 %q 非法（期望 ms 或 ms:id）", ErrInvalid, after)
		}
		return afterMs, id, nil
	}
	var afterMs int64
	if _, err := fmt.Sscan(after, &afterMs); err == nil && afterMs > 0 {
		return afterMs, "", nil
	}
	// 当作 id：先解析出它的 created_at_ms
	if err := s.pool.QueryRow(ctx, `SELECT created_at_ms FROM teaching WHERE id = $1`, after).Scan(&afterMs); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return 0, "", fmt.Errorf("%w：after 游标 %q 既不是毫秒也不是已知 id", ErrInvalid, after)
		}
		return 0, "", fmt.Errorf("解析 after 游标失败：%w", err)
	}
	return afterMs, after, nil
}

// newTeachingID 生成 `k-` + 32 位小写 hex（SPEC §3：'k-'+uuid4hex）。
func newTeachingID() string {
	var buf [16]byte
	if _, err := rand.Read(buf[:]); err != nil {
		// 随机源失效：退化成时间戳（仍然唯一到毫秒 + 纳秒），不能返回空 id
		return fmt.Sprintf("k-%032x", time.Now().UnixNano())
	}
	return "k-" + hex.EncodeToString(buf[:])
}

func contains(values []string, v string) bool {
	for _, item := range values {
		if item == v {
			return true
		}
	}
	return false
}
