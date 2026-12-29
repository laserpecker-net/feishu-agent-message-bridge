package ks

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const (
	// 与 PRINTOCOL 一致的超时档位：写操作 8s，只读 8s。
	writeTimeout = 8 * time.Second
	readTimeout  = 8 * time.Second
	maxBody      = 64 * 1024
)

// Client 是 KS 的最小客户端。身份走两个请求头，与 KS v1 同口径（无 token）。
type Client struct {
	BaseURL string
	// Label 是控制台在 KS 白名单里的机器标识（每人一行 `<open_id> kb <姓名>`）。
	Label string
	// HTTP 可注入（测试用）。
	HTTP *http.Client
}

// New 构造客户端；BaseURL 形如 http://127.0.0.1:8477。
func New(baseURL, label string) *Client {
	return &Client{
		BaseURL: strings.TrimRight(baseURL, "/"),
		Label:   label,
		HTTP:    &http.Client{Timeout: writeTimeout},
	}
}

// ShareRequest 是一次共享；Owner 决定 KS 侧的归属人。
type ShareRequest struct {
	Owner  string
	Kind   string
	Text   string
	Name   string
	Expose string
	// ReqID 是这次共享的幂等键：同一 outbox 行重试时保持不变，KS 日志可据此对齐。
	ReqID string
}

// Result 是所有 KS 调用的统一结果（错误分类在这里收敛，别处不再判断状态码）。
type Result struct {
	Status    int    `json:"status"`
	ID        string `json:"id,omitempty"`
	Deduped   bool   `json:"deduped,omitempty"`
	ErrorCode string `json:"error_code,omitempty"`
	Detail    string `json:"detail,omitempty"`
	// Retryable 为 true 表示值得退避重试（5xx / 传输错误）。
	Retryable bool `json:"retryable,omitempty"`
	// Stop 为 true 表示"人要去修配置"（401/403），重试没用。
	Stop bool `json:"stop,omitempty"`
}

// OK 表示这次调用成功（含 deduped）。
func (r Result) OK() bool { return r.ErrorCode == "" && r.Status >= 200 && r.Status < 300 }

func (c *Client) client(timeout time.Duration) *http.Client {
	if c.HTTP != nil {
		return &http.Client{Timeout: timeout, Transport: c.HTTP.Transport}
	}
	return &http.Client{Timeout: timeout}
}

func (c *Client) headers(owner string, extra map[string]string) http.Header {
	header := http.Header{}
	header.Set("X-KS-Open-Id", owner)
	header.Set("X-KS-Label", c.Label)
	for key, value := range extra {
		header.Set(key, value)
	}
	return header
}

// Share 共享一条（POST /v1/teachings）。body 里**不带身份**：owner 只由请求头决定。
func (c *Client) Share(ctx context.Context, req ShareRequest) Result {
	body := map[string]any{
		"scope":      "company",
		"kind":       req.Kind,
		"text":       Normalize(req.Text),
		"expose":     req.Expose,
		"confidence": 1.0,
	}
	if req.Name != "" {
		body["name"] = Normalize(req.Name)
	}
	return c.do(ctx, http.MethodPost, "/v1/teachings", req.Owner, body, writeTimeout, req.ReqID,
		func(status int, payload map[string]any) Result {
			return Result{Status: status, ID: stringField(payload, "id"), Deduped: payload["deduped"] == true}
		})
}

// Revoke 撤回一条（POST /v1/teachings/{id}/revoke）。已不存在（404）当成功。
// reqID 与共享一样是重试不变的幂等键。
func (c *Client) Revoke(ctx context.Context, owner, ksID, reqID string) Result {
	path := "/v1/teachings/" + url.PathEscape(ksID) + "/revoke"
	result := c.do(ctx, http.MethodPost, path, owner, nil, writeTimeout, reqID, func(status int, payload map[string]any) Result {
		return Result{Status: status}
	})
	if result.Status == http.StatusNotFound {
		return Result{Status: http.StatusNotFound, ErrorCode: "", Detail: "KS 上已不存在（视为已撤回）"}
	}
	return result
}

// Health 探活（带身份时 KS 会回 you_allowed）。
func (c *Client) Health(ctx context.Context) Result {
	return c.do(ctx, http.MethodGet, "/healthz", "", nil, readTimeout, "", nil)
}

// Report 取团队报告（GET /v1/report）——控制台的复利数字直接用它的口径，不自己算。
func (c *Client) Report(ctx context.Context, owner string, days int) (map[string]any, Result) {
	var payload map[string]any
	result := c.do(ctx, http.MethodGet, fmt.Sprintf("/v1/report?days=%d", days), owner, nil, readTimeout, "",
		func(status int, body map[string]any) Result { payload = body; return Result{Status: status} })
	return payload, result
}

func (c *Client) do(ctx context.Context, method, path, owner string, body any, timeout time.Duration,
	reqID string, onSuccess func(int, map[string]any) Result) Result {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return Result{ErrorCode: "encode_failed", Detail: err.Error()}
		}
		reader = bytes.NewReader(raw)
	}
	request, err := http.NewRequestWithContext(ctx, method, c.BaseURL+path, reader)
	if err != nil {
		return Result{ErrorCode: "request_failed", Detail: err.Error()}
	}
	request.Header = c.headers(owner, nil)
	if reqID != "" {
		request.Header.Set("X-KS-Client-Req-Id", reqID)
	}
	if body != nil {
		request.Header.Set("Content-Type", "application/json; charset=utf-8")
	}
	response, err := c.client(timeout).Do(request)
	if err != nil {
		return Result{ErrorCode: "transport", Detail: err.Error(), Retryable: true}
	}
	defer func() { _ = response.Body.Close() }()
	raw, _ := io.ReadAll(io.LimitReader(response.Body, maxBody))

	status := response.StatusCode
	if status >= 200 && status < 300 {
		payload := map[string]any{}
		_ = json.Unmarshal(raw, &payload)
		result := Result{Status: status}
		if onSuccess != nil {
			result = onSuccess(status, payload)
		}
		return result
	}

	result := Result{Status: status}
	var envelope struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	_ = json.Unmarshal(raw, &envelope)
	result.ErrorCode = envelope.Error.Code
	result.Detail = envelope.Error.Message
	switch {
	case status == http.StatusUnauthorized || status == http.StatusForbidden:
		result.Stop = true
	case status == http.StatusTooManyRequests || status >= 500:
		result.Retryable = true
	}
	return result
}

func stringField(payload map[string]any, key string) string {
	value, ok := payload[key].(string)
	if !ok {
		return ""
	}
	return value
}
