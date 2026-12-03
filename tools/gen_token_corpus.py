#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 / 校验跨语言一致性语料 ``tests/corpus/token_conformance.jsonl``（Q-01）。

## 这个文件钉的是什么

同一个"分词 + 归一化"要在**两份实现**里给出逐字节相同的答案：Python（bridge 侧读
教材、算 ``text_hash``）与 Go（KS 侧建倒排、算 ``norm_impl_hash``）。语料是这条跨语言
合同的**执行体**——两侧同读同一份文件，谁改了行为谁就红。

- ``normalize()`` / ``tokens()`` 的**唯一实现**是仓库根 ``teach_tokens.py``（规范定义见
  ``KS-SPEC.md`` §6.1/§6.2）。本脚本只 **import**，既不自己实现一遍、也绝不修改别的文件；
  ``bridge/memory.py`` 与其它调用方都是 ``from teach_tokens import ...``，所以这里若发现
  "另一份真的独立实现"（不是同一个函数对象）就直接报漂移，不静默取其一；
- 每一行的 ``tokens`` 是 ``tokens(text)``——对**原文**调用，**不是**
  ``tokens(normalize(text))``（SPEC §10 的判据是「``normalize``/``tokens`` 逐行等于语料」）。
  两者对含零宽/全角的输入本来就不一样，语料把差异**如实钉住**：
  入库倒排用的是组合 ``indexTokens(normalize(text))``，那是 §6.2 的索引规则，
  不是本语料要钉的 ``tokens()`` 函数契约。

## 每行格式（4 个键，顺序固定，不多不少）

    {"text": "...", "normalized": "...", "tokens": ["..."], "sha256": "..."}

- ``sha256`` = ``sha256(normalized 的 UTF-8 字节)`` 的 64 位小写 hex，就是数据库里的
  ``text_hash``（SPEC §3）。**不是** 原文的哈希。
- ``tokens`` 为空时写 ``[]``（不写 ``null``）；Go 侧请按**序列**比较
  （``nil`` 与空切片等价），不要用 ``reflect.DeepEqual`` 直接比。
- 文件用 ``ensure_ascii=True`` 序列化：整份文件是纯 ASCII，零宽/双向控制符都是
  ``\\uXXXX`` 转义，肉眼可审、diff 可读、不藏不可见字符。
- 行按 ``(text, tokens)`` 升序排序；只去重 ``text`` 完全相同的行。
- 文件末尾恰好一个 ``\\n``，只用 LF。

## 附带的基线常量

``tests/corpus/norm_impl_hash.txt``：单行，64 hex。定义（两侧都能照抄，无需 JSON 解析）：

    norm_impl_hash = sha256("\\n".join(sorted(文件里每一行的原文文本)))

也就是"语料全量 text→tokens"的哈希：行本身已经包含 text 与 tokens，所以直接对
**原始行**排序后哈希即可，Go 侧 ``ImplHash()`` 读文件行、排序、拼 ``\\n``、sha256。
**不**对重新序列化的 JSON 求哈希（那样会被两端的转义策略带偏）。
``/healthz.norm_impl_hash`` 若只展示前 8 位，比较只能用前缀，建议两端都保留全量。

## 已裁定（2026-11-27，``KS-SPEC.md`` 已同步；语料钉的是**现状实现**）

1. ``tokens()`` = 现状实现：**不去重、不截断**（长文本行产出几百个 token 是预期）。
   "去重 + 上限 64"只属于 ``indexTokens()``（§6.2）；语料钉不到 ``indexTokens``，
   所以这里**不会**出现 64 这个数。
2. ``U+007F``（DEL）与 C0/C1 一样**显式删除**（§6.1 第 2 步已写明），语料里有 DEL 行钉住。
3. 语料钉 ``tokens(raw)`` + ``normalize(raw)``；流水线是 ``indexTokens(normalize(text))`` ——
   两者口径不同、不冲突（不要为了"对齐流水线"去改语料里的 tokens）。

## 用法

    /usr/bin/python3 tools/gen_token_corpus.py --out tests/corpus/token_conformance.jsonl
    /usr/bin/python3 tools/gen_token_corpus.py --check [路径]
    /usr/bin/python3 tools/gen_token_corpus.py --summary
    /usr/bin/python3 tools/gen_token_corpus.py --print-impl-hash

``--check`` 逐行比对 ``text`` / ``normalized`` / ``tokens`` / ``sha256`` 四个字段并校验
``norm_impl_hash.txt``：任何一处被手改（含多一行、少一行、换顺序、改空白）都是非 0 退出。

退出码：``0`` 一致；``1`` 不一致（被手改 / 实现漂移）；``2`` 用法错误或文件不可读。

## 边界

- 只用标准库；不联网；不写 ``bridge/**``；不修改任何既有文件。
- 语料是**合成数据**，不含真实姓名 / open_id / 内部地址（仓库脱敏门禁
  ``tests/test_repo_hygiene.py`` 会扫到进 git 的文件）。
- ``--out`` 是原子写（同目录临时文件 + ``os.replace``），中断不会留半份。
"""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS_DIR = REPO_ROOT / 'tests' / 'corpus'
DEFAULT_OUT = CORPUS_DIR / 'token_conformance.jsonl'
HASH_FILE = CORPUS_DIR / 'norm_impl_hash.txt'

#: 每行的键与顺序（多了少了都算手改）。
CORPUS_FIELDS = ('text', 'normalized', 'tokens', 'sha256')
#: normalize() 截断长度（rune / 码点计数，不是字节）。
MAX_RUNES = 500
#: 语料最少行数（Q-01 要求 ≥200）。
MIN_ROWS = 200
# ---------------------------------------------------------------------------
# 实现来源：tokens/normalize 只有一处实现 teach_tokens.py（本文件不复制任何算法）
# ---------------------------------------------------------------------------


class Impl(object):
    """tokens/normalize 的实际来源，以及它是从哪加载的（报错时要能说清楚）。"""

    def __init__(self, tokens, normalize, source, notes=()):
        self.tokens = tokens
        self.normalize = normalize
        self.source = source
        self.notes = list(notes)


def _load_single_impl():
    """加载**唯一**实现 teach_tokens.py；缺 tokens/normalize 就硬失败，不降级。"""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    try:
        import teach_tokens
    except Exception as error:  # 导入失败要说清原因，不能让 --check 静默变绿
        raise SystemExit('无法加载唯一实现 teach_tokens.py（F-01 产物）：%s: %s'
                         % (type(error).__name__, error))
    missing = [name for name in ('tokens', 'normalize')
               if not callable(getattr(teach_tokens, name, None))]
    if missing:
        raise SystemExit('teach_tokens.py 缺少 %s()：实现不完整，先修 F-01 再生成语料'
                         % '/'.join(missing))
    return teach_tokens


def resolve_impl():
    """加载唯一实现；若仓里同时存在**另一份真的独立实现**，先做漂移交叉比对。

    F-01 之后 ``bridge/memory.py`` 只是 ``from teach_tokens import tokens``（同一个函数对象），
    所以正常情况下这里没有"第二份"可比；只有真的有人复制了一份算法时才会比对出声。
    """
    module = _load_single_impl()
    notes = []
    impl = Impl(module.tokens, module.normalize, 'teach_tokens', notes)
    impl._other_tokens = None
    try:
        from bridge import memory
    except Exception:
        notes.append('bridge.memory 暂时导入不了，跳过跨模块一致性比对')
    else:
        mirror = getattr(memory, 'tokens', None)
        if callable(mirror) and mirror is not module.tokens:
            notes.append('bridge.memory.tokens 不是 teach_tokens.tokens 的对象本身，已做逐行交叉比对')
            impl._other_tokens = mirror
        else:
            notes.append('bridge.memory 复用 teach_tokens.tokens（同一函数对象，无第二份实现）')
    return impl


# ---------------------------------------------------------------------------
# 语料内容：全部合成数据。分类只用于 --summary 与覆盖自检，不进文件。
# ---------------------------------------------------------------------------

_CJK_SENTENCES = [
    '本月收入合计以对账单为准',
    '包装尺寸表在共享盘第三层目录',
    '上新素材先走运营确认再给设计出图',
    '交付节点以合同附件里的排期为准',
    '库存不足时先联系仓库再回复客户',
    '报价单不在群里报底价',
    '灰度发布先放一个进线观察十分钟',
    '回滚之前先备份数据库',
    '白名单加一行就能加一台机器',
    '隧道断了等于全员降级',
    '审批链走到财务就停住不动',
    '发票抬头按合同主体填写',
    '质检不合格的批次整批退回',
    '打样费用先走预算再下单',
    '售后投诉当天必须有人回',
    '物流单号同步到工单里',
    '会议纪要的结论写进待办',
    '周报只写结论不写过程',
    '成本毛利按季度复盘',
    '版本冻结之后只修阻断问题',
]

_CJK_PHRASES = [
    '报价单', '价格口径', '上新流程', '交付节点', '客户确认', '库存',
    '补货', '包装尺寸', '素材', '设计出图', '运营', '复盘',
    '会议纪要', '审批', '合同', '发票', '对账', '排期',
    '需求', '验收', '灰度', '上线', '回滚', '备份',
    '恢复', '权限', '白名单', '隧道', '密钥', '环境变量',
    '日志', '监控', '告警', '工单', '值班', '周报',
    '预算', '成本', '毛利', '单价', '数量', '批次',
]

_CJK_SINGLE = ['钱', '价', '库', '码', '单', '率', '量', '款', '账', '样']

_ASCII_ROWS = [
    'LP3000', 'lp3000', 'LP-3000', 'lp_3000', 'abc123', 'a1b2c3d4e5f6',
    'sku_0001', 'sku-0001', 'v1.2.3', 'HTTPS', 'MixedCase', 'x',
    'a_b_c', 'sn_2026_11', 'batch#7', 'order123456', 'user@example.test',
    '2026-11-27', '10:30', 'v2', 'AK47', 'zzz', 'id_9f8e7d6c',
    'SKU0001', 'sku 0001', '__dunder__', 'x_', '_x', '007',
    'PO-2026-11', 'SF1234567890', 'rev_20261127',
]

_MIXED_ROWS = [
    '把 LP-3000 的价格口径发我',
    '第 12 条：灰度发布 v1.2.3 先放一个进线',
    '报价单 draft_v2 在共享盘',
    '单号 SF1234567890 已发出',
    '请核对 PO-2026-11 的交付节点',
    'sku_0001 库存不足，先别回客户',
    '型号 AK47 的图纸在版本库里',
    'batch#7 的质检结论是什么',
    'order123456 对应的发票开了吗',
    '10:30 的评审会改到 14:00',
    'v2 接口加了一个可选字段',
    'HTTP 500 要看 req_id 再定位',
    'X-KS-Open-Id 只放请求头',
    'budget_ms 必须小于 read 超时',
    'queries 最多 12 条，第 13 条走本地',
    'local_hashes 最多 500 条',
    'notes_max_chars 默认 3400',
    'charter 总长上限 600 字',
    'norm_impl_hash 不一致就停报 usage',
    'allowed_open_ids 只回数量不回名单',
    'hash_algo 是 nfkc-v1',
    'php 和 go 两种实现都要过语料',
]

_PUNCT_ROWS = [
    '价格！？', '口径，。；：', '——……', '（备注）', '「引用」', '《规范》',
    '【待办】', '50%→80%', 'A/B 测试', '3.14', '-_-', '***', '###',
    '→ ← ↑ ↓', '√ ×', '①②③', '＋－×÷', '…', '~~~', '!!!!',
    '（价格）口径', '收（支）对账',
]

_NFKC_ROWS = [
    'ＡＢＣ１２３', 'ａｂｃ＿１２３', '１０：００', 'Ⅻ', '²', '½', '㈱',
    'ﬁle', 'ｈｅｌｌｏ', '全角空格\u3000分隔', '①', '㈱東京', 'ｅｘａｍｐｌｅ＠ｔｅｓｔ',
    '•••', '③④⑤', '价格ＡＢＣ１２３', 'ＬＰ－３０００',
    '量：１２ｋｇ', '温度２５℃', '直径⌀８０',
    'Ｖ１．２．３', 'ｓｋｕ＿０００１',
]

_ZERO_WIDTH_ROWS = [
    '定价\u200b口径', '\ufeff开头有BOM', '中\u200c文', '连\u200d接',
    'abc\u200bdef', '\u202a价格\u202c', '\u2066口径\u2069',
    '价格\u0000口径', '文本\x07响铃', 'C1\u0085控制',
    '前后\u200b\u200b\u200b多零宽', 'BOM\uFEFF在中间',
    '\u202b右到左嵌入\u202c', '\u2069收尾隔离',
    'lp\u200b3000', 'sku_\u200b0001',
    '\x01\x02\x03控制在前', '正文\x1f单元分隔',
    'ａ\u200bｂ全角零宽', '价格\u200d\u200d口径',
]

_WHITESPACE_ROWS = [
    '  首尾空格  ', 'a\tb', '多\r\n行\n文本', '\r旧式换行\r',
    '\t\t\t全是制表', '中 文 空 格', 'a\r\n\r\n\r\nb',
    '价格 \t 口径', '保留 单个 空格', '\n\n\n',
    '行尾空格 \n', ' \t\r 混排空白 \t ', '两\t个\t制表',
    'a\rb\r\nc\nd',
]

#: SPEC §6.1 第 2 步显式删除的 ``DEL``（U+007F）。DEL 单独成组是因为它**不在**
#: C0(0x00–0x1F) / C1(0x80–0x9F) 里：不写进语料，两端就会出现一个用 ``unicode.IsControl``
#: （含 DEL）、一个按字面删，而谁也发现不了。2026-11-27 这行措辞进了 SPEC，语料同步补上。
_DEL_ROWS = [
    '\x7f',
    'a\x7fb',
    '价格\x7f口径',
    '\x7fDEL在开头',
]

_MISC_ROWS = [
    '', ' ', '\u3000', '\u200b\u200b', '😀', '价格😀口径',
    '🙂🙂', '中文＋emoji😀混排', '-', '—', '---', '0'
]


def _long_text(seed, repeat):
    """造 >500 字的长文本（验证 normalize 截断到 500 码点）。"""
    chunks = []
    for index in range(repeat):
        chunks.append(_CJK_PHRASES[(seed * 7 + index) % len(_CJK_PHRASES)])
    return '，'.join(chunks)


def _fullwidth(text):
    """ASCII → 全角（NFKC 会折回去，用来钉 NFKC 的可逆覆盖）。"""
    out = []
    for ch in text:
        code = ord(ch)
        out.append(chr(code + 0xFEE0) if 0x21 <= code <= 0x7E else ch)
    return ''.join(out)


def _with_zero_width(text, step=3):
    """每 step 个字符插一个 U+200B（钉零宽删除，且不改变 tokens 口径里的可见字符）。"""
    out = []
    for index, ch in enumerate(text):
        if index and index % step == 0:
            out.append('\u200b')
        out.append(ch)
    return ''.join(out)


def corpus_categories():
    """返回 [(分类, [text, ...]), ...]：顺序固定 ⇒ 生成结果确定。"""
    categories = []

    chinese = list(_CJK_SENTENCES)
    chinese.extend('%s%s' % (_CJK_PHRASES[index], _CJK_PHRASES[index + 1])
                   for index in range(len(_CJK_PHRASES) - 1))
    chinese.extend('%s、%s' % (_CJK_PHRASES[index], _CJK_PHRASES[(index * 7 + 3) % len(_CJK_PHRASES)])
                   for index in range(18))
    categories.append(('中文二元组', chinese))

    categories.append(('单字/短词', list(_CJK_SINGLE) + ['价格', '口径', '库位']))
    categories.append(('ASCII 连写', list(_ASCII_ROWS)))
    categories.append(('混合中英', list(_MIXED_ROWS)))
    categories.append(('标点符号', list(_PUNCT_ROWS)))
    categories.append(('NFKC', list(_NFKC_ROWS) + [_fullwidth(row) for row in _ASCII_ROWS[:10]]))
    categories.append(('零宽/双向/控制符',
                       list(_ZERO_WIDTH_ROWS) + list(_DEL_ROWS)
                       + [_with_zero_width(row) for row in _CJK_SENTENCES[:6]]))
    categories.append(('空白/换行', list(_WHITESPACE_ROWS)))
    categories.append(('长文本(>500)', [_long_text(1, 200), _long_text(2, 260), _long_text(3, 320)]))
    categories.append(('空/emoji/边界', list(_MISC_ROWS)))
    return categories


#: 每个分类的最少行数：覆盖缺了就在 --out/--check 时报错，不靠人眼看。
_MIN_PER_CATEGORY = {
    '中文二元组': 40,
    '单字/短词': 8,
    'ASCII 连写': 20,
    '混合中英': 15,
    '标点符号': 15,
    'NFKC': 20,
    '零宽/双向/控制符': 15,
    '空白/换行': 10,
    '长文本(>500)': 2,
    '空/emoji/边界': 8,
}


def build_rows(impl):
    """生成行（已排序、已按 text 去重）。任何行为漂移在这里一次性暴露。"""
    categories = corpus_categories()
    seen = {}
    rows = []
    for category, texts in categories:
        for text in texts:
            if text in seen:
                continue
            seen[text] = category
            rows.append(_row(impl, text, category))
    if len(rows) < MIN_ROWS:
        raise SystemExit('语料只有 %d 行，少于 Q-01 要求的 %d 行' % (len(rows), MIN_ROWS))
    counts = {}
    for row in rows:
        counts[row['_category']] = counts.get(row['_category'], 0) + 1
    missing = ['%s（%d < %d）' % (name, counts.get(name, 0), need)
               for name, need in _MIN_PER_CATEGORY.items() if counts.get(name, 0) < need]
    if missing:
        raise SystemExit('语料覆盖不足：%s' % '；'.join(missing))
    rows.sort(key=lambda row: (row['text'], row['tokens']))
    return rows, counts


def _row(impl, text, category):
    normalized = impl.normalize(text)
    tokens = list(impl.tokens(text))
    row = {
        'text': text,
        'normalized': normalized,
        'tokens': tokens,
        'sha256': hashlib.sha256(normalized.encode('utf-8')).hexdigest(),
        '_category': category,
    }
    if category.startswith('长文本'):
        # 长文本行必须真的触发截断，否则这条判据就是空的。
        if len(normalized) != MAX_RUNES:
            raise SystemExit('长文本行没有被截断到 %d 码点（实测 %d，原文 %d 码点）：%r…'
                             % (MAX_RUNES, len(normalized), len(text), text[:24]))
    # 双实现交叉比对（F-01 迁移期）：tokens 必须逐行一致，否则说明行为被改动了。
    other = getattr(impl, '_other_tokens', None)
    if other is not None:
        mirror = list(other(text))
        if mirror != tokens:
            raise SystemExit('tokens 双实现不一致，先裁定再生成语料：\n  text=%r\n  %s=%r\n  bridge.memory=%r'
                             % (text, impl.source, tokens, mirror))
    return row


def slim(row):
    """落盘/校验用的 4 键视图（内部 _category 不进文件）。"""
    return {field: row[field] for field in CORPUS_FIELDS}


def serialize_line(row):
    """一行 JSONL：纯 ASCII 转义、紧凑分隔、键顺序固定。"""
    return json.dumps(slim(row), ensure_ascii=True, separators=(',', ':'))


def build_corpus(impl):
    rows, counts = build_rows(impl)
    lines = [serialize_line(row) for row in rows]
    impl_hash = hashlib.sha256('\n'.join(sorted(lines)).encode('utf-8')).hexdigest()
    return rows, counts, lines, impl_hash


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def _brief(value, limit=160):
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + '…'


def check_corpus(path, rows, impl_hash):
    """逐行比对四个字段 + 基线常量。返回 (problems, 行数)。"""
    problems = []
    if not path.exists():
        return ['语料文件不存在：%s（先跑 --out 生成）' % path], 0
    raw = path.read_bytes()
    if raw.startswith(b'\xef\xbb\xbf'):
        problems.append('文件带 BOM（应为无 BOM 的 UTF-8）')
    if b'\r' in raw:
        problems.append('文件含 CR（应只用 LF）')
    if raw and not raw.endswith(b'\n'):
        problems.append('文件末尾缺一个换行')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as error:
        return problems + ['不是合法 UTF-8：%s' % error], 0
    lines = text.splitlines()
    if len(lines) != len(rows):
        problems.append('行数不一致：文件 %d 行，期望 %d 行' % (len(lines), len(rows)))
    for number, (line, expected) in enumerate(zip(lines, rows), 1):
        try:
            got = json.loads(line)
        except ValueError as error:
            problems.append('第 %d 行 JSON 解析失败：%s' % (number, error))
            continue
        if not isinstance(got, dict):
            problems.append('第 %d 行不是 JSON 对象' % number)
            continue
        if tuple(got.keys()) != CORPUS_FIELDS:
            problems.append('第 %d 行键不对：%r（应为 %r）' % (number, tuple(got.keys()), CORPUS_FIELDS))
            continue
        want = slim(expected)
        for field in CORPUS_FIELDS:
            if got[field] == want[field]:
                continue
            problems.append('第 %d 行 %s 不一致（text=%s）\n    文件：%s\n    期望：%s'
                            % (number, field, _brief(want['text'], 60),
                               _brief(got[field]), _brief(want[field])))
            if len(problems) >= 25:
                problems.append('…… 不一致太多，先修第一批')
                return problems, len(lines)
    if len(lines) > len(rows):
        for number in range(len(rows) + 1, len(lines) + 1):
            problems.append('第 %d 行是多余的（文件比实现多出内容）' % number)
    if problems:
        return problems, len(lines)
    # 基线常量：和语料必须成对，缺一个就是有人只改了一半。
    if HASH_FILE.exists():
        recorded = HASH_FILE.read_text(encoding='utf-8').strip()
        if recorded != impl_hash:
            problems.append('%s 与语料不一致：文件 %s，期望 %s（有人改了一边没改另一边）'
                            % (HASH_FILE.name, recorded or '<空>', impl_hash))
    else:
        problems.append('缺基线常量文件 %s（--out 会一并写出）' % HASH_FILE)
    return problems, len(lines)


# ---------------------------------------------------------------------------
# 写盘
# ---------------------------------------------------------------------------


def _atomic_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.%s.tmp%d' % (path.name, os.getpid()))
    data = payload if isinstance(payload, bytes) else payload.encode('utf-8')
    try:
        with open(str(tmp), 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def print_summary(rows, counts, impl, impl_hash, path):
    print('实现来源：%s' % impl.source)
    for note in impl.notes:
        print('  注：%s' % note)
    print('分类覆盖：')
    for name, count in counts.items():
        print('  %-18s %3d 行' % (name, count))
    print('合计 %d 行；最长文本 %d 码点；最长 token 序列 %d 个'
          % (len(rows), max(len(row['text']) for row in rows),
             max(len(row['tokens']) for row in rows)))
    over = [row for row in rows if len(row['tokens']) > 64]
    if over:
        print('  %d 行的 token 数 > 64：`tokens()` 不去重、不截断，64 上限只在 `indexTokens`（SPEC §6.2）'
              % len(over))
    differing = [row for row in rows if row['tokens'] != list(impl.tokens(row['normalized']))]
    if differing:
        print('  注意：%d 行的 tokens(text) != tokens(normalized(text))（零宽/全角行，属预期，'
              '语料钉的是 tokens(text)）' % len(differing))
    empty = [row for row in rows if not row['tokens']]
    print('  tokens 为空的行：%d（写 []）' % len(empty))
    print('目标文件：%s' % path)
    print('norm_impl_hash = %s' % impl_hash)


def run_out(impl, path):
    rows, counts, lines, impl_hash = build_corpus(impl)
    _atomic_write(path, '\n'.join(lines) + '\n')
    _atomic_write(HASH_FILE, impl_hash + '\n')
    print_summary(rows, counts, impl, impl_hash, path)
    print('已写出：%s（%d 行）+ %s' % (path, len(lines), HASH_FILE.name))
    return 0


def run_check(impl, path):
    rows, _counts, _lines, impl_hash = build_corpus(impl)
    problems, line_count = check_corpus(path, rows, impl_hash)
    if problems:
        print('FAIL %s：%d 处不一致' % (path, len(problems)), file=sys.stderr)
        for problem in problems:
            print('  - %s' % problem, file=sys.stderr)
        print('  提示：确认是有意改动就重跑 --out 并 review diff；否则把文件恢复回去。',
              file=sys.stderr)
        return 1
    print('OK %d 行（实现来源：%s）' % (line_count, impl.source))
    print('norm_impl_hash = %s' % impl_hash)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='生成/校验跨语言一致性语料 token_conformance.jsonl（Q-01）')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--out', metavar='PATH', nargs='?', const=str(DEFAULT_OUT),
                       help='生成并原子写出语料（可省略路径，默认 %s）' % DEFAULT_OUT)
    group.add_argument('--check', metavar='PATH', nargs='?', const=str(DEFAULT_OUT),
                       help='逐行校验语料与基线常量（可省略路径，默认 %s）' % DEFAULT_OUT)
    group.add_argument('--summary', action='store_true', help='只打印覆盖统计，不读不写文件')
    group.add_argument('--print-impl-hash', action='store_true', help='只打印 norm_impl_hash')
    args = parser.parse_args(argv)
    if not (args.out or args.check or args.summary or args.print_impl_hash):
        parser.print_help()
        return 2
    impl = resolve_impl()
    if args.out:
        return run_out(impl, Path(args.out))
    if args.check:
        return run_check(impl, Path(args.check))
    if args.summary:
        rows, counts, _lines, impl_hash = build_corpus(impl)
        print_summary(rows, counts, impl, impl_hash, DEFAULT_OUT)
        return 0
    _rows, _counts, _lines, impl_hash = build_corpus(impl)
    print(impl_hash)
    return 0


if __name__ == '__main__':
    sys.exit(main())
