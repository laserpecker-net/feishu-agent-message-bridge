package textnorm

import (
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"sync"
)

// corpus.jsonl 与 corpus_impl_hash.txt 是 `tests/corpus/` 下同名文件的**原样副本**
// （由 `make corpus` 只拷不改）。用 go:embed 打进二进制，启动时自检——
// 部署出去一个"分词行为与客户端不一致"的服务端，比启动失败难查一个数量级。
//
//go:embed corpus.jsonl
var corpusJSONL []byte

//go:embed corpus_impl_hash.txt
var corpusImplHashBaseline string

// CorpusRow 是语料的一行（KS-SPEC.md §6.4）：
// `text` 是原文；`normalized` = normalize(text)；`tokens` = **tokens(text)**（对原文，不是归一化后）；
// `sha256` = sha256(normalized)（即库里的 text_hash，**不是**原文的哈希）。
type CorpusRow struct {
	Text       string   `json:"text"`
	Normalized string   `json:"normalized"`
	Tokens     []string `json:"tokens"`
	SHA256     string   `json:"sha256"`
}

// CorpusRows 解析内嵌语料（保持文件顺序）。
func CorpusRows() ([]CorpusRow, error) {
	lines := corpusLines()
	rows := make([]CorpusRow, 0, len(lines))
	for i, line := range lines {
		var row CorpusRow
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			return nil, fmt.Errorf("语料第 %d 行不是合法 JSON：%w", i+1, err)
		}
		rows = append(rows, row)
	}
	return rows, nil
}

// CorpusLineCount 是内嵌语料的行数。
func CorpusLineCount() int { return len(corpusLines()) }

// CorpusBaseline 是内嵌的基线哈希（QA 生成，全 64 位小写 hex）。
func CorpusBaseline() string { return strings.TrimSpace(corpusImplHashBaseline) }

var (
	implHashOnce sync.Once
	implHash     string
)

// ImplHash 是 `/healthz.norm_impl_hash`：`sha256("\n".join(sorted(原始行)))`。
//
// 定义与 `tests/corpus/norm_impl_hash.txt` 一致：语料行本身已含 text 与 tokens，
// 所以直接对**原始行**排序后哈希；**不要**解析成结构体再序列化回去
// （两端转义策略不同会把哈希带偏，见 tests/corpus/README.md）。
func ImplHash() string {
	implHashOnce.Do(func() {
		lines := corpusLines()
		sorted := make([]string, len(lines))
		copy(sorted, lines)
		sort.Strings(sorted)
		sum := sha256.Sum256([]byte(strings.Join(sorted, "\n")))
		implHash = hex.EncodeToString(sum[:])
	})
	return implHash
}

// VerifyCorpus 逐行比对 `normalize` / `tokens` / `sha256`，并校验基线哈希。
// 返回 nil 才允许启动（main 启动链会调它）。
func VerifyCorpus() error {
	rows, err := CorpusRows()
	if err != nil {
		return err
	}

	var problems []string
	for i, row := range rows {
		line := i + 1
		if got := Normalize(row.Text); got != row.Normalized {
			problems = append(problems, fmt.Sprintf("第 %d 行 normalize 不一致：got %q want %q", line, got, row.Normalized))
		}
		if got := Tokens(row.Text); !equalTokens(got, row.Tokens) {
			problems = append(problems, fmt.Sprintf("第 %d 行 tokens 不一致：got %v want %v", line, got, row.Tokens))
		}
		if got := hashOfString(row.Normalized); got != row.SHA256 {
			problems = append(problems, fmt.Sprintf("第 %d 行 sha256 不一致：got %s want %s", line, got, row.SHA256))
		}
		if len(problems) >= 8 {
			problems = append(problems, "（只列前 8 条）")
			break
		}
	}

	if got, want := ImplHash(), CorpusBaseline(); got != want {
		problems = append(problems, fmt.Sprintf("norm_impl_hash 与基线不一致：got %s want %s"+
			"（改过 corpus.jsonl 却忘了同步 corpus_impl_hash.txt，或分词实现漂移）", got, want))
	}

	if len(problems) > 0 {
		return fmt.Errorf("一致性语料自检失败（%d 处）：\n  - %s", len(problems), strings.Join(problems, "\n  - "))
	}
	return nil
}

// hashOfString 是 sha256 的 64 位小写 hex（text_hash 的定义）。
func hashOfString(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

// corpusLines 返回语料文件的非空行（去掉末尾换行带来的空行）。
func corpusLines() []string {
	raw := strings.Split(string(corpusJSONL), "\n")
	lines := make([]string, 0, len(raw))
	for _, line := range raw {
		if line == "" {
			continue
		}
		lines = append(lines, line)
	}
	return lines
}

// equalTokens 按序列比较；nil 与空切片等价（语料把空写成 []，Go 侧可能拿到 nil）。
func equalTokens(got, want []string) bool {
	if len(got) != len(want) {
		return false
	}
	for i := range got {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}
