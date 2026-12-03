package backup

import (
	"context"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"
)

// lazyPool 造一个**不连接**的连接池：Dump 只读 ConnConfig（host/port/user/db），
// 所以备份权限的单元测试不需要真 PG，CI 无库也能跑。
func lazyPool(t *testing.T) *pgxpool.Pool {
	t.Helper()
	pc, err := pgxpool.ParseConfig("postgres://postgres:dev@127.0.0.1:1/postgres?sslmode=disable")
	if err != nil {
		t.Fatalf("解析 DSN 失败：%v", err)
	}
	pool, err := pgxpool.NewWithConfig(context.Background(), pc)
	if err != nil {
		t.Fatalf("建惰性连接池失败：%v", err)
	}
	t.Cleanup(pool.Close)
	return pool
}

// fakePgDump 写一个假 pg_dump：创建 dump 文件并按脚本给的权限（模拟 pg_dump 跟随 umask）。
func fakePgDump(t *testing.T, mode string, createFile bool) string {
	t.Helper()
	dir := t.TempDir()
	script := filepath.Join(dir, "fake-pg_dump")
	body := "#!/bin/sh\n"
	body += "out=''\nprev=''\nfor a in \"$@\"; do\n  if [ \"$prev\" = '-f' ]; then out=\"$a\"; fi\n  prev=\"$a\"\ndone\n"
	if createFile {
		body += "printf 'FAKE-DUMP-CONTENT' > \"$out\"\n"
		body += "chmod " + mode + " \"$out\"\n"
	}
	body += "exit 0\n"
	if err := os.WriteFile(script, []byte(body), 0o700); err != nil {
		t.Fatalf("写假 pg_dump 失败：%v", err)
	}
	return script
}

// dump 的权限必须是 0600：pg_dump 自己建的文件跟随 umask（真机实测 0664），
// 而 dump 是全库快照（含共享教材正文与 owner_open_id），必须收紧。
func TestDumpFileMode0600(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows 无 POSIX 权限位，跳过 0600 断言（目标主机是 Linux）")
	}
	pool := lazyPool(t)
	outDir := filepath.Join(t.TempDir(), "backups")

	// 假 pg_dump 故意建 0666（最松），Dump 必须收紧到 0600
	path, err := Dump(context.Background(), pool, Options{
		Dir:    outDir,
		Binary: fakePgDump(t, "0666", true),
	})
	if err != nil {
		t.Fatalf("Dump 失败：%v", err)
	}

	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat 备份文件失败：%v", err)
	}
	if got := info.Mode().Perm(); got != DumpFileMode {
		t.Errorf("dump 权限 = %#o，期望 %#o（RUNBOOK §1.1 要求 0600）", got, DumpFileMode)
	}
	if got := info.Mode().Perm(); got&0o077 != 0 {
		t.Errorf("dump 权限 %#o 对 group/other 可访问（含教材正文与 owner_open_id）", got)
	}
	content, err := os.ReadFile(path)
	if err != nil || string(content) != "FAKE-DUMP-CONTENT" {
		t.Errorf("dump 内容不对：%q err=%v", content, err)
	}
	if !strings.HasSuffix(path, ".dump") {
		t.Errorf("文件名 = %q，期望 *.dump", path)
	}
}

// 权限收紧失败（文件压根没生成）必须报错，且不留下任何文件。
func TestDumpFailsWhenChmodCannotApply(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows 无 POSIX 权限位")
	}
	pool := lazyPool(t)
	outDir := filepath.Join(t.TempDir(), "backups")

	// 假 pg_dump 退出 0 但不创建文件 → os.Chmod 必然失败
	_, err := Dump(context.Background(), pool, Options{
		Dir:    outDir,
		Binary: fakePgDump(t, "0666", false),
	})
	if err == nil {
		t.Fatal("文件不存在时 Dump 应报错（不能返回一个不存在的备份路径）")
	}
	if entries, readErr := os.ReadDir(outDir); readErr == nil && len(entries) > 0 {
		t.Errorf("失败时不应留下文件：%v", entries)
	}
}

// pg_dump 失败：返回错误 + 删掉半份文件。
func TestDumpRemovesPartialFileOnFailure(t *testing.T) {
	pool := lazyPool(t)
	dir := t.TempDir()
	script := filepath.Join(dir, "fail-pg_dump")
	body := "#!/bin/sh\n" +
		"out=''\nprev=''\nfor a in \"$@\"; do\n  if [ \"$prev\" = '-f' ]; then out=\"$a\"; fi\n  prev=\"$a\"\ndone\n" +
		"printf 'PARTIAL' > \"$out\"\nexit 1\n"
	if err := os.WriteFile(script, []byte(body), 0o700); err != nil {
		t.Fatalf("写假 pg_dump 失败：%v", err)
	}

	outDir := filepath.Join(dir, "backups")
	if _, err := Dump(context.Background(), pool, Options{Dir: outDir, Binary: script}); err == nil {
		t.Fatal("pg_dump 失败时 Dump 应报错")
	}
	if entries, readErr := os.ReadDir(outDir); readErr == nil && len(entries) > 0 {
		t.Errorf("失败时不应留下半份 dump：%v", entries)
	}
}

// 迁移前备份（prefix=ks-migrate）走的是同一个 Dump，权限同样 0600。
func TestDumpMigratePrefixAlso0600(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows 无 POSIX 权限位")
	}
	pool := lazyPool(t)
	outDir := filepath.Join(t.TempDir(), "backups")
	path, err := Dump(context.Background(), pool, Options{
		Dir:    outDir,
		Prefix: "ks-migrate",
		Binary: fakePgDump(t, "0664", true),
	})
	if err != nil {
		t.Fatalf("Dump 失败：%v", err)
	}
	if !strings.Contains(filepath.Base(path), "ks-migrate-") {
		t.Errorf("迁移前备份文件名 = %q，期望含 ks-migrate-", path)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat 失败：%v", err)
	}
	if got := info.Mode().Perm(); got != DumpFileMode {
		t.Errorf("迁移前 dump 权限 = %#o，期望 %#o", got, DumpFileMode)
	}
}

func TestDumpRejectsEmptyDir(t *testing.T) {
	if _, err := Dump(context.Background(), lazyPool(t), Options{}); err == nil {
		t.Fatal("空目录应报错")
	}
	if _, err := Dump(context.Background(), nil, Options{Dir: t.TempDir()}); err == nil {
		t.Fatal("nil 连接池应报错")
	}
}
