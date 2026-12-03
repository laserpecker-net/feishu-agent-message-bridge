// Package auth 把请求头里的自报身份变成服务端派生的 Actor（KS-SPEC.md §4.1）。
//
// v1 刻意从简：**不设凭证、不设共享口令、不做签名校验**。客户端在请求头自报本机飞书账号的
// open_id + 机器 label，服务端只做白名单 `(open_id, label)` 配对校验；认证实际由传输层承担
// （云主机只开 22、8477 只绑回环、只能经 SSH 隧道到达）。升级到真凭证时只改这一个包，
// 上层拿到的 Actor 结构不变。
package auth

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strings"
	"sync/atomic"

	"feishu.local/knowledge/internal/config"
)

// 请求头（KS-SPEC.md §4.1）。不用 Authorization：v1 的请求头就是身份本身，没有凭证校验。
const (
	HeaderOpenID      = "X-KS-Open-Id"
	HeaderLabel       = "X-KS-Label"
	HeaderClientReqID = "X-KS-Client-Req-Id"
)

// maxClientReqIDLen 是客户端请求号的长度上限（KS-SPEC.md §5）。
const maxClientReqIDLen = 64

// Actor 是服务端派生出来的身份。上层（policy/teaching/usage）只认这个结构。
type Actor struct {
	OpenID string // 飞书 open_id（ou_…），白名单命中项
	Label  string // 机器短名，白名单命中项
	Name   string // 白名单该行的姓名快照，只用于显示与台账
	Origin string // sha256(open_id + "|" + label)[:12]，服务端算
}

// 身份层错误。调用方用 StatusOf 映射成 HTTP 状态与契约错误码（KS-SPEC.md §5.0）。
var (
	ErrUnauthorized   = errors.New("unauthorized")     // 401：缺头 / 格式非法
	ErrNotAllowed     = errors.New("not_allowed")      // 403：白名单未配对（不回显名单）
	ErrIdentityInBody = errors.New("identity_in_body") // 400：身份只认请求头
)

// StatusOf 把身份层错误映射成（HTTP 状态, 契约错误码）。不是身份错误时返回 (0, "")。
func StatusOf(err error) (status int, code string) {
	switch {
	case errors.Is(err, ErrUnauthorized):
		return http.StatusUnauthorized, "unauthorized"
	case errors.Is(err, ErrNotAllowed):
		return http.StatusForbidden, "not_allowed"
	case errors.Is(err, ErrIdentityInBody):
		return http.StatusBadRequest, "identity_in_body"
	default:
		return 0, ""
	}
}

// OriginOf = sha256(open_id + "|" + label)[:12]（KS-SPEC.md §0/§4.1）。
// 标识"哪台机报的这条 usage"；不是秘密，也不参与认证。
func OriginOf(openID, label string) string {
	sum := sha256.Sum256([]byte(openID + "|" + label))
	return hex.EncodeToString(sum[:])[:12]
}

// Authenticator 是身份中间件的输入：白名单 + 日志。
//
// 白名单用**原子指针**持有：SIGHUP 热载时整体换掉快照，读路径（每个请求）不加锁。
// 这里是"当前生效白名单"的唯一状态源——/healthz 的 allowed_open_ids、请求鉴权都读它。
type Authenticator struct {
	whitelist atomic.Pointer[config.Whitelist]
	logger    *slog.Logger
}

// New 构造 Authenticator。whitelist 为 nil 时等价于空名单（所有请求 403）。
func New(whitelist *config.Whitelist, logger *slog.Logger) *Authenticator {
	a := &Authenticator{logger: logger}
	a.whitelist.Store(whitelist)
	return a
}

// Use 原子替换当前生效的白名单（nil 安全：等价于空名单）。
func (a *Authenticator) Use(whitelist *config.Whitelist) {
	if a == nil {
		return
	}
	a.whitelist.Store(whitelist)
}

// Reload 重新读白名单文件并原子替换（SIGHUP 用）。
//
// 读不到 / 解析失败时**返回错误且不替换**——旧名单继续生效；
// 好过"空名单生效"（那会让所有请求 403，看起来像身份系统挂了）。
func (a *Authenticator) Reload(path string, logger *slog.Logger) error {
	if a == nil {
		return errors.New("Authenticator 未初始化")
	}
	next, err := config.ReloadWhitelist(path, a.currentWhitelist(), logger)
	if err != nil {
		return err
	}
	a.whitelist.Store(next)
	return nil
}

func (a *Authenticator) currentWhitelist() *config.Whitelist {
	if a == nil {
		return nil
	}
	return a.whitelist.Load()
}

// Identify 校验请求头并返回派生身份。
//
// 失败语义（KS-SPEC.md §4.1）：缺头/格式错 → 401 unauthorized；
// `(open_id, label)` 未同时命中白名单 → 403 not_allowed（错误信息不回显名单）。
func (a *Authenticator) Identify(r *http.Request) (Actor, error) {
	rawOpenID := r.Header.Get(HeaderOpenID)
	rawLabel := r.Header.Get(HeaderLabel)

	switch {
	case rawOpenID == "" && rawLabel == "":
		return Actor{}, fmt.Errorf("%w：缺少 %s 与 %s 请求头", ErrUnauthorized, HeaderOpenID, HeaderLabel)
	case rawOpenID == "":
		return Actor{}, fmt.Errorf("%w：缺少 %s 请求头", ErrUnauthorized, HeaderOpenID)
	case rawLabel == "":
		return Actor{}, fmt.Errorf("%w：缺少 %s 请求头", ErrUnauthorized, HeaderLabel)
	}

	// 头值不做 TrimSpace：格式判定必须严格（" ou_xxx" 是非法输入，不是"差不多能用"）
	if err := checkNoCRLF(HeaderOpenID, rawOpenID); err != nil {
		return Actor{}, err
	}
	if err := checkNoCRLF(HeaderLabel, rawLabel); err != nil {
		return Actor{}, err
	}
	if !config.ValidOpenID(rawOpenID) {
		return Actor{}, fmt.Errorf("%w：%s 格式非法（期望 `ou_` + 8..64 位字母数字）", ErrUnauthorized, HeaderOpenID)
	}
	if !config.ValidLabel(rawLabel) {
		return Actor{}, fmt.Errorf("%w：%s 格式非法（期望 `[A-Za-z0-9._-]{1,32}`）", ErrUnauthorized, HeaderLabel)
	}

	entry, ok := a.currentWhitelist().Lookup(rawOpenID, rawLabel)
	if !ok {
		return Actor{}, fmt.Errorf("%w：(open_id, label) 未在白名单里配对（v1 按机器授权；%s/%s 的格式是对的）",
			ErrNotAllowed, rawOpenID, rawLabel)
	}

	return Actor{
		OpenID: entry.OpenID,
		Label:  entry.Label,
		Name:   entry.Name,
		Origin: OriginOf(entry.OpenID, entry.Label),
	}, nil
}

// AllowedOpenID 判断某 open_id 是否在名单里（任一 label 命中即可）。
// 只给 `/healthz` 的 `you_allowed` 用：它回答"我是否还在白名单"，不泄漏名单细节。
func (a *Authenticator) AllowedOpenID(openID string) bool {
	return a.currentWhitelist().HasOpenID(openID)
}

// Whitelist 返回当前生效的白名单（/healthz 的 allowed_open_ids 计数用）。
func (a *Authenticator) Whitelist() *config.Whitelist {
	return a.currentWhitelist()
}

func checkNoCRLF(header, value string) error {
	// 服务端解析头时已经挡掉 CRLF；这里再挡一次是因为"构造请求"的代码路径也可能被复用。
	if strings.ContainsAny(value, "\r\n") {
		return fmt.Errorf("%w：%s 含 CR/LF", ErrUnauthorized, header)
	}
	return nil
}

// ---------- 客户端请求号（只用于日志对齐，不校验不落库） ----------

type clientReqIDKey struct{}

// WithClientReqID 把 X-KS-Client-Req-Id 记进 ctx（超过 64 字符截断，CR/LF 去掉）。
// 值缺失时 ctx 不变。
func WithClientReqID(ctx context.Context, r *http.Request) context.Context {
	id := ClientReqIDFromRequest(r)
	if id == "" {
		return ctx
	}
	return context.WithValue(ctx, clientReqIDKey{}, id)
}

// ClientReqIDFromRequest 取请求头里的客户端请求号（已做长度截断与 CR/LF 清理）。
func ClientReqIDFromRequest(r *http.Request) string {
	if r == nil {
		return ""
	}
	return sanitizeClientReqID(r.Header.Get(HeaderClientReqID))
}

// ClientReqID 从 ctx 取客户端请求号；没有则返回空串。
func ClientReqID(ctx context.Context) string {
	if ctx == nil {
		return ""
	}
	id, _ := ctx.Value(clientReqIDKey{}).(string)
	return id
}

func sanitizeClientReqID(raw string) string {
	raw = strings.Map(func(r rune) rune {
		if r == '\r' || r == '\n' || r == '\t' {
			return -1
		}
		return r
	}, raw)
	raw = strings.TrimSpace(raw)
	if len(raw) > maxClientReqIDLen {
		raw = raw[:maxClientReqIDLen]
	}
	return raw
}

// ---------- Actor 在 ctx 里传递（handler 用） ----------

type actorKey struct{}

// WithActor 把 Actor 放进 ctx。
func WithActor(ctx context.Context, actor Actor) context.Context {
	return context.WithValue(ctx, actorKey{}, actor)
}

// ActorFrom 从 ctx 取 Actor。
func ActorFrom(ctx context.Context) (Actor, bool) {
	if ctx == nil {
		return Actor{}, false
	}
	actor, ok := ctx.Value(actorKey{}).(Actor)
	return actor, ok
}

// ---------- 请求体身份字段纪律（KS-SPEC.md §4.1） ----------

// IdentityBodyKeys 是请求体里**禁止出现**的身份字段：身份只认请求头，避免"两个来源"。
var IdentityBodyKeys = []string{"open_id", "actor_open_id", "origin", "label"}

// OwnerNameBodyKey 是展示字段：出现时**忽略 + 记 warn**，不报 400（不给客户端做版本锁死）。
const OwnerNameBodyKey = "owner_name"

// CheckIdentityInBody 检查已解析的请求体顶层键；命中身份字段返回 ErrIdentityInBody。
func CheckIdentityInBody(body map[string]json.RawMessage) error {
	for _, key := range IdentityBodyKeys {
		if _, ok := body[key]; ok {
			return fmt.Errorf("%w：请求体里不允许出现 %q（身份只认 %s / %s 请求头）",
				ErrIdentityInBody, key, HeaderOpenID, HeaderLabel)
		}
	}
	return nil
}

// HasOwnerNameInBody 判断请求体是否带了 owner_name（调用方 WARN 后忽略）。
func HasOwnerNameInBody(body map[string]json.RawMessage) bool {
	_, ok := body[OwnerNameBodyKey]
	return ok
}

// DecodeObject 把请求体解析成"顶层键 → 原始值"，给 CheckIdentityInBody 用。
func DecodeObject(raw []byte) (map[string]json.RawMessage, error) {
	var body map[string]json.RawMessage
	if err := json.Unmarshal(raw, &body); err != nil {
		return nil, fmt.Errorf("请求体不是 JSON 对象：%w", err)
	}
	if body == nil {
		body = map[string]json.RawMessage{}
	}
	return body, nil
}
