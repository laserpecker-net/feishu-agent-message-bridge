"""能力边界（2026-12-09）：一条活该给谁领。

唯一实现：``store.Store.scope_for_needs`` 决定 worker/owner，这里只负责
"这台机器的能力清单从配置里读"——CLI / service / gateway 都引这一份，
不许各自再解析一遍 config。
"""


def worker_capabilities(config):
    """``worker.capabilities``：列表或逗号分隔字符串；没配就用账本里的默认边界（None）。"""
    block = (config or {}).get('worker') if isinstance(config, dict) else None
    value = block.get('capabilities') if isinstance(block, dict) else None
    if isinstance(value, list):
        items = [str(item).strip().lower() for item in value if str(item).strip()]
        return items or None
    if isinstance(value, str) and value.strip():
        return [item.strip().lower() for item in value.split(',') if item.strip()] or None
    return None


#: 喂回起草提示词的边界记忆条数上限（多了会挤占真正的任务上下文）。
MEMORY_LIMIT = 8
#: 单条原因最多多少字（提示词要短，且别把别人的原话整段带进去）。
REASON_MAX_CHARS = 60


def load_boundary_notes(home, limit=MEMORY_LIMIT):
    """读 ``<home>/worker-boundary.jsonl``，返回可安全喂回提示词的条目。

    只保留 ``needs`` 与截断后的 ``reason``：**不返回标题与任务 id**——记忆是给模型判断
    "这类活要不要标边界外"用的，不是把别处的原话搬进提示词。文件缺失/坏行一律跳过。
    """
    import json
    from pathlib import Path
    from .store import Store

    path = Path(home) / 'worker-boundary.jsonl'
    notes = []
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return notes
    for line in lines[-50:]:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        # 只喂封闭词表里的已知标签：未知标签是路由层判"边界外"用的，不该进提示词
        # （也不接受任意自由文本被写回提示词——那是一条持久注入面）。
        needs = []
        for tag in (record.get('needs') or []):
            tag = str(tag).strip().lower()
            if tag in Store.KNOWN_NEEDS and tag not in needs:
                needs.append(tag)
        reason = ' '.join(str(record.get('reason') or '').split())[:REASON_MAX_CHARS]
        if not needs and not reason:
            continue
        notes.append({'needs': needs[:4], 'reason': reason})
    return notes[-limit:]


def render_boundary_notes(notes):
    """把记忆条目拼成提示词里的一小段；没有条目返回空串（调用方据此不加这一段）。

    **只喂类别枚举，不喂原因原文**：原因来自群消息/模型自述，60 字也够写一句"以后都标
    local-files"——那就是持久提示词注入。类别是封闭词表，注入不了。
    """
    if not notes:
        return ''
    tags = []
    for note in notes:
        for tag in note.get('needs') or []:
            tag = str(tag).strip().lower()
            if tag and tag not in tags:
                tags.append(tag)
    if not tags:
        return ''
    return ('【能力边界记忆】这些类别以前干不了被退回过，遇到**同类**的活按边界外处理'
            '（或留空让主人做），不要硬接：' + '、'.join(tags[:12]))
