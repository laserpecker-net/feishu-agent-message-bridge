// Package ks 是控制台到 KS（共享库）的客户端：只有 share / revoke / report / health 四个调用。
//
// 本包**不参与 claim 热路径**：它只被"人点共享/撤回"与后台投递 worker 使用。
// 跨语言口径：Normalize/TextHash 必须与仓库根 teach_tokens.py 逐字一致，
// 由 tests/corpus/token_conformance.jsonl 钉住（Go 侧测试逐行比对）。
package ks

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"unicode/utf8"

	"golang.org/x/text/unicode/norm"
)

// NormalizeMaxChars 与 KS-SPEC §6.1 一致：**字符**（码点）数，不是字节数。
const NormalizeMaxChars = 500

// Normalize 是 nfkc-v1 口径：NFKC → 删不可见字符 → 空白归一 → 去首尾空格 → 截 500 字符。
func Normalize(text string) string {
	if text == "" {
		return ""
	}
	value := norm.NFKC.String(text)
	value = stripInvisible(value)
	value = collapseSpace(value)
	value = strings.Trim(value, " ")
	return truncateRunes(value, NormalizeMaxChars)
}

// NormalizeUntruncated 同 Normalize 但**不截断**：只用于"长度校验"，
// 不能拿去算 TextHash（与 Python 侧 normalize_untruncated 同一作用）。
func NormalizeUntruncated(text string) string {
	if text == "" {
		return ""
	}
	value := norm.NFKC.String(text)
	value = stripInvisible(value)
	value = collapseSpace(value)
	return strings.Trim(value, " ")
}

// TextHash 是共享条目的唯一键：sha256(hex) 的 Normalize(text)。
func TextHash(text string) string {
	sum := sha256.Sum256([]byte(Normalize(text)))
	return hex.EncodeToString(sum[:])
}

// stripInvisible 删掉 C0（保留 \t \n \r）/ DEL / C1 / 零宽 / 双向控制符。
func stripInvisible(value string) string {
	var builder strings.Builder
	builder.Grow(len(value))
	for _, r := range value {
		switch {
		case r <= 0x08, r == 0x0b, r == 0x0c, r >= 0x0e && r <= 0x1f:
			continue
		case r >= 0x7f && r <= 0x9f:
			continue
		case r >= 0x200b && r <= 0x200d, r == 0xfeff:
			continue
		case r >= 0x202a && r <= 0x202e, r >= 0x2066 && r <= 0x2069:
			continue
		}
		builder.WriteRune(r)
	}
	return builder.String()
}

// collapseSpace 把空格与 \t \r \n 的连续段压成一个空格（只认这四个 ASCII 空白，与 Python 侧一致）。
func collapseSpace(value string) string {
	var builder strings.Builder
	builder.Grow(len(value))
	previousSpace := false
	for _, r := range value {
		if r == ' ' || r == '\t' || r == '\r' || r == '\n' {
			if !previousSpace {
				builder.WriteByte(' ')
				previousSpace = true
			}
			continue
		}
		previousSpace = false
		builder.WriteRune(r)
	}
	return builder.String()
}

func truncateRunes(value string, limit int) string {
	if utf8.RuneCountInString(value) <= limit {
		return value
	}
	runes := []rune(value)
	return string(runes[:limit])
}
