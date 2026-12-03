package httpapi

import (
	"context"
	"encoding/json"
	"net/http"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/teaching"
)

func reportHandler(t *testing.T, pool *pgxpool.Pool) http.Handler {
	t.Helper()
	deps := baseDeps(t)
	deps.DB = pool
	deps.Metrics = metrics.New(pool)
	return New(deps)
}

func TestReportEndpointShape(t *testing.T) {
	pool := migratedPool(t)
	ctx := context.Background()

	// 两条 active 条目（走真实 teaching.Store）
	store := teaching.New(pool)
	for i, text := range []string{"报告用教材一。", "报告用教材二。"} {
		if _, err := store.Create(ctx, teaching.CreateInput{
			Scope: "company", Kind: "fact", Expose: "know",
			Name: "条目" + string(rune('A'+i)), Text: text, Confidence: 1.0, Actor: usageActor(),
		}); err != nil {
			t.Fatalf("造教材失败：%v", err)
		}
	}

	h := reportHandler(t, pool)
	rec := doRequest(t, h, http.MethodGet, "/v1/report?days=30", nil, identityHeaders())
	if rec.Code != http.StatusOK {
		t.Fatalf("状态 = %d，期望 200：%s", rec.Code, rec.Body.String())
	}

	var rep metrics.Report
	if err := json.Unmarshal(rec.Body.Bytes(), &rep); err != nil {
		t.Fatalf("响应不是报告 JSON：%v（%s）", err, rec.Body.String())
	}
	if !rep.OK || rep.Days != 30 || rep.TZ != "UTC" {
		t.Errorf("报告头不对：ok=%v days=%d tz=%q", rep.OK, rep.Days, rep.TZ)
	}
	if rep.Numbers.Stock != 2 {
		t.Errorf("stock = %d，期望 2", rep.Numbers.Stock)
	}
	if rep.Signals.ReuseBidirectional {
		t.Error("只有自己用自己时不应判为双向复用")
	}
	if rep.TopEntries == nil || rep.Recent == nil {
		t.Error("top_entries / recent 必须是数组（不能是 null）")
	}
	if len(rep.Recent) != 2 {
		t.Errorf("recent 条数 = %d，期望 2", len(rep.Recent))
	}

	// 不传 days 用默认 30
	rec = doRequest(t, h, http.MethodGet, "/v1/report", nil, identityHeaders())
	if rec.Code != http.StatusOK {
		t.Fatalf("默认 days 状态 = %d", rec.Code)
	}
	if got := decodeJSONMap(t, rec)["days"]; got != float64(30) {
		t.Errorf("默认 days = %v，期望 30", got)
	}
}

func TestReportEndpointValidation(t *testing.T) {
	pool := migratedPool(t)
	h := reportHandler(t, pool)

	for _, q := range []string{"?days=abc", "?days=0", "?days=-3"} {
		rec := doRequest(t, h, http.MethodGet, "/v1/report"+q, nil, identityHeaders())
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s 状态 = %d，期望 400", q, rec.Code)
		}
		if code := errorCode(t, rec); code != "invalid_field" {
			t.Errorf("%s 错误码 = %q，期望 invalid_field", q, code)
		}
	}

	// 超上限夹到 365（不是报错）
	rec := doRequest(t, h, http.MethodGet, "/v1/report?days=9999", nil, identityHeaders())
	if rec.Code != http.StatusOK {
		t.Fatalf("days=9999 状态 = %d，期望 200（夹到 365）", rec.Code)
	}
	if got := decodeJSONMap(t, rec)["days"]; got != float64(365) {
		t.Errorf("days = %v，期望 365", got)
	}
}

func TestReportEndpointNeedsIdentity(t *testing.T) {
	pool := migratedPool(t)
	h := reportHandler(t, pool)

	if rec := doRequest(t, h, http.MethodGet, "/v1/report", nil, nil); rec.Code != http.StatusUnauthorized {
		t.Errorf("无身份头 = %d，期望 401", rec.Code)
	}
	if rec := doRequest(t, h, http.MethodGet, "/v1/report", nil, map[string]string{
		auth.HeaderOpenID: "ou_test0000000000000000000000000009", auth.HeaderLabel: "stranger-mac",
	}); rec.Code != http.StatusForbidden {
		t.Errorf("名单外 = %d，期望 403", rec.Code)
	}
}

// 只发 usage 时 rev 不变的判据在 usage 包；这里再确认报告端点不修改任何状态。
func TestReportEndpointReadOnly(t *testing.T) {
	pool := migratedPool(t)
	h := reportHandler(t, pool)

	readRev := func() int {
		var rev int
		if err := pool.QueryRow(context.Background(), `SELECT CAST(value AS INTEGER) FROM ks_meta WHERE key='rev'`).Scan(&rev); err != nil {
			t.Fatalf("读 rev 失败：%v", err)
		}
		return rev
	}
	before := readRev()
	for i := 0; i < 3; i++ {
		if rec := doRequest(t, h, http.MethodGet, "/v1/report", nil, identityHeaders()); rec.Code != http.StatusOK {
			t.Fatalf("第 %d 次报告失败：%d", i+1, rec.Code)
		}
	}
	if after := readRev(); after != before {
		t.Errorf("报告端点不应修改 rev：%d → %d", before, after)
	}
}
