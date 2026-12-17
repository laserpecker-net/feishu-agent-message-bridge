package auth

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"time"
)

// ErrNoSession 表示会话不存在或已过期。
var ErrNoSession = errors.New("no session")

// SessionRepo 是会话的持久化接口；生产用 PG（store 实现），测试用内存。
type SessionRepo interface {
	CreateSession(ctx context.Context, idHash, openID string, createdMS, expiresMS int64, ua string) error
	GetSession(ctx context.Context, idHash string, nowMS int64) (string, error)
	DeleteSession(ctx context.Context, idHash string) error
}

// Sessions 负责发号、校验、算 CSRF。
//
// CSRF 不落库：由 HMAC(key, "csrf:"+sessionID) 派生，双提交校验（cookie 与请求头都要带上）。
// 这样服务重启后已登录用户的 CSRF 仍然有效，也不用多一列。
type Sessions struct {
	Repo SessionRepo
	Key  []byte
	TTL  time.Duration
	Now  func() int64
}

// NewSessions 构造；key 至少 32 字节。
func NewSessions(repo SessionRepo, key []byte, ttl time.Duration) *Sessions {
	return &Sessions{Repo: repo, Key: key, TTL: ttl, Now: func() int64 { return time.Now().UnixMilli() }}
}

// Create 新建会话，返回原始会话 id（只给 cookie）与 CSRF token。
func (s *Sessions) Create(ctx context.Context, openID, ua string) (string, string, error) {
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", "", fmt.Errorf("生成会话 id：%w", err)
	}
	sid := base64.RawURLEncoding.EncodeToString(raw)
	now := s.Now()
	if err := s.Repo.CreateSession(ctx, hashID(sid), openID, now, now+s.TTL.Milliseconds(), ua); err != nil {
		return "", "", err
	}
	return sid, s.CSRF(sid), nil
}

// Resolve 校验会话；过期或不存在都当未登录。
func (s *Sessions) Resolve(ctx context.Context, sid string) (string, error) {
	if sid == "" {
		return "", ErrNoSession
	}
	openID, err := s.Repo.GetSession(ctx, hashID(sid), s.Now())
	if err != nil {
		return "", ErrNoSession
	}
	return openID, nil
}

// Drop 注销。
func (s *Sessions) Drop(ctx context.Context, sid string) error {
	if sid == "" {
		return nil
	}
	return s.Repo.DeleteSession(ctx, hashID(sid))
}

// CSRF 派生该会话的 CSRF token。
func (s *Sessions) CSRF(sid string) string {
	mac := hmac.New(sha256.New, s.Key)
	_, _ = mac.Write([]byte("csrf:" + sid))
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))[:32]
}

func hashID(sid string) string {
	sum := sha256.Sum256([]byte(sid))
	return hex.EncodeToString(sum[:])
}
