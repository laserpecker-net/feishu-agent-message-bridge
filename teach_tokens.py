"""分词与归一化的**唯一实现**（跨语言合同的 Python 一侧）。

为什么在仓库根、而不是留在 ``bridge/memory.py``：同一套算法要供三处使用——
本地记忆检索（``bridge/memory.py``）、共享教材客户端（``bridge/shared_teach.py`` /
``bridge/claim.py`` 的 ``local_hashes`` / 去重）、以及一致性语料生成器
（``tools/gen_token_corpus.py``，语料再由 Go 侧 ``internal/textnorm`` 逐行钉死）。
放在 ``memory`` 里，另外两处就只能 ``from bridge.memory import tokens`` 或各抄一份；
抄一份的下场是"同一份文本算出两个 text_hash"。所以分词函数的实现全仓只允许出现在
本文件（验收判据见 ``KS-IMPLEMENTATION.md`` §11 表格：那条 grep 只命中一处）。

两个函数的事实来源：

- ``tokens(text)``：与 ``bridge/memory.py`` 2026-11 之前的实现**逐字节一致**（汉字二元组 +
  ASCII 词小写），是已经写进 ``KS-SPEC.md`` §6.2 的跨语言合同，不许改语义；
- ``normalize(text)``：``KS-SPEC.md`` §6.1 的 ``nfkc-v1``（NFKC → 删不可见字符 → 空白归一 →
  首尾去空白 → 截 500 字符）。``text_hash = sha256(normalize(text))`` 是共享教材的唯一键。

本文件是发布单元的运行时文件：``bridge/release.py`` 的 ``CONSUMER_FILES`` 列着它，
否则 release 里会缺这个模块而 ``bridge/memory.py`` 一 import 就炸。
"""

import hashlib
import re
import unicodedata

#: ``tokens()`` 认的汉字区间（基本区 + 扩展 A）。与 ``bridge/memory.py`` 原实现一致。
_CJK_RUN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff]+')
#: ``tokens()`` 认的 ASCII 词（字母、数字、下划线连写）。
_ASCII_WORD = re.compile(r'[a-z0-9_]+')

#: ``normalize()`` 第 2 步要删的"看不见的字符"。
#: C0（除 \t \n \r、它们在第 3 步归一成空格）+ DEL + C1 + 零宽（U+200B–200D、U+FEFF）
#: + 双向控制符（U+202A–202E、U+2066–2069）。
_INVISIBLE = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f'
                        '\u200b-\u200d\ufeff\u202a-\u202e\u2066-\u2069]')
#: ``normalize()`` 第 3 步：把空格与 \t \r \n 的连续段压成一个空格。
#: 只认这四个 ASCII 空白是**故意的**：Go 侧照抄这一行不会因为 Unicode 空白表不一致而漂移
#: （NBSP / U+3000 这类会被第 1 步的 NFKC 先归一成空格，所以中文全角空格同样被处理）。
_WHITESPACE_RUN = re.compile(r'[ \t\r\n]+')

#: ``normalize()`` 第 5 步的截断长度：**字符**（码点）数，不是字节数。
NORMALIZE_MAX_CHARS = 500


def tokens(text):
    """把一段任意文本切成"可被 LIKE/MATCH 命中的词"：汉字二元组 + 英文数字词。

    单字成词（"钱"）保留，因为中文里单字查询确实存在；二元组让"收入"能命中"本月收入合计"。
    """
    if not isinstance(text, str) or not text:
        return []
    lowered = text.lower()
    words = _ASCII_WORD.findall(lowered)
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            words.append(run)
        else:
            words.extend(run[index:index + 2] for index in range(len(run) - 1))
    return words


def normalize_untruncated(text):
    """同 :func:`normalize`，但**不截断**（只给"长度校验"用，别拿去算 hash）。"""
    if not isinstance(text, str) or not text:
        return ''
    value = unicodedata.normalize('NFKC', text)
    value = _INVISIBLE.sub('', value)
    return _WHITESPACE_RUN.sub(' ', value).strip(' ')


def normalize(text):
    """``KS-SPEC.md`` §6.1 的 ``nfkc-v1``：入库、检索、去重、``text_hash`` 共用这一个口径。

    1. Unicode NFKC（全角/半角、``㈱``、``Ⅳ``、NBSP 先被拍平）；
    2. 删除 C0/C1 控制符、零宽（U+200B–U+200D、U+FEFF）、双向控制符（U+202A–U+202E、U+2066–U+2069）；
    3. ``\\r\\n`` / ``\\r`` / ``\\n`` / ``\\t`` 与空格一起压成单个空格；
    4. 首尾去空白；
    5. 截断到 500 字符。

    非字符串输入按空串处理（返回 ``''`` 而不是 ``None``）：``text_hash`` 要能直接哈希。
    """
    if not isinstance(text, str) or not text:
        return ''
    value = unicodedata.normalize('NFKC', text)
    value = _INVISIBLE.sub('', value)
    value = _WHITESPACE_RUN.sub(' ', value).strip(' ')
    return value[:NORMALIZE_MAX_CHARS]


def text_hash(text):
    """``sha256(normalize(text))`` 全 64 位小写 hex：共享教材的唯一键（SPEC §6.5）。"""
    return hashlib.sha256(normalize(text).encode('utf-8')).hexdigest()


def local_hash(text):
    """``local_hashes`` 用的 32 位小写 hex（``text_hash(text)[:32]``，SPEC §5.2）。

    截断只在**这一处**发生：请求里的 500 条各 32 hex 是 body 预算算出来的，
    散在调用点各切一刀，迟早有一处切错位。
    """
    return text_hash(text)[:32]
