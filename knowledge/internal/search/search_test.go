package search

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/textnorm"
)

const dbSkipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的检索测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

// fixedNow 让 recency 完全可控（否则同一份数据两次运行分数可能不同）。
var fixedNow = time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC).UnixMilli()

// testPool 建独立 schema + 迁移；没 TEST_DSN 就 skip。
func testPool(t *testing.T) *pgxpool.Pool {
	t.Helper()
	dsn := os.Getenv("TEST_DSN")
	if dsn == "" {
		t.Skip(dbSkipReason)
	}
	ctx := context.Background()

	admin, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Skipf("TEST_DSN 指向的 PG 不可用（%v）：跳过", err)
	}
	schemaName := fmt.Sprintf("ks_search_test_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, `CREATE SCHEMA `+schemaName); err != nil {
		admin.Close()
		t.Fatalf("建测试 schema 失败：%v", err)
	}
	admin.Close()

	pc, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatalf("解析 TEST_DSN 失败：%v", err)
	}
	pc.MaxConns = 3
	pc.ConnConfig.RuntimeParams["search_path"] = schemaName
	pool, err := pgxpool.NewWithConfig(ctx, pc)
	if err != nil {
		t.Fatalf("建测试连接池失败：%v", err)
	}
	t.Cleanup(func() {
		pool.Close()
		cleanup, err := pgxpool.New(context.Background(), dsn)
		if err != nil {
			return
		}
		defer cleanup.Close()
		_, _ = cleanup.Exec(context.Background(), `DROP SCHEMA IF EXISTS `+schemaName+` CASCADE`)
	})
	if err := schema.Migrate(ctx, pool, ""); err != nil {
		t.Fatalf("迁移测试库失败：%v", err)
	}
	return pool
}

// fixture 是一条待插入的教材。
type fixture struct {
	ID         string
	Scope      string
	Kind       string
	Expose     string
	Name       string
	Text       string
	Confidence float64
	AtMs       int64
	SourceJSON string
	Status     string
}

// insert 写 teaching + teaching_token（倒排用 indexTokens(normalize(text))，与生产路径一致）。
func insert(t *testing.T, pool *pgxpool.Pool, f fixture) string {
	t.Helper()
	ctx := context.Background()

	if f.ID == "" {
		f.ID = fmt.Sprintf("k-%d", time.Now().UnixNano())
	}
	if f.Scope == "" {
		f.Scope = "company"
	}
	if f.Kind == "" {
		f.Kind = "fact"
	}
	if f.Expose == "" {
		f.Expose = "know"
	}
	if f.Confidence == 0 {
		f.Confidence = 1.0
	}
	if f.AtMs == 0 {
		f.AtMs = fixedNow
	}
	if f.Status == "" {
		f.Status = "active"
	}
	if f.SourceJSON == "" {
		f.SourceJSON = `{"kind":"feishu_doc","title":"测试来源"}`
	}
	if f.Name == "" {
		f.Name = "条目"
	}
	if _, err := pool.Exec(ctx, `
		INSERT INTO teaching(id, scope, owner_open_id, owner_name, kind, expose, name, text, confidence,
		                     status, text_hash, source_json, created_at_ms, updated_at_ms)
		VALUES ($1,$2,'ou_test0000000000000000000000000001','张三',$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11,$11)`,
		f.ID, f.Scope, f.Kind, f.Expose, f.Name, f.Text, f.Confidence, f.Status,
		textnorm.TextHash(f.Text), f.SourceJSON, f.AtMs); err != nil {
		t.Fatalf("插 teaching 失败：%v", err)
	}

	tokens := textnorm.IndexTokens(textnorm.Normalize(f.Text))
	batch := make([][]any, 0, len(tokens))
	for _, tok := range tokens {
		batch = append(batch, []any{tok, f.ID})
	}
	if len(batch) > 0 {
		if _, err := pool.CopyFrom(ctx, pgx.Identifier{"teaching_token"},
			[]string{"token", "teaching_id"}, &sliceSource{rows: batch}); err != nil {
			t.Fatalf("插倒排失败：%v", err)
		}
	}
	return f.ID
}

// sliceSource 是 CopyFrom 的最小数据源（避免为测试引入额外依赖）。
type sliceSource struct{ rows [][]any }

func (s *sliceSource) Next() bool { return len(s.rows) > 0 }
func (s *sliceSource) Values() ([]any, error) {
	row := s.rows[0]
	s.rows = s.rows[1:]
	return row, nil
}
func (s *sliceSource) Err() error { return nil }

// addFillers 插入 n 条"与查询词无关"的填充条目。
// 为什么需要：SPEC §6.3 的剪枝会把 df > 0.5N 的词全部丢掉，只有 1~2 条条目时
// 任何词都是"高频词"，检索必然空——这是规格的字面语义（见 TestSingleEntryLibraryPrunesEverything）。
var fillerSeq int

func addFillers(t *testing.T, pool *pgxpool.Pool, n int) {
	t.Helper()
	fillerSeq++
	for i := 0; i < n; i++ {
		insert(t, pool, fixture{
			ID:   fmt.Sprintf("k-fill-%d-%d", fillerSeq, i),
			Kind: "fact", Name: fmt.Sprintf("填充%d", i),
			Text: fmt.Sprintf("填充材料第%d批第%d号 甲乙丙丁戊己。", fillerSeq, i),
		})
	}
}

func TestRetrieveTooShort(t *testing.T) {
	pool := testPool(t)
	s := New(pool).WithNow(func() int64 { return fixedNow })
	ctx := context.Background()

	for _, text := range []string{"", "   ", "钱", "！？。，", "a"} { // 单字符（汉字/ASCII）与纯符号都算太短
		res, err := s.Retrieve(ctx, Query{Text: text})
		if err != nil {
			t.Fatalf("Retrieve(%q) 报错：%v", text, err)
		}
		if res.Reason != "too_short" {
			t.Errorf("Retrieve(%q).Reason = %q，期望 too_short", text, res.Reason)
		}
		if len(res.Charter) != 0 || len(res.Notes) != 0 {
			t.Errorf("too_short 必须返回空结果（不兜底旧条目）：%+v", res)
		}
	}

	// 有可检索词但库里没数据：空结果，但**不是** too_short
	res, err := s.Retrieve(ctx, Query{Text: "季度复盘"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	if res.Reason != "" {
		t.Errorf("有检索词却标了 reason=%q", res.Reason)
	}
	if len(res.Notes) != 0 {
		t.Errorf("空库不应有结果：%+v", res.Notes)
	}
}

func TestRetrieveChineseBigram(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-a", Kind: "fact", Name: "上新流程", Text: "上架素材先走运营确认，再给设计出图。"})
	insert(t, pool, fixture{ID: "k-b", Kind: "fact", Name: "无关条目", Text: "包装尺寸表放在共享盘第二层。"})
	addFillers(t, pool, 2)
	s := New(pool).WithNow(func() int64 { return fixedNow })

	res, err := s.Retrieve(context.Background(), Query{Text: "上新素材流程"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	if len(res.Notes) == 0 {
		t.Fatalf("应命中 k-a，实际空结果：%+v", res)
	}
	if res.Notes[0].ID != "k-a" {
		t.Errorf("首选 = %s，期望 k-a（%+v）", res.Notes[0].ID, res.Notes)
	}
	if res.Notes[0].Score <= 0 || res.Notes[0].Score > 1 {
		t.Errorf("score = %v，期望 ∈(0,1]", res.Notes[0].Score)
	}
	if res.Notes[0].TextHash != textnorm.TextHash("上架素材先走运营确认，再给设计出图。") {
		t.Error("响应里的 text_hash 必须是 textnorm.TextHash(text)（客户端拿它做二次去重）")
	}
	if res.Notes[0].Source["title"] != "测试来源" {
		t.Errorf("source 未透出：%+v", res.Notes[0].Source)
	}
}

// LP-3000 与 LP3000 必须互相命中（SPEC §6.2 的例子，检索层再验一次）。
func TestRetrieveAsciiCompoundCrossHit(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-lp", Kind: "fact", Name: "型号说明", Text: "LP-3000 为主推型号，接口在左侧。"})
	addFillers(t, pool, 2)
	s := New(pool).WithNow(func() int64 { return fixedNow })
	ctx := context.Background()

	res, err := s.Retrieve(ctx, Query{Text: "LP3000"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	if len(res.Notes) == 0 || res.Notes[0].ID != "k-lp" {
		t.Fatalf("用 LP3000 查 LP-3000 条目应命中：%+v", res.Notes)
	}

	insert(t, pool, fixture{ID: "k-lp2", Kind: "fact", Name: "型号说明2", Text: "LP3000 备件清单见附件。"})
	addFillers(t, pool, 2)
	res, err = s.Retrieve(ctx, Query{Text: "LP-3000"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	found := false
	for _, n := range res.Notes {
		if n.ID == "k-lp2" {
			found = true
		}
	}
	if !found {
		t.Fatalf("用 LP-3000 查 LP3000 条目应命中：%+v", res.Notes)
	}
}

// 确定性：同 DB 状态 + 同请求 ⇒ 输出顺序与 float 逐位相同。
func TestRetrieveDeterministic(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-1", Kind: "fact", Name: "甲", Text: "季度复盘 要点一：交付节奏。"})
	insert(t, pool, fixture{ID: "k-2", Kind: "fact", Name: "乙", Text: "季度复盘 要点二：库存周转。"})
	insert(t, pool, fixture{ID: "k-3", Kind: "lesson", Name: "丙", Text: "季度复盘 结论：先对齐口径再动手。"})
	insert(t, pool, fixture{ID: "k-4", Kind: "fact", Name: "丁", Text: "完全无关的内容，只在一边。"})
	addFillers(t, pool, 4)

	s := New(pool).WithNow(func() int64 { return fixedNow })
	ctx := context.Background()
	q := Query{Text: "季度复盘 口径", NoteLimit: 8, NotesMaxChars: 3400}

	first, err := s.Retrieve(ctx, q)
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	second, err := s.Retrieve(ctx, q)
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}

	if len(first.Notes) == 0 {
		t.Fatal("应命中 k-1..k-3（检查剪枝预算与填充条目）")
	}
	firstJSON, _ := json.Marshal(first)
	secondJSON, _ := json.Marshal(second)
	if string(firstJSON) != string(secondJSON) {
		t.Fatalf("两次检索结果不一致：\n%s\n%s", firstJSON, secondJSON)
	}
	for i := range first.Notes {
		got := strconv.FormatFloat(first.Notes[i].Score, 'g', -1, 64)
		want := strconv.FormatFloat(second.Notes[i].Score, 'g', -1, 64)
		if got != want {
			t.Fatalf("第 %d 条 score 逐位不同：%s vs %s", i, got, want)
		}
	}
}

// 8×500 字 notes 必须在 3400 字预算内贪心装填；charter 与 notes 互斥。
func TestCharterNotesBudgetsAndMutualExclusion(t *testing.T) {
	pool := testPool(t)
	longText := func(prefix string, total int) string {
		base := prefix + "季度复盘 "
		return base + strings.Repeat("文", total-utf8.RuneCountInString(base))
	}

	// 8 条 500 字的 notes 候选
	for i := 0; i < 8; i++ {
		insert(t, pool, fixture{
			ID:   fmt.Sprintf("k-note-%d", i),
			Kind: "fact", Name: fmt.Sprintf("要点%d", i),
			Text: longText(fmt.Sprintf("条目%d ", i), 500),
		})
	}
	// 2 条 charter 候选（principle，100 字）
	for i := 0; i < 2; i++ {
		insert(t, pool, fixture{
			ID:   fmt.Sprintf("k-charter-%d", i),
			Kind: "principle", Name: fmt.Sprintf("准则%d", i),
			Text: longText(fmt.Sprintf("准则%d ", i), 100),
		})
	}
	// 4 条不含查询词的 principle（只为抬高 N，不参与候选）
	for i := 0; i < 4; i++ {
		insert(t, pool, fixture{
			ID:   fmt.Sprintf("k-charter-filler-%d", i),
			Kind: "principle", Name: fmt.Sprintf("其它准则%d", i),
			Text: fmt.Sprintf("其它准则第%d条：不相关的内容。", i),
		})
	}
	// 20 条填充：把 N 抬高，保证查询词 df ≤ 0.5N（不被剪枝）
	for i := 0; i < 20; i++ {
		insert(t, pool, fixture{
			ID:   fmt.Sprintf("k-fill-%d", i),
			Kind: "fact", Name: fmt.Sprintf("填充%d", i),
			Text: fmt.Sprintf("样本条目第%d号 甲乙丙丁。", i),
		})
	}

	s := New(pool).WithNow(func() int64 { return fixedNow })
	res, err := s.Retrieve(context.Background(), Query{
		Text:          "季度复盘",
		NoteLimit:     8,
		NotesMaxChars: 3400,
	})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}

	if len(res.Charter) == 0 || len(res.Charter) > 5 {
		t.Fatalf("charter 条数 = %d，期望 1..5", len(res.Charter))
	}
	charterChars := 0
	for _, it := range res.Charter {
		if it.Kind != "principle" && it.Kind != "style" {
			t.Errorf("charter 里出现非准则 kind=%s", it.Kind)
		}
		charterChars += utf8.RuneCountInString(it.Text)
	}
	if charterChars > 600 {
		t.Errorf("charter 总字数 = %d，超过 600", charterChars)
	}

	if len(res.Notes) > 8 {
		t.Errorf("notes 条数 = %d，超过 note_limit 8", len(res.Notes))
	}
	notesChars := 0
	for _, it := range res.Notes {
		notesChars += utf8.RuneCountInString(it.Text)
	}
	if notesChars > 3400 {
		t.Errorf("notes 总字数 = %d，超过 notes_max_chars 3400", notesChars)
	}
	// 8×500 = 4000 > 3400：贪心最多装 6 条（6×500=3000，第 7 条放不下）
	if len(res.Notes) != 6 {
		t.Errorf("notes 条数 = %d，期望 6（8×500 装进 3400 字预算）", len(res.Notes))
	}
	if notesChars != 3000 {
		t.Errorf("notes 总字数 = %d，期望 3000", notesChars)
	}

	// charter ∩ notes = ∅（SPEC §5.2-3）
	inCharter := map[string]bool{}
	for _, it := range res.Charter {
		inCharter[it.ID] = true
	}
	for _, it := range res.Notes {
		if inCharter[it.ID] {
			t.Errorf("id %s 同时出现在 charter 与 notes（必须互斥）", it.ID)
		}
	}
}

// group 聊天不返回 expose='say' 的条目（SPEC §5.2-7，在 KS 侧过滤）。
func TestGroupChatExcludesSay(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-say", Kind: "fact", Expose: "say", Name: "对外口径", Text: "季度复盘 对外说价格以报价单为准。"})
	insert(t, pool, fixture{ID: "k-know", Kind: "fact", Expose: "know", Name: "内部口径", Text: "季度复盘 内部按成本口径。"})
	addFillers(t, pool, 4)
	s := New(pool).WithNow(func() int64 { return fixedNow })
	ctx := context.Background()

	p2p, err := s.Retrieve(ctx, Query{Text: "季度复盘", ChatType: "p2p"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	if len(p2p.Notes) != 2 {
		t.Fatalf("p2p 应返回两条：%+v", p2p.Notes)
	}

	group, err := s.Retrieve(ctx, Query{Text: "季度复盘", ChatType: "group"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	for _, it := range group.Notes {
		if it.Expose == "say" {
			t.Errorf("group 聊天返回了 expose=say：%+v", it)
		}
		if it.ID != "k-know" {
			t.Errorf("group 只应返回 k-know，实际 %s", it.ID)
		}
	}
	if len(group.Notes) != 1 {
		t.Errorf("group notes 条数 = %d，期望 1", len(group.Notes))
	}
}

// local_hashes 命中的条目**不返回**（客户端已有，避免白白占预算）。
func TestLocalHashesFiltered(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-local", Kind: "fact", Name: "本地已有", Text: "季度复盘 已经在本地记忆里。"})
	insert(t, pool, fixture{ID: "k-remote", Kind: "fact", Name: "远端新条目", Text: "季度复盘 新知识。"})
	addFillers(t, pool, 4)
	s := New(pool).WithNow(func() int64 { return fixedNow })

	res, err := s.Retrieve(context.Background(), Query{
		Text:        "季度复盘",
		LocalHashes: []string{textnorm.LocalHash("季度复盘 已经在本地记忆里。")},
	})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	for _, it := range res.Notes {
		if it.ID == "k-local" {
			t.Fatalf("local_hashes 命中的条目不应返回：%+v", res.Notes)
		}
	}
	if len(res.Notes) != 1 || res.Notes[0].ID != "k-remote" {
		t.Fatalf("应只剩 k-remote：%+v", res.Notes)
	}
}

// 可见性走调用方传入的判定（v1 恒真；v2 由 policy 接管）。
func TestVisibilityHook(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-v1", Kind: "fact", Name: "可见", Text: "季度复盘 可见条目。"})
	insert(t, pool, fixture{ID: "k-v2", Kind: "lesson", Name: "不可见", Text: "季度复盘 不可见条目。"})
	addFillers(t, pool, 4)
	s := New(pool).WithNow(func() int64 { return fixedNow })

	// 可见性判定拿到的是轻量 Subject（owner/scope/kind/expose/at/conf），不含正文
	onlyV1 := func(sub Subject) bool { return sub.Kind == "fact" }
	res, err := s.Retrieve(context.Background(), Query{Text: "季度复盘", Visible: onlyV1})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	for _, it := range res.Notes {
		if it.ID != "k-v1" {
			t.Fatalf("可见性过滤无效：%+v", res.Notes)
		}
	}
	if len(res.Notes) != 1 {
		t.Errorf("notes 条数 = %d，期望 1", len(res.Notes))
	}
}

// 撤回的条目：不进候选、df 也不算它的孤儿倒排行。
func TestRevokedExcludedFromSearchAndDF(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-live", Kind: "fact", Name: "在架", Text: "季度复盘 在架条目。"})
	insert(t, pool, fixture{ID: "k-dead", Kind: "fact", Name: "已撤", Text: "季度复盘 已撤回条目。", Status: "revoked"})
	addFillers(t, pool, 4)
	s := New(pool).WithNow(func() int64 { return fixedNow })
	ctx := context.Background()

	res, err := s.Retrieve(ctx, Query{Text: "季度复盘"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	for _, it := range res.Notes {
		if it.ID == "k-dead" {
			t.Fatalf("撤回条目不应被检索返回：%+v", res.Notes)
		}
	}

	toks := textnorm.IndexTokens("季度复盘")
	df, err := s.DF(ctx, toks)
	if err != nil {
		t.Fatalf("DF 报错：%v", err)
	}
	if len(df) == 0 {
		t.Fatal("df 不应为空（在架条目含查询词）")
	}
	for tok, cnt := range df {
		if cnt != 1 {
			t.Errorf("df[%q] = %d，期望 1（撤回条目的孤儿倒排行不应计入）", tok, cnt)
		}
	}
}

// SPEC §6.3-4 的字面语义：只有 1 条 active 时，任何词的 df=1 > 0.5N=0.5 都会被剪掉，
// 于是检索返回空结果（reason 为空，不是 too_short）。这里把行为钉住，
// 免得以后有人把它当 bug 偷偷改成"小库不剪枝"（要改先改 SPEC）。
func TestSingleEntryLibraryPrunesEverything(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-only", Kind: "fact", Name: "唯一条目", Text: "季度复盘 只有这一条。"})
	s := New(pool).WithNow(func() int64 { return fixedNow })

	res, err := s.Retrieve(context.Background(), Query{Text: "季度复盘"})
	if err != nil {
		t.Fatalf("Retrieve 报错：%v", err)
	}
	if res.Reason != "" || len(res.Notes) != 0 || len(res.Charter) != 0 {
		t.Fatalf("N=1 时按 SPEC 剪枝后应为空结果（reason 空），实际 reason=%q notes=%d", res.Reason, len(res.Notes))
	}
}

func TestRetrieveBatch(t *testing.T) {
	pool := testPool(t)
	insert(t, pool, fixture{ID: "k-1", Kind: "fact", Name: "甲", Text: "季度复盘 交付节奏。"})
	addFillers(t, pool, 4)
	s := New(pool).WithNow(func() int64 { return fixedNow })
	ctx := context.Background()

	resp, err := s.RetrieveBatch(ctx, BatchRequest{
		Queries: []Query{
			{EventRef: "ev-1", Text: "季度复盘"},
			{EventRef: "ev-2", Text: "交付节奏"},
			{EventRef: "ev-3", Text: "钱"}, // too_short
		},
		Budget: 3 * time.Second,
	})
	if err != nil {
		t.Fatalf("RetrieveBatch 报错：%v", err)
	}
	if len(resp.Results) != 3 {
		t.Fatalf("结果条数 = %d，期望 3", len(resp.Results))
	}
	if len(resp.BudgetExhausted) != 0 {
		t.Errorf("预算充足时不应有 budget_exhausted：%v", resp.BudgetExhausted)
	}
	if len(resp.Results["ev-1"].Notes) == 0 {
		t.Error("ev-1 应有命中")
	}
	if resp.Results["ev-3"].Reason != "too_short" {
		t.Errorf("ev-3 reason = %q，期望 too_short", resp.Results["ev-3"].Reason)
	}
}

// 预算耗尽：ctx 已取消 ⇒ 每条 query 都进 budget_exhausted 且给空结果（不整单失败）。
func TestRetrieveBatchBudgetExhausted(t *testing.T) {
	pool := testPool(t)
	s := New(pool)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	resp, err := s.RetrieveBatch(ctx, BatchRequest{
		Queries: []Query{{EventRef: "ev-1", Text: "季度复盘"}, {EventRef: "ev-2", Text: "交付节奏"}},
		Budget:  50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("RetrieveBatch 不应整单失败：%v", err)
	}
	if len(resp.BudgetExhausted) != 2 {
		t.Fatalf("budget_exhausted = %v，期望 2 条", resp.BudgetExhausted)
	}
	for _, ref := range resp.BudgetExhausted {
		if len(resp.Results[ref].Notes) != 0 || len(resp.Results[ref].Charter) != 0 {
			t.Errorf("%s 预算耗尽时应为空结果", ref)
		}
	}
}

func TestRetrieveBatchRejectsTooManyQueries(t *testing.T) {
	s := New(nil)
	queries := make([]Query, MaxQueries+1)
	for i := range queries {
		queries[i] = Query{EventRef: fmt.Sprintf("ev-%d", i), Text: "季度复盘"}
	}
	if _, err := s.RetrieveBatch(context.Background(), BatchRequest{Queries: queries}); err == nil {
		t.Fatalf("%d 条 query 应被拒绝（上限 %d）", len(queries), MaxQueries)
	}
}

func TestRetrieveNilPool(t *testing.T) {
	if _, err := New(nil).Retrieve(context.Background(), Query{Text: "季度复盘"}); err == nil {
		t.Fatal("nil 连接池应返回明确错误")
	}
}

// ---------- 纯函数测试（不需要 DB） ----------

func TestKeepTokensPruning(t *testing.T) {
	df := map[string]int{"a": 5, "b": 6, "c": 0, "d": 1}
	got := KeepTokens([]string{"a", "b", "c", "d"}, df, 10) // 0.5N = 5
	want := []string{"a", "d"}
	if len(got) != len(want) || got[0] != want[0] || got[1] != want[1] {
		t.Fatalf("KeepTokens = %v，期望 %v（df>0.5N 与 df=0 都剪掉）", got, want)
	}
	// 顺序必须等于输入顺序（浮点累加依赖它）
	if got := KeepTokens([]string{"d", "a"}, df, 10); len(got) != 2 || got[0] != "d" || got[1] != "a" {
		t.Fatalf("KeepTokens 必须保持输入顺序：%v", got)
	}
}

func TestRecencyAndLengthPenalty(t *testing.T) {
	now := fixedNow
	day := int64(86400000)
	cases := []struct {
		kind string
		age  int64
		want float64
	}{
		{"principle", 1000 * day, 1.0},
		{"style", 1000 * day, 1.0},
		{"pointer", 30 * day, 0.5},
		{"pointer", 60 * day, 0.25},
		{"fact", 180 * day, 0.5},
		{"lesson", 180 * day, 0.5},
		{"feedback", 180 * day, 0.5},
		{"fact", 0, 1.0},
	}
	for _, c := range cases {
		got := recency(c.kind, now-c.age, now)
		if math.Abs(got-c.want) > 1e-12 {
			t.Errorf("recency(%s, age=%d 天) = %v，期望 %v", c.kind, c.age/day, got, c.want)
		}
	}
	// 未来时间按 0 天算（时钟回拨也不能给出 >1 的分数）
	if got := recency("pointer", now+10*day, now); got != 1.0 {
		t.Errorf("未来时间 recency = %v，期望 1.0", got)
	}

	if got := lengthPenaltyRunes(120); got != 1.0 {
		t.Errorf("120 字 lenPen = %v，期望 1.0", got)
	}
	if got := lengthPenaltyRunes(400); math.Abs(got-0.5) > 1e-12 {
		t.Errorf("400 字 lenPen = %v，期望 0.5", got)
	}
}

func TestRankDeterministicFormula(t *testing.T) {
	keep := []string{"季度", "复盘"}
	df := map[string]int{"季度": 2, "复盘": 4}
	n := 10
	at := fixedNow
	cands := []Candidate{
		{ID: "k-a", Kind: "fact", TextLen: 4, Confidence: 1.0, AtMs: at},
		{ID: "k-b", Kind: "fact", TextLen: 2, Confidence: 0.5, AtMs: at},
		{ID: "k-c", Kind: "fact", TextLen: 2, Confidence: 1.0, AtMs: at - 86400000},
	}

	// matched 模拟 matchedTokens 的批量结果：keep=[季度,复盘]
	matched := map[string][]bool{
		"k-a": {true, true},
		"k-b": {true, false},
		"k-c": {false, true},
	}
	ranked := Rank(cands, keep, df, n, at, map[string]int{"k-a": 2, "k-b": 1, "k-c": 1}, matched)
	if len(ranked) != 3 {
		t.Fatalf("ranked 条数 = %d", len(ranked))
	}

	idfQuarter := math.Log(1 + float64(n)/float64(df["季度"]))
	idfReview := math.Log(1 + float64(n)/float64(df["复盘"]))
	total := idfQuarter + idfReview

	// k-a：两个词全命中，confidence 1.0，fact 新条目 ⇒ lenPen 1，rec 1
	wantA := (idfQuarter + idfReview) / total * (0.5 + 0.5*1.0) * 1.0 * 1.0
	if math.Abs(ranked[0].Score-wantA) > 1e-12 || ranked[0].ID != "k-a" {
		t.Fatalf("k-a score = %v（期望 %v），ranked[0].ID = %s", ranked[0].Score, wantA, ranked[0].ID)
	}
	// 两次调用逐位相同
	again := Rank(cands, keep, df, n, at, map[string]int{"k-a": 2, "k-b": 1, "k-c": 1}, matched)
	for i := range ranked {
		a := strconv.FormatFloat(ranked[i].Score, 'g', -1, 64)
		b := strconv.FormatFloat(again[i].Score, 'g', -1, 64)
		if a != b || ranked[i].ID != again[i].ID {
			t.Fatalf("Rank 不确定：第 %d 项 %s/%s vs %s/%s", i, a, ranked[i].ID, b, again[i].ID)
		}
	}
}

func TestRankTieBreak(t *testing.T) {
	// 三个候选分数完全一样（同样文本、同样 kind/at），只能靠 id 升序
	keep := []string{"季度"}
	df := map[string]int{"季度": 1}
	cands := []Candidate{
		{ID: "k-c", Kind: "fact", TextLen: 2, Confidence: 1.0, AtMs: fixedNow},
		{ID: "k-a", Kind: "fact", TextLen: 2, Confidence: 1.0, AtMs: fixedNow},
		{ID: "k-b", Kind: "fact", TextLen: 2, Confidence: 1.0, AtMs: fixedNow},
	}
	matchedAll := map[string][]bool{"k-a": {true}, "k-b": {true}, "k-c": {true}}
	ranked := Rank(cands, keep, df, 10, fixedNow, nil, matchedAll)
	ids := []string{ranked[0].ID, ranked[1].ID, ranked[2].ID}
	if ids[0] != "k-a" || ids[1] != "k-b" || ids[2] != "k-c" {
		t.Fatalf("同分时按 id 升序，实际 %v", ids)
	}

	// at_ms 不同：新条目优先
	cands[0].AtMs = fixedNow + 1000
	ranked = Rank(cands, keep, df, 10, fixedNow, nil, matchedAll)
	if ranked[0].ID != "k-c" {
		t.Fatalf("同分时新条目优先，实际 %s", ranked[0].ID)
	}
}

func TestNoteAndCharterDefaults(t *testing.T) {
	if got := noteLimit(0); got != DefaultNoteLimit {
		t.Errorf("noteLimit(0) = %d", got)
	}
	if got := noteLimit(100); got != DefaultNoteLimit {
		t.Errorf("noteLimit(100) 应被夹到默认上限")
	}
	if got := notesMaxChars(0); got != DefaultNotesMaxChars {
		t.Errorf("notesMaxChars(0) = %d", got)
	}
	if got := notesMaxChars(9999); got != DefaultNotesMaxChars {
		t.Errorf("notesMaxChars(9999) 应被夹到 3400")
	}
	spec := CharterSpec{}.withDefaults()
	if spec.Limit != 5 || spec.MaxChars != 600 || spec.MinConfidence != 0.7 ||
		len(spec.Kinds) != 2 || spec.Kinds[0] != "principle" {
		t.Errorf("charter 默认值不对：%+v", spec)
	}
}
