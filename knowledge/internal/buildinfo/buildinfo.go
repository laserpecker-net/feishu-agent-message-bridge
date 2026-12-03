// Package buildinfo 提供进程级构建信息：协议主版本与二进制自哈希。
//
// 对应 KS-SPEC.md §5.1（`api`、`code_hash`），供 `/healthz` 与启动日志使用。
package buildinfo

import (
	"crypto/sha256"
	"encoding/hex"
	"io"
	"os"
	"sync"
)

// APIVersion 是协议主版本（KS-SPEC.md §11）：只有不兼容变更才 +1。
const APIVersion = "1"

var (
	codeHashOnce sync.Once
	codeHash     = "unknown"
)

// CodeHash 返回当前可执行文件 sha256 的前 8 个十六进制字符（KS-SPEC.md §5.1）。
// 第一次调用时计算并缓存；读不到自身二进制时返回 "unknown"（宁可显示未知，也不让启动失败）。
func CodeHash() string {
	codeHashOnce.Do(func() {
		if h, err := hashExecutable(); err == nil {
			codeHash = h
		}
	})
	return codeHash
}

func hashExecutable() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	f, err := os.Open(exe)
	if err != nil {
		return "", err
	}
	defer f.Close()

	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil))[:8], nil
}
