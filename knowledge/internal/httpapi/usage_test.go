package httpapi

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/teaching"
	"feishu.local/knowledge/internal/usage"
)

func usageActor() auth.Actor {
	return auth.Actor{
		OpenID: ownerOpenID, Label: "owner-mac", Name: "张三",
		Origin: auth.OriginOf(ownerOpenID, "owner-mac"),
	}
}

// makeTeaching 用真实 teaching.Store 建条目，返回 id。
func makeTeaching(t *testing.T, pool *pgxpool.Pool, text string) string {
	t.Helper()
	out, err := teaching.New(pool).Create(context.Background(), teaching.CreateInput{
		Scope: "company", Kind: "fact", Expose: "know", Name: "条目", Text: text,
		Confidence: 1.0, Actor: usageActor(),
	})
	if err != nil {
		t.Fatalf("造教材失败：%v", err)
	}
	return out.ID
}

func usageHandler(t *testing.T, pool *pgxpool.Pool) http.Handler {
	t.Helper()
	deps := baseDeps(t)
	deps.DB = pool
	deps.Usage = usage.New(pool)
	return New(deps)
}

func postUsage(t *testing.T, h http.Handler, body string, headers map[string]string) (int, map[string]any) {
	t.Helper()
	rec := doRequest(t, h, http.MethodPost, "/v1/usage", []byte(body), headers)
	var out map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("响应不是 JSON：%v（body=%s）", err, rec.Body.String())
	}
	return rec.Code, out
}

func identityHeaders() map[string]string {
	return map[string]string{auth.HeaderOpenID: ownerOpenID, auth.HeaderLabel: "owner-mac"}
}

func TestUsageEndpointReplacesSet(t *testing.T) {
	pool := migratedPool(t)
	h := usageHandler(t, pool)
	idA := makeTeaching(t, pool, "usage 端点教材 A。")
	idB := makeTeaching(t, pool, "usage 端点教材 B。")

	code, body := postUsage(t, h, fmt.Sprintf(
		`{"phase":"injected","events":[{"event_ref":"ev-1","teaching_ids":[%q,%q]}]}`, idA, idB),
		identityHeaders())
	if code != 200 {
		t.Fatalf("状态 = %d，期望 200：%v", code, body)
	}
	if body["ok"] != true || body["applied"] != float64(2) || body["rejected"] != float64(0) {
		t.Errorf("响应 = %v，期望 ok/applied=2/rejected=0", body)
	}

	// 重放同集合：仍 200、applied 相同（幂等）
	code, body = postUsage(t, h, fmt.Sprintf(
		`{"phase":"injected","events":[{"event_ref":"ev-1","teaching_ids":[%q,%q]}]}`, idA, idB),
		identityHeaders())
	if code != 200 || body["applied"] != float64(2) {
		t.Errorf("重放结果 = %d %v", code, body)
	}
	var n int
	if err := pool.QueryRow(context.Background(),
		`SELECT count(*) FROM teaching_usage WHERE event_ref='ev-1'`).Scan(&n); err != nil {
		t.Fatalf("统计失败：%v", err)
	}
	if n != 2 {
		t.Errorf("usage 行数 = %d，期望 2（整体替换）", n)
	}
}

func TestUsageEndpointRejectsUnknownIDs(t *testing.T) {
	pool := migratedPool(t)
	h := usageHandler(t, pool)
	id := makeTeaching(t, pool, "usage 未知 id 教材。")

	code, body := postUsage(t, h, fmt.Sprintf(
		`{"phase":"injected","events":[{"event_ref":"ev-1","teaching_ids":[%q,"k-missing"]}]}`, id),
		identityHeaders())
	if code != 200 {
		t.Fatalf("未知 id 不应报错（静默丢弃 + rejected）：%d %v", code, body)
	}
	if body["applied"] != float64(1) || body["rejected"] != float64(1) {
		t.Errorf("applied/rejected = %v/%v，期望 1/1", body["applied"], body["rejected"])
	}
}

func TestUsageEndpointEmptyClears(t *testing.T) {
	pool := migratedPool(t)
	h := usageHandler(t, pool)
	id := makeTeaching(t, pool, "usage 清空教材。")

	if code, body := postUsage(t, h, fmt.Sprintf(
		`{"phase":"injected","events":[{"event_ref":"ev-1","teaching_ids":[%q]}]}`, id), identityHeaders()); code != 200 {
		t.Fatalf("首次上报失败：%d %v", code, body)
	}
	code, body := postUsage(t, h, `{"phase":"injected","events":[{"event_ref":"ev-1","teaching_ids":[]}]}`, identityHeaders())
	if code != 200 {
		t.Fatalf("清空失败：%d %v", code, body)
	}
	if body["applied"] != float64(0) {
		t.Errorf("applied = %v，期望 0", body["applied"])
	}
	var n int
	if err := pool.QueryRow(context.Background(),
		`SELECT count(*) FROM teaching_usage WHERE event_ref='ev-1'`).Scan(&n); err != nil {
		t.Fatalf("统计失败：%v", err)
	}
	if n != 0 {
		t.Errorf("清空后行数 = %d，期望 0", n)
	}
}

func TestUsageEndpointValidationAndIdentity(t *testing.T) {
	pool := migratedPool(t)
	h := usageHandler(t, pool)

	// 未知 phase → 400 invalid_field
	code, body := postUsage(t, h, `{"phase":"answered","events":[{"event_ref":"ev-1","teaching_ids":[]}]}`, identityHeaders())
	if code != 400 {
		t.Fatalf("未知 phase 状态 = %d，期望 400：%v", code, body)
	}
	if errInfo, _ := body["error"].(map[string]any); errInfo["code"] != "invalid_field" {
		t.Errorf("错误码 = %v，期望 invalid_field", body["error"])
	}

	// body 里带身份字段 → 400 identity_in_body（身份只认请求头）
	code, body = postUsage(t, h, `{"phase":"injected","events":[],"actor_open_id":"ou_test0000000000000000000000000002"}`, identityHeaders())
	if code != 400 {
		t.Fatalf("body 带身份状态 = %d，期望 400", code)
	}
	if errInfo, _ := body["error"].(map[string]any); errInfo["code"] != "identity_in_body" {
		t.Errorf("错误码 = %v，期望 identity_in_body", body["error"])
	}

	// 坏 JSON → 400 bad_request
	if code, _ := postUsage(t, h, `{not json`, identityHeaders()); code != 400 {
		t.Errorf("坏 JSON 状态 = %d，期望 400", code)
	}
}

// 只发 usage 时 rev 不变（SPEC §10 的 rev 语义）。
func TestUsageEndpointDoesNotBumpRev(t *testing.T) {
	pool := migratedPool(t)
	h := usageHandler(t, pool)
	id := makeTeaching(t, pool, "usage rev 判据教材。")

	readRev := func() int {
		var rev int
		if err := pool.QueryRow(context.Background(), `SELECT CAST(value AS INTEGER) FROM ks_meta WHERE key='rev'`).Scan(&rev); err != nil {
			t.Fatalf("读 rev 失败：%v", err)
		}
		return rev
	}
	before := readRev()

	body := fmt.Sprintf(`{"phase":"injected","events":[{"event_ref":"ev-1","teaching_ids":[%q]}]}`, id)
	for i := 0; i < 3; i++ {
		if code, resp := postUsage(t, h, body, identityHeaders()); code != 200 {
			t.Fatalf("第 %d 次上报失败：%d %v", i+1, code, resp)
		}
	}
	if after := readRev(); after != before {
		t.Errorf("连续 usage 后 rev = %d，期望不变（%d）", after, before)
	}
}
