// Package search 是 KS 的检索与打分（KS-SPEC.md §6.3、KS-CORE-DESIGN.md §3）。
//
// 确定性是这个包的硬指标：同一 DB 状态 + 同一请求 ⇒ 输出顺序与数值**逐位相同**。
// 因此这里禁止：
//   - map 迭代累加浮点（只允许按 `keep` 切片的固定顺序累加）；
//   - 没有 ORDER BY 的 LIMIT；
//   - 用墙钟做决策（墙钟只做 `budget_exhausted` 保险丝，预算充足时不影响结果）。
package search

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"sort"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/textnorm"
)

// 契约常量（KS-SPEC.md §5.2/§6.3）。
const (
	MaxQueries = 12 // 一次 claim 最多 12 条 query 走远端

	DefaultNoteLimit     = 8
	DefaultNotesMaxChars = 3400 // = 4000 − charter 600
	DefaultServerBudget  = 300 * time.Millisecond
	MaxServerBudget      = 400 * time.Millisecond

	CandidateLimit = 5000 // 候选保险丝（排序键固定 ⇒ 确定性）

	CharterDefaultLimit         = 5
	CharterDefaultMaxChars      = 600
	CharterDefaultMinConfidence = 0.7
)

// 默认 kind 集合（请求可覆盖）。
var (
	DefaultNoteKinds    = []string{"fact", "pointer", "lesson"}
	DefaultCharterKinds = []string{"principle", "style"}
)

// Query 是一条检索请求（一个 event 一条 query）。
type Query struct {
	EventRef      string
	Text          string
	ChatType      string // p2p（默认）| group
	NoteKinds     []string
	NoteLimit     int
	NotesMaxChars int
	Charter       CharterSpec
	LocalHashes   []string // 32 hex；命中的条目**不返回**（客户端已有）
	Visible       Visibility
}

// CharterSpec 是 charter（准则）组的配额参数。
type CharterSpec struct {
	Kinds         []string
	MinConfidence float64
	Limit         int
	MaxChars      int
}

func (c CharterSpec) withDefaults() CharterSpec {
	if len(c.Kinds) == 0 {
		c.Kinds = DefaultCharterKinds
	}
	if c.MinConfidence <= 0 {
		c.MinConfidence = CharterDefaultMinConfidence
	}
	if c.Limit <= 0 || c.Limit > CharterDefaultLimit {
		c.Limit = CharterDefaultLimit
	}
	if c.MaxChars <= 0 || c.MaxChars > CharterDefaultMaxChars {
		c.MaxChars = CharterDefaultMaxChars
	}
	return c
}

// Visibility 是条目级可见性判定（KS-SPEC.md §4.4：读判定只有 internal/policy 一处）。
// nil 表示"全部可见"——v1 策略即恒真；v2 由调用方传 policy.Visible 包装。
type Visibility func(Subject) bool

// Subject 是可见性判定需要的最小信息：**故意不带 Text/Source**，
// 免得为每个候选构造完整 Item 并解析 source_json（候选可达数千，那是纯浪费）。
type Subject struct {
	OwnerOpenID string
	Scope       string
	Kind        string
	Expose      string
	AtMs        int64
	Confidence  float64
}

// Item 是响应里的一条教材（KS-SPEC.md §5.2）。
type Item struct {
	ID          string         `json:"id"`
	OwnerOpenID string         `json:"-"` // 只给授权判定用，不进响应（SPEC §5.2 的 item 没有 owner）
	Scope       string         `json:"scope"`
	Kind        string         `json:"kind"`
	Expose      string         `json:"expose"`
	Name        string         `json:"name"`
	Text        string         `json:"text"`
	Confidence  float64        `json:"confidence"`
	AtMs        int64          `json:"at_ms"`
	Score       float64        `json:"score"`
	Source      map[string]any `json:"source,omitempty"`
	TextHash    string         `json:"text_hash"`
}

// Result 是一条 query 的检索结果。`reason=too_short` 表示查询词太短（不兜底旧条目）。
type Result struct {
	Charter []Item `json:"charter"`
	Notes   []Item `json:"notes"`
	Reason  string `json:"reason,omitempty"`
}

func emptyResult() Result {
	return Result{Charter: []Item{}, Notes: []Item{}}
}

// Candidate 是候选条目（打分需要的字段）。
//
// 刻意**不带正文与来源**：候选可达数千条、每条 ≤500 字，把全文拉回 Go 只为算一个
// 长度惩罚是纯浪费（2026-11-27 线上 225 候选时这条路径就是主要开销之一）。
// 正文/来源只在最后选中 ≤13 条时用 fetchDetails 取一次。
type Candidate struct {
	ID          string
	OwnerOpenID string
	Scope       string
	Kind        string
	Expose      string
	TextHash    string
	Confidence  float64
	AtMs        int64
	TextLen     int // char_length(text)：rune 数，与 utf8.RuneCountInString 等价
}

// subject 是可见性判定的输入（不复制正文/来源，避免每候选一次 JSON 解析）。
func (c Candidate) subject() Subject {
	return Subject{
		OwnerOpenID: c.OwnerOpenID,
		Scope:       c.Scope,
		Kind:        c.Kind,
		Expose:      c.Expose,
		AtMs:        c.AtMs,
		Confidence:  c.Confidence,
	}
}

// detail 是最终要回给客户端的条目内容（只对选中的 ≤13 条取一次）。
type detail struct {
	Name   string
	Text   string
	Source map[string]any
}

// Scored 是打完分、排好序的候选。
type Scored struct {
	Candidate
	Hits       int     // 命中的倒排词数（SQL 的 count(*)）
	MatchedIDF float64 // Σ 命中词 idf（调试与测试用）
	Score      float64
}

// Searcher 是检索入口。
type Searcher struct {
	pool *pgxpool.Pool
	now  func() int64
}

// New 构造 Searcher。pool 为 nil 时所有方法返回明确错误（不 panic）。
func New(pool *pgxpool.Pool) *Searcher {
	return &Searcher{pool: pool, now: func() int64 { return time.Now().UnixMilli() }}
}

// WithNow 注入时钟（测试用：recency 必须可控，否则结果不可复现）。
func (s *Searcher) WithNow(now func() int64) *Searcher {
	clone := *s
	clone.now = now
	return &clone
}

// Retrieve 处理一条 query。错误与空结果是两回事：
// 文本太短 / 高频词全被剪掉 → 空结果（Reason 可能非空）；DB 出错 → error。
func (s *Searcher) Retrieve(ctx context.Context, q Query) (Result, error) {
	if s.pool == nil {
		return Result{}, errors.New("连接池未初始化")
	}

	toks := textnorm.IndexTokens(textnorm.Normalize(q.Text))
	if tokenTooShort(toks) {
		res := emptyResult()
		res.Reason = "too_short"
		return res, nil
	}

	// N 与 df 一条 SQL 取回（CTE 里算 count）：省一次往返，且在"没有任何词命中"时也能直接收工
	df, n, err := s.dfAndTotal(ctx, toks)
	if err != nil {
		return Result{}, err
	}
	if n == 0 || len(df) == 0 {
		return emptyResult(), nil
	}

	keep := KeepTokens(toks, df, n)
	if len(keep) == 0 {
		// 所有词都是高频词：剪枝后没有候选，返回空结果（不兜底旧条目）
		return emptyResult(), nil
	}

	// 候选一次取回（含 hits 序与 char_length，不拉正文）
	cands, hitsByID, err := s.candidates(ctx, keep)
	if err != nil {
		return Result{}, err
	}
	if len(cands) == 0 {
		return emptyResult(), nil
	}

	// 过滤（SPEC §6.3 第 6 步）：可见性 / local_hashes / group 排除 expose=say。
	// kind 过滤分成"能进 notes"与"能进 charter"两类，否则 charter 的 principle/style
	// 会被 note_kinds 误杀（两者是不同的配额池）。
	charter := q.Charter.withDefaults()
	noteKinds := q.NoteKinds
	if len(noteKinds) == 0 {
		noteKinds = DefaultNoteKinds
	}
	noteKindSet := toSet(noteKinds)
	charterKindSet := toSet(charter.Kinds)
	local := toSet(q.LocalHashes)
	groupChat := q.ChatType == "group"

	// local_hashes 是 32 hex 前缀（客户端按 body 预算截断，SPEC §5.2），
	// 所以比较时要把服务端的 64 hex text_hash 截成同一个前缀，否则永远匹配不上。
	filtered := make([]Candidate, 0, len(cands))
	for _, c := range cands {
		if _, drop := local[localHashOf(c.TextHash)]; drop {
			continue
		}
		if groupChat && c.Expose == "say" {
			continue
		}
		_, inNotes := noteKindSet[c.Kind]
		_, inCharter := charterKindSet[c.Kind]
		if !inNotes && !inCharter {
			continue
		}
		if q.Visible != nil && !q.Visible(c.subject()) {
			continue
		}
		filtered = append(filtered, c)
	}
	if len(filtered) == 0 {
		return emptyResult(), nil
	}

	// 命中 token 一次批量取回：排名阶段不再对每个候选重新分词
	// （线上 2026-11-27 的 P0 回归就是 225 候选 × 逐条 normalize/tokenize 烧掉 ~50ms；
	// 这里把"逐候选 CPU"换成"一次 ANY 查询"，候选数再多也只多行、不多往返）。
	filteredIDs := make([]string, 0, len(filtered))
	for _, c := range filtered {
		filteredIDs = append(filteredIDs, c.ID)
	}
	matched, err := s.matchedTokens(ctx, filteredIDs, keep)
	if err != nil {
		return Result{}, err
	}
	ranked := Rank(filtered, keep, df, n, s.now(), hitsByID, matched)

	chosenCharter := selectCharter(ranked, charter)
	charterIDs := make(map[string]struct{}, len(chosenCharter))
	for _, sc := range chosenCharter {
		charterIDs[sc.ID] = struct{}{}
	}
	chosenNotes := selectNotes(ranked, noteLimit(q.NoteLimit), notesMaxChars(q.NotesMaxChars), noteKindSet, charterIDs)

	// 只对选中的 ≤13 条取正文/来源（一次批量）
	selectedIDs := make([]string, 0, len(chosenCharter)+len(chosenNotes))
	for _, sc := range chosenCharter {
		selectedIDs = append(selectedIDs, sc.ID)
	}
	for _, sc := range chosenNotes {
		selectedIDs = append(selectedIDs, sc.ID)
	}
	details, err := s.fetchDetails(ctx, selectedIDs)
	if err != nil {
		return Result{}, err
	}

	res := emptyResult()
	for _, sc := range chosenCharter {
		d, ok := details[sc.ID]
		if !ok {
			continue // 两次查询之间被撤回：不返回（宁可少一条，也不返回已撤条目）
		}
		res.Charter = append(res.Charter, itemOfScored(sc, d))
	}
	for _, sc := range chosenNotes {
		d, ok := details[sc.ID]
		if !ok {
			continue
		}
		res.Notes = append(res.Notes, itemOfScored(sc, d))
	}
	return res, nil
}

// BatchRequest 是一次 claim 的检索请求（对应 POST /v1/retrieve）。
type BatchRequest struct {
	Queries     []Query
	Budget      time.Duration // 服务端预算（默认 300ms，上限 400ms）
	LocalHashes []string      // 请求级（≤500）：对所有 query 生效
	Visible     Visibility
}

// BatchResponse 是批量检索结果：按 event_ref 索引 + 预算耗尽的事件列表。
type BatchResponse struct {
	Results         map[string]Result
	BudgetExhausted []string
}

// RetrieveBatch 按请求顺序处理 queries，每条 query 的墙钟上限 = min(剩余预算, 100ms)。
//
// `budget_exhausted` 是**保险丝，不是确定性契约**：只承诺"预算充足时同输入同输出"
// （测试用 Budget ≥ 3s）。超时/未处理的 query 进 BudgetExhausted，并给空结果。
func (s *Searcher) RetrieveBatch(ctx context.Context, req BatchRequest) (BatchResponse, error) {
	budget := req.Budget
	if budget <= 0 {
		budget = DefaultServerBudget
	}
	if budget > MaxServerBudget {
		budget = MaxServerBudget
	}
	if len(req.Queries) > MaxQueries {
		return BatchResponse{}, fmt.Errorf("queries 超过 %d 条：%d", MaxQueries, len(req.Queries))
	}

	out := BatchResponse{
		Results:         make(map[string]Result, len(req.Queries)),
		BudgetExhausted: []string{},
	}
	deadline := time.Now().Add(budget)

	for _, q := range req.Queries {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			out.Results[q.EventRef] = emptyResult()
			out.BudgetExhausted = append(out.BudgetExhausted, q.EventRef)
			continue
		}
		if len(req.LocalHashes) > 0 && len(q.LocalHashes) == 0 {
			q.LocalHashes = req.LocalHashes
		}
		if q.Visible == nil {
			q.Visible = req.Visible
		}

		perQuery := remaining
		if perQuery > 100*time.Millisecond {
			perQuery = 100 * time.Millisecond
		}
		qctx, cancel := context.WithTimeout(ctx, perQuery)
		res, err := s.Retrieve(qctx, q)
		cancel()

		switch {
		case err == nil:
			out.Results[q.EventRef] = res
		case errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled):
			// 单条超时：空结果 + 进 budget_exhausted，不整单失败
			out.Results[q.EventRef] = emptyResult()
			out.BudgetExhausted = append(out.BudgetExhausted, q.EventRef)
		default:
			return BatchResponse{}, fmt.Errorf("检索 %s 失败：%w", q.EventRef, err)
		}
	}
	return out, nil
}

// dfAndTotal 一次 SQL 取回 §6.3 的 N 与 df（N 与 df 每请求现算，不缓存）。
// 合并的理由：两者都是"每请求必算"的全库小聚合，分成两条只是多一次往返
// （线上跨进程 unix socket 一次 ~0.3–0.5ms，12 条批就是 ~5ms 白花）。
func (s *Searcher) dfAndTotal(ctx context.Context, toks []string) (map[string]int, int, error) {
	df := make(map[string]int, len(toks))
	if len(toks) == 0 {
		var n int
		if err := s.pool.QueryRow(ctx, `SELECT count(*) FROM teaching WHERE status = 'active'`).Scan(&n); err != nil {
			return nil, 0, fmt.Errorf("统计 active 条目失败：%w", err)
		}
		return df, n, nil
	}

	rows, err := s.pool.Query(ctx, `
		WITH n AS (SELECT count(*) AS total FROM teaching WHERE status = 'active')
		SELECT t.token, count(*), (SELECT total FROM n)
		  FROM teaching_token t
		  JOIN teaching g ON g.id = t.teaching_id AND g.status = 'active'
		 WHERE t.token = ANY($1)
		 GROUP BY t.token`, toks)
	if err != nil {
		return nil, 0, fmt.Errorf("查询 df 失败：%w", err)
	}
	defer rows.Close()

	total := 0
	for rows.Next() {
		var token string
		var cnt int
		if err := rows.Scan(&token, &cnt, &total); err != nil {
			return nil, 0, fmt.Errorf("读 df 失败：%w", err)
		}
		df[token] = cnt
	}
	if err := rows.Err(); err != nil {
		return nil, 0, fmt.Errorf("读 df 失败：%w", err)
	}
	return df, total, nil
}

// matchedTokens 一次批量取回"候选 × 保留词"的命中关系。
//
// 返回 map[teaching_id][]bool，bool 切片与 keep 的下标一一对应——排名时按 keep 的
// **固定顺序**遍历，浮点累加顺序不变，确定性契约不破。
// 关键点：只取相交部分（token = ANY(keep)），不把候选的全部倒排拉回来。
func (s *Searcher) matchedTokens(ctx context.Context, ids, keep []string) (map[string][]bool, error) {
	out := make(map[string][]bool, len(ids))
	if len(ids) == 0 || len(keep) == 0 {
		return out, nil
	}

	keepIndex := make(map[string]int, len(keep))
	for i, tok := range keep {
		keepIndex[tok] = i
	}

	rows, err := s.pool.Query(ctx, `
		SELECT teaching_id, token
		  FROM teaching_token
		 WHERE teaching_id = ANY($1) AND token = ANY($2)`, ids, keep)
	if err != nil {
		return nil, fmt.Errorf("查询命中 token 失败：%w", err)
	}
	defer rows.Close()

	for rows.Next() {
		var id, token string
		if err := rows.Scan(&id, &token); err != nil {
			return nil, fmt.Errorf("读命中 token 失败：%w", err)
		}
		idx, ok := keepIndex[token]
		if !ok {
			continue
		}
		flags := out[id]
		if flags == nil {
			flags = make([]bool, len(keep))
		}
		flags[idx] = true
		out[id] = flags
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("读命中 token 失败：%w", err)
	}
	return out, nil
}

// DF 一条 SQL 取全部 token 的文档频次（不是每个 token 查一次）。
// JOIN active 让已撤回条目的孤儿倒排行不参与 df（否则 idf 会被幽灵词拉偏）。
func (s *Searcher) DF(ctx context.Context, toks []string) (map[string]int, error) {
	df, _, err := s.dfAndTotal(ctx, toks)
	return df, err
}

// KeepTokens 是确定性剪枝：丢掉 0 频（没出现）与**高频**（df > 0.5N）的词。
// 返回顺序 = 输入 toks 的顺序（后续浮点累加必须按这个固定顺序）。
func KeepTokens(toks []string, df map[string]int, n int) []string {
	keep := make([]string, 0, len(toks))
	half := 0.5 * float64(n)
	for _, tok := range toks {
		d := df[tok]
		if d > 0 && float64(d) <= half {
			keep = append(keep, tok)
		}
	}
	return keep
}

// candidates 用一条 SQL 取回候选（hits 序 + 确定性 LIMIT 保险丝），并带上打分要用的字段。
//
// 合并"取 hits 序"与"取详情"的理由：两者都按同一批 teaching_id，分成两条只是多一次
// 往返和一次参数传输；而真正的开销在 ROW 数上——所以这里**不取正文**，只取 char_length。
func (s *Searcher) candidates(ctx context.Context, keep []string) ([]Candidate, map[string]int, error) {
	hitsByID := make(map[string]int, 64)
	if len(keep) == 0 {
		return nil, hitsByID, nil
	}

	rows, err := s.pool.Query(ctx, `
		WITH cand AS (
		  SELECT t.teaching_id, count(*) AS hits
		    FROM teaching_token t
		    JOIN teaching g ON g.id = t.teaching_id AND g.status = 'active'
		   WHERE t.token = ANY($1)
		   GROUP BY t.teaching_id
		   ORDER BY count(*) DESC, t.teaching_id ASC
		   LIMIT $2
		)
		SELECT c.teaching_id, c.hits, g.owner_open_id, g.scope, g.kind, g.expose,
		       g.text_hash, g.confidence, g.created_at_ms, char_length(g.text)
		  FROM cand c
		  JOIN teaching g ON g.id = c.teaching_id AND g.status = 'active'
		 ORDER BY c.hits DESC, c.teaching_id ASC`, keep, CandidateLimit)
	if err != nil {
		return nil, nil, fmt.Errorf("查询候选失败：%w", err)
	}
	defer rows.Close()

	out := make([]Candidate, 0, 64)
	for rows.Next() {
		var c Candidate
		var hits int
		if err := rows.Scan(&c.ID, &hits, &c.OwnerOpenID, &c.Scope, &c.Kind, &c.Expose,
			&c.TextHash, &c.Confidence, &c.AtMs, &c.TextLen); err != nil {
			return nil, nil, fmt.Errorf("读候选失败：%w", err)
		}
		hitsByID[c.ID] = hits
		out = append(out, c)
	}
	if err := rows.Err(); err != nil {
		return nil, nil, fmt.Errorf("读候选失败：%w", err)
	}
	return out, hitsByID, nil
}

// fetchDetails 只对最终选中的 ≤13 条取正文/来源（一次 ANY 查询）。
func (s *Searcher) fetchDetails(ctx context.Context, ids []string) (map[string]detail, error) {
	out := make(map[string]detail, len(ids))
	if len(ids) == 0 {
		return out, nil
	}
	rows, err := s.pool.Query(ctx, `
		SELECT id, name, text, source_json
		  FROM teaching
		 WHERE id = ANY($1) AND status = 'active'`, ids)
	if err != nil {
		return nil, fmt.Errorf("读取条目详情失败：%w", err)
	}
	defer rows.Close()

	for rows.Next() {
		var id, name, text string
		var source []byte
		if err := rows.Scan(&id, &name, &text, &source); err != nil {
			return nil, fmt.Errorf("读条目详情失败：%w", err)
		}
		d := detail{Name: name, Text: text}
		if len(source) > 0 {
			var obj map[string]any
			if err := json.Unmarshal(source, &obj); err == nil && len(obj) > 0 {
				d.Source = obj
			}
		}
		out[id] = d
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("读条目详情失败：%w", err)
	}
	return out, nil
}

// Rank 按 SPEC §6.3 打分并做确定性排序：score DESC, at_ms DESC, id ASC。
//
// `matched` 是"候选 → 命中哪些保留词"的批量结果（见 Searcher.matchedTokens）；
// 浮点累加**只按 `keep` 的固定顺序**进行（禁 map 迭代），保证逐位可复现。
// 注意：这里**不再**对每个候选重新分词——那是 2026-11-27 P0 回归的根因
// （225 候选 × 每条近 500 字 normalize/tokenize ≈ 50ms 量级）。
func Rank(cands []Candidate, keep []string, df map[string]int, n int, nowMs int64, hits map[string]int,
	matched map[string][]bool) []Scored {
	scored := make([]Scored, 0, len(cands))
	if len(keep) == 0 || n <= 0 {
		return scored
	}

	// Σ 保留词 idf（分母）
	var totalIDF float64
	idf := make([]float64, len(keep))
	for i, tok := range keep {
		d := df[tok]
		if d <= 0 {
			return scored
		}
		idf[i] = math.Log(1 + float64(n)/float64(d))
		totalIDF += idf[i]
	}
	if totalIDF <= 0 {
		return scored
	}

	for _, c := range cands {
		flags := matched[c.ID]
		var matchedIDF float64
		for i := range keep { // 固定顺序累加（浮点确定性）
			if flags != nil && flags[i] {
				matchedIDF += idf[i]
			}
		}
		coverw := matchedIDF / totalIDF

		conf := 0.5 + 0.5*c.Confidence
		rec := recency(c.Kind, c.AtMs, nowMs)
		lenPen := lengthPenaltyRunes(c.TextLen)
		score := coverw * conf * rec * lenPen

		scored = append(scored, Scored{
			Candidate:  c,
			Hits:       hits[c.ID],
			MatchedIDF: matchedIDF,
			Score:      score,
		})
	}

	sort.Slice(scored, func(i, j int) bool {
		if scored[i].Score != scored[j].Score {
			return scored[i].Score > scored[j].Score
		}
		if scored[i].AtMs != scored[j].AtMs {
			return scored[i].AtMs > scored[j].AtMs
		}
		return scored[i].ID < scored[j].ID
	})
	return scored
}

// recency 是 rec(kind)：准则不因旧而失效；指针烂得最快（SPEC §6.3 第 7 步）。
func recency(kind string, atMs, nowMs int64) float64 {
	ageDays := float64(nowMs-atMs) / 86400000.0
	if ageDays < 0 {
		ageDays = 0
	}
	switch kind {
	case "principle", "style":
		return 1.0
	case "pointer":
		return math.Pow(0.5, ageDays/30)
	default: // fact / lesson / feedback
		return math.Pow(0.5, ageDays/180)
	}
}

// lengthPenaltyRunes 惩罚超长文本：120 字以内不罚（SPEC §6.3 第 7 步）。
// 入参是 `char_length(text)`（DB 侧算好），避免为了一个长度把正文拉回 Go。
func lengthPenaltyRunes(n int) float64 {
	if n <= 120 {
		return 1.0
	}
	return 1 / (1 + float64(n-120)/280)
}

// selectCharter 先选 charter 组：company + kind ∈ charter.Kinds + confidence ≥ min，≤limit 条、总长 ≤maxChars（硬裁）。
func selectCharter(ranked []Scored, spec CharterSpec) []Scored {
	out := make([]Scored, 0, spec.Limit)
	chars := 0
	kindSet := toSet(spec.Kinds)
	for _, sc := range ranked {
		if len(out) >= spec.Limit {
			break
		}
		if sc.Scope != "company" { // charter 只从 company 组选（SPEC §5.2/§6.3）
			continue
		}
		if _, ok := kindSet[sc.Kind]; !ok {
			continue
		}
		if sc.Confidence < spec.MinConfidence {
			continue
		}
		if chars+sc.TextLen > spec.MaxChars {
			continue // 硬裁：装不下就跳过（不截断正文）
		}
		chars += sc.TextLen
		out = append(out, sc)
	}
	return out
}

// selectNotes 在 charter 之外按分数贪心装填 notes：kind ∈ note_kinds、≤noteLimit 条、总字数 ≤maxChars。
func selectNotes(ranked []Scored, limit, maxChars int, noteKindSet map[string]struct{}, charterIDs map[string]struct{}) []Scored {
	out := make([]Scored, 0, limit)
	chars := 0
	for _, sc := range ranked {
		if len(out) >= limit {
			break
		}
		if _, inCharter := charterIDs[sc.ID]; inCharter {
			continue // charter 与 notes 互斥（防同一字被两边各算一次）
		}
		if _, ok := noteKindSet[sc.Kind]; !ok {
			continue
		}
		if chars+sc.TextLen > maxChars {
			continue // 贪心装填：装不下跳过，试下一条
		}
		chars += sc.TextLen
		out = append(out, sc)
	}
	return out
}

func noteLimit(v int) int {
	if v <= 0 || v > DefaultNoteLimit {
		return DefaultNoteLimit
	}
	return v
}

func notesMaxChars(v int) int {
	if v <= 0 || v > DefaultNotesMaxChars {
		return DefaultNotesMaxChars
	}
	return v
}

// tokenTooShort 判定查询词"太短"：没有任何可检索的词（纯符号），或只剩单字符词
// （1 个汉字、1 个 ASCII 字符）。索引不倒排展开单字（SPEC §6.2），
// 这种查询按 §5.2-8 返回 too_short，不兜底旧条目。
func tokenTooShort(toks []string) bool {
	if len(toks) == 0 {
		return true
	}
	for _, tok := range toks {
		if utf8.RuneCountInString(tok) > 1 {
			return false
		}
	}
	return true
}

// itemOfScored 把打分结果 + 取回的详情拼成响应条目。
func itemOfScored(sc Scored, d detail) Item {
	return Item{
		ID:          sc.ID,
		OwnerOpenID: sc.OwnerOpenID,
		Scope:       sc.Scope,
		Kind:        sc.Kind,
		Expose:      sc.Expose,
		Name:        d.Name,
		Text:        d.Text,
		Confidence:  sc.Confidence,
		AtMs:        sc.AtMs,
		Score:       sc.Score,
		Source:      d.Source,
		TextHash:    sc.TextHash,
	}
}

// localHashOf 把 64 hex 的 text_hash 截成 local_hashes 用的 32 hex 前缀。
func localHashOf(textHash string) string {
	if len(textHash) <= localHashLen {
		return textHash
	}
	return textHash[:localHashLen]
}

const localHashLen = 32

func toSet(values []string) map[string]struct{} {
	out := make(map[string]struct{}, len(values))
	for _, v := range values {
		out[v] = struct{}{}
	}
	return out
}
