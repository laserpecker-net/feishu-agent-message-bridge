#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""条目级知识性分 K（KS-INGEST §4.7 的唯一实现）。

为什么不是 ROI：ROI 的分子/分母是"源价值 / 提炼成本"，条目级没有成本项；拿 ROI 筛条目
等于用"处理难度"判断"知识价值"（扎实的 10 万字 SOP ROI 低，3 行寒暄文档 ROI 高）。
**ROI 只管先处理哪个源；K 管这条能不能入库。**

    K = 0.35·命题性 + 0.30·具体性 + 0.20·可复用性 + 0.15·非琐碎      (clamp 0..1)

纯规则、确定性、无网络、无随机；中文全角/URL/空串都覆盖。仓库里只允许这一份实现
（candidate_score / 三个生成器 / accept 共用）。
"""

import re
import unicodedata

WEIGHTS = (('proposition', 0.35), ('specificity', 0.30),
           ('reusability', 0.20), ('nontrivial', 0.15))

#: 分档阈值（§4.7）。
TIER_HIGH = 0.70
TIER_NORMAL = 0.45
TIER_BORDERLINE = 0.40
#: high 还要求候选 S′ ≥ 0.6。
HIGH_S_PRIME = 0.60

_LINK_ONLY = re.compile(r'^(?:https?://|www\.)\S+$', re.IGNORECASE)
_ALL_DIGITS = re.compile(r'^[\d\s.,:：%/％+\-－—()（）]+$')
_NUMBER = re.compile(r'(?<![\w])\d+(?:[.,]\d+)*(?:%|％|万|千|ms|分钟|小时|天|字|条|行|个)?')
_COMMAND = re.compile(r'(?<![\w-])--[a-z][a-z0-9-]+')
_FIELD = re.compile(r'[\u4e00-\u9fff]{1,8}(?:表|字段|列名|接口)|[a-z][a-z0-9]*_[a-z0-9_]+')
_QUOTED = re.compile(r'[「“"『\']([^」”"』\']{1,30})[」”"』\']')
_PROPER_EN = re.compile(r'\b[A-Z][A-Za-z0-9]{1,}\b')
_DATE = re.compile(r'\d{4}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?')
_THRESHOLD = re.compile(r'(?:>=|<=|≥|≤|>|<)\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*%')

_QUESTION = re.compile(r'[?？]|吗|呢|怎么|如何|为什么|多少|是否|哪|几(?:个|条|种|张)')
_EXCLAIM = re.compile(r'[!！]|^哈|^笑|^233+')
_EMOJI_ONLY = re.compile(r'^[\W_]+$')

_PROPOSITION_MARKERS = (
    '是', '为', '由', '按', '需要', '需', '应', '必须', '默认', '流程', '步骤', '规则',
    '口径', '入口', '位置', '路径', '包含', '包括', '含', '执行', '先', '再', '通过',
    '采用', '支持', '停止', '禁止', '不允许', '注意', '坑', '文档', '链接', '见', '参考',
    '阈值', '公式', '计算', '填写', '提交', '审批', '配置', '位于', '对应', '等价',
)
_REUSE_MARKERS = (
    '流程', '规则', '口径', '步骤', '应该', '必须', '默认', '注意', '坑', '位置', '路径',
    '文档', '入口', '表', '字段', '阈值', '公式', '计算', '审批', '配置', '提交', '填写',
    '支持', '禁止', '不允许', '优先', '优先级', '规范', '约定', '标准', '判断', '逻辑',
    '重试', '回滚', '幂等', '版本', '超时', '限额', '默认值',
)
_ONE_SHOT = ('帮我', '数一下', '看下', '看一下', '查一下', '今天', '刚才', '现在', '马上')
_GREETING = ('吃饭', '好冷', '哈哈', '在吗', '早安', '晚安', '谢谢', '收到', '好的',
             '可以', '嗯', '行吧')


def _normalize(text):
    """NFKC + 去首尾空白（不打码、不截断；长度判据用原文）。"""
    return unicodedata.normalize('NFKC', str(text or '')).strip()


def _entities(text):
    """实体集合：数字、命令、字段/表名、引号专名、英文专名、日期、阈值（去重计数）。"""
    found = set()
    for pattern in (_NUMBER, _COMMAND, _FIELD, _DATE, _THRESHOLD, _PROPER_EN):
        for match in pattern.findall(text):
            value = match if isinstance(match, str) else str(match)
            if value:
                found.add(value)
    for match in _QUOTED.findall(text):
        if match:
            found.add(match)
    return found


def proposition_score(text):
    stripped = _normalize(text)
    if not stripped or _EMOJI_ONLY.match(stripped) or _LINK_ONLY.match(stripped):
        return 0.0
    if len(stripped) <= 1:
        return 0.0
    if _QUESTION.search(stripped) or _EXCLAIM.search(stripped):
        return 0.0
    if any(marker in stripped for marker in _PROPOSITION_MARKERS) and len(stripped) >= 8:
        return 1.0
    if len(stripped) >= 20 and _entities(stripped):
        return 1.0
    return 0.5


def specificity_score(text):
    entities = _entities(_normalize(text))
    return min(1.0, len(entities) / 3.0)


def reusability_score(text):
    stripped = _normalize(text)
    if any(marker in stripped for marker in _REUSE_MARKERS):
        return 1.0
    if any(marker in stripped for marker in _ONE_SHOT):
        return 0.2
    if any(word in stripped for word in _GREETING):
        return 0.0
    return 0.5


def nontrivial_score(text):
    stripped = _normalize(text)
    if len(stripped) < 8:
        return 0.0
    if _LINK_ONLY.match(stripped) or _ALL_DIGITS.match(stripped):
        return 0.0
    if any(word in stripped for word in _GREETING):
        return 0.0
    return 1.0


def tier_of(k, s_prime=None):
    """§4.7 分档：high 还要求 S′≥0.6；其余只看 K。"""
    if not isinstance(k, (int, float)) or isinstance(k, bool):
        return 'low'
    if k >= TIER_HIGH and isinstance(s_prime, (int, float)) and not isinstance(s_prime, bool) \
            and s_prime >= HIGH_S_PRIME:
        return 'high'
    if k >= TIER_NORMAL:
        return 'normal'
    if k >= TIER_BORDERLINE:
        return 'borderline'
    return 'low'


def score_k(text, name='', s_prime=None):
    """条目级知识性分。返回 ``{'k','parts','tier'}``；``name`` 只补实体，不改其它因子。"""
    text = _normalize(text)
    combined = (text + '\n' + _normalize(name)).strip()
    parts = {
        'proposition': round(proposition_score(text), 3),
        'specificity': round(specificity_score(combined), 3),
        'reusability': round(reusability_score(text), 3),
        'nontrivial': round(nontrivial_score(text), 3),
    }
    if not text:
        parts = {key: 0.0 for key in parts}
    k = sum(weight * parts[key] for key, weight in WEIGHTS)
    k = round(max(0.0, min(1.0, k)), 3)
    return {'k': k, 'parts': parts, 'tier': tier_of(k, s_prime)}


def apply_scores(rows):
    """给候选行写 ``knowledge_score/k_parts/quality_tier``（S′ 取 ``value_score``）。"""
    rows = list(rows or ())
    for row in rows:
        result = score_k(row.get('text') or '', row.get('name') or '',
                         s_prime=row.get('value_score'))
        row['knowledge_score'] = result['k']
        row['k_parts'] = result['parts']
        row['quality_tier'] = result['tier']
    return rows
