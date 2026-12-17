package auth

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func fakeFeishu(t *testing.T, tokenStatus int, tokenBody string) (*OAuth, *httptest.Server) {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("/token", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("换 token 必须是 POST，得到 %s", r.Method)
		}
		if got := r.Header.Get("Content-Type"); !strings.HasPrefix(got, "application/x-www-form-urlencoded") {
			t.Errorf("Content-Type=%q", got)
		}
		if err := r.ParseForm(); err != nil {
			t.Errorf("表单解析失败：%v", err)
		}
		for _, key := range []string{"grant_type", "client_id", "client_secret", "code", "redirect_uri"} {
			if r.PostForm.Get(key) == "" {
				t.Errorf("换 token 请求缺参数 %s", key)
			}
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(tokenStatus)
		_, _ = w.Write([]byte(tokenBody))
	})
	mux.HandleFunc("/userinfo", func(w http.ResponseWriter, r *http.Request) {
		if got := r.Header.Get("Authorization"); got != "Bearer u-1" {
			t.Errorf("userinfo Authorization=%q", got)
		}
		_, _ = w.Write([]byte(`{"code":0,"data":{"open_id":"ou_test","name":"测试同学"}}`))
	})
	server := httptest.NewServer(mux)
	t.Cleanup(server.Close)
	oauth := &OAuth{
		AppID: "cli_test", AppSecret: "secret-value", Redirect: "https://kb.example.com/auth/callback",
		Authorize: server.URL + "/authorize", Token: server.URL + "/token",
		UserInfo: server.URL + "/userinfo", HTTPClient: server.Client(),
	}
	return oauth, server
}

func TestExchangeSuccess(t *testing.T) {
	oauth, _ := fakeFeishu(t, 200, `{"access_token":"u-1","expires_in":7200}`)
	identity, err := oauth.Exchange(context.Background(), "code-1", "verifier-1")
	if err != nil {
		t.Fatalf("Exchange：%v", err)
	}
	if identity.OpenID != "ou_test" || identity.Name != "测试同学" {
		t.Fatalf("identity=%+v", identity)
	}
}

func TestExchangeUpstreamErrorDoesNotLeakSecret(t *testing.T) {
	oauth, _ := fakeFeishu(t, 400, `{"code":20002,"error":"invalid_grant","error_description":"code 已用过"}`)
	_, err := oauth.Exchange(context.Background(), "bad", "v")
	if err == nil {
		t.Fatal("上游 400 时必须报错")
	}
	message := err.Error()
	if !strings.Contains(message, "400") || !strings.Contains(message, "invalid_grant") {
		t.Fatalf("错误要说清状态与原因：%s", message)
	}
	if strings.Contains(message, "secret-value") || strings.Contains(message, "u-1") {
		t.Fatalf("错误里不许出现 secret/token：%s", message)
	}
}

func TestExchangeRejectsBadJSON(t *testing.T) {
	oauth, _ := fakeFeishu(t, 200, `<html>not json</html>`)
	if _, err := oauth.Exchange(context.Background(), "c", "v"); err == nil {
		t.Fatal("非 JSON 响应必须报错")
	}
}

func TestAuthorizeURLHasStateAndNoPKCE(t *testing.T) {
	// 2026-12-08：飞书对我们发的 S256 challenge 判失败（400 invalid_grant），机密客户端不走 PKCE。
	oauth := NewOAuth("cli_x", "s", "https://kb.example.com/auth/callback", "contact:user.base:readonly")
	link := oauth.AuthorizeURL("state-1")
	for _, want := range []string{"client_id=cli_x", "state=state-1",
		"redirect_uri=https%3A%2F%2Fkb.example.com%2Fauth%2Fcallback"} {
		if !strings.Contains(link, want) {
			t.Fatalf("授权链接缺 %q：%s", want, link)
		}
	}
	for _, banned := range []string{"code_challenge", "code_verifier"} {
		if strings.Contains(link, banned) {
			t.Fatalf("不该再带 %s：%s", banned, link)
		}
	}
}

func TestCodeChallengeIsS256(t *testing.T) {
	// RFC 7636 附录 B 的示例向量。
	if got := CodeChallenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"); got != "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM" {
		t.Fatalf("S256 challenge 不对：%s", got)
	}
}

func TestUserInfoNonZeroCode(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/token", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"access_token":"u-1"}`))
	})
	mux.HandleFunc("/userinfo", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(`{"code":20010,"msg":"用户没有应用的使用权限"}`))
	})
	server := httptest.NewServer(mux)
	defer server.Close()
	oauth := &OAuth{AppID: "a", AppSecret: "b", Redirect: "r", Token: server.URL + "/token",
		UserInfo: server.URL + "/userinfo", HTTPClient: server.Client()}
	_, err := oauth.Exchange(context.Background(), "c", "v")
	if err == nil || !strings.Contains(err.Error(), "20010") {
		t.Fatalf("应把飞书错误码带出来：%v", err)
	}
}

var _ = json.Marshal
