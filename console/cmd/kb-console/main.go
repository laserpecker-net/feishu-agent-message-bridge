// kb-console：个人知识库控制台服务端。
//
// 两个监听器同时跑（spec §14）：
//   - 公网：只服务浏览器与登录，设备 API 在这里是 404；
//   - 内网：额外承载 /v1/* 设备 API（bridge 从这条路上来同步与汇报）。
//
// 任一监听器起不来就整体退出——半个服务在跑比明着失败更难查（AGENTS.md §1）。
package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/console/internal/auth"
	"feishu.local/console/internal/config"
	"feishu.local/console/internal/httpapi"
	"feishu.local/console/internal/ks"
	"feishu.local/console/internal/schema"
	"feishu.local/console/internal/store"
	"feishu.local/console/internal/web"
)

const (
	shutdownTimeout = 15 * time.Second
	startupTimeout  = 10 * time.Second
	purgeInterval   = time.Hour
	outboxInterval  = 5 * time.Second
	// ksLabel 是控制台在 KS 白名单里的机器标识：每人一行 `<open_id> kb <姓名>`。
	ksLabel = "kb"
)

func main() {
	if err := run(); err != nil {
		slog.Error("kb-console 启动失败", "err", err)
		os.Exit(1)
	}
}

func run() error {
	cfg, err := config.Load()
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), startupTimeout)
	defer cancel()

	pool, err := pgxpool.New(ctx, cfg.DSN)
	if err != nil {
		return fmt.Errorf("连数据库：%w（检查 KB_DSN 与 pg 是否在跑）", err)
	}
	defer pool.Close()
	if err := pool.Ping(ctx); err != nil {
		return fmt.Errorf("数据库 ping 失败：%w（检查 /var/run/postgresql 的 socket 与 peer 认证）", err)
	}
	if err := schema.Migrate(ctx, pool); err != nil {
		return err
	}

	st := store.New(pool)
	ksClient := ks.New(cfg.KSAddr, ksLabel)
	outbox := &ks.Worker{Repo: outboxAdapter{st: st}, Client: ksClient, Logger: slog.Default()}
	sessions := auth.NewSessions(st, sessionKey(cfg.OAuthSecret),
		time.Duration(cfg.SessionTTLHours)*time.Hour)

	deps := httpapi.Deps{
		DBHealthy: func() bool {
			pingCtx, pingCancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer pingCancel()
			return pool.Ping(pingCtx) == nil
		},
		KSHealthy: func() bool {
			healthCtx, healthCancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer healthCancel()
			return ksClient.Health(healthCtx).OK()
		},
		Login:     st,
		Sessions:  sessions,
		Items:     st,
		ItemsRepo: st,
		Devices:   st,
		Tasks:     st,
		KSReport: func(ctx context.Context, owner string, days int) (map[string]any, error) {
			payload, result := ksClient.Report(ctx, owner, days)
			if !result.OK() {
				return nil, fmt.Errorf("KS 报告不可用（%s）", result.ErrorCode)
			}
			return payload, nil
		},
		SecureCookie: cfg.CookieSecure,
	}

	if cfg.OAuthAppID != "" && cfg.OAuthSecret != "" && cfg.OAuthRedirect != "" {
		deps.OAuth = auth.NewOAuth(cfg.OAuthAppID, cfg.OAuthSecret, cfg.OAuthRedirect, cfg.OAuthScope)
	} else {
		slog.Warn("未配置飞书 OAuth（KB_OAUTH_APP_ID / SECRET / REDIRECT），登录路由会返回 503")
	}
	if cfg.AllowedMachinesFile != "" {
		machines, err := auth.LoadMachines(cfg.AllowedMachinesFile)
		if err != nil {
			return fmt.Errorf("加载机器名单：%w", err)
		}
		deps.Machines = machines
	} else {
		slog.Warn("未配置 KB_ALLOWED_MACHINES_FILE：设备同步接口会被禁用（403）")
	}
	if cfg.AllowedOpenIDsFile != "" {
		allowed, err := auth.LoadAllowed(cfg.AllowedOpenIDsFile)
		if err != nil {
			return fmt.Errorf("加载允许登录名单：%w", err)
		}
		deps.Allowed = allowed
	} else {
		slog.Warn("未配置 KB_ALLOWED_OPEN_IDS_FILE：登录会被拒绝（名单为空）")
	}

	useTLS := cfg.TLSCert != "" && cfg.TLSKey != ""
	slog.Info("kb-console 启动", "version", httpapi.Version, "mode", cfg.Mode,
		"public", cfg.PublicAddr, "internal", cfg.InternalAddr, "tls", useTLS,
		"allowed_people", allowedCount(deps.Allowed))

	public := &http.Server{
		Addr:              cfg.PublicAddr,
		Handler:           httpapi.New(cfg, deps),
		ReadHeaderTimeout: 10 * time.Second,
	}
	internal := &http.Server{
		Addr:              cfg.InternalAddr,
		Handler:           httpapi.NewDevice(cfg, deps),
		ReadHeaderTimeout: 10 * time.Second,
	}
	servers := []*http.Server{public, internal}
	if cfg.ACMEAddr != "" {
		servers = append(servers, &http.Server{
			Addr:              cfg.ACMEAddr,
			Handler:           web.ACMEHandler(cfg.ACMEDir),
			ReadHeaderTimeout: 10 * time.Second,
		})
	}

	errCh := make(chan error, len(servers))
	for index, srv := range servers {
		name := "internal"
		if index == 0 {
			name = "public"
		} else if index == 2 {
			name = "acme"
		}
		name, srv := name, srv
		go func() {
			var err error
			if name == "public" && useTLS {
				err = srv.ListenAndServeTLS(cfg.TLSCert, cfg.TLSKey)
			} else {
				err = srv.ListenAndServe()
			}
			if err != nil && !errors.Is(err, http.ErrServerClosed) {
				errCh <- fmt.Errorf("%s 监听 %s 失败：%w", name, srv.Addr, err)
			}
		}()
	}

	purgeStop := make(chan struct{})
	go purgeLoop(st, purgeStop)
	defer close(purgeStop)

	workerCtx, workerCancel := context.WithCancel(context.Background())
	go outbox.Run(workerCtx, outboxInterval)
	defer workerCancel()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	var runErr error
	for {
		select {
		case err := <-errCh:
			runErr = err
		case sig := <-sigCh:
			if sig == syscall.SIGHUP {
				// 改名单不用重启：kill -HUP <pid> 重读。
				if err := deps.Allowed.Reload(); err != nil {
					slog.Error("重载允许名单失败，保留旧名单", "err", err)
				} else {
					slog.Info("允许名单已重载", "allowed_people", deps.Allowed.Len())
				}
				continue
			}
			slog.Info("收到退出信号，开始优雅收尾", "signal", sig.String())
		}
		break
	}

	shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer shutdownCancel()
	for _, srv := range servers {
		if err := srv.Shutdown(shutdownCtx); err != nil {
			slog.Warn("监听器收尾不干净", "addr", srv.Addr, "err", err)
		}
	}
	return runErr
}

// sessionKey 从应用密钥派生：换应用/换密钥时旧会话全部失效，这是想要的行为。
// 未配置密钥（本地 dev）时用随机值，重启即失效。
func sessionKey(oauthSecret string) []byte {
	if oauthSecret == "" {
		raw := make([]byte, 32)
		_, _ = rand.Read(raw)
		return raw
	}
	sum := sha256.Sum256([]byte("kb-session-key:" + oauthSecret))
	return sum[:]
}

// outboxAdapter 把 store 的行类型转成 ks 包的类型（两个包都不互相依赖）。
type outboxAdapter struct{ st *store.Store }

func (a outboxAdapter) DueOutbox(ctx context.Context, nowMS int64, limit int) ([]ks.OutboxRow, error) {
	rows, err := a.st.DueOutbox(ctx, nowMS, limit)
	if err != nil {
		return nil, err
	}
	out := make([]ks.OutboxRow, 0, len(rows))
	for _, row := range rows {
		out = append(out, ks.OutboxRow{
			ID: row.ID, ItemID: row.ItemID, Op: row.Op, Payload: row.Payload, Attempts: row.Attempts,
		})
	}
	return out, nil
}

func (a outboxAdapter) CompleteShare(ctx context.Context, outboxID, itemID, ksID string, nowMS int64) error {
	return a.st.CompleteShare(ctx, outboxID, itemID, ksID, nowMS)
}

func (a outboxAdapter) CompleteRevoke(ctx context.Context, outboxID, itemID string) error {
	return a.st.CompleteRevoke(ctx, outboxID, itemID)
}

func (a outboxAdapter) FailOutbox(ctx context.Context, outboxID, itemID, lastError string,
	attempts, nextAtMS int64, permanent bool) error {
	return a.st.FailOutbox(ctx, outboxID, itemID, lastError, attempts, nextAtMS, permanent)
}

func allowedCount(allowed *auth.AllowedOpenIDs) int {
	if allowed == nil {
		return 0
	}
	return allowed.Len()
}

func purgeLoop(st *store.Store, stop <-chan struct{}) {
	ticker := time.NewTicker(purgeInterval)
	defer ticker.Stop()
	for {
		select {
		case <-stop:
			return
		case now := <-ticker.C:
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			if err := st.PurgeExpired(ctx, now.UnixMilli()); err != nil {
				slog.Warn("清过期会话失败", "err", err)
			}
			cancel()
		}
	}
}
