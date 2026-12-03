package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"feishu.local/knowledge/internal/config"
)

const (
	ownerOpenID = "ou_test0000000000000000000000000001"
	peerOpenID  = "ou_test0000000000000000000000000002"
)

func testLogger() (*slog.Logger, *bytes.Buffer) {
	var buf bytes.Buffer
	return slog.New(slog.NewTextHandler(&buf, nil)), &buf
}

func mustWhitelist(t *testing.T, content string) *config.Whitelist {
	t.Helper()
	logger, _ := testLogger()
	w, err := config.ParseWhitelist(strings.NewReader(content), logger)
	if err != nil {
		t.Fatalf("解析白名单失败：%v", err)
	}
	return w
}

func twoMachineWhitelist(t *testing.T) *config.Whitelist {
	t.Helper()
	return mustWhitelist(t, `
ou_test0000000000000000000000000001  owner-mac   主人
ou_test0000000000000000000000000002  lisi-mac  李四
`)
}

func newAuth(t *testing.T, w *config.Whitelist) *Authenticator {
	t.Helper()
	logger, _ := testLogger()
	return New(w, logger)
}

func request(openID, label string) *http.Request {
	r := httptest.NewRequest(http.MethodPost, "/v1/teachings", nil)
	if openID != "" {
		r.Header.Set(HeaderOpenID, openID)
	}
	if label != "" {
		r.Header.Set(HeaderLabel, label)
	}
	return r
}

func TestIdentifySuccess(t *testing.T) {
	a := newAuth(t, twoMachineWhitelist(t))

	actor, err := a.Identify(request(ownerOpenID, "owner-mac"))
	if err != nil {
		t.Fatalf("合法身份应通过：%v", err)
	}
	if actor.OpenID != ownerOpenID || actor.Label != "owner-mac" || actor.Name != "主人" {
		t.Errorf("Actor 字段不对：%+v", actor)
	}
	if actor.Origin != OriginOf(ownerOpenID, "owner-mac") {
		t.Errorf("Origin = %q，期望 %q", actor.Origin, OriginOf(ownerOpenID, "owner-mac"))
	}
	if len(actor.Origin) != 12 {
		t.Errorf("origin 必须是 sha256 前 12 位十六进制，实际 %q", actor.Origin)
	}
}

func TestIdentifyHeaderNameIsCaseInsensitive(t *testing.T) {
	a := newAuth(t, twoMachineWhitelist(t))

	r := request("", "")
	// 客户端可能小写/混合大小写发头；net/http 会规范化成 X-Ks-Open-Id
	r.Header.Set("x-ks-open-id", ownerOpenID)
	r.Header.Set("X-KS-LABEL", "owner-mac")

	if _, err := a.Identify(r); err != nil {
		t.Fatalf("头名大小写不应影响识别：%v", err)
	}
}

func TestIdentifyUnauthorized(t *testing.T) {
	a := newAuth(t, twoMachineWhitelist(t))

	cases := []struct {
		name   string
		openID string
		label  string
	}{
		{"缺两个头", "", ""},
		{"缺 open_id", "", "owner-mac"},
		{"缺 label", ownerOpenID, ""},
		{"open_id 前缀错", "UR_aaaaaaaaaaaaaaaa", "owner-mac"},
		{"open_id 太短", "ou_aaa", "owner-mac"},
		{"open_id 含非法字符", "ou_aaaa-aaaa", "owner-mac"},
		{"label 含斜杠", ownerOpenID, "owner/mac"},
		{"label 含中文", ownerOpenID, "主人-mac"},
		{"label 太长", ownerOpenID, strings.Repeat("a", 33)},
		{"label 带前导空格", ownerOpenID, " owner-mac"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := a.Identify(request(c.openID, c.label))
			if !errors.Is(err, ErrUnauthorized) {
				t.Fatalf("期望 401 unauthorized，实际：%v", err)
			}
			if status, code := StatusOf(err); status != http.StatusUnauthorized || code != "unauthorized" {
				t.Errorf("StatusOf = (%d,%q)，期望 (401,\"unauthorized\")", status, code)
			}
		})
	}
}

func TestIdentifyNotAllowed(t *testing.T) {
	a := newAuth(t, twoMachineWhitelist(t))

	cases := []struct{ name, openID, label string }{
		{"合法格式但不在名单", "ou_test0000000000000000000000000003", "owner-mac"},
		{"同 open_id 换 label（按机器授权）", ownerOpenID, "another-mac"},
		{"别人的 open_id 用我的 label", peerOpenID, "owner-mac"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := a.Identify(request(c.openID, c.label))
			if !errors.Is(err, ErrNotAllowed) {
				t.Fatalf("期望 403 not_allowed，实际：%v", err)
			}
			if status, code := StatusOf(err); status != http.StatusForbidden || code != "not_allowed" {
				t.Errorf("StatusOf = (%d,%q)，期望 (403,\"not_allowed\")", status, code)
			}
			// 不回显白名单（错误信息里不能出现别的成员）
			if strings.Contains(err.Error(), "lisi-mac") && c.label != "lisi-mac" {
				t.Errorf("错误信息泄漏了白名单内容：%v", err)
			}
		})
	}
}

func TestIdentifyRemovedFromWhitelist(t *testing.T) {
	a := newAuth(t, twoMachineWhitelist(t))
	if _, err := a.Identify(request(peerOpenID, "lisi-mac")); err != nil {
		t.Fatalf("移除前应通过：%v", err)
	}

	// 运维删掉那一行 + reload（= 换一个 Authenticator）后立刻 403
	after := newAuth(t, mustWhitelist(t, "ou_test0000000000000000000000000001  owner-mac   主人\n"))
	_, err := after.Identify(request(peerOpenID, "lisi-mac"))
	if !errors.Is(err, ErrNotAllowed) {
		t.Fatalf("从白名单移除后应 403，实际：%v", err)
	}
}

// SIGHUP 热载：Reload 成功换快照（新机器通过/被删机器 403），失败保留旧快照。
func TestAuthenticatorReload(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "allowed-open-ids")
	if err := os.WriteFile(path, []byte(ownerOpenID+"  owner-mac  张三\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	logger, _ := testLogger()
	wl, err := config.LoadWhitelist(path, logger)
	if err != nil {
		t.Fatalf("加载白名单失败：%v", err)
	}
	a := New(wl, logger)

	if _, err := a.Identify(request(peerOpenID, "lisi-mac")); !errors.Is(err, ErrNotAllowed) {
		t.Fatalf("reload 前 peer 应 403，实际：%v", err)
	}

	// 加机器 + 删旧机器，然后 reload
	if err := os.WriteFile(path, []byte(peerOpenID+"  lisi-mac  李四\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := a.Reload(path, logger); err != nil {
		t.Fatalf("Reload 失败：%v", err)
	}
	actor, err := a.Identify(request(peerOpenID, "lisi-mac"))
	if err != nil {
		t.Fatalf("reload 后新机器应通过：%v", err)
	}
	if actor.Name != "李四" {
		t.Errorf("reload 后姓名快照 = %q，期望 李四", actor.Name)
	}
	if _, err := a.Identify(request(ownerOpenID, "owner-mac")); !errors.Is(err, ErrNotAllowed) {
		t.Error("reload 后被移除的机器应立刻 403")
	}

	// 坏文件：Reload 报错但旧快照仍生效
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := a.Reload(path, logger); err == nil {
		t.Fatal("坏文件 Reload 应报错")
	}
	if _, err := a.Identify(request(peerOpenID, "lisi-mac")); err != nil {
		t.Errorf("Reload 失败后旧名单必须仍然生效：%v", err)
	}
	if got := a.Whitelist().AllowedCount(); got != 1 {
		t.Errorf("Reload 失败后条数 = %d，期望保留 1 条", got)
	}
}

func TestAuthenticatorUseNilSafe(t *testing.T) {
	logger, _ := testLogger()
	a := New(twoMachineWhitelist(t), logger)
	a.Use(nil)
	if _, err := a.Identify(request(ownerOpenID, "owner-mac")); !errors.Is(err, ErrNotAllowed) {
		t.Errorf("Use(nil) 后应等价空名单（403），实际：%v", err)
	}
	var nilAuth *Authenticator
	nilAuth.Use(twoMachineWhitelist(t)) // 不 panic
	if err := nilAuth.Reload("/any", logger); err == nil {
		t.Error("nil Authenticator 的 Reload 应返回错误而不是 panic")
	}
}

func TestIdentifyRejectsCRLFInHeaderValues(t *testing.T) {
	a := newAuth(t, twoMachineWhitelist(t))

	r := request("", "")
	// 绕过 Header.Set：直接塞原始值，模拟"构造请求"的代码路径
	r.Header[http.CanonicalHeaderKey(HeaderOpenID)] = []string{ownerOpenID + "\r\nX-Evil: 1"}
	r.Header.Set(HeaderLabel, "owner-mac")

	_, err := a.Identify(r)
	if !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("含 CRLF 的头值必须 401，实际：%v", err)
	}
}

func TestOriginStableAndDistinct(t *testing.T) {
	first := OriginOf(ownerOpenID, "owner-mac")
	for i := 0; i < 5; i++ {
		if got := OriginOf(ownerOpenID, "owner-mac"); got != first {
			t.Fatalf("origin 必须稳定：%q != %q", got, first)
		}
	}
	if OriginOf(ownerOpenID, "owner-mac") == OriginOf(ownerOpenID, "owner-mac-2") {
		t.Error("同一人的两台机 origin 必须不同（区分机器）")
	}
	if OriginOf(ownerOpenID, "owner-mac") == OriginOf(peerOpenID, "owner-mac") {
		t.Error("不同 open_id 同 label 的 origin 必须不同")
	}
	if len(first) != 12 {
		t.Errorf("origin 长度 = %d，期望 12", len(first))
	}
	// 不能是"可逆拼串"：origin 里不应出现明文 open_id
	if strings.Contains(first, "ou_") {
		t.Errorf("origin 不应含明文 open_id：%q", first)
	}
}

func TestWhitelistAccessors(t *testing.T) {
	a := newAuth(t, twoMachineWhitelist(t))

	if !a.AllowedOpenID(ownerOpenID) || !a.AllowedOpenID(peerOpenID) {
		t.Error("名单内 open_id 的 AllowedOpenID 应为 true")
	}
	if a.AllowedOpenID("ou_test0000000000000000000000000003") {
		t.Error("名单外 open_id 的 AllowedOpenID 应为 false")
	}
	if a.AllowedOpenID("") {
		t.Error("空 open_id 的 AllowedOpenID 应为 false")
	}
	if got := a.Whitelist().AllowedCount(); got != 2 {
		t.Errorf("allowed_open_ids 计数 = %d，期望 2", got)
	}

	// nil 身份组件：等价空名单
	var nilAuth *Authenticator
	if nilAuth.AllowedOpenID(ownerOpenID) {
		t.Error("nil Authenticator 不应允许任何 open_id")
	}
	if got := nilAuth.Whitelist(); got != nil {
		t.Errorf("nil Authenticator.Whitelist() = %v", got)
	}
	empty := New(nil, nil)
	if _, err := empty.Identify(request(ownerOpenID, "owner-mac")); !errors.Is(err, ErrNotAllowed) {
		t.Errorf("空名单应 403，实际：%v", err)
	}
}

func TestClientReqID(t *testing.T) {
	r := request(ownerOpenID, "owner-mac")
	r.Header.Set(HeaderClientReqID, "  abc-123  ")
	ctx := WithClientReqID(context.Background(), r)
	if got := ClientReqID(ctx); got != "abc-123" {
		t.Errorf("ClientReqID = %q，期望 abc-123（去首尾空白）", got)
	}
	if got := ClientReqIDFromRequest(r); got != "abc-123" {
		t.Errorf("ClientReqIDFromRequest = %q", got)
	}

	// 超长截断到 64
	long := strings.Repeat("x", 100)
	r.Header.Set(HeaderClientReqID, long)
	if got := ClientReqIDFromRequest(r); len(got) != maxClientReqIDLen || got != long[:maxClientReqIDLen] {
		t.Errorf("超长请求号应截断到 %d，实际长度 %d", maxClientReqIDLen, len(got))
	}

	// CR/LF 去掉
	r.Header.Set(HeaderClientReqID, "a\r\nb")
	if got := ClientReqIDFromRequest(r); strings.ContainsAny(got, "\r\n") {
		t.Errorf("请求号不应含 CR/LF：%q", got)
	}

	// 缺失：ctx 不变、取值空串
	r2 := request(ownerOpenID, "owner-mac")
	base := context.Background()
	if got := WithClientReqID(base, r2); got != base {
		t.Error("缺失请求号时 ctx 不应被改写")
	}
	if got := ClientReqID(base); got != "" {
		t.Errorf("空 ctx 的 ClientReqID = %q", got)
	}
	// nil 安全
	if got := ClientReqIDFromRequest(nil); got != "" {
		t.Errorf("nil request 的 ClientReqIDFromRequest = %q", got)
	}
	if got := ClientReqID(nil); got != "" {
		t.Errorf("nil ctx 的 ClientReqID = %q", got)
	}
}

func TestActorContext(t *testing.T) {
	actor := Actor{OpenID: ownerOpenID, Label: "owner-mac", Name: "主人", Origin: OriginOf(ownerOpenID, "owner-mac")}
	ctx := WithActor(context.Background(), actor)
	got, ok := ActorFrom(ctx)
	if !ok || got != actor {
		t.Fatalf("ActorFrom = %+v, ok=%v", got, ok)
	}
	if _, ok := ActorFrom(context.Background()); ok {
		t.Error("空 ctx 不应有 Actor")
	}
}

func TestCheckIdentityInBody(t *testing.T) {
	for _, key := range IdentityBodyKeys {
		body := map[string]json.RawMessage{key: json.RawMessage(`"x"`)}
		err := CheckIdentityInBody(body)
		if !errors.Is(err, ErrIdentityInBody) {
			t.Fatalf("body 里出现 %q 必须 400 identity_in_body，实际：%v", key, err)
		}
		if status, code := StatusOf(err); status != http.StatusBadRequest || code != "identity_in_body" {
			t.Errorf("StatusOf = (%d,%q)，期望 (400,\"identity_in_body\")", status, code)
		}
	}

	// owner_name 只是展示字段：不报 400，但要能被识别出来（调用方 WARN 后忽略）
	body := map[string]json.RawMessage{OwnerNameBodyKey: json.RawMessage(`"主人"`)}
	if err := CheckIdentityInBody(body); err != nil {
		t.Fatalf("owner_name 不应导致 400：%v", err)
	}
	if !HasOwnerNameInBody(body) {
		t.Error("HasOwnerNameInBody 应为 true")
	}

	if err := CheckIdentityInBody(map[string]json.RawMessage{"text": json.RawMessage(`"x"`)}); err != nil {
		t.Fatalf("正常 body 不应报错：%v", err)
	}
	if HasOwnerNameInBody(map[string]json.RawMessage{"text": json.RawMessage(`"x"`)}) {
		t.Error("没 owner_name 时 HasOwnerNameInBody 应为 false")
	}
}

func TestDecodeObject(t *testing.T) {
	body, err := DecodeObject([]byte(`{"scope":"company","kind":"fact"}`))
	if err != nil {
		t.Fatalf("解析失败：%v", err)
	}
	if len(body) != 2 {
		t.Errorf("len(body) = %d，期望 2", len(body))
	}

	if _, err := DecodeObject([]byte(`not json`)); err == nil {
		t.Error("坏 JSON 应报错")
	}
	if body, err := DecodeObject([]byte(`null`)); err != nil || len(body) != 0 {
		t.Errorf("null 请求体应解析成空对象：%v, %v", body, err)
	}
}

func TestStatusOfUnknownError(t *testing.T) {
	if status, code := StatusOf(errors.New("别的错误")); status != 0 || code != "" {
		t.Errorf("非身份错误应返回 (0,\"\")，实际 (%d,%q)", status, code)
	}
}
