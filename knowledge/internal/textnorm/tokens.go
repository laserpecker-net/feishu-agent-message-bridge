package textnorm

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"unicode/utf8"
)

// maxIndexTokens 是 indexTokens 的上限（SPEC §6.2）：去重/截断只发生在这里，
// `Tokens()` 本身不去重不截断。
const maxIndexTokens = 64

// Tokens 是 SPEC §6.2 的 `tokens()`：**与 Python 侧 `teach_tokens.py::tokens()` 逐字节一致**
// （由语料钉死），入参是**原文**（不是 normalize 之后的文本）。
//
// 算法（现状实现，不许改语义）：
//   - 先取全部 ASCII 词（`[A-Za-z0-9_]` 连写，转小写）；
//   - 再取全部汉字连续段（基本区 U+4E00–U+9FFF + 扩展 A U+3400–U+4DBF）的**二元组**，
//     长度 1 的段保留该单字；
//   - **不去重、不截断**（长文本会有几百个 token，这是预期）。
//
// 注意顺序：ASCII 词全部在前、汉字二元组全部在后——这是 Python 现状实现的产物，
// 语料如实钉住了它，Go 侧照抄，不要"顺手改成文档序"。
func Tokens(text string) []string {
	if text == "" {
		return nil
	}
	lowered := strings.ToLower(text)

	// 第一趟：ASCII 词（字母/数字/下划线连写）
	var words []string
	start := -1
	for i, r := range lowered {
		if isASCIIWordRune(r) {
			if start < 0 {
				start = i
			}
			continue
		}
		if start >= 0 {
			words = append(words, lowered[start:i])
			start = -1
		}
	}
	if start >= 0 {
		words = append(words, lowered[start:])
	}

	// 第二趟：汉字连续段 → 二元组（单字段保留单字）
	run := make([]rune, 0, 16)
	flushRun := func() {
		switch len(run) {
		case 0:
			return
		case 1:
			words = append(words, string(run))
		default:
			for i := 0; i+1 < len(run); i++ {
				words = append(words, string(run[i:i+2]))
			}
		}
		run = run[:0]
	}
	for _, r := range lowered {
		if isCJK(r) {
			run = append(run, r)
			continue
		}
		flushRun()
	}
	flushRun()

	return words
}

// IndexTokens 是 SPEC §6.2 的 `indexTokens()`，**全仓唯一一处定义**：
//
//	indexTokens(txt) = dedupe(tokens(txt) ∪ {ASCII 连写})，上限 64
//
// `LP-3000` 经 `Tokens()` 得到 `lp`、`3000`，这里额外补一个 `lp3000`，
// 于是 `LP3000` 与 `LP-3000` 能互相命中。入库倒排与查询倒排都必须调它。
func IndexTokens(txt string) []string {
	if txt == "" {
		return nil
	}
	out := make([]string, 0, 72)
	seen := make(map[string]struct{}, 72)
	appendTok := func(tok string) bool {
		if tok == "" {
			return true
		}
		if _, ok := seen[tok]; ok {
			return true
		}
		seen[tok] = struct{}{}
		out = append(out, tok)
		return len(out) < maxIndexTokens
	}

	for _, tok := range Tokens(txt) {
		if !appendTok(tok) {
			return out
		}
	}
	for _, compact := range asciiCompounds(txt) {
		if !appendTok(compact) {
			return out
		}
	}
	return out
}

// asciiCompounds 找出文本里"带分隔符的 ASCII 连写"的压缩形式（小写、去掉 `-` 与 `.`）。
// 只处理 `-`/`.` 连接（`LP-3000`、`v1.2`）：这是 SPEC §6.2 举的例子；
// 其它标点不做二次压缩，避免凭空造词。
func asciiCompounds(txt string) []string {
	lowered := strings.ToLower(txt)
	var out []string
	segStart, segEnd := -1, -1
	hasSep := false
	flush := func() {
		if segStart < 0 {
			return
		}
		seg := lowered[segStart:segEnd]
		hadSep := hasSep
		segStart, segEnd, hasSep = -1, -1, false
		if !hadSep {
			return
		}
		if compact := stripNonASCIIWord(seg); compact != "" {
			out = append(out, compact)
		}
	}
	for i, r := range lowered {
		if isASCIIWordRune(r) || r == '-' || r == '.' {
			if segStart < 0 {
				segStart = i
			}
			segEnd = i + utf8.RuneLen(r)
			if r == '-' || r == '.' {
				hasSep = true
			}
			continue
		}
		flush()
	}
	flush()
	return out
}

// stripNonASCIIWord 只留 `[a-z0-9_]`（压缩后的连写形式）。
func stripNonASCIIWord(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		if isASCIIWordRune(r) {
			b.WriteRune(r)
		}
	}
	return b.String()
}

// TextHash 是库里的 `text_hash`：sha256(normalize(text)) 的 64 位小写 hex（SPEC §3/§6.5）。
func TextHash(text string) string {
	sum := sha256.Sum256([]byte(Normalize(text)))
	return hex.EncodeToString(sum[:])
}

// LocalHash 是 `local_hashes` 用的 32 位小写 hex（`TextHash(text)[:32]`，SPEC §5.2）。
// 截断只在这里发生，调用点不要各切一刀。
func LocalHash(text string) string {
	return TextHash(text)[:32]
}

func isASCIIWordRune(r rune) bool {
	return (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '_'
}

func isCJK(r rune) bool {
	return (r >= 0x3400 && r <= 0x4dbf) || (r >= 0x4e00 && r <= 0x9fff)
}
