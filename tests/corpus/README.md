# 跨语言一致性语料（`token_conformance.jsonl`）

**这是 Python（bridge 客户端）与 Go（KS 服务端）之间的合同执行体**：两侧读同一份文件，
谁改了分词/归一化行为谁就红。权威定义见 `KS-SPEC.md` §6.1/§6.2/§6.4；
生成与校验只有一条命令：

```bash
/usr/bin/python3 tools/gen_token_corpus.py --check     # 0 = 一致；1 = 被手改/实现漂移；2 = 用法错
/usr/bin/python3 tools/gen_token_corpus.py --out       # 有意改动才重跑，然后 review diff
/usr/bin/python3 tools/gen_token_corpus.py --summary   # 只看覆盖统计，不读写文件
```

## 一行是什么

```json
{"text":"...","normalized":"...","tokens":["..."],"sha256":"..."}
```

| 字段 | 定义 | Go 侧怎么判 |
|---|---|---|
| `text` | 输入的原文（合成数据） | 作为 `Normalize()` / `Tokens()` 的入参 |
| `normalized` | `normalize(text)`（SPEC §6.1，`hash_algo=nfkc-v1`） | `Normalize(row.Text) == row.Normalized` |
| `tokens` | **`tokens(text)`——对原文调用** | `Tokens(row.Text) == row.Tokens`（按序列比） |
| `sha256` | `sha256(normalized 的 UTF-8 字节)` 的 64 hex（= 库里的 `text_hash`，SPEC §3） | `sha256hex(row.Normalized) == row.Sha256`；**不要**对 `text` 求哈希 |

三条容易踩的细节：

1. **`tokens` 是 `tokens(text)`，不是 `tokens(normalize(text))`。** SPEC §10 的判据是
   「`normalize`/`tokens` 逐行等于语料」。两者对含全角/零宽的行**本来就不同**（例如
   `text="ＡＢＣ１２３"` → `tokens=[]`，而 `tokens(normalized)=["abc123"]`），语料把差异
   如实钉住。入库倒排用 `indexTokens(normalize(text))` 是 SPEC §6.2 的**索引规则**，
   不是本语料要钉的 `tokens()` 函数契约。
2. **`tokens` 为空写 `[]`，不是 `null`。** Go 侧请按序列比较（`nil` 与空切片等价），
   不要用 `reflect.DeepEqual` 直接比。
3. 文件是**纯 ASCII**（`ensure_ascii=True`）：中文/零宽/控制符全是 `\uXXXX` 转义。
   行按 `(text, tokens)` 升序；末尾恰好一个 `\n`；只用 LF。`--check` 会拒绝 BOM/CR/多余空行。

## `norm_impl_hash.txt`

单行 64 hex，与语料成对——只改一边会被 `--check` 抓住。

```
norm_impl_hash = sha256("\n".join(sorted(语料文件里的每一行原文)))
```

行本身已含 `text` 与 `tokens`，所以 Go 侧 `ImplHash()` 直接读**原始行**、排序、拼 `\n`、
sha256 即可；**不要**先解析再重新序列化 JSON（两端转义策略会把哈希带偏）。
`/healthz.norm_impl_hash` 若只展示前 8 位，比对只能用前缀；建议两端都保留全量。

## 覆盖（257 行，`--summary` 可复现）

中文二元组 79 / 单字·短词 13 / ASCII 连写 32 / 混合中英 22 / 标点 22 / NFKC 30 /
零宽·双向·控制符 **30**（含 4 行 `U+007F` DEL）/ 空白·换行 14 / 长文本(>500，验证截断到 500 码点) 3 /
空·emoji·边界 12。

## 已裁定（2026-11-27，`KS-SPEC.md` 已同步为下面这套口径）

1. **`tokens()` 就是现状实现：不去重、不截断。** "去重 + 上限 64"只属于 `indexTokens()`
   （SPEC §6.2）。语料钉的是 `tokens()`，所以长文本行会有几百个 token——**这是预期，不是漏钉**。
2. **`U+007F`（DEL）显式删除**，与 C0/C1 同待遇（SPEC §6.1 第 2 步已写明）；语料里有 4 行 DEL 钉住，
   不允许一端用 `unicode.IsControl`（含 DEL）、另一端按字面只删 C0/C1。
3. **本语料钉 `tokens(raw)` 与 `normalize(raw)`**；流水线用的是 `indexTokens(normalize(text))`。
   两者口径不同、不冲突——不要为了"和流水线对齐"去改语料里的 `tokens`。
4. 语料是合成数据：没有真实姓名 / `open_id` / 内网地址（`tests/test_repo_hygiene.py` 扫进 git 的文件）。

## 谁负责什么

- 语料与生成器：QA 车道（`tools/gen_token_corpus.py`、本目录）。
- Go 侧 `go:embed` + `VerifyCorpus()` + `ImplHash()`：B-08（`knowledge/internal/textnorm`）。
- Python 侧读同一语料的 pytest：`tests/test_token_conformance.py`（已落地；`pytest tests/test_token_conformance.py -q`）。
