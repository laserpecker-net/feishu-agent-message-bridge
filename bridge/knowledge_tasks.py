"""链接任务执行器：领任务 → 读完整篇 → 通读提炼 → 上报（机器侧，2026-12-08）。

每轮由 service 的 tick 调用 ``run_once``（与同步同一个 15 秒节奏）。三条纪律：

- **只做白名单动作**：读链接、提炼候选；不接受任意命令、不接受任意路径；
- **通读提炼**：整篇交给模型提炼结论/核心逻辑/核心观点，每条附原文链接（不切块）；
- **失败要说明原因**（链接打不开 / 需要登录 / 读出来是空的），不静默；
- **超限就截断**：单任务最多 200 条候选，超出记失败原因，不悄悄丢；
- **授权前置**：每轮先查 `company.permitted(home, 'digest')`，每个任务处理前再查一次，
  digest 完成、上报候选前还要再查一次；未授权不拉任务、不抓链接、不上报。
  未授权是正常的 disabled 状态（``ok=True, skipped='disabled'``），不是持续错误。
  digest 授权与 mining 开关互不影响。
"""
import http.client

from . import knowledge_digest, knowledge_extract, knowledge_miner, knowledge_sync

MAX_ITEMS_PER_TASK = 200


def _disabled(report):
    """授权关闭 = 正常停用，不是 service 的健康错误。"""
    report.update({'ok': True, 'skipped': 'disabled', 'authorized': False})
    return report


def _report_status(home, task_id, state, *, item_count=0, error=''):
    config = knowledge_sync.read_config(home)
    return knowledge_sync._request(config, 'POST', '/v1/tasks/%s/status' % task_id, {
        'state': state, 'item_count': item_count, 'error': error,
    })


def _report_items(home, task, candidates):
    config = knowledge_sync.read_config(home)
    items = []
    for candidate in candidates[:MAX_ITEMS_PER_TASK]:
        source = dict(candidate.get('source') or {})
        source['task_id'] = task.get('id')
        items.append({
            'client_ref': 'task:%s:%d' % (task.get('id'), len(items)),
            'kind': candidate.get('kind') or 'fact',
            'expose': 'know',
            'name': (candidate.get('name') or '')[:16],
            'text': candidate.get('text') or '',
            'state': 'pending',
            'source': source,
            # 链接任务（含「重新导入」）明确要求重新提出同一段文本；即使主人之前
            # 把同文本标过 rejected，也要允许这次任务创建 pending。自动挖掘不设此字段。
            'allow_rejected': True,
        })
    return knowledge_sync._request(config, 'POST', '/v1/report', {'items': items})


def run_once(home, *, extractor=None, fetcher=None, digest_fn=None):
    """处理本轮领到的任务；返回可读报告（日志与测试用）。"""
    config = knowledge_sync.read_config(home)
    report = {'ok': True, 'tasks': 0, 'items': 0, 'failed': 0}
    if not config.get('enabled') or config.get('personal_pull'):
        report['skipped'] = 'disabled'
        return report
    if not knowledge_miner.permitted(home, knowledge_digest.PURPOSE):
        return _disabled(report)
    pulled = knowledge_sync._request(config, 'GET', '/v1/sync?after_rev=0&limit=1&tasks=1')
    if not pulled.get('ok'):
        report.update({'ok': False, 'error': pulled.get('error')})
        return report
    tasks = pulled.get('body', {}).get('tasks') or []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = task.get('id')
        if not task_id:
            continue
        if not knowledge_miner.permitted(home, knowledge_digest.PURPOSE):
            # 本轮处理中被撤权：立即停止，未处理的任务留在服务端。
            return _disabled(report)
        report['tasks'] += 1
        # running 只是告知；任务可能已被标为 running（重复领的旧版本），忽略冲突即可。
        _report_status(home, task_id, 'running')
        try:
            url = task.get('url') or ''
            kind = task.get('url_kind') or 'web'
            fetch = fetcher or knowledge_extract.fetch_text
            from . import access, personal
            current=personal.config(home)
            if not fetcher and access.identity(current):
                from . import office_user
                text,title=fetch(url,kind,feishu_fetcher=lambda link:office_user.document(current,link))
            else:
                text, title = fetch(url, kind)
            digest = digest_fn or knowledge_digest.digest
            candidates = digest(home, url, text, title=title)
        except (OSError, http.client.HTTPException) as error:
            # 网络异常只回类型名：不把 URL/查询串/凭据带进控制台。
            message = '网络异常（%s）' % type(error).__name__
            _report_status(home, task_id, 'failed', error=message)
            report['failed'] += 1
            continue
        except Exception as error:  # noqa: BLE001 - 原因要回传给控制台
            message = str(error)[:200] or type(error).__name__
            _report_status(home, task_id, 'failed', error=message)
            report['failed'] += 1
            continue
        if not candidates:
            _report_status(home, task_id, 'failed', error='读出来是空的')
            report['failed'] += 1
            continue
        if not knowledge_miner.permitted(home, knowledge_digest.PURPOSE):
            # digest 完成后、上报候选前再核一次：撤权窗口内绝不把候选送到控制台。
            return _disabled(report)
        truncated = len(candidates) > MAX_ITEMS_PER_TASK
        reported = candidates[:MAX_ITEMS_PER_TASK]
        result = _report_items(home, task, reported)
        if not result.get('ok'):
            _report_status(home, task_id, 'failed', error='上报候选失败（%s）' % result.get('error'))
            report['failed'] += 1
            continue
        body = result.get('body') or {}
        accepted = body.get('accepted') or []
        rejected = body.get('rejected') or []
        if not accepted and rejected:
            # 全部被服务端拒绝（比如单条过长）：必须报失败并带原因，不能显示"完成 0 条"。
            reason = rejected[0].get('reason') if isinstance(rejected[0], dict) else '被服务端拒绝'
            _report_status(home, task_id, 'failed', error='候选被拒：%s' % (reason or '未知原因'))
            report['failed'] += 1
            continue
        note = ''
        if truncated:
            note = '超出上限，只收前 200 条'
        if rejected:
            note = (note + '；' if note else '') + '%d 条被拒（%s）' % (
                len(rejected), (rejected[0].get('reason') if isinstance(rejected[0], dict) else ''))
        _report_status(home, task_id, 'done', item_count=len(accepted), error=note)
        report['items'] += len(reported)
    return report
