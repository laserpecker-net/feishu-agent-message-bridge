// Package auth 负责"人"的身份：飞书扫码登录、会话、CSRF、允许名单。
//
// 端点按飞书当前文档（2026-12）：
//   - 授权页   https://accounts.feishu.cn/open-apis/authen/v1/authorize（client_id + PKCE）
//   - 换 token https://accounts.feishu.cn/oauth/v3/token（form-urlencoded，code + client_secret + code_verifier）
//   - 用户信息 https://open.feishu.cn/open-apis/authen/v1/user_info（Bearer user_access_token）
//
// 端点可注入，测试用 httptest 假飞书；生产不要改。
package auth

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// 飞书默认端点。
const (
	DefaultAuthorizeURL  = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
	DefaultTokenURL      = "https://accounts.feishu.cn/oauth/v3/token"
	DefaultUserInfoURL   = "https://open.feishu.cn/open-apis/authen/v1/user_info"
	defaultHTTPTimeout   = 8 * time.Second
	maxOAuthResponseSize = 64 * 1024
)

// Identity 是登录后我们能确定的两件事。
type Identity struct {
	OpenID string
	Name   string
}

// OAuth 是飞书 OAuth 客户端（自建应用的授权码 + PKCE）。
type OAuth struct {
	AppID      string
	AppSecret  string
	Redirect   string
	Scope      string
	Authorize  string
	Token      string
	UserInfo   string
	HTTPClient *http.Client
}

// NewOAuth 用默认端点构造；AppID/Secret/Redirect 来自环境（0600 的 env 文件）。
func NewOAuth(appID, appSecret, redirect, scope string) *OAuth {
	return &OAuth{
		AppID: appID, AppSecret: appSecret, Redirect: redirect, Scope: scope,
		Authorize: DefaultAuthorizeURL, Token: DefaultTokenURL, UserInfo: DefaultUserInfoURL,
		HTTPClient: &http.Client{Timeout: defaultHTTPTimeout},
	}
}

// AuthorizeURL 拼授权页地址。
//
// 不用 PKCE：飞书对"带 client_secret 的机密客户端"不要求 PKCE，而 2026-12-08 实测
// 我们的 S256 challenge 被飞书判为 "PKCE code challenge failed"（换 token 400 invalid_grant）。
// 机密客户端的换 token 请求本身带 client_secret，CSRF 由一次性 state 兜底。
func (o *OAuth) AuthorizeURL(state string) string {
	values := url.Values{}
	values.Set("client_id", o.AppID)
	values.Set("redirect_uri", o.Redirect)
	values.Set("state", state)
	if o.Scope != "" {
		values.Set("scope", o.Scope)
	}
	return o.Authorize + "?" + values.Encode()
}

type tokenResponse struct {
	Code        *int   `json:"code"`
	Msg         string `json:"msg"`
	AccessToken string `json:"access_token"`
	Error       string `json:"error"`
	Description string `json:"error_description"`
}

type userInfoResponse struct {
	Code int    `json:"code"`
	Msg  string `json:"msg"`
	Data struct {
		OpenID string `json:"open_id"`
		Name   string `json:"name"`
	} `json:"data"`
}

// Exchange 用授权码换 user_access_token，再取 open_id 与姓名。
// 错误里只说状态码与飞书给出的 message，**绝不回显 token/secret**。
func (o *OAuth) Exchange(ctx context.Context, code, codeVerifier string) (Identity, error) {
	form := url.Values{}
	form.Set("grant_type", "authorization_code")
	form.Set("client_id", o.AppID)
	form.Set("client_secret", o.AppSecret)
	form.Set("code", code)
	form.Set("redirect_uri", o.Redirect)
	if codeVerifier != "" {
		form.Set("code_verifier", codeVerifier)
	}

	request, err := http.NewRequestWithContext(ctx, http.MethodPost, o.Token,
		strings.NewReader(form.Encode()))
	if err != nil {
		return Identity{}, fmt.Errorf("构造换 token 请求：%w", err)
	}
	request.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	response, err := o.client().Do(request)
	if err != nil {
		return Identity{}, fmt.Errorf("请求飞书换 token：%w", err)
	}
	defer func() { _ = response.Body.Close() }()
	body, err := io.ReadAll(io.LimitReader(response.Body, maxOAuthResponseSize))
	if err != nil {
		return Identity{}, fmt.Errorf("读飞书换 token 响应：%w", err)
	}
	var token tokenResponse
	if err := json.Unmarshal(body, &token); err != nil {
		return Identity{}, fmt.Errorf("飞书换 token 返回不是 JSON（HTTP %d）", response.StatusCode)
	}
	if response.StatusCode != http.StatusOK || token.AccessToken == "" {
		parts := make([]string, 0, 3)
		if token.Error != "" {
			parts = append(parts, token.Error)
		}
		if token.Description != "" && token.Description != token.Error {
			parts = append(parts, token.Description)
		}
		if token.Msg != "" && token.Msg != token.Description {
			parts = append(parts, token.Msg)
		}
		reason := strings.Join(parts, "；")
		if reason == "" && token.Code != nil {
			reason = fmt.Sprintf("code=%d", *token.Code)
		}
		return Identity{}, fmt.Errorf("飞书换 token 失败（HTTP %d）：%s", response.StatusCode, reason)
	}

	infoRequest, err := http.NewRequestWithContext(ctx, http.MethodGet, o.UserInfo, nil)
	if err != nil {
		return Identity{}, fmt.Errorf("构造取用户信息请求：%w", err)
	}
	infoRequest.Header.Set("Authorization", "Bearer "+token.AccessToken)
	infoResponse, err := o.client().Do(infoRequest)
	if err != nil {
		return Identity{}, fmt.Errorf("请求飞书用户信息：%w", err)
	}
	defer func() { _ = infoResponse.Body.Close() }()
	infoBody, err := io.ReadAll(io.LimitReader(infoResponse.Body, maxOAuthResponseSize))
	if err != nil {
		return Identity{}, fmt.Errorf("读飞书用户信息响应：%w", err)
	}
	var info userInfoResponse
	if err := json.Unmarshal(infoBody, &info); err != nil {
		return Identity{}, fmt.Errorf("飞书用户信息返回不是 JSON（HTTP %d）", infoResponse.StatusCode)
	}
	if info.Code != 0 || info.Data.OpenID == "" {
		return Identity{}, fmt.Errorf("飞书用户信息不可用（HTTP %d, code=%d）：%s",
			infoResponse.StatusCode, info.Code, info.Msg)
	}
	return Identity{OpenID: info.Data.OpenID, Name: info.Data.Name}, nil
}

func (o *OAuth) client() *http.Client {
	if o.HTTPClient != nil {
		return o.HTTPClient
	}
	return &http.Client{Timeout: defaultHTTPTimeout}
}

// CodeChallenge 由 code_verifier 算 S256 challenge（RFC 7636）。
func CodeChallenge(verifier string) string {
	sum := sha256.Sum256([]byte(verifier))
	return base64.RawURLEncoding.EncodeToString(sum[:])
}
