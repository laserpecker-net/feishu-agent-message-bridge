package main

import (
	"bytes"
	"context"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/config"
)

const (
	ownerOpenID = "ou_test0000000000000000000000000001"
	peerOpenID  = "ou_test0000000000000000000000000002"
)

// safeBuffer 是并发安全的日志缓冲：SIGHUP 处理在独立 goroutine 里写日志，
// 测试主 goroutine 同时在读（-race 下 bytes.Buffer 会报数据竞争）。
type safeBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *safeBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *safeBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func testLogger() (*slog.Logger, *safeBuffer) {
	buf := &safeBuffer{}
	return slog.New(slog.NewJSONHandler(buf, nil)), buf
}

func writeWhitelist(t *testing.T, path, content string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("写白名单失败：%v", err)
	}
}

// waitFor 轮询等待条件成立（SIGHUP 处理在独立 goroutine 里，断言要等它跑完）。
func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("等待超时：%s", what)
}

// SIGHUP 热载：新加的立刻能用、被删的立刻失效；坏文件保留旧名单且不崩。
func TestWatchWhitelistReload(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "allowed-open-ids")
	writeWhitelist(t, path, ownerOpenID+"  owner-mac  张三\n")

	logger, logs := testLogger()
	initial, err := config.LoadWhitelist(path, logger)
	if err != nil {
		t.Fatalf("初次加载白名单失败：%v", err)
	}
	authn := auth.New(initial, logger)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	reloads := make(chan os.Signal, 1)
	go watchWhitelistReload(ctx, reloads, authn, path, logger)

	// 1) 加一台机 → SIGHUP 后立刻生效
	writeWhitelist(t, path, ownerOpenID+"  owner-mac  张三\n"+peerOpenID+"  lisi-mac  李四\n")
	reloads <- syscall.SIGHUP
	waitFor(t, "白名单加到 2 台", func() bool { return authn.Whitelist().AllowedCount() == 2 })
	if _, ok := authn.Whitelist().Lookup(peerOpenID, "lisi-mac"); !ok {
		t.Error("新增的机器应立即可用")
	}

	// 2) 移掉第一台 → SIGHUP 后立刻失效（RUNBOOK §3.5 的"撤 token"语义）
	writeWhitelist(t, path, peerOpenID+"  lisi-mac  李四\n")
	reloads <- syscall.SIGHUP
	waitFor(t, "白名单减到 1 台", func() bool { return authn.Whitelist().AllowedCount() == 1 })
	if _, ok := authn.Whitelist().Lookup(ownerOpenID, "owner-mac"); ok {
		t.Error("被移除的机器应立刻 403")
	}

	// 3) 坏文件（被删掉）→ 保留旧名单 + ERROR，不崩
	if err := os.Remove(path); err != nil {
		t.Fatalf("删白名单失败：%v", err)
	}
	reloads <- syscall.SIGHUP
	waitFor(t, "reload 失败日志", func() bool {
		return strings.Contains(logs.String(), "白名单 reload 失败")
	})
	if got := authn.Whitelist().AllowedCount(); got != 1 {
		t.Errorf("坏文件后应保留旧名单（1 台），实际 %d", got)
	}
	if _, ok := authn.Whitelist().Lookup(peerOpenID, "lisi-mac"); !ok {
		t.Error("坏文件后旧名单里的机器必须仍然可用")
	}

	// 4) 写回一个好文件 → 仍然能从失败里恢复
	writeWhitelist(t, path, ownerOpenID+"  owner-mac  张三\n")
	reloads <- syscall.SIGHUP
	waitFor(t, "reload 恢复正常", func() bool {
		return authn.Whitelist().AllowedCount() == 1 &&
			func() bool { _, ok := authn.Whitelist().Lookup(ownerOpenID, "owner-mac"); return ok }()
	})

	// ctx 取消后 goroutine 退出（不泄漏）
	cancel()
	time.Sleep(20 * time.Millisecond)
}

func TestWatchWhitelistReloadStopsOnContextDone(t *testing.T) {
	logger, _ := testLogger()
	authn := auth.New(nil, logger)
	ctx, cancel := context.WithCancel(context.Background())
	reloads := make(chan os.Signal, 1)
	done := make(chan struct{})
	go func() {
		watchWhitelistReload(ctx, reloads, authn, "/nonexistent", logger)
		close(done)
	}()
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("ctx 取消后 watchWhitelistReload 应退出")
	}
}
