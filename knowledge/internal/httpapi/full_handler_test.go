package httpapi

import (
	"context"
	"fmt"
	"net/http"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/search"
	"feishu.local/knowledge/internal/teaching"
	"feishu.local/knowledge/internal/usage"
)

// fullDeps 是"所有模块都接上"的 handler 依赖（集成式 httptest 用）。
func fullDeps(t *testing.T, pool *pgxpool.Pool) Deps {
	t.Helper()
	logger, _ := testLogger()
	deps := Deps{
		Version:      "1.0.0",
		CodeHash:     "a1b2c3d4",
		NormImplHash: "85c0f0813c5fc82ac0629e61a7fb11a42abf77919f4b9920e1a89a6564efc6f8",
		HashAlgo:     schema.HashAlgo,
		Scopes:       []string{"company"},
		TenantKey:    "tenant-test",
		Auth:         auth.New(testWhitelist(t), logger),
		DB:           pool,
		Logger:       logger,
		Usage:        usage.New(pool),
		Metrics:      metrics.New(pool),
		Teaching:     teaching.New(pool),
		Searcher:     search.New(pool),
		Now:          newFakeClock().Now,
	}
	return deps
}

func fullHandler(t *testing.T, pool *pgxpool.Pool) http.Handler {
	t.Helper()
	return New(fullDeps(t, pool))
}

// 教材端点：创建 201 / 去重 200 / 撤回幂等 / 404 / 列举。
func TestTeachingEndpointsLifecycle(t *testing.T) {
	pool := migratedPool(t)
	h := fullHandler(t, pool)
	ctx := identityHeaders()

	body := `{"scope":"company","kind":"fact","expose":"say","name":"上新流程","text":"上架素材先走运营确认，再给设计出图。","confidence":1.0,"source":{"kind":"feishu_doc","title":"新品上架 SOP"}}`
	rec := doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(body), ctx)
	if rec.Code != http.StatusCreated {
		t.Fatalf("创建状态 = %d，期望 201：%s", rec.Code, rec.Body.String())
	}
	created := decodeJSONMap(t, rec)
	id, _ := created["id"].(string)
	if id == "" {
		t.Fatalf("创建响应缺少 id：%v", created)
	}
	if created["owner_open_id"] != ownerOpenID || created["owner_name"] != "主人" {
		t.Errorf("owner 必须是请求头身份 + 白名单姓名：%v", created)
	}

	// 同文再创建：200 + deduped
	rec = doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(body), ctx)
	if rec.Code != http.StatusOK {
		t.Fatalf("去重状态 = %d，期望 200：%s", rec.Code, rec.Body.String())
	}
	deduped := decodeJSONMap(t, rec)
	if deduped["deduped"] != true || deduped["id"] != id {
		t.Errorf("去重响应 = %v，期望 deduped=true 且同 id", deduped)
	}

	// 列举
	rec = doRequest(t, h, http.MethodGet, "/v1/teachings?scope=company&limit=10", nil, ctx)
	if rec.Code != http.StatusOK {
		t.Fatalf("列举状态 = %d：%s", rec.Code, rec.Body.String())
	}
	list := decodeJSONMap(t, rec)
	items, _ := list["teachings"].([]any)
	if len(items) != 1 {
		t.Fatalf("列举条数 = %d，期望 1：%v", len(items), list)
	}
	first, _ := items[0].(map[string]any)
	if first["id"] != id || first["status"] != "active" || first["owner_open_id"] != ownerOpenID {
		t.Errorf("列举项不对：%v", first)
	}

	// 撤回（两次幂等）
	rec = doRequest(t, h, http.MethodPost, "/v1/teachings/"+id+"/revoke", []byte(`{}`), ctx)
	if rec.Code != http.StatusOK {
		t.Fatalf("撤回状态 = %d：%s", rec.Code, rec.Body.String())
	}
	firstRevoke := decodeJSONMap(t, rec)
	rec = doRequest(t, h, http.MethodPost, "/v1/teachings/"+id+"/revoke", []byte(`{}`), ctx)
	if rec.Code != http.StatusOK {
		t.Fatalf("重复撤回状态 = %d：%s", rec.Code, rec.Body.String())
	}
	if second := decodeJSONMap(t, rec); second["revoked_at_ms"] != firstRevoke["revoked_at_ms"] {
		t.Errorf("重复撤回时间戳不同：%v vs %v", second["revoked_at_ms"], firstRevoke["revoked_at_ms"])
	}

	// 不存在的 id → 404
	rec = doRequest(t, h, http.MethodPost, "/v1/teachings/k-missing/revoke", []byte(`{}`), ctx)
	if rec.Code != http.StatusNotFound {
		t.Errorf("不存在 id 撤回 = %d，期望 404", rec.Code)
	}
}

func TestTeachingEndpointsValidation(t *testing.T) {
	pool := migratedPool(t)
	h := fullHandler(t, pool)
	ctx := identityHeaders()

	// scope 不在 KS_SCOPES → 400 invalid_field
	bad := `{"scope":"team:ops","kind":"fact","expose":"say","name":"x","text":"正文"}`
	rec := doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(bad), ctx)
	if rec.Code != http.StatusBadRequest || errorCode(t, rec) != "invalid_field" {
		t.Errorf("未授权 scope = %d %s，期望 400 invalid_field", rec.Code, rec.Body.String())
	}

	// kind 非法 → 400 invalid_field
	bad = `{"scope":"company","kind":"nope","expose":"say","name":"x","text":"正文"}`
	rec = doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(bad), ctx)
	if rec.Code != http.StatusBadRequest || errorCode(t, rec) != "invalid_field" {
		t.Errorf("非法 kind = %d %s，期望 400", rec.Code, rec.Body.String())
	}

	// body 带身份 → 400 identity_in_body
	bad = `{"scope":"company","kind":"fact","expose":"say","name":"x","text":"正文","open_id":"ou_test0000000000000000000000000002"}`
	rec = doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(bad), ctx)
	if rec.Code != http.StatusBadRequest || errorCode(t, rec) != "identity_in_body" {
		t.Errorf("body 身份 = %d %s，期望 400 identity_in_body", rec.Code, rec.Body.String())
	}

	// 无身份 → 401
	if rec := doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(`{}`), nil); rec.Code != http.StatusUnauthorized {
		t.Errorf("无身份 = %d，期望 401", rec.Code)
	}
}

// 列表 === /healthz.company_entries === 检索可见集合：撤回的条目必须从三处一起消失。
func TestListMatchesHealthzCompanyEntries(t *testing.T) {
	pool := migratedPool(t)
	h := fullHandler(t, pool)
	ctx := identityHeaders()

	createOne := func(body string) string {
		rec := doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(body), ctx)
		if rec.Code != http.StatusCreated {
			t.Fatalf("创建失败：%d %s", rec.Code, rec.Body.String())
		}
		id, _ := decodeJSONMap(t, rec)["id"].(string)
		return id
	}
	first := createOne(`{"scope":"company","kind":"fact","expose":"know","name":"条一","text":"建 2 撤 1 的正文一。","confidence":1.0}`)
	createOne(`{"scope":"company","kind":"fact","expose":"know","name":"条二","text":"建 2 撤 1 的正文二。","confidence":1.0}`)

	listLen := func() int {
		rec := doRequest(t, h, http.MethodGet, "/v1/teachings?scope=company&limit=50", nil, ctx)
		if rec.Code != http.StatusOK {
			t.Fatalf("列举失败：%d %s", rec.Code, rec.Body.String())
		}
		items, _ := decodeJSONMap(t, rec)["teachings"].([]any)
		return len(items)
	}
	companyEntries := func() int {
		rec := doRequest(t, h, http.MethodGet, "/healthz", nil, nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("/healthz = %d", rec.Code)
		}
		got, _ := decodeJSONMap(t, rec)["company_entries"].(float64)
		return int(got)
	}

	if got := listLen(); got != 2 {
		t.Fatalf("撤回前列表 = %d，期望 2", got)
	}
	if got := companyEntries(); got != 2 {
		t.Fatalf("撤回前 company_entries = %d，期望 2", got)
	}

	if rec := doRequest(t, h, http.MethodPost, "/v1/teachings/"+first+"/revoke", []byte(`{}`), ctx); rec.Code != http.StatusOK {
		t.Fatalf("撤回失败：%d %s", rec.Code, rec.Body.String())
	}

	if got := listLen(); got != 1 {
		t.Fatalf("撤回后列表 = %d，期望 1（revoked 不应出现在 teach shared list）", got)
	}
	if entries := companyEntries(); entries != 1 {
		t.Fatalf("撤回后 company_entries = %d，期望 1", entries)
	}
	if got, want := listLen(), companyEntries(); got != want {
		t.Errorf("列表条数 %d != company_entries %d（两者必须同口径）", got, want)
	}

	// 撤回的条目也不应被检索返回（三处口径一致）
	rec := doRequest(t, h, http.MethodPost, "/v1/retrieve",
		[]byte(`{"budget_ms":320,"queries":[{"event_ref":"ev-1","text":"建 2 撤 1 的正文一"}]}`), ctx)
	if rec.Code != http.StatusOK {
		t.Fatalf("检索失败：%d", rec.Code)
	}
	resp := decodeJSONMap(t, rec)
	results, _ := resp["results"].(map[string]any)
	block, _ := results["ev-1"].(map[string]any)
	notes, _ := block["notes"].([]any)
	for _, raw := range notes {
		if item, _ := raw.(map[string]any); item["id"] == first {
			t.Errorf("撤回条目仍被检索返回：%v", item)
		}
	}
}

// 检索端点：正常命中 + 请求校验（§5.2）。
func TestRetrieveEndpoint(t *testing.T) {
	pool := migratedPool(t)
	store := teaching.New(pool)
	texts := []string{"季度复盘 要点一。", "季度复盘 要点二。", "季度复盘 要点三。"}
	// 4 条填充条目：把 N 抬高，避免查询词 df > 0.5N 被确定性剪枝剪掉
	for i := 0; i < 4; i++ {
		texts = append(texts, fmt.Sprintf("填充材料第%d号 甲乙丙丁。", i))
	}
	for _, text := range texts {
		if _, err := store.Create(context.Background(), teaching.CreateInput{
			Scope: "company", Kind: "fact", Expose: "know", Name: "条目", Text: text,
			Confidence: 1.0, Actor: usageActor(),
		}); err != nil {
			t.Fatalf("造教材失败：%v", err)
		}
	}
	h := fullHandler(t, pool)
	ctx := identityHeaders()

	body := `{"hash_algo":"nfkc-v1","chat_type":"p2p","budget_ms":320,"note_kinds":["fact"],"note_limit":8,"notes_max_chars":3400,"charter":{"kinds":["principle"],"min_confidence":0.7,"limit":5,"max_chars":600},"local_hashes":[],"queries":[{"event_ref":"ev-1","text":"季度复盘"}]}`
	rec := doRequest(t, h, http.MethodPost, "/v1/retrieve", []byte(body), ctx)
	if rec.Code != http.StatusOK {
		t.Fatalf("检索状态 = %d，期望 200：%s", rec.Code, rec.Body.String())
	}
	resp := decodeJSONMap(t, rec)
	if resp["api"] != "1" || resp["hash_algo"] != "nfkc-v1" {
		t.Errorf("响应头字段不对：%v", resp)
	}
	if resp["norm_impl_hash"] != "85c0f0813c5fc82ac0629e61a7fb11a42abf77919f4b9920e1a89a6564efc6f8" {
		t.Errorf("norm_impl_hash = %v", resp["norm_impl_hash"])
	}
	results, _ := resp["results"].(map[string]any)
	one, _ := results["ev-1"].(map[string]any)
	if one == nil {
		t.Fatalf("缺少 ev-1 的结果：%v", resp["results"])
	}
	notes, _ := one["notes"].([]any)
	if len(notes) == 0 {
		t.Errorf("ev-1 应有命中：%v", one)
	}

	// hash_algo 不一致 → 400 hash_algo_mismatch
	bad := `{"hash_algo":"nfkc-v0","queries":[{"event_ref":"ev-1","text":"季度复盘"}]}`
	rec = doRequest(t, h, http.MethodPost, "/v1/retrieve", []byte(bad), ctx)
	if rec.Code != http.StatusBadRequest || errorCode(t, rec) != "hash_algo_mismatch" {
		t.Errorf("hash_algo 不一致 = %d %s，期望 400 hash_algo_mismatch", rec.Code, rec.Body.String())
	}

	// queries 超过 12 条 → 400
	var tooMany string
	tooMany = `{"queries":[`
	for i := 0; i < 13; i++ {
		if i > 0 {
			tooMany += ","
		}
		tooMany += `{"event_ref":"ev-` + string(rune('a'+i)) + `","text":"季度复盘"}`
	}
	tooMany += `]}`
	rec = doRequest(t, h, http.MethodPost, "/v1/retrieve", []byte(tooMany), ctx)
	if rec.Code != http.StatusBadRequest {
		t.Errorf("13 条 query = %d，期望 400", rec.Code)
	}

	// budget_ms 超上限 → 400
	rec = doRequest(t, h, http.MethodPost, "/v1/retrieve",
		[]byte(`{"budget_ms":401,"queries":[{"event_ref":"ev-1","text":"季度复盘"}]}`), ctx)
	if rec.Code != http.StatusBadRequest {
		t.Errorf("budget_ms=401 = %d，期望 400", rec.Code)
	}

	// 无身份 → 401
	if rec := doRequest(t, h, http.MethodPost, "/v1/retrieve", []byte(`{}`), nil); rec.Code != http.StatusUnauthorized {
		t.Errorf("无身份 = %d，期望 401", rec.Code)
	}
}

// 创建/撤回会 bump rev，检索不 bump（SPEC §10 的 rev 语义）。
func TestRevBumpedByWritesOnly(t *testing.T) {
	pool := migratedPool(t)
	h := fullHandler(t, pool)
	ctx := identityHeaders()

	readRev := func() int {
		var rev int
		if err := pool.QueryRow(context.Background(), `SELECT CAST(value AS INTEGER) FROM ks_meta WHERE key='rev'`).Scan(&rev); err != nil {
			t.Fatalf("读 rev 失败：%v", err)
		}
		return rev
	}
	before := readRev()

	body := `{"scope":"company","kind":"fact","expose":"say","name":"rev 判据","text":"创建会 bump rev。","confidence":1.0}`
	rec := doRequest(t, h, http.MethodPost, "/v1/teachings", []byte(body), ctx)
	if rec.Code != http.StatusCreated {
		t.Fatalf("创建失败：%d %s", rec.Code, rec.Body.String())
	}
	id, _ := decodeJSONMap(t, rec)["id"].(string)
	if after := readRev(); after != before+1 {
		t.Errorf("创建后 rev = %d，期望 %d", after, before+1)
	}

	// 检索不 bump
	retrieveBody := `{"budget_ms":320,"queries":[{"event_ref":"ev-1","text":"创建会 bump rev"}]}`
	for i := 0; i < 3; i++ {
		if rec := doRequest(t, h, http.MethodPost, "/v1/retrieve", []byte(retrieveBody), ctx); rec.Code != http.StatusOK {
			t.Fatalf("检索失败：%d", rec.Code)
		}
	}
	if after := readRev(); after != before+1 {
		t.Errorf("检索不应 bump rev：%d → %d", before+1, after)
	}

	// 撤回 +1
	if rec := doRequest(t, h, http.MethodPost, "/v1/teachings/"+id+"/revoke", []byte(`{}`), ctx); rec.Code != http.StatusOK {
		t.Fatalf("撤回失败：%d", rec.Code)
	}
	if after := readRev(); after != before+2 {
		t.Errorf("撤回后 rev = %d，期望 %d", after, before+2)
	}
}
