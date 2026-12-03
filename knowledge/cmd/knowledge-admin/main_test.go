package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/schema"
)

const dbSkipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的 admin CLI 测试"

func runCLI(t *testing.T, args ...string) (code int, stdout, stderr string) {
	t.Helper()
	var out, errBuf bytes.Buffer
	code = run(args, &out, &errBuf)
	return code, out.String(), errBuf.String()
}

func TestRunUsageAndHelp(t *testing.T) {
	if code, _, _ := runCLI(t); code != exitUsage {
		t.Errorf("缺子命令 exit = %d，期望 %d", code, exitUsage)
	}
	if code, _, _ := runCLI(t, "bogus"); code != exitUsage {
		t.Errorf("未知子命令 exit = %d，期望 %d", code, exitUsage)
	}
	if code, _, _ := runCLI(t, "migrate"); code != exitUsage {
		t.Errorf("migrate 缺 --offline exit = %d，期望 %d", code, exitUsage)
	}
	if code, _, _ := runCLI(t, "status", "--offline"); code != exitUsage {
		t.Errorf("status 带 --offline exit = %d，期望 %d", code, exitUsage)
	}
	if code, out, _ := runCLI(t, "help"); code != exitOK || !strings.Contains(out, "--offline migrate") {
		t.Errorf("help exit=%d out=%q", code, out)
	}
	if code, out, _ := runCLI(t, "--version"); code != exitOK || !strings.Contains(out, "version=") {
		t.Errorf("--version exit=%d out=%q", code, out)
	}
	// help 里必须列出全部子命令（验收：--help 列出子命令）
	_, out, _ := runCLI(t, "help")
	for _, sub := range []string{"migrate", "purge", "backup", "status", "report"} {
		if !strings.Contains(out, sub) {
			t.Errorf("help 缺少子命令 %q", sub)
		}
	}
}

// status 读 /healthz：成功时把原始 JSON 打出来，失败非 0 退出。
func TestStatusAgainstServer(t *testing.T) {
	payload := `{"ok":true,"version":"1.0.0","api":"1","code_hash":"deadbeef","db_ok":true,"allowed_open_ids":2}`
	var gotOpenID string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/healthz" {
			t.Errorf("status 应只打 /healthz，实际 %s", r.URL.Path)
		}
		gotOpenID = r.Header.Get("X-KS-Open-Id")
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(payload))
	}))
	defer srv.Close()

	code, out, errOut := runCLI(t, "status", "--base-url", srv.URL, "--open-id", "ou_test0000000000000000000000000001")
	if code != exitOK {
		t.Fatalf("status exit = %d，stderr=%s", code, errOut)
	}
	if !strings.Contains(out, `"code_hash":"deadbeef"`) {
		t.Errorf("status 输出不是 healthz JSON：%q", out)
	}
	if gotOpenID != "ou_test0000000000000000000000000001" {
		t.Errorf("status 没带 X-KS-Open-Id：%q", gotOpenID)
	}

	// 服务端 5xx → 非 0
	bad := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"ok":false}`))
	}))
	defer bad.Close()
	if code, _, _ := runCLI(t, "status", "--base-url", bad.URL); code != exitFail {
		t.Errorf("5xx 时 status exit = %d，期望 %d", code, exitFail)
	}

	// 连不上 → 非 0
	if code, _, _ := runCLI(t, "status", "--base-url", "http://127.0.0.1:1"); code != exitFail {
		t.Errorf("连不上时 status exit = %d，期望 %d", code, exitFail)
	}
}

// migrate / report / backup 需要真 PG。
func requirePG(t *testing.T) string {
	t.Helper()
	dsn := os.Getenv("TEST_DSN")
	if dsn == "" {
		t.Skip(dbSkipReason)
	}
	return dsn
}

// public schema 可能还没有表；先迁一次（幂等），让 report 能读到。
func ensurePublicSchema(t *testing.T, dsn string) {
	t.Helper()
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Skipf("TEST_DSN 指向的 PG 不可用（%v）：跳过", err)
	}
	defer pool.Close()
	if err := schema.Migrate(ctx, pool, ""); err != nil {
		t.Fatalf("迁移 public schema 失败：%v", err)
	}
}

func TestOfflineMigrate(t *testing.T) {
	dsn := requirePG(t)
	ensurePublicSchema(t, dsn)
	t.Setenv("KS_DB_DSN", dsn)

	code, out, errOut := runCLI(t, "--offline", "migrate")
	if code != exitOK {
		t.Fatalf("migrate exit = %d，stderr=%s", code, errOut)
	}
	if !strings.Contains(out, "migrate ok") {
		t.Errorf("migrate 输出 = %q", out)
	}
	// 幂等：再跑一次仍然 0
	if code, _, _ := runCLI(t, "--offline", "migrate"); code != exitOK {
		t.Errorf("第二次 migrate exit = %d，期望 0（幂等）", code)
	}
}

func TestReport(t *testing.T) {
	dsn := requirePG(t)
	ensurePublicSchema(t, dsn)
	t.Setenv("KS_DB_DSN", dsn)

	code, out, errOut := runCLI(t, "report", "--days", "7")
	if code != exitOK {
		t.Fatalf("report exit = %d，stderr=%s", code, errOut)
	}
	var rep map[string]any
	if err := json.Unmarshal([]byte(out), &rep); err != nil {
		t.Fatalf("report 输出不是 JSON：%v（%q）", err, out)
	}
	if rep["days"] != float64(7) || rep["tz"] != "UTC" {
		t.Errorf("report 头不对：%v", rep)
	}
	for _, key := range []string{"numbers", "signals", "top_entries", "recent"} {
		if _, ok := rep[key]; !ok {
			t.Errorf("report 缺少字段 %q", key)
		}
	}
	for _, key := range []string{"stock", "added_30d", "reuse_all", "reuse_rounds_30d", "islands", "observing"} {
		numbers, _ := rep["numbers"].(map[string]any)
		if _, ok := numbers[key]; !ok {
			t.Errorf("report.numbers 缺少 %q", key)
		}
	}
}

func TestOfflinePurge(t *testing.T) {
	dsn := requirePG(t)
	ensurePublicSchema(t, dsn)
	t.Setenv("KS_DB_DSN", dsn)

	code, out, errOut := runCLI(t, "--offline", "purge")
	if code != exitOK {
		t.Fatalf("purge exit = %d，stderr=%s", code, errOut)
	}
	var res map[string]any
	if err := json.Unmarshal([]byte(out), &res); err != nil {
		t.Fatalf("purge 输出不是 JSON：%v（%q）", err, out)
	}
	if _, ok := res["orphan_tokens"]; !ok {
		t.Errorf("purge 结果缺少 orphan_tokens：%v", res)
	}
	if res["orphan_tokens"] != float64(0) {
		t.Errorf("孤儿倒排应为 0，实际 %v", res["orphan_tokens"])
	}
}

// backup：用假 pg_dump 断言命令行参数正确 + 产物落盘；失败时不留半份文件。
func TestBackupInvocation(t *testing.T) {
	dsn := requirePG(t)
	ensurePublicSchema(t, dsn)
	t.Setenv("KS_DB_DSN", dsn)

	dir := t.TempDir()
	argsFile := filepath.Join(dir, "args.txt")
	script := filepath.Join(dir, "fake-pg_dump")
	scriptBody := "#!/bin/sh\nprintf '%s\\n' \"$@\" > " + argsFile + "\n" +
		"out=''\nprev=''\nfor a in \"$@\"; do\n  if [ \"$prev\" = '-f' ]; then out=\"$a\"; fi\n  prev=\"$a\"\ndone\n" +
		"printf 'FAKE-DUMP-CONTENT' > \"$out\"\n"
	if err := os.WriteFile(script, []byte(scriptBody), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KS_PG_DUMP", script)

	outDir := filepath.Join(dir, "backups")
	code, out, errOut := runCLI(t, "backup", "--out", outDir)
	if code != exitOK {
		t.Fatalf("backup exit = %d，stderr=%s", code, errOut)
	}
	if !strings.Contains(out, "backup ok") {
		t.Errorf("backup 输出 = %q", out)
	}

	entries, err := os.ReadDir(outDir)
	if err != nil || len(entries) != 1 {
		t.Fatalf("备份目录应恰好一个文件：%v, err=%v", entries, err)
	}
	path := filepath.Join(outDir, entries[0].Name())
	if !strings.HasSuffix(path, ".dump") {
		t.Errorf("备份文件名 = %q，期望 *.dump", path)
	}
	content, err := os.ReadFile(path)
	if err != nil || string(content) != "FAKE-DUMP-CONTENT" {
		t.Errorf("备份文件内容不对：%q err=%v", content, err)
	}
	// 0600：dump 含教材正文与 owner_open_id，不能 group/other 可读（RUNBOOK §1.1）
	if info, statErr := os.Stat(path); statErr != nil {
		t.Errorf("stat 备份文件失败：%v", statErr)
	} else if got := info.Mode().Perm(); got != 0o600 {
		t.Errorf("备份文件权限 = %#o，期望 0600", got)
	}

	args, err := os.ReadFile(argsFile)
	if err != nil {
		t.Fatalf("假 pg_dump 没被调用：%v", err)
	}
	argStr := string(args)
	for _, want := range []string{"-Fc", "-f"} {
		if !strings.Contains(argStr, want) {
			t.Errorf("pg_dump 参数缺少 %q：%s", want, argStr)
		}
	}
	if !strings.Contains(argStr, "-d") {
		t.Errorf("pg_dump 参数缺少 -d（库名）：%s", argStr)
	}

	// 失败路径：脚本退出 1 → CLI 非 0 且不留半份文件
	failDir := t.TempDir()
	failScript := filepath.Join(failDir, "fail-pg_dump")
	if err := os.WriteFile(failScript, []byte("#!/bin/sh\nexit 1\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KS_PG_DUMP", failScript)
	failOut := filepath.Join(failDir, "backups")
	if code, _, _ := runCLI(t, "backup", "--out", failOut); code != exitFail {
		t.Errorf("pg_dump 失败时 exit = %d，期望 %d", code, exitFail)
	}
	if leftover, err := os.ReadDir(failOut); err == nil && len(leftover) > 0 {
		t.Errorf("失败的备份不应留下文件：%v", leftover)
	}
}
