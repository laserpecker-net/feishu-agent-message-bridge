package store

import (
	"context"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"

	"feishu.local/console/internal/auth"
)

// 下面三个方法让 *Store 直接满足 auth.SessionRepo（生产会话落地 PG）。
// 会话 id 只存 sha256，库里没有原始 cookie 值。

// CreateSession 写一条会话。
func (s *Store) CreateSession(ctx context.Context, idHash, openID string, createdMS, expiresMS int64, ua string) error {
	_, err := s.pool.Exec(ctx,
		`INSERT INTO session (id, open_id, created_ms, expires_ms, ua) VALUES ($1, $2, $3, $4, $5)`,
		idHash, openID, createdMS, expiresMS, truncate(ua, 200))
	if err != nil {
		return fmt.Errorf("写会话：%w", err)
	}
	return nil
}

// GetSession 读会话；不存在或过期都返回 auth.ErrNoSession。
func (s *Store) GetSession(ctx context.Context, idHash string, nowMS int64) (string, error) {
	var openID string
	err := s.pool.QueryRow(ctx,
		`SELECT open_id FROM session WHERE id = $1 AND expires_ms > $2`, idHash, nowMS).Scan(&openID)
	if errors.Is(err, pgx.ErrNoRows) || err != nil {
		if err != nil && !errors.Is(err, pgx.ErrNoRows) {
			return "", fmt.Errorf("读会话：%w", err)
		}
		return "", auth.ErrNoSession
	}
	return openID, nil
}

// DeleteSession 注销。
func (s *Store) DeleteSession(ctx context.Context, idHash string) error {
	if _, err := s.pool.Exec(ctx, `DELETE FROM session WHERE id = $1`, idHash); err != nil {
		return fmt.Errorf("删会话：%w", err)
	}
	return nil
}

// CreateOAuthState 记一次授权跳转（state → PKCE verifier），一次性使用。
func (s *Store) CreateOAuthState(ctx context.Context, state, verifier, nextURL string, expiresMS int64) error {
	_, err := s.pool.Exec(ctx,
		`INSERT INTO oauth_state (state, verifier, next_url, expires_ms) VALUES ($1, $2, $3, $4)`,
		state, verifier, truncate(nextURL, 500), expiresMS)
	if err != nil {
		return fmt.Errorf("写 oauth_state：%w", err)
	}
	return nil
}

// ConsumeOAuthState 取出并删除（回调只能用一次）；过期或不存在返回 auth.ErrNoSession。
func (s *Store) ConsumeOAuthState(ctx context.Context, state string, nowMS int64) (string, string, error) {
	var verifier, nextURL string
	err := s.pool.QueryRow(ctx,
		`DELETE FROM oauth_state WHERE state = $1 AND expires_ms > $2
         RETURNING verifier, next_url`, state, nowMS).Scan(&verifier, &nextURL)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", "", auth.ErrNoSession
	}
	if err != nil {
		return "", "", fmt.Errorf("消费 oauth_state：%w", err)
	}
	return verifier, nextURL, nil
}

// PurgeExpired 清过期会话与授权状态（启动时与每小时调用）。
func (s *Store) PurgeExpired(ctx context.Context, nowMS int64) error {
	if _, err := s.pool.Exec(ctx, `DELETE FROM session WHERE expires_ms <= $1`, nowMS); err != nil {
		return fmt.Errorf("清过期会话：%w", err)
	}
	if _, err := s.pool.Exec(ctx, `DELETE FROM oauth_state WHERE expires_ms <= $1`, nowMS); err != nil {
		return fmt.Errorf("清过期 oauth_state：%w", err)
	}
	return nil
}

func truncate(value string, limit int) string {
	runes := []rune(value)
	if len(runes) <= limit {
		return value
	}
	return string(runes[:limit])
}
