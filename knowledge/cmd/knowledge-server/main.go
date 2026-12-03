// Command knowledge-server 是 KS（Knowledge Service）的进程入口。
//
// 启动顺序（每一步失败都拒绝启动，不半启动）：
//  1. 读配置并校验（KS_LISTEN 必须是回环）；
//  2. 读白名单（缺文件 → 失败，不让进程起来后"全 403"却没人知道为什么）；
//  3. 连 PG、跑 schema 迁移与自检；
//  4. 装配 HTTP（internal/httpapi）并监听；
//  5. 收到 SIGTERM/SIGINT 后优雅退出（先停接收、再关连接池）。
//
// 规范见 KS-SPEC.md；部署与处置见 KS-RUNBOOK.md。
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/buildinfo"
	"feishu.local/knowledge/internal/config"
	"feishu.local/knowledge/internal/db"
	"feishu.local/knowledge/internal/httpapi"
	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/schema"
	"feishu.local/knowledge/internal/search"
	"feishu.local/knowledge/internal/teaching"
	"feishu.local/knowledge/internal/textnorm"
	"feishu.local/knowledge/internal/usage"
)

// version 是产品版本，构建时注入：-ldflags "-X main.version=$(VERSION)"（见 Makefile）。
var version = "dev"

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "knowledge-server: %v\n", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	fs := flag.NewFlagSet("knowledge-server", flag.ContinueOnError)
	showVersion := fs.Bool("version", false, "打印版本、协议主版本与 code_hash 后退出")
	if err := fs.Parse(args); err != nil {
		return err
	}
	// 位置参数没有意义：宁可报错，也不要静默忽略（静默降级会把问题搬到更晚）
	if fs.NArg() > 0 {
		return fmt.Errorf("不接受位置参数：%q", fs.Args())
	}

	if *showVersion {
		fmt.Printf("knowledge-server version=%s api=%s code_hash=%s\n",
			version, buildinfo.APIVersion, buildinfo.CodeHash())
		return nil
	}

	cfg, err := config.Load(nil)
	if err != nil {
		return err
	}

	// 分词/归一化必须与 Python 客户端（客户端会比对 norm_impl_hash）逐行一致：
	// 内嵌语料自检不过就拒绝启动，别放一个"算出的 text_hash 与客户端不同"的服务端出去。
	if err := textnorm.VerifyCorpus(); err != nil {
		return fmt.Errorf("一致性语料自检失败：%w", err)
	}

	// 日志固定 JSON 一行一条（KS-SPEC.md §8）：不含 body / text / 身份头原值
	logger := slog.New(slog.NewJSONHandler(os.Stderr, &slog.HandlerOptions{Level: cfg.LogLevel}))

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()

	// SIGHUP = 重读白名单（改人/移人不重启服务，KS-RUNBOOK §3.3/§3.5）。
	// 注册得越早越好：默认动作是终止进程，注册前收到的 SIGHUP 会直接杀掉 KS。
	hupSignals := make(chan os.Signal, 1)
	signal.Notify(hupSignals, syscall.SIGHUP)
	defer signal.Stop(hupSignals)

	whitelist, err := config.LoadWhitelist(cfg.AllowedOpenIDsFile, logger)
	if err != nil {
		return err
	}
	authn := auth.New(whitelist, logger)
	go watchWhitelistReload(ctx, hupSignals, authn, cfg.AllowedOpenIDsFile, logger)

	pool, err := db.Open(cfg)
	if err != nil {
		return err
	}
	defer pool.Close()

	// 建表 / 迁移 / 自检：失败就拒绝启动（KS-SPEC.md §9"迁移失败 → 拒绝启动"）
	migrateCtx, cancelMigrate := context.WithTimeout(ctx, 60*time.Second)
	err = schema.Migrate(migrateCtx, pool, cfg.BackupDir)
	cancelMigrate()
	if err != nil {
		return fmt.Errorf("schema 自检/迁移失败：%w", err)
	}

	handler := httpapi.New(httpapi.Deps{
		Version:  version,
		CodeHash: buildinfo.CodeHash(),
		// norm_impl_hash = 一致性语料全量 text→tokens 的 sha256（SPEC §6.4），客户端用它比对
		NormImplHash: textnorm.ImplHash(),
		HashAlgo:     schema.HashAlgo,
		Scopes:       cfg.Scopes,
		TenantKey:    cfg.TenantKey,
		Auth:         authn,
		DB:           pool,
		Logger:       logger,
		Usage:        usage.New(pool),
		Metrics:      metrics.New(pool),
		Teaching:     teaching.New(pool),
		Searcher:     search.New(pool),
		RateLimit:    cfg.RateLimit,
	})

	srv := &http.Server{
		Addr:              cfg.Listen,
		Handler:           handler,
		ReadHeaderTimeout: 2 * time.Second,
		ReadTimeout:       5 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    16 << 10,
	}

	logger.Info("startup",
		"version", version,
		"api", buildinfo.APIVersion,
		"code_hash", buildinfo.CodeHash(),
		"listen", cfg.Listen,
		"schema", schema.Version,
		"norm_impl_hash", textnorm.ImplHash(),
		"allowed_open_ids", whitelist.AllowedCount(),
		"pid", os.Getpid(),
	)

	serveErr := make(chan error, 1)
	go func() {
		// ListenAndServe 正常关闭时返回 http.ErrServerClosed
		serveErr <- srv.ListenAndServe()
	}()

	select {
	case err := <-serveErr:
		if err != nil && !errors.Is(err, http.ErrServerClosed) {
			return fmt.Errorf("HTTP 服务退出：%w", err)
		}
		return nil
	case <-ctx.Done():
		logger.Info("shutdown", "reason", "signal")
	}

	// 优雅退出：停止接收新请求（宽限 10s），然后关闭连接池（defer pool.Close）
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := srv.Shutdown(shutdownCtx); err != nil {
		return fmt.Errorf("优雅退出失败：%w", err)
	}
	logger.Info("shutdown", "reason", "done")
	return nil
}

// watchWhitelistReload 处理 SIGHUP：重读 KS_ALLOWED_OPEN_IDS_FILE 并**原子替换**白名单。
//
// 语义：
//   - 成功：新名单立刻生效（adding/removing 一台机不需要重启进程），记 INFO 含人数；
//   - 失败（文件没了/坏了）：**保留旧名单** + 记 ERROR，进程不崩——
//     改错一次文件不该把所有同事挡在门外，也不该让 systemd 反复重启。
func watchWhitelistReload(ctx context.Context, reloads <-chan os.Signal, authn *auth.Authenticator, path string, logger *slog.Logger) {
	for {
		select {
		case <-ctx.Done():
			return
		case <-reloads:
			if err := authn.Reload(path, logger); err != nil {
				logger.Error("白名单 reload 失败：保留旧名单", "file", path, "err", err.Error())
				continue
			}
			allowed := 0
			if current := authn.Whitelist(); current != nil {
				allowed = current.AllowedCount()
			}
			logger.Info("白名单已 reload", "file", path, "allowed_open_ids", allowed)
		}
	}
}
