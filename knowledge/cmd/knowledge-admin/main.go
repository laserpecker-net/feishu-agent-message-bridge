// Command knowledge-admin 是 KS 的离线 / 运维 CLI（KS-IMPLEMENTATION.md §9）。
//
// 子命令：
//
//	--offline migrate   建表与迁移（必须停 KS：执行期持 pg_advisory_lock）
//	--offline purge     维护作业（清 usage / 清撤回正文 / 孤儿巡检 / 快照 / VACUUM）
//	backup              备份（pg_dump -Fc；可与 KS 并存）
//	status              读 /healthz（等价 curl，给运维脚本与 doctor 用）
//	report [--days N]   读只读连接出报告（可与 KS 并存）
//
// 身份在配置（KS_ALLOWED_OPEN_IDS_FILE）里，**没有**任何 CLI 需要密钥/口令。
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/backup"
	"feishu.local/knowledge/internal/config"
	"feishu.local/knowledge/internal/db"
	"feishu.local/knowledge/internal/maintenance"
	"feishu.local/knowledge/internal/metrics"
	"feishu.local/knowledge/internal/schema"
)

// version 是产品版本，构建时注入：-ldflags "-X main.version=$(VERSION)"。
var version = "dev"

// 退出码：0 成功 / 1 执行失败 / 2 用法错误（与仓库既有 0/2/4 约定不冲突：admin 不用 4）。
const (
	exitOK    = 0
	exitFail  = 1
	exitUsage = 2
)

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("knowledge-admin", flag.ContinueOnError)
	fs.SetOutput(stderr)
	showVersion := fs.Bool("version", false, "打印版本后退出")
	offline := fs.Bool("offline", false, "离线子命令（migrate/purge）必须带；此时 KS 必须已停")
	if err := fs.Parse(args); err != nil {
		if err == flag.ErrHelp {
			return exitOK
		}
		return exitUsage
	}
	if *showVersion {
		fmt.Fprintf(stdout, "knowledge-admin version=%s\n", version)
		return exitOK
	}

	rest := fs.Args()
	if len(rest) == 0 {
		return usage(stderr, "缺少子命令")
	}
	sub, subArgs := rest[0], rest[1:]
	if sub == "help" {
		fmt.Fprintln(stdout, usageText)
		return exitOK
	}

	// 子命令自己的 flag（Go 的 flag 遇到子命令名就停止解析，所以必须分开一轮）
	subFS := flag.NewFlagSet(sub, flag.ContinueOnError)
	subFS.SetOutput(stderr)
	days := subFS.Int("days", metrics.DefaultDays, "report 的统计窗口（天）")
	outDir := subFS.String("out", "", "backup 输出目录（默认 KS_BACKUP_DIR）")
	baseURL := subFS.String("base-url", "", "status 访问的地址（默认 http://<KS_LISTEN>）")
	openID := subFS.String("open-id", "", "status 时可带：让 /healthz 额外回答 you_allowed")
	if err := subFS.Parse(subArgs); err != nil {
		if err == flag.ErrHelp {
			return exitOK
		}
		return exitUsage
	}
	if subFS.NArg() > 0 {
		return usage(stderr, fmt.Sprintf("子命令 %s 不接受位置参数：%v", sub, subFS.Args()))
	}
	allowedFlags := map[string]map[string]bool{
		"migrate": {}, "purge": {},
		"backup": {"out": true},
		"status": {"base-url": true, "open-id": true},
		"report": {"days": true},
	}
	if allowed, ok := allowedFlags[sub]; ok {
		badFlag := ""
		subFS.Visit(func(f *flag.Flag) {
			if !allowed[f.Name] {
				badFlag = f.Name
			}
		})
		if badFlag != "" {
			return usage(stderr, fmt.Sprintf("子命令 %s 不支持 --%s", sub, badFlag))
		}
	}

	switch sub {
	case "migrate", "purge":
		if !*offline {
			return usage(stderr, sub+" 必须带 --offline（会写 schema/删数据，执行前必须停 KS）")
		}
	case "backup", "status", "report":
		if *offline {
			return usage(stderr, sub+" 是在线操作，不要带 --offline")
		}
	default:
		return usage(stderr, "未知子命令："+sub)
	}

	cfg, err := config.Load(nil)
	if err != nil {
		fmt.Fprintf(stderr, "knowledge-admin: %v\n", err)
		return exitFail
	}
	logger := slog.New(slog.NewJSONHandler(stderr, &slog.HandlerOptions{Level: cfg.LogLevel}))
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()

	switch sub {
	case "migrate":
		return withPool(ctx, cfg, logger, stderr, func(pool *pgxpool.Pool) int {
			if err := schema.Migrate(ctx, pool, cfg.BackupDir); err != nil {
				fmt.Fprintf(stderr, "knowledge-admin: 迁移/自检失败：%v\n", err)
				return exitFail
			}
			fmt.Fprintf(stdout, "migrate ok：schema=%d\n", schema.Version)
			return exitOK
		})
	case "purge":
		return withPool(ctx, cfg, logger, stderr, func(pool *pgxpool.Pool) int {
			store := maintenance.New(pool, logger)
			res, err := store.Daily(ctx, func(ctx context.Context) (metrics.Report, error) {
				return metrics.New(pool).Report(ctx, metrics.DefaultDays)
			})
			printJSON(stdout, res)
			if err != nil {
				fmt.Fprintf(stderr, "knowledge-admin: %v\n", err)
				return exitFail
			}
			return exitOK
		})
	case "backup":
		dir := *outDir
		if dir == "" {
			dir = cfg.BackupDir
		}
		return withPool(ctx, cfg, logger, stderr, func(pool *pgxpool.Pool) int {
			path, err := backup.Dump(ctx, pool, backup.Options{Dir: dir})
			if err != nil {
				fmt.Fprintf(stderr, "knowledge-admin: 备份失败：%v\n", err)
				return exitFail
			}
			fmt.Fprintf(stdout, "backup ok：%s\n", path)
			return exitOK
		})
	case "status":
		url := *baseURL
		if url == "" {
			url = "http://" + cfg.Listen
		}
		body, err := fetchStatus(ctx, strings.TrimRight(url, "/"), *openID)
		if err != nil {
			fmt.Fprintf(stderr, "knowledge-admin: status 失败：%v\n", err)
			return exitFail
		}
		stdout.Write(body)
		if len(body) == 0 || body[len(body)-1] != '\n' {
			fmt.Fprintln(stdout)
		}
		return exitOK
	case "report":
		return withPool(ctx, cfg, logger, stderr, func(pool *pgxpool.Pool) int {
			rep, err := metrics.New(pool).Report(ctx, *days)
			if err != nil {
				fmt.Fprintf(stderr, "knowledge-admin: report 失败：%v\n", err)
				return exitFail
			}
			printJSON(stdout, rep)
			return exitOK
		})
	}
	return usage(stderr, "未知子命令："+sub)
}

// withPool 负责"打开池 → 跑子命令 → 关池"。
func withPool(ctx context.Context, cfg config.Config, logger *slog.Logger, stderr io.Writer, fn func(*pgxpool.Pool) int) int {
	pool, err := db.Open(cfg)
	if err != nil {
		fmt.Fprintf(stderr, "knowledge-admin: 连接池失败：%v\n", err)
		return exitFail
	}
	defer pool.Close()
	if err := db.Ping(ctx, pool); err != nil {
		fmt.Fprintf(stderr, "knowledge-admin: PG 不可用：%v\n", err)
		return exitFail
	}
	_ = logger
	return fn(pool)
}

// fetchStatus 读 /healthz（可选带 open_id 让服务端回答 you_allowed）。
func fetchStatus(ctx context.Context, baseURL, openID string) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/healthz", nil)
	if err != nil {
		return nil, err
	}
	if openID != "" {
		req.Header.Set("X-KS-Open-Id", openID)
	}
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("HTTP %d：%s", resp.StatusCode, strings.TrimSpace(string(body)))
	}
	return body, nil
}

func printJSON(w io.Writer, v any) {
	encoded, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		fmt.Fprintf(w, "%v\n", v)
		return
	}
	fmt.Fprintln(w, string(encoded))
}

func usage(w io.Writer, msg string) int {
	fmt.Fprintf(w, "knowledge-admin: %s\n%s\n", msg, usageText)
	return exitUsage
}

const usageText = `用法：
  knowledge-admin --version
  knowledge-admin --offline migrate
  knowledge-admin --offline purge
  knowledge-admin backup [--out DIR]
  knowledge-admin status [--base-url URL] [--open-id OU_XXX]
  knowledge-admin report [--days N]
  knowledge-admin help

说明：
  migrate / purge 会写 schema 或删数据，必须先停 KS（--offline）。
  status 读 /healthz；report 读只读连接；backup 用 pg_dump -Fc，三者都可与 KS 并存。`
