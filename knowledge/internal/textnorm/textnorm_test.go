package textnorm

import (
	"strings"
	"testing"
	"unicode/utf8"
)

// 当前基线（tests/corpus/norm_impl_hash.txt）。QA 追加语料时必须同步更新这里与文件——
// 两边不一致就是行为漂移，测试应当红。
const wantImplHash = "85c0f0813c5fc82ac0629e61a7fb11a42abf77919f4b9920e1a89a6564efc6f8"

func TestVerifyCorpus(t *testing.T) {
	if err := VerifyCorpus(); err != nil {
		t.Fatalf("一致性语料自检失败（Go 侧 normalize/tokens 与语料不符）：%v", err)
	}
}

func TestCorpusLoaded(t *testing.T) {
	if got := CorpusLineCount(); got != 257 {
		t.Errorf("内嵌语料行数 = %d，期望 257（应为 tests/corpus/token_conformance.jsonl 的副本）", got)
	}
	rows, err := CorpusRows()
	if err != nil {
		t.Fatalf("解析语料失败：%v", err)
	}
	if len(rows) != CorpusLineCount() {
		t.Errorf("解析行数 = %d，与 CorpusLineCount = %d 不一致", len(rows), CorpusLineCount())
	}
}

func TestImplHashMatchesBaselineFile(t *testing.T) {
	if got := ImplHash(); got != wantImplHash {
		t.Fatalf("ImplHash = %s，期望 %s", got, wantImplHash)
	}
	if got := CorpusBaseline(); got != wantImplHash {
		t.Fatalf("内嵌基线 = %s，期望 %s（corpus_impl_hash.txt 与语料不同步）", got, wantImplHash)
	}
	// 稳定：多次调用同值（缓存不影响结果）
	for i := 0; i < 3; i++ {
		if ImplHash() != wantImplHash {
			t.Fatal("ImplHash 不稳定")
		}
	}
	if len(ImplHash()) != 64 {
		t.Errorf("norm_impl_hash 长度 = %d，期望 64", len(ImplHash()))
	}
}

// tokens 是 indexTokens 的子集：语料每一行都要成立（SPEC §6.4 的额外断言）。
func TestTokensSubsetOfIndexTokens(t *testing.T) {
	rows, err := CorpusRows()
	if err != nil {
		t.Fatalf("解析语料失败：%v", err)
	}
	for i, row := range rows {
		idx := IndexTokens(row.Text)
		have := make(map[string]struct{}, len(idx))
		for _, tok := range idx {
			have[tok] = struct{}{}
		}
		for _, tok := range Tokens(row.Text) {
			if _, ok := have[tok]; !ok {
				t.Fatalf("第 %d 行：tokens() 的 %q 不在 indexTokens() 里（indexTokens 必须是超集）", i+1, tok)
			}
		}
		if len(idx) > 64 {
			t.Fatalf("第 %d 行：indexTokens 长度 %d > 64", i+1, len(idx))
		}
	}
}

func TestNormalizeBasicRules(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{"空串", "", ""},
		{"纯空白", "   \t\r\n  ", ""},
		{"空白压缩", "a \t\r\n b", "a b"},
		{"连续空格", "a     b", "a b"},
		{"NFKC 全角", "ＡＢＣ１２３", "ABC123"},
		{"NFKC ㈱", "㈱", "(株)"},
		{"NFKC NBSP", "a\u00a0b", "a b"},
		{"删除零宽", "a\u200bb\ufeffc\u200d", "abc"},
		{"删除双向控制符", "a\u202ab\u202ec\u2066d\u2069", "abcd"},
		{"删除 C0", "a\u0000\u0001b\u001fc", "abc"},
		{"删除 DEL", "a\u007fb", "ab"},
		{"删除 C1", "a\u0080\u009fb", "ab"},
		{"保留制表换行转空格", "a\nb\r\nc\td", "a b c d"},
		{"首尾去空格", "  正文  ", "正文"},
		{"中文全角空格", "中文　空格", "中文 空格"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := Normalize(c.in); got != c.want {
				t.Errorf("Normalize(%q) = %q，期望 %q", c.in, got, c.want)
			}
		})
	}
}

func TestNormalizeTruncatesTo500Runes(t *testing.T) {
	long := strings.Repeat("字", 600)
	got := Normalize(long)
	if n := utf8.RuneCountInString(got); n != MaxNormalizedRunes {
		t.Fatalf("截断后 rune 数 = %d，期望 %d", n, MaxNormalizedRunes)
	}
	// 不能把多字节字符切成半个
	if !utf8.ValidString(got) {
		t.Fatal("截断后不是合法 UTF-8")
	}
}

func TestTokensRules(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want []string
	}{
		{"空串", "", nil},
		{"单字汉字段保留", "钱", []string{"钱"}},
		{"汉字二元组", "本月收入", []string{"本月", "月收", "收入"}},
		{"不去重", "收入收入", []string{"收入", "入收", "收入"}},
		{"ASCII 小写", "ABC_def", []string{"abc_def"}},
		{"ASCII 在前、汉字在后", "abc 收入 5000 合计", []string{"abc", "5000", "收入", "合计"}},
		{"纯符号无 token", "！？。，", nil},
		{"全角字母不算 ASCII 词", "ＡＢＣ１２３", nil},
		{"下划线连写算一个词", "LP_3000", []string{"lp_3000"}},
		{"连字符切开", "LP-3000", []string{"lp", "3000"}},
		{"扩展 A 区汉字", "\u3400\u3401", []string{"\u3400\u3401"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := Tokens(c.in)
			if len(got) != len(c.want) {
				t.Fatalf("Tokens(%q) = %v，期望 %v", c.in, got, c.want)
			}
			for i := range got {
				if got[i] != c.want[i] {
					t.Fatalf("Tokens(%q) = %v，期望 %v", c.in, got, c.want)
				}
			}
		})
	}
}

// tokens() 不去重、不截断：长文本 299 个二元组是预期（SPEC §6.2）。
func TestTokensDoesNotDedupeOrTruncate(t *testing.T) {
	var b strings.Builder
	for i := 0; i < 300; i++ {
		b.WriteRune(rune(0x4e00 + i))
	}
	toks := Tokens(b.String())
	if len(toks) != 299 {
		t.Fatalf("300 个汉字的 tokens 数 = %d，期望 299（不去重不截断）", len(toks))
	}
	idx := IndexTokens(b.String())
	if len(idx) != 64 {
		t.Fatalf("indexTokens 长度 = %d，期望 64（上限）", len(idx))
	}
}

func TestIndexTokensRules(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want []string
	}{
		{"空串", "", nil},
		{"ASCII 连写补一份", "LP-3000", []string{"lp", "3000", "lp3000"}},
		{"纯数字连写", "3000-5000", []string{"3000", "5000", "30005000"}},
		{"点号连写", "v1.2", []string{"v1", "2", "v12"}},
		{"无分隔符不重复加", "abc", []string{"abc"}},
		{"下划线已在词内", "LP_3000", []string{"lp_3000"}},
		{"中英混合", "价格LP-3000型", IndependentTokens("价格LP-3000型")},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := IndexTokens(c.in)
			if len(got) != len(c.want) {
				t.Fatalf("IndexTokens(%q) = %v，期望 %v", c.in, got, c.want)
			}
			for i := range got {
				if got[i] != c.want[i] {
					t.Fatalf("IndexTokens(%q) = %v，期望 %v", c.in, got, c.want)
				}
			}
		})
	}
}

// IndependentTokens 是"按文档序手写"的期望值（只在本测试里用，避免用被测函数自证）。
func IndependentTokens(_ string) []string {
	// "价格LP-3000型"：tokens 先 ASCII 后汉字 → lp, 3000, 价格(价格是 2 字→二元组"价格"), 型；
	// 再补 ASCII 连写 lp3000；去重保序。
	return []string{"lp", "3000", "价格", "型", "lp3000"}
}

func TestIndexTokensTruncatesAt64(t *testing.T) {
	parts := make([]string, 0, 70)
	for i := 0; i < 70; i++ {
		parts = append(parts, string(rune('a'+i%26))+strings.Repeat("x", i%5+1)+"-"+string(rune('0'+i%10)))
	}
	got := IndexTokens(strings.Join(parts, " "))
	if len(got) != 64 {
		t.Fatalf("indexTokens 长度 = %d，期望 64（上限）", len(got))
	}
	seen := map[string]bool{}
	for _, tok := range got {
		if seen[tok] {
			t.Fatalf("indexTokens 输出里有重复 %q（必须去重保序）", tok)
		}
		seen[tok] = true
	}
}

// LP-3000 与 LP3000 必须互相命中（SPEC §6.2 举的例子，检索层再验一次）。
func TestAsciiCompoundCrossHit(t *testing.T) {
	indexed := setOf(IndexTokens("LP-3000 型号说明"))
	if _, ok := indexed["lp3000"]; !ok {
		t.Fatalf("对 'LP-3000' 建索引时缺少 lp3000：%v", IndexTokens("LP-3000 型号说明"))
	}
	query := setOf(IndexTokens("LP3000"))
	if _, ok := query["lp3000"]; !ok {
		t.Fatalf("用 'LP3000' 查询时缺少 lp3000：%v", IndexTokens("LP3000"))
	}

	// 反向：索引 LP3000，查询 LP-3000
	indexed2 := setOf(IndexTokens("LP3000 型号说明"))
	query2 := setOf(IndexTokens("LP-3000"))
	if _, ok := indexed2["lp3000"]; !ok {
		t.Fatal("对 'LP3000' 建索引时缺少 lp3000")
	}
	if _, ok := query2["lp3000"]; !ok {
		t.Fatal("用 'LP-3000' 查询时缺少 lp3000")
	}
}

func TestTextHashAndLocalHash(t *testing.T) {
	// 空串的 sha256 是已知常量，也是语料第一行
	if got, want := TextHash(""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"; got != want {
		t.Errorf("TextHash(\"\") = %s，期望 %s", got, want)
	}
	// text_hash 先归一化再哈希：带全角/空白的同一个意思得到同一个 hash
	if TextHash("ＡＢＣ") != TextHash("ABC") {
		t.Error("text_hash 应先 normalize：全角与半角应一致")
	}
	if TextHash("  a   b  ") != TextHash("a b") {
		t.Error("text_hash 应先 normalize：空白差异应被抹平")
	}
	// LocalHash 是前 32 位
	h := TextHash("测试正文")
	if l := LocalHash("测试正文"); len(l) != 32 || !strings.HasPrefix(h, l) {
		t.Errorf("LocalHash = %q，期望 TextHash[:32] = %q", l, h[:32])
	}
}

func TestNormalizeIdempotent(t *testing.T) {
	for _, s := range []string{
		"  正文  ",
		"a\tb\nc",
		"㈱全角Ａ１",
		strings.Repeat("长", 600),
		"零宽\u200b测试\ufeff",
	} {
		once := Normalize(s)
		if twice := Normalize(once); twice != once {
			t.Errorf("Normalize 不幂等：%q → %q → %q", s, once, twice)
		}
	}
}

func setOf(tokens []string) map[string]struct{} {
	out := make(map[string]struct{}, len(tokens))
	for _, tok := range tokens {
		out[tok] = struct{}{}
	}
	return out
}
