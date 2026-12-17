// kb-console-admin：一次性运维命令（迁移 / 导入候选 / 导出 / 体检）。
//
// 日常入口是网页；这个二进制只在装机和迁移时用（spec §13）。
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/console/internal/admin"
	"feishu.local/console/internal/config"
	"feishu.local/console/internal/schema"
	"feishu.local/console/internal/store"
)

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	command := os.Args[1]
	args := os.Args[2:]

	cfg, err := config.Load()
	if err != nil {
		fail(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()

	pool, err := pgxpool.New(ctx, cfg.DSN)
	if err != nil {
		fail(fmt.Errorf("连数据库：%w", err))
	}
	defer pool.Close()

	switch command {
	case "migrate":
		if err := schema.Migrate(ctx, pool); err != nil {
			fail(err)
		}
		printJSON(map[string]any{"ok": true, "schema_version": schema.Version})
	case "status":
		st := store.New(pool)
		counts, err := st.StateCounts(ctx)
		if err != nil {
			fail(err)
		}
		printJSON(map[string]any{"ok": true, "schema_version": schema.Version, "counts": counts})
	case "import-candidates":
		runImport(ctx, pool, args)
	case "export":
		runExport(ctx, pool, args)
	case "help", "-h", "--help":
		usage()
	default:
		usage()
		os.Exit(2)
	}
}

func runImport(ctx context.Context, pool *pgxpool.Pool, args []string) {
	flags := flag.NewFlagSet("import-candidates", flag.ExitOnError)
	dir := flags.String("dir", "var/candidates", "候选目录（*.jsonl）")
	owner := flags.String("owner", "", "归属人 open_id（ou_ 开头）")
	dryRun := flags.Bool("dry-run", false, "只统计不写库")
	_ = flags.Parse(args)
	if *owner == "" {
		fail(fmt.Errorf("必须给 --owner <ou_…>：候选要落到某个人名下，否则网页上看不到"))
	}
	candidates, paths, err := admin.LoadCandidates(*dir)
	if err != nil {
		fail(err)
	}
	st := store.New(pool)
	stats, err := admin.Import(ctx, st, *owner, candidates, *dryRun, time.Now().UnixMilli())
	if err != nil {
		fail(err)
	}
	printJSON(map[string]any{
		"ok": true, "files": len(paths), "dry_run": *dryRun, "stats": stats,
	})
}

func runExport(ctx context.Context, pool *pgxpool.Pool, args []string) {
	flags := flag.NewFlagSet("export", flag.ExitOnError)
	to := flags.String("to", "", "导出目录")
	_ = flags.Parse(args)
	if *to == "" {
		fail(fmt.Errorf("必须给 --to <目录>"))
	}
	st := store.New(pool)
	items, err := st.AllItems(ctx, 5000)
	if err != nil {
		fail(err)
	}
	if err := os.MkdirAll(*to, 0o700); err != nil {
		fail(err)
	}
	path := filepath.Join(*to, "items-"+time.Now().Format("20060102-150405")+".jsonl")
	file, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_EXCL, 0o600)
	if err != nil {
		fail(err)
	}
	defer func() { _ = file.Close() }()
	encoder := json.NewEncoder(file)
	for _, item := range items {
		if err := encoder.Encode(item); err != nil {
			fail(err)
		}
	}
	printJSON(map[string]any{"ok": true, "count": len(items), "path": path})
}

func usage() {
	fmt.Fprint(os.Stderr, `用法：
  kb-console-admin migrate                          # 建表/升级（幂等）
  kb-console-admin status                           # 全库按状态计数
  kb-console-admin import-candidates --owner ou_… [--dir var/candidates] [--dry-run]
  kb-console-admin export --to /path/to/dir         # 导出全部条目（回滚/迁移用）
`)
}

func printJSON(payload any) {
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	_ = encoder.Encode(payload)
}

func fail(err error) {
	fmt.Fprintf(os.Stderr, "失败：%v\n", err)
	os.Exit(1)
}
