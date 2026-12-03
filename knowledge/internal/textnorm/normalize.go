// Package textnorm 实现 KS 的文本归一化与分词（KS-SPEC.md §6.1/§6.2、§6.4）。
//
// 这一层是**跨语言合同**：Python 侧（`teach_tokens.py`）与 Go 侧必须对同一输入给出
// 逐字节相同的 `normalize()` / `tokens()`，由 `tests/corpus/token_conformance.jsonl`
// 与 `norm_impl_hash` 钉死。改这里之前先看 SPEC §6.2 的"为什么不要改 tokens()"。
//
// 三个函数的口径（别混）：
//   - `Tokens(raw)`：对**原文**分词（语料钉的就是它）；不去重、不截断；
//   - `Normalize(raw)`：nfkc-v1 归一化，`text_hash = sha256(Normalize(text))`；
//   - `IndexTokens(txt)`：入库/查询倒排都走它 = dedupe(Tokens ∪ ASCII 连写)，上限 64。
package textnorm

import (
	"strings"
	"unicode/utf8"

	"golang.org/x/text/unicode/norm"
)

// MaxNormalizedRunes 是 normalize 的截断长度：**字符**（rune）数，不是字节（SPEC §6.1-5）。
const MaxNormalizedRunes = 500

// Normalize 是 SPEC §6.1 的 `nfkc-v1`：
//
//  1. Unicode NFKC（全角/半角、㈱、Ⅳ、NBSP 先被拍平）；
//  2. 删 C0（除 \t\n\r，它们在第 3 步归一成空格）、DEL(U+007F)、C1(U+0080–U+009F)、
//     零宽（U+200B–200D、U+FEFF）、双向控制符（U+202A–202E、U+2066–2069）；
//  3. 空格与 \t \r \n 的连续段压成一个空格；
//  4. 首尾去空格；
//  5. 截断到 500 字符。
//
// 只认 `[ \t\r\n]` 这四个 ASCII 空白是**故意的**：Python 侧照抄同一行，
// 两端不会因为 Unicode 空白表不一致而漂移（NBSP/U+3000 已被第 1 步 NFKC 拍平成空格）。
func Normalize(s string) string {
	value, _ := NormalizeLen(s)
	return value
}

// NormalizeLen 返回 normalize 结果，以及**截断前**的字符数。
// 写入侧用它判 "text > 500 就 400"（SPEC §5.0 invalid_field）：
// 只比较截断后的长度永远看不出原文超长（Normalize 会把它截到 500）。
func NormalizeLen(s string) (string, int) {
	if s == "" {
		return "", 0
	}
	value := norm.NFKC.String(s)
	value = stripInvisible(value)
	value = collapseWhitespace(value)
	value = strings.Trim(value, " ")

	rawLen := utf8.RuneCountInString(value)
	return truncateRunes(value, MaxNormalizedRunes), rawLen
}

// stripInvisible 删掉"看不见但会污染哈希/倒排"的字符（SPEC §6.1-2）。
func stripInvisible(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		if isInvisible(r) {
			continue
		}
		b.WriteRune(r)
	}
	return b.String()
}

func isInvisible(r rune) bool {
	switch {
	case r == '\t' || r == '\n' || r == '\r':
		return false // 交给第 3 步压成空格
	case r <= 0x1f: // C0
		return true
	case r == 0x7f: // DEL
		return true
	case r >= 0x80 && r <= 0x9f: // C1
		return true
	case r >= 0x200b && r <= 0x200d: // 零宽空格/连接符
		return true
	case r == 0xfeff: // BOM / 零宽不换行空格
		return true
	case r >= 0x202a && r <= 0x202e: // 双向嵌入/覆盖
		return true
	case r >= 0x2066 && r <= 0x2069: // 双向隔离
		return true
	default:
		return false
	}
}

// collapseWhitespace 把 `[ \t\r\n]+` 压成一个空格（SPEC §6.1-3）。
func collapseWhitespace(s string) string {
	if !strings.ContainsAny(s, " \t\r\n") {
		return s
	}
	var b strings.Builder
	b.Grow(len(s))
	prevSpace := false
	for _, r := range s {
		if r == ' ' || r == '\t' || r == '\r' || r == '\n' {
			if !prevSpace {
				b.WriteByte(' ')
				prevSpace = true
			}
			continue
		}
		prevSpace = false
		b.WriteRune(r)
	}
	return b.String()
}

// truncateRunes 按字符（rune）截断，不切断 UTF-8 码点。
func truncateRunes(s string, max int) string {
	if max <= 0 {
		return ""
	}
	count := 0
	for i := range s {
		if count == max {
			return s[:i]
		}
		count++
	}
	return s
}
