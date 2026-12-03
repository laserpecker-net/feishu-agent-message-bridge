package search

import (
	"context"
	"fmt"
	"os"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/config"
	"feishu.local/knowledge/internal/db"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/textnorm"
)

const perfSkipReason = "未设置 TEST_DSN：跳过检索性能/查询计数测试（需要 PostgreSQL）。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

// queryCounter 数一次 Retrieve 里发了几条 SQL（pgx 原生 tracer；生产不挂）。
type queryCounter struct {
	n int
}

func (c *queryCounter) TraceQueryStart(ctx context.Context, _ *pgx.Conn, _ pgx.TraceQueryStartData) context.Context {
	c.n++
	return ctx
}

func (c *queryCounter) TraceQueryEnd(context.Context, *pgx.Conn, pgx.TraceQueryEndData) {}

// perfPool 建独立 schema + 迁移，并用 db.OpenWithTracer 打开（与生产同样的连接参数）。
func perfPool(t *testing.T, tracer pgx.QueryTracer) *pgxpool.Pool {
	t.Helper()
	dsn := os.Getenv("TEST_DSN")
	if dsn == "" {
		t.Skip(perfSkipReason)
	}
	ctx := context.Background()

	admin, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Skipf("TEST_DSN 指向的 PG 不可用（%v）：跳过", err)
	}
	schemaName := fmt.Sprintf("ks_perf_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, `CREATE SCHEMA `+schemaName); err != nil {
		admin.Close()
		t.Fatalf("建测试 schema 失败：%v", err)
	}
	admin.Close()
	t.Cleanup(func() {
		cleanup, err := pgxpool.New(context.Background(), dsn)
		if err != nil {
			return
		}
		defer cleanup.Close()
		_, _ = cleanup.Exec(context.Background(), `DROP SCHEMA IF EXISTS `+schemaName+` CASCADE`)
	})

	cfg := config.Config{DBDSN: dsnWithSearchPath(dsn, schemaName), DBMaxConns: 4}
	pool, err := db.OpenWithTracer(cfg, tracer)
	if err != nil {
		t.Fatalf("Open 失败：%v", err)
	}
	t.Cleanup(pool.Close)
	if err := schema.Migrate(ctx, pool, ""); err != nil {
		t.Fatalf("迁移失败：%v", err)
	}
	return pool
}

// dsnWithSearchPath 把 search_path 塞进 DSN 的 options（让 db.Open 走生产路径）。
func dsnWithSearchPath(dsn, schemaName string) string {
	sep := "?"
	if strings.Contains(dsn, "?") {
		sep = "&"
	}
	return dsn + sep + "options=-csearch_path%3D" + schemaName
}

// seedEntry 是一个要灌进库的条目（text 决定倒排）。
type seedEntry struct {
	Text string
	Kind string
	Name string
}

// seedEntries 批量写 teaching + teaching_token（CopyFrom，几千条秒级）。
func seedEntries(t *testing.T, pool *pgxpool.Pool, entries []seedEntry) {
	t.Helper()
	ctx := context.Background()

	teachingRows := make([][]any, 0, len(entries))
	tokenRows := make([][]any, 0, len(entries)*16)
	for i, e := range entries {
		id := fmt.Sprintf("k-%08d", i)
		kind := e.Kind
		if kind == "" {
			kind = "fact"
		}
		name := e.Name
		if name == "" {
			name = fmt.Sprintf("条目%d", i)
		}
		text := e.Text
		teachingRows = append(teachingRows, []any{
			id, "company", "ou_test0000000000000000000000000001", "张三", "tenant-test",
			kind, "know", name, text, 1.0, "active", textnorm.TextHash(text), []byte(`{"kind":"feishu_doc","title":"性能夹具"}`), int64(1), int64(1),
		})
		for _, tok := range textnorm.IndexTokens(textnorm.Normalize(text)) {
			tokenRows = append(tokenRows, []any{tok, id})
		}
	}

	if _, err := pool.CopyFrom(ctx, pgx.Identifier{"teaching"},
		[]string{"id", "scope", "owner_open_id", "owner_name", "tenant_key", "kind", "expose", "name",
			"text", "confidence", "status", "text_hash", "source_json", "created_at_ms", "updated_at_ms"},
		&rowsSource{rows: teachingRows}); err != nil {
		t.Fatalf("灌 teaching 失败：%v", err)
	}
	if _, err := pool.CopyFrom(ctx, pgx.Identifier{"teaching_token"},
		[]string{"token", "teaching_id"}, &rowsSource{rows: tokenRows}); err != nil {
		t.Fatalf("灌倒排失败：%v", err)
	}
	if _, err := pool.Exec(ctx, `ANALYZE teaching; ANALYZE teaching_token;`); err != nil {
		t.Fatalf("ANALYZE 失败：%v", err)
	}
}

type rowsSource struct{ rows [][]any }

func (s *rowsSource) Next() bool { return len(s.rows) > 0 }
func (s *rowsSource) Values() ([]any, error) {
	row := s.rows[0]
	s.rows = s.rows[1:]
	return row, nil
}
func (s *rowsSource) Err() error { return nil }

// productionShape731 构造与线上同形状的库：
// 731 条 active；"平台" 185 条、"归因" 44 条（重叠 4 条）→ 同一 query 候选 225 条。
func productionShape731() []seedEntry {
	// 线上条目正文接近 500 字上限；tokenize 成本与正文长度成正比，夹具必须按真实长度造，
	// 否则测不出"逐候选分词"的开销（2026-11-27 线上回归就是这么漏掉的）。
	const padding = "这是用于性能回归测试的示例正文，包含一些常见的工作描述、流程说明与清单条目；" +
		"每条正文接近共享教材 500 字上限，用来复现排名阶段按候选逐条分词的 CPU 成本。"
	entries := make([]seedEntry, 0, 731)
	withPlatform, withAttribution, both := 181, 40, 4
	for i := 0; i < 731; i++ {
		prefix := ""
		switch {
		case i < both:
			prefix = "平台 归因 "
		case i < both+withPlatform:
			prefix = "平台 "
		case i < both+withPlatform+withAttribution:
			prefix = "归因 "
		}
		entries = append(entries, seedEntry{
			Text: fmt.Sprintf("%s正文第%d条：%s", prefix, i, padding),
		})
	}
	return entries
}

func percentile(durations []time.Duration, p float64) time.Duration {
	if len(durations) == 0 {
		return 0
	}
	sorted := append([]time.Duration(nil), durations...)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i] < sorted[j] })
	idx := int(float64(len(sorted)-1) * p)
	return sorted[idx]
}

// 一次 retrieve 的 SQL 条数必须 ≤5，且**与候选数无关**（防 N+1 回归）。
func TestRetrieveQueryCountIsConstant(t *testing.T) {
	counter := &queryCounter{}
	pool := perfPool(t, counter)
	ctx := context.Background()

	// N=2000：让 50 / 200 / 1000 三种候选都能存在（1000 = 0.5N，刚好不被剪枝）
	entries := make([]seedEntry, 0, 2000)
	for i := 0; i < 2000; i++ {
		prefix := ""
		switch {
		case i < 50:
			prefix = "甲组 "
		case i < 50+200:
			prefix = "乙组 "
		case i < 50+200+1000:
			prefix = "丙组 "
		}
		entries = append(entries, seedEntry{Text: fmt.Sprintf("%s查询计数夹具第%d条。", prefix, i)})
	}
	seedEntries(t, pool, entries)
	s := New(pool).WithNow(func() int64 { return fixedNow })

	cases := []struct {
		name string
		text string
		want int
	}{
		{"候选 50", "甲组", 50},
		{"候选 200", "乙组", 200},
		{"候选 1000", "丙组", 1000},
	}
	counts := make([]int, 0, len(cases))
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			counter.n = 0
			res, err := s.Retrieve(ctx, Query{Text: c.text, NoteLimit: 8, NotesMaxChars: 3400})
			if err != nil {
				t.Fatalf("Retrieve 失败：%v", err)
			}
			if counter.n == 0 {
				t.Fatal("tracer 没数到 SQL（钩子失效）")
			}
			if counter.n > 5 {
				t.Errorf("一次 retrieve 发了 %d 条 SQL（上限 5，疑似 N+1）", counter.n)
			}
			if len(res.Notes) == 0 && res.Reason == "" {
				t.Logf("%s：候选 %d 条但无可配额（数据形状导致），仍按查询条数断言", c.name, c.want)
			}
			counts = append(counts, counter.n)
			t.Logf("%s → SQL 条数 = %d", c.name, counter.n)
		})
	}
	for i := 1; i < len(counts); i++ {
		if counts[i] != counts[0] {
			t.Errorf("SQL 条数随候选数变化（%v）：必须与候选数无关", counts)
		}
	}
}

// 线上形状（731 条、单 query 候选 225 条）：单 query P50 ≤15ms，12-query 批 P95 ≤320ms、budget_exhausted=0。
func TestRetrievePerformance731(t *testing.T) {
	pool := perfPool(t, nil)
	ctx := context.Background()
	seedEntries(t, pool, productionShape731())
	s := New(pool).WithNow(func() int64 { return fixedNow })

	// 预热（连接池建连、语句首次准备）
	for i := 0; i < 3; i++ {
		if _, err := s.Retrieve(ctx, Query{Text: "平台 归因", NoteLimit: 8, NotesMaxChars: 3400}); err != nil {
			t.Fatalf("预热 Retrieve 失败：%v", err)
		}
	}

	// 单 query P50
	const singleRuns = 20
	single := make([]time.Duration, 0, singleRuns)
	for i := 0; i < singleRuns; i++ {
		start := time.Now()
		if _, err := s.Retrieve(ctx, Query{Text: "平台 归因", NoteLimit: 8, NotesMaxChars: 3400}); err != nil {
			t.Fatalf("Retrieve 失败：%v", err)
		}
		single = append(single, time.Since(start))
	}
	p50 := percentile(single, 0.5)
	p95 := percentile(single, 0.95)
	t.Logf("731 条 / 候选~225：单 query p50=%v p95=%v", p50, p95)
	if p50 > 15*time.Millisecond {
		t.Errorf("单 query p50 = %v，超过 15ms 验收线", p50)
	}

	// 12-query 批（与客户端预算一致：9–12 条给 320ms）
	queries := make([]Query, 0, MaxQueries)
	for i := 0; i < MaxQueries; i++ {
		queries = append(queries, Query{
			EventRef:      fmt.Sprintf("ev-%d", i),
			Text:          fmt.Sprintf("平台 归因 场景%d", i),
			NoteLimit:     8,
			NotesMaxChars: 3400,
		})
	}
	const batchRuns = 10
	batches := make([]time.Duration, 0, batchRuns)
	exhausted := 0
	for i := 0; i < batchRuns; i++ {
		start := time.Now()
		resp, err := s.RetrieveBatch(ctx, BatchRequest{Queries: queries, Budget: 320 * time.Millisecond})
		if err != nil {
			t.Fatalf("RetrieveBatch 失败：%v", err)
		}
		batches = append(batches, time.Since(start))
		exhausted += len(resp.BudgetExhausted)
	}
	batchP95 := percentile(batches, 0.95)
	t.Logf("731 条 / 12-query 批：p50=%v p95=%v budget_exhausted 总计=%d",
		percentile(batches, 0.5), batchP95, exhausted)
	if batchP95 > 320*time.Millisecond {
		t.Errorf("12-query 批 p95 = %v，超过 320ms（会击穿客户端预算）", batchP95)
	}
	if exhausted != 0 {
		t.Errorf("12-query 批出现 %d 次 budget_exhausted，应为 0", exhausted)
	}
}
