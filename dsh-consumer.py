#!/usr/bin/env python3
"""DSH headless adapter: reply, retrieve and complete tasks inside a sandbox.

The bridge event protocol is owned by ``consumer_runtime``; this adapter only
answers one message with one ``dsh headless`` run. The capability model comes
from ``consumer_safety``: reply, retrieve (read/search/web) and execute
(commands, edits) are allowed; delete/destructive commands, secret access,
delegation to subagents and MCP are denied.

**运行机制不在这个文件里**：overlay、NDJSON 契约、超时与进程树收尾、凭证路由
都在 ``bridge/workbench.py`` 一处定义（干活端也要用同一套；两套实现 = 改一处忘一处，
见 ``AGENTS.md`` §0）。本文件只保留"回话端自己的策略"：

  * 一次回话的时间预算是 240 秒（干活的预算是任务级的 1800 秒，见 ``bridge/workbench.py``）；
  * 每轮运行目录放在 ``<home>/consumer-agent-runs/dsh/run-*``，并写一份 ``run.json`` 回执；
  * 它把 final 原文交回 ``consumer_runtime``——解析、脱敏与长度上限的唯一入口是
    ``consumer_safety.finalize_reply``，在这里剥掉那层 JSON 会丢掉 ``ask_owner``
    （2026-11-04 真机踩过：私聊升级因此从没触发）。
"""
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time

from consumer_safety import (DENIED_TOOL_NAMES, capabilities_report, require_posix_runtime)
from consumer_runtime import main, owner_name_at
from agent_prompt import build_prompt


def _boundary_notes(home):
    """起草提示词里的"以前超纲"记忆；读不到就当没有（起草不能因此失败）。"""
    try:
        from bridge.boundary import load_boundary_notes, render_boundary_notes
        return render_boundary_notes(load_boundary_notes(home)) or None
    except Exception:  # noqa: BLE001 - 记忆是加分项，坏了不许拖垮起草
        return None

from bridge import workbench


#: 回话端一次生成的时间预算（秒）。干活端用 ``workbench.TASK_TIMEOUT_SECONDS``。
AGENT_TIMEOUT_SECONDS = workbench.CONSUMER_TIMEOUT_SECONDS
#: 单次输出的字节上限（stdout + stderr）。与干活端共用同一个缺省值。
MAX_OUTPUT_BYTES = workbench.DEFAULT_MAX_OUTPUT_BYTES
# 下面这些名字继续从本模块导出：既有测试与运维脚本按它们定位契约（沙箱策略、overlay 文件名、
# 机器级补丁层）。定义只有一处——在 ``bridge/workbench.py``。
#: 本进程的角色：**回话端只说话**（沙箱 read-only，写不进去）。这是设计上的分工，不是配置。
CONSUMER_ROLE = 'replier'
#: 兼容旧引用：本端实际使用的沙箱策略（= read-only）。
SANDBOX_MODE = workbench.sandbox_mode(CONSUMER_ROLE)
APPROVAL_POLICY = workbench.APPROVAL_POLICY
DISABLED_TOOLS = workbench.DISABLED_TOOLS
OVERLAY_NAME = workbench.OVERLAY_NAME
EXTRA_PATCH_NAME = workbench.EXTRA_PATCH_NAME
EXTRA_ENV_NAME = workbench.EXTRA_ENV_NAME
FORCED_ENV = workbench.FORCED_ENV
ALLOWED_EVENTS = workbench.ALLOWED_EVENTS

overlay_text = workbench.overlay_text
write_overlay = workbench.write_overlay
extra_patch_args = workbench.extra_patch_args
extra_env = workbench.extra_env
workspace_from_env = workbench.workspace_from_env
credential_route = workbench.credential_route
sandbox_mode = workbench.sandbox_mode
# 旧名字继续导出：agentkit 的 legacy 适配器（`agentkit/adapters/legacy.py`）按这些私有名
# 定位契约（overlay 文本、凭证路由、DSH home）。定义仍只有一处——`bridge/workbench.py`。
_overlay_text = workbench.overlay_text
_credential_route = workbench.credential_route
_dsh_home = workbench.dsh_home


#: 运行目录保留多少个（每个里面是这一轮的事件流与 stderr；长期不清会一直长）。
RUNS_KEEP = 200
#: 超过这个天数的运行目录一律删（诊断只看最近几次）。
RUNS_KEEP_DAYS = 14


def _prune_runs(root, keep=RUNS_KEEP, days=RUNS_KEEP_DAYS):
    """清掉旧的运行目录：留最近 ``keep`` 个、且不满 ``days`` 天的。

    为什么要有（2026-11-30 圆桌 P2）：每轮最多写 2 MiB，但 ``run-*`` 目录**从来不删**；
    跑久了会攒出几千个目录，`ls`/备份/排查都变慢。删的是运行证据，不是账本。
    """
    import shutil
    import time as _time
    try:
        entries = [path for path in root.iterdir()
                   if path.is_dir() and path.name.startswith('run-')]
    except OSError:
        return 0
    entries.sort(key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
    cutoff = _time.time() - days * 86400
    removed = 0
    for index, path in enumerate(entries):
        try:
            too_many = index >= keep
            too_old = path.stat().st_mtime < cutoff
        except OSError:
            continue
        if not (too_many or too_old):
            continue
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError:
            continue
    return removed


def _kill_group(process):
    """收尸进程组。保留本模块的名字：既有测试直接调用替换它。"""
    return workbench.kill_group(process)


def _generate(binary, overlay, run_dir, workdir, prompt, stop_event, receipt, events,
              timeout=None, idle_timeout=None):
    """跑一次 headless，返回 final 原文。

    ``timeout`` / ``idle_timeout`` 由运行时按"事件剩余窗口"算好传进来（见
    `consumer_runtime.answer_budget`）；不给就用本模块的基线，保持旧调用面可用。
    """
    kwargs = {}
    if receipt.get('connection'):
        kwargs['env_overrides'] = receipt.pop('connection')
    if receipt.get('private_mac'):
        inner = workbench.headless_argv(binary, overlay)
        profile = workbench.task_profile(run_dir.parents[2], None, workdir, run_dir, True)
        kwargs['argv'] = workbench.sandbox_argv(inner, profile)
    return workbench.generate_headless(binary, overlay, run_dir, workdir, prompt, stop_event,
                                       receipt, **kwargs,
                                       timeout=AGENT_TIMEOUT_SECONDS if timeout is None else timeout,
                                       max_output_bytes=MAX_OUTPUT_BYTES,
                                       kill=_kill_group, events=events,
                                       idle_timeout=idle_timeout)


def build_agent(home: Path):
    require_posix_runtime()
    binary = shutil.which('dsh')
    if not binary:
        raise RuntimeError('DSH executable is not available')
    from bridge import personal
    import sys
    managed = 'company_required' in personal.config(home) or (Path(home) / 'workspace.enabled').is_file()
    # An upgraded reply unit may still name an entire Documents tree. Never use
    # that directory as the model's cwd or request context on corporate desktops.
    workspace = None if managed else workspace_from_env()
    from bridge import access
    credential = 'stored' if managed and access.private(personal.config(home)) else credential_route(workspace)
    if credential is None:
        # Headless ignores the GUI sign-in; fail before any event is claimed.
        raise RuntimeError(
            'no headless DSH credential: export DEEPSEEK_API_KEY in the launch environment, '
            "or sign in with `dsh` so $DSH_HOME/.credentials.yaml exists, or add "
            'DEEPSEEK_API_KEY to the .env in $DSH_HOME or the workspace '
            '(headless ignores the GUI sign-in); no bridge event was claimed')

    def generate(payload: dict, event: dict, stop_event: threading.Event, *,
                 timeout=None, idle_timeout=None) -> str:
        if stop_event.is_set():
            raise RuntimeError('DSH generation cancelled')
        # 预算跟着真实窗口走（`consumer_runtime.answer_budget`）；提示词里的"你有多少秒"
        # 必须与真正会执行的超时是同一个数，否则模型按 240 秒规划、实际只给 120 秒。
        budget = AGENT_TIMEOUT_SECONDS if timeout is None else float(timeout)
        prompt = build_prompt(payload, workspace, timeout_seconds=budget,
                              owner_name=owner_name_at(home),
                              teachings=payload.get('teachings'), role=CONSUMER_ROLE,
                              boundary_notes=_boundary_notes(home))
        root = Path(home) / 'consumer-agent-runs' / 'dsh'
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        _prune_runs(root)
        run_dir = Path(tempfile.mkdtemp(prefix='run-', dir=str(root))).resolve()
        receipt = {'event_id': event.get('id'), 'status': 'failed',
                   'profile': 'headless', 'model': 'inherited',
                   'credential_route': credential, 'workspace': workspace,
                   'capabilities': capabilities_report(CONSUMER_ROLE)['capabilities'],
                   'sandbox_mode': sandbox_mode(CONSUMER_ROLE), 'approval_policy': APPROVAL_POLICY,
                   'role': CONSUMER_ROLE,
                   'denied_tools': sorted(DENIED_TOOL_NAMES),
                   'extra_patch': (extra_patch_args() or [None, None])[1],
                   'extra_env': sorted(extra_env()),
                   'overlay': None, 'tool_calls': 0, 'violations': []}
        if managed and sys.platform == 'darwin':
            receipt['private_mac'] = True
        started = time.monotonic()
        events = workbench.RunEvents(workspace or run_dir)
        from bridge import desk_models
        model = None
        try:
            model = desk_models.selected(home, CONSUMER_ROLE, binary)
            receipt["model"] = model[1] if model else "inherited"
            overlay = write_overlay(run_dir / OVERLAY_NAME, credential, CONSUMER_ROLE, model=model)
            receipt['overlay'] = overlay
            if access.directory(model):
                receipt['connection'] = access.env(model)
            answer = _generate(binary, overlay, run_dir, workspace or run_dir,
                               prompt, stop_event, receipt, events,
                               timeout=budget, idle_timeout=idle_timeout)
            receipt['status'] = 'completed'
            return answer
        finally:
            desk_models.record_call(home,CONSUMER_ROLE,model,receipt['status']=='completed')
            receipt['duration_seconds'] = round(time.monotonic() - started, 3)
            with os.fdopen(os.open(str(run_dir / 'run.json'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as file:
                json.dump(receipt, file, ensure_ascii=False)

    return generate


if __name__ == '__main__':
    main(build_agent, default_consumer='dsh-cli-main', default_kind='dsh')
