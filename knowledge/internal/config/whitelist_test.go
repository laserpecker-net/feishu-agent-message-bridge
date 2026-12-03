package config

import (
	"bytes"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func testLogger() (*slog.Logger, *bytes.Buffer) {
	var buf bytes.Buffer
	l := slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{Level: slog.LevelDebug}))
	return l, &buf
}

func mustParse(t *testing.T, content string) (*Whitelist, string) {
	t.Helper()
	logger, logs := testLogger()
	w, err := ParseWhitelist(strings.NewReader(content), logger)
	if err != nil {
		t.Fatalf("解析白名单失败：%v", err)
	}
	return w, logs.String()
}

func TestParseWhitelistThreeColumns(t *testing.T) {
	w, _ := mustParse(t, `# 白名单即台账（KS-RUNBOOK §3.7）
ou_test0000000000000000000000000001  owner-mac   主人     # 日常 + 运维

ou_test0000000000000000000000000002  lisi-mac  李四     # 协作测试
ou_test0000000000000000000000000003  chen-mac    张 三
`)
	if got, want := w.AllowedCount(), 3; got != want {
		t.Fatalf("AllowedCount = %d，期望 %d", got, want)
	}

	e, ok := w.Lookup("ou_test0000000000000000000000000001", "owner-mac")
	if !ok {
		t.Fatal("owner-mac 未命中")
	}
	if e.Name != "主人" {
		t.Errorf("姓名 = %q，期望 主人（中文不乱码）", e.Name)
	}

	e, ok = w.Lookup("ou_test0000000000000000000000000003", "chen-mac")
	if !ok || e.Name != "张 三" {
		t.Errorf("姓名含空格应保留：%+v, ok=%v", e, ok)
	}

	// 按机器配对：同 open_id 换 label 不算命中
	if _, ok := w.Lookup("ou_test0000000000000000000000000001", "lisi-mac"); ok {
		t.Error("(open_id,label) 未配对却命中")
	}
	if _, ok := w.Lookup("ou_ffffffffffffffff", "owner-mac"); ok {
		t.Error("不在名单里的 open_id 却命中")
	}
}

func TestParseWhitelistBadLinesWarnAndSkip(t *testing.T) {
	w, logs := mustParse(t, `ou_test0000000000000000000000000001  owner-mac  主人
ou_aaa               short-mac  太短
ou_test0000000000000000000000000002  bad/label  斜杠非法
nonsense
ou_test0000000000000000000000000003  lisi-mac 李四
`)
	if got, want := w.AllowedCount(), 2; got != want {
		t.Fatalf("坏行应被跳过：AllowedCount = %d，期望 %d", got, want)
	}
	if !strings.Contains(logs, "白名单行被跳过") {
		t.Errorf("坏行必须 WARN，实际日志：%q", logs)
	}
	if n := strings.Count(logs, "白名单行被跳过"); n != 3 {
		t.Errorf("期望 3 条坏行 WARN，实际 %d 条：%s", n, logs)
	}
	if _, ok := w.Lookup("ou_test0000000000000000000000000001", "owner-mac"); !ok {
		t.Error("坏行不应影响好行")
	}
}

func TestParseWhitelistDuplicateLastWins(t *testing.T) {
	w, _ := mustParse(t, `ou_test0000000000000000000000000001  owner-mac  旧名字
ou_test0000000000000000000000000001  owner-mac  新名字
`)
	if got := w.AllowedCount(); got != 1 {
		t.Fatalf("重复 (open_id,label) 应去重：AllowedCount = %d", got)
	}
	e, ok := w.Lookup("ou_test0000000000000000000000000001", "owner-mac")
	if !ok || e.Name != "新名字" {
		t.Errorf("重复行应以最后一行为准：%+v", e)
	}
}

func TestParseWhitelistCRLFAndBOM(t *testing.T) {
	content := "\ufeffou_test0000000000000000000000000001  owner-mac  主人\r\nou_test0000000000000000000000000002  lisi-mac  李四\r\n"
	w, logs := mustParse(t, content)
	if got := w.AllowedCount(); got != 2 {
		t.Fatalf("CRLF/BOM 文件解析：AllowedCount = %d，期望 2（日志：%s）", got, logs)
	}
	if e, ok := w.Lookup("ou_test0000000000000000000000000001", "owner-mac"); !ok || e.Name != "主人" {
		t.Errorf("CRLF 行解析错误：%+v ok=%v", e, ok)
	}
}

func TestParseWhitelistCommaSeparatedMachinesOnOneLine(t *testing.T) {
	w, _ := mustParse(t, "ou_test0000000000000000000000000001  owner-mac  主人,ou_test0000000000000000000000000002  lisi-mac  李四\n")
	if got := w.AllowedCount(); got != 2 {
		t.Fatalf("逗号分隔多台机：AllowedCount = %d，期望 2", got)
	}
	if _, ok := w.Lookup("ou_test0000000000000000000000000002", "lisi-mac"); !ok {
		t.Error("逗号后的条目未生效")
	}
}

func TestParseWhitelistLineWithBadSegmentDoesNotHalfApply(t *testing.T) {
	w, logs := mustParse(t, "ou_test0000000000000000000000000001  owner-mac  主人,ou_bbb  bad-mac  坏openid\n")
	if got := w.AllowedCount(); got != 0 {
		t.Fatalf("一行里有坏条目时应整行跳过（不允许半行生效）：AllowedCount = %d，日志：%s", got, logs)
	}
}

func TestParseWhitelistMissingNameWarns(t *testing.T) {
	w, logs := mustParse(t, "ou_test0000000000000000000000000001  owner-mac\n")
	if got := w.AllowedCount(); got != 1 {
		t.Fatalf("缺姓名列仍应生效（姓名只用于显示）：AllowedCount = %d", got)
	}
	if !strings.Contains(logs, "缺少姓名列") {
		t.Errorf("缺姓名列应 WARN，实际：%q", logs)
	}
}

func TestParseWhitelistEmptyIsNotError(t *testing.T) {
	w, _ := mustParse(t, "# 只有注释\n\n   \n")
	if got := w.AllowedCount(); got != 0 {
		t.Fatalf("空名单 AllowedCount = %d，期望 0", got)
	}
	if _, ok := w.Lookup("ou_test0000000000000000000000000001", "owner-mac"); ok {
		t.Error("空名单不应命中任何身份")
	}
}

func TestLoadWhitelistFromFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "allowed-open-ids")
	content := "ou_test0000000000000000000000000001  owner-mac  主人\n"
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	logger, _ := testLogger()
	w, err := LoadWhitelist(path, logger)
	if err != nil {
		t.Fatalf("加载白名单失败：%v", err)
	}
	if w.AllowedCount() != 1 {
		t.Fatalf("AllowedCount = %d", w.AllowedCount())
	}
}

func TestLoadWhitelistMissingFileIsError(t *testing.T) {
	logger, _ := testLogger()
	_, err := LoadWhitelist(filepath.Join(t.TempDir(), "nope"), logger)
	if err == nil {
		t.Fatal("白名单文件缺失必须报错（不能静默起来一个全 403 的进程）")
	}
	if !strings.Contains(err.Error(), "KS-RUNBOOK") {
		t.Errorf("错误信息应给出下一步：%v", err)
	}
}

func TestLoadWhitelistEmptyFileWarns(t *testing.T) {
	path := filepath.Join(t.TempDir(), "allowed-open-ids")
	if err := os.WriteFile(path, []byte("# 还没加人\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	logger, logs := testLogger()
	w, err := LoadWhitelist(path, logger)
	if err != nil {
		t.Fatalf("空白名单不应阻断启动（RUNBOOK §3.3）：%v", err)
	}
	if w.AllowedCount() != 0 {
		t.Errorf("AllowedCount = %d", w.AllowedCount())
	}
	if !strings.Contains(logs.String(), "白名单为空") {
		t.Errorf("空白名单应 WARN，实际：%q", logs.String())
	}
}

// ReloadWhitelist：成功返回新快照；失败返回旧快照 + error（调用方据此保留旧名单）。
func TestReloadWhitelist(t *testing.T) {
	dir := t.TempDir()
	logger, _ := testLogger()

	previous, err := ParseWhitelist(strings.NewReader("ou_test0000000000000000000000000001  owner-mac  张三\n"), logger)
	if err != nil {
		t.Fatalf("解析初始白名单失败：%v", err)
	}

	path := filepath.Join(dir, "allowed-open-ids")
	if err := os.WriteFile(path, []byte("ou_test0000000000000000000000000002  lisi-mac  李四\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	next, err := ReloadWhitelist(path, previous, logger)
	if err != nil {
		t.Fatalf("ReloadWhitelist 应成功：%v", err)
	}
	if next.AllowedCount() != 1 {
		t.Fatalf("新快照条数 = %d", next.AllowedCount())
	}
	if _, ok := next.Lookup("ou_test0000000000000000000000000002", "lisi-mac"); !ok {
		t.Error("新快照应含新机器")
	}

	// 文件缺失：返回旧快照 + error
	kept, err := ReloadWhitelist(filepath.Join(dir, "nope"), previous, logger)
	if err == nil {
		t.Fatal("文件缺失应返回 error")
	}
	if kept != previous {
		t.Error("失败时必须返回旧快照（调用方据此保留旧名单）")
	}
}

func TestWhitelistNilSafe(t *testing.T) {
	var w *Whitelist
	if _, ok := w.Lookup("ou_test0000000000000000000000000001", "owner-mac"); ok {
		t.Error("nil 白名单不应命中")
	}
	if w.AllowedCount() != 0 {
		t.Error("nil 白名单计数应为 0")
	}
	if w.Entries() != nil {
		t.Error("nil 白名单条目应为 nil")
	}
}

func TestEntriesSorted(t *testing.T) {
	w, _ := mustParse(t, `ou_test0000000000000000000000000002  b-mac  乙
ou_test0000000000000000000000000001  z-mac  甲
ou_test0000000000000000000000000001  a-mac  甲
`)
	got := w.Entries()
	if len(got) != 3 {
		t.Fatalf("len = %d", len(got))
	}
	want := []string{"ou_test0000000000000000000000000001|a-mac", "ou_test0000000000000000000000000001|z-mac", "ou_test0000000000000000000000000002|b-mac"}
	for i, e := range got {
		if key := entryKey(e.OpenID, e.Label); key != want[i] {
			t.Errorf("第 %d 项 = %s，期望 %s（输出顺序必须确定）", i, key, want[i])
		}
	}
}

func TestValidOpenIDAndLabel(t *testing.T) {
	goodOpenIDs := []string{"ou_aaaaaaaa", "ou_" + strings.Repeat("z", 64), "ou_test0000000000000000000000000004"}
	for _, s := range goodOpenIDs {
		if !ValidOpenID(s) {
			t.Errorf("ValidOpenID(%q) = false，期望 true", s)
		}
	}
	badOpenIDs := []string{"", "ou_", "ou_aaaaaaa", "OU_aaaaaaaa", "ou_aaaa-aaaa", " ou_aaaaaaaa", "ou_aaaaaaaa\r", "ou_" + strings.Repeat("z", 65)}
	for _, s := range badOpenIDs {
		if ValidOpenID(s) {
			t.Errorf("ValidOpenID(%q) = true，期望 false", s)
		}
	}

	goodLabels := []string{"owner-mac", "a", "a.b_c-d", strings.Repeat("x", 32), "lisi-mac.2"}
	for _, s := range goodLabels {
		if !ValidLabel(s) {
			t.Errorf("ValidLabel(%q) = false，期望 true", s)
		}
	}
	badLabels := []string{"", "owner mac", "主人", "owner/mac", "owner-mac\r", strings.Repeat("x", 33)}
	for _, s := range badLabels {
		if ValidLabel(s) {
			t.Errorf("ValidLabel(%q) = true，期望 false", s)
		}
	}
}
