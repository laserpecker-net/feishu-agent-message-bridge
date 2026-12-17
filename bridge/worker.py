"""干活端：领活、在**独立目录**里干、把结论**送回飞书**并落账。

三条纪律（都有测试钉着）：

* **只领 work**：能领什么由消费者角色决定（``bridge/store.py:ROLE_EVENT_KINDS``），
  这里再显式传 ``kind='work'``，抢错会当场报错而不是空转；
* **每个活一个独立目录**：``<home>/work/<task_id>/space/`` 就是 agent 的工作目录，产物写在里面。
  **不假设机器上有 git**（主人 2026-11-19 定：同事机上没有 git）：不建工作树、不切分支、
  不提交；产物就是文件，回执里报路径与大小。开不出目录才 ``blocked``；
* **"活有结论"与"事件没人处理"是两件事**：活的结论（超时/锁/凭证/工作目录）要 ack 掉事件
  并给任务落状态 + 交接包；只有账本本身写不进去（干线坏了）才走 ``fail_event`` 的重试语义。
"""
import hashlib
import json
import logging
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path

from . import capabilities, hold, report, workbench as workbench_module


#: 干活端消费者名（与 launchd 单元同源，见 ``install.py:DSH_WORKER_LABEL``）。
DEFAULT_CONSUMER = 'dsh-worker'
#: 一件活的租约：任务级超时 1800 秒，租约要覆盖"跑完 + 落账"这段，否则会被别人当成过期领走。
#: 一次领活的租约（秒）。必须 > 任务上限，否则正常长活也会在跑的时候被回收再领。
DEFAULT_LEASE_SECONDS = 2100
#: 跑活期间续租的间隔（秒）；理由同 ``DEFAULT_LEASE_SECONDS`` 的注释。
LEASE_RENEW_SECONDS = 300.0
#: 没有活时的轮询间隔。
POLL_SECONDS = 5.0
#: 同时只跑一件活：一台机器一个人，回到常识。
DEFAULT_MAX_CONCURRENCY = 1
#: 一次结论最多回传几个文件（再多就变成"往群里灌文件"；群里那句已经列了路径）。
UPLOAD_LIMIT = 3
#: 跑活期间刷新任务 ``updated_at`` 的间隔（秒）。服务的心跳会按"多久没更新"判任务是否停滞，
#: 而一条编码活动辄十几分钟——不刷就会被判死、翻回 open，跑完的结论再也没地方落（圆桌 P0）。
TASK_HEARTBEAT_SECONDS = 60.0
#: 长活的**进度回执**：每这么久在提出这条活的那个会话里说一句"还在干"。
#: 为什么需要（2026-12-01 从 dsh-im 的"进度可见"榨出来的一条）：一条编码活可能跑 20–30 分钟，
#: 期间账本在动、心跳在刷，但**人那边一个字都收不到**——和过去的"静默心跳"是同一类问题。
PROGRESS_SECONDS = 240.0
#: 进度节奏：第 1 条 4 分钟，之后逐步拉长（4/12/24/39 分钟），覆盖 30 分钟的活；
#: 固定 240s×3 只能盖住前 12 分钟（2026-12-01 圆桌 P2）。
PROGRESS_SCHEDULE = (240.0, 480.0, 720.0, 900.0)
#: 最多几条：再多就是刷屏，而且结论里本来就会说干了多久。
PROGRESS_LIMIT = len(PROGRESS_SCHEDULE)


class _LeaseHeartbeat:
    """跑活期间续租：租约到期被回收再领 = 同一件活两个进程同时写同一个 space。"""

    def __init__(self, store, consumer, event, now=time.time,
                 interval=LEASE_RENEW_SECONDS, lease=DEFAULT_LEASE_SECONDS):
        self.store, self.consumer, self.event = store, consumer, event
        self.now, self.interval, self.lease = now, interval, lease
        self._stop = threading.Event()
        self._thread = None
        self.lost = False

    def start(self):
        self._thread = threading.Thread(target=self._run, name='work-lease', daemon=True)
        self._thread.start()
        return self

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                ok = self.store.renew_event(
                    self.consumer, self.event['id'], self.now(), self.lease,
                    claim_token=self.event.get('claim_token'))
            except Exception:  # noqa: BLE001 - 续租失败不能连累正在跑的活
                logging.warning('lease renew failed event=%s', self.event.get('id'))
                return
            if not ok:
                # 已经不再持有：别人接管了。记下来，交给收尾阶段按既有 CAS 语义处理。
                self.lost = True
                logging.warning('lease lost event=%s consumer=%s',
                                self.event.get('id'), self.consumer)
                return

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


class _ProgressNotice:
    """跑活期间定期往原会话发一条进度（``say``，不是回复）。

    用 ``say`` 而不是 ``reply``：这不是对那条消息的答复，结论另有一条；``say`` 也不会碰
    inbox 状态（``publish_say`` 的既有语义）。uuid 里带 attempt + 序号，重派/重放都幂等。
    """

    def __init__(self, store, consumer, task, now=time.time,
                 interval=PROGRESS_SECONDS, limit=PROGRESS_LIMIT):
        self.store, self.consumer, self.task = store, consumer, task
        self.now, self.interval, self.limit = now, interval, limit
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name='work-progress', daemon=True)
        self._thread.start()
        return self

    def _body(self, minutes):
        title = (self.task.get('title') or '').strip()
        if len(title) > 40:
            title = title[:40] + '…'
        return '还在干（已经 %d 分钟）：%s' % (minutes, title or '这件事')

    def _run(self):
        started = self.now()
        for index in range(1, self.limit + 1):
            wait = PROGRESS_SCHEDULE[min(index - 1, len(PROGRESS_SCHEDULE) - 1)] \
                if self.interval == PROGRESS_SECONDS else self.interval
            if self._stop.wait(wait):
                return
            try:
                body = self._body(max(1, int((self.now() - started) / 60)))
                self.store.publish_say(
                    self.consumer, self.now(), body,
                    'work-progress:%s:%s:%d' % (self.task['id'],
                                                int(self.task.get('attempts') or 1), index),
                    chat_id=self.task.get('chat_id'))
            except Exception:  # noqa: BLE001 - 进度是旁路，失败不能连累正在跑的活
                logging.warning('work progress notice failed task=%s', self.task.get('id'))
                return

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


class _TaskHeartbeat:
    """跑活时的保活线程：只刷 ``updated_at``，不动状态、不写 step。"""

    def __init__(self, store, task_id, executor, now=time.time, interval=TASK_HEARTBEAT_SECONDS):
        self.store, self.task_id, self.executor = store, task_id, executor
        self.now, self.interval = now, interval
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name='task-heartbeat', daemon=True)
        self._thread.start()
        return self

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                # 状态已经被改成别的（作废/完成）时 set_task_executor 的 CAS 会返回 False，
                # 这时就停下：活已经不归这次结论管了。
                if not self.store.set_task_executor(self.task_id, self.executor, self.now()):
                    return
            except Exception:  # noqa: BLE001 - 保活失败不能连累正在跑的活
                logging.warning('task heartbeat failed task=%s', self.task_id)

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

#: 认得出"会话被占用"的那句话（真机实测文案，见设计稿 §6.1）。
LOCK_MARKER = 'already owned by an active write handle'

#: 哪些失败算"卡住了、等人处理"（blocked），哪些算"干不成"（failed）。
BLOCKED_KINDS = frozenset(('lock_conflict', 'credential_missing', 'cli_unavailable',
                          'workdir', 'policy_violation', 'stalled'))


class WorkdirError(RuntimeError):
    """开不出这个活的工作目录。``reason`` 是给账本看的短标签，``message`` 是给人看的解释。"""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def space_path(root, task_id):
    """一件活的工作目录：``<root>/<task_id>/space/``。

    ``root`` 是**可配置**的（``worker.work_root``，默认 ``<bridge home>/work``）：
    Windows 上必须指到 ``/mnt/c/…``——WSL ext4 里的目录在 Windows 看来是 UNC，
    ``cmd.exe`` 不接受 UNC 作 cwd（2026-11-20 真机）。
    """
    return Path(root).expanduser() / task_id / 'space'


def prepare_space(root, task_id):
    """建这个活的独立目录（0700）。建不出来就 ``blocked``，别硬干。

    为什么不复用上一次的目录：同一件活重派时人还想看上一次现场，覆盖掉就没证据了。
    所以目录已存在**不报错**（重派续用），只是新产物会和上一次的混在一起——这由回执里的
    产物清单说清楚即可。
    """
    target = space_path(root, task_id)
    try:
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(str(target), 0o700)
    except OSError as error:
        raise WorkdirError('workdir', '这个活的工作目录建不出来：%s（%s）' % (target, error)) from None
    return target


#: 任务包的边界：这几条比"做得漂亮"更重要。**不许出现任何 git 假设**。
PROMPT_CONSTRAINTS = (
    '只做这一件活：不要顺手改别的文件、不要顺手重构、不要做卡片里没要求的事。',
    '要验证就只验证这件活相关的东西；不要跑全量测试（那是主人自己决定的事）。',
    '不要后台执行（不要用 run_in_background 这类方式起长任务）：整件活跑完就结束。',
    # 主人 2026-11-19：同事机上没有 git。不建工作树、不提交，产物就是文件。
    '不要执行任何 git 命令（初始化、暂存、提交都不要）：这台机器可能根本没装 git。',
    '不要访问工作目录以外的东西（不要读别处的文件、不要改系统设置）。',
    '不要探测环境（`env` / `printenv` / `ls ~/.dsh` 这类）、不要尝试提权或绕开沙箱；'
    '被拦住了就把原因写进回复，别硬试。',
)


def build_prompt(requirement, hints, *, space):
    """把任务包变成一段干活说明。**不夹带系统词**：这是给模型看的工作交代。

    requirement 必须是**卡片正文**（主人批准的那张卡），不是群里的来源消息——
    来源消息可能是几分钟前毫不相干的一句话，2026-11-19 真机就因此让模型去干了另一件活。
    """
    lines = ['你在一件独立的工作目录里干活：产物写在这个目录里，做完就结束。', '',
             '## 要干的事', requirement.strip() or '（没有留下原话，按标题理解）']
    extras = [str(item).strip() for item in (hints or []) if str(item).strip()]
    if extras:
        lines += ['', '## 主人批这件活时补充的话'] + ['- %s' % item for item in extras]
    lines += ['', '## 干活的地方',
              '- 工作目录（就是你当前所在的目录）：`%s`' % space,
              '- 要交付的东西都写在这个目录里；外面不要碰', '',
              '## 边界（这几条比「做得漂亮」更重要）']
    lines += ['- %s' % item for item in PROMPT_CONSTRAINTS]
    lines += ['', '## 收尾要求',
              '- 在回复里用三到五行说清：做了什么、产出了哪些文件、怎么验证的、有没有没做完的',
              '- 没做成也要说清卡在哪；不要假装完成']
    return '\n'.join(lines) + '\n'


def machine_name():
    """``dsh-web@<机器名>``：账本里要能回答"这件活是哪台机器干的"。"""
    return socket.gethostname().split('.')[0]


def worker_config(config=None, *, home=None, consumer=None, max_concurrency=None):
    """把 ``worker`` 配置块与显式参数合成一份（缺省值只在这里定义一次）。

    **没有 repo / 工作树配置**：干活端不假设机器上有 git，也就不需要"主仓库"和"工作树放哪"。
    """
    block = dict((config or {}).get('worker') or {})
    home = Path(home or block.get('home') or _default_home()).expanduser()
    #: 每个活的目录根。默认 ``<bridge home>/work``；Windows（cmd-interop）上**必须**配成
    #: ``/mnt/c/Users/<用户>/…``，否则 cmd.exe 会把 cwd 翻成 UNC 并拒绝启动。
    work_root = Path(block.get('work_root') or (home / 'work')).expanduser()
    # cmd-interop（WSL 里经 cmd.exe 跑 Windows 桌面版）要求 work_root 是 WSL 可见形态
    # （`/mnt/c/…`），而配置里可能写成 Windows 形态（`C:\…`）。**解析只做一处**：
    # 用 workbench 的同一个换算函数，避免工作台在 `/mnt/c/…` 干活、账本/回传却在按字面建的
    # `C:\…` 目录里找文件（2026-11-30 review：那时产物回传会静默消失）。
    launch = str((block.get('launch') or ((config or {}).get('workbench') or {}).get('launch')
                  or 'direct')).strip().lower()
    if launch == 'cmd-interop':
        work_root = Path(workbench_module._interop_posix_path(str(work_root)))
    return {'home': home, 'work_root': work_root,
            'consumer': consumer or block.get('consumer_name') or DEFAULT_CONSUMER,
            'max_concurrency': int(max_concurrency if max_concurrency is not None
                                   else block.get('max_concurrency') or DEFAULT_MAX_CONCURRENCY)}


def read_config(home):
    """读 bridge 的 ``config.json``；读不到/不是对象就返回 ``None``（调用方各自决定失败语义）。"""
    try:
        value = json.loads((Path(home) / 'config.json').read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _default_home():
    return Path(os.environ.get('FEISHU_BRIDGE_HOME')
                or (Path.home() / 'Library/Application Support/FeishuPersonalAgent'))


class Worker:
    """干活端主循环。一次 ``tick()`` 最多干一件活。"""

    def __init__(self, store, config, *, workbench_factory=None, now=time.time,
                 kill_switch=None, prompt_builder=None, raw_config=None):
        self.store = store
        self.config = config
        #: 原始 ``config.json``（``workbench`` 块的唯一读者是 Workbench 自己）。
        self.raw_config = raw_config if raw_config is not None else dict(config or {})
        self.home = Path(config['home'])
        self.work_root = Path(config.get('work_root') or (self.home / 'work'))
        self.consumer = config['consumer']
        self.max_concurrency = max(1, int(config['max_concurrency']))
        self.workbench_factory = workbench_factory or self._default_workbench
        self.now = now
        self.kill_switch = kill_switch
        self.prompt_builder = prompt_builder or build_prompt
        self.busy = False

    # -- 自检 ---------------------------------------------------------------
    def _default_workbench(self, space):
        # work_root 必须显式传 bridge home：默认是 DSH home，运行证据就会写进
        # `~/.dsh/work/…`，而账本 note 指向 bridge home 下的同一个路径（那里是空的）。
        # `allow_truncating_redirect=True`：干活端在自己的独立目录里跑命令，`cmd > log`
        # 是最普通的写法；回话端没有独立目录、删了就没了，那边继续全禁（同一判据、一个开关）。
        return workbench_module.Workbench(self.raw_config, workspace=space, cwd=space,
                                          work_root=self.home, space_root=self.work_root,
                                          allow_truncating_redirect=True, role='worker')

    def prepare(self, workbench=None):
        """启动自检：工作目录根可写、工作台能起。不过就抛异常（不空转）。

        **不检查 git**：这台机器可能根本没有 git（主人 2026-11-19 定），
        所以"是不是 git 仓库"不是干活端的前提。
        """
        root = Path(self.work_root)
        try:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as error:
            raise RuntimeError('工作目录根建不出来：%s（%s）' % (root, error)) from None
        # 用工厂拿探针：真跑用哪个，自检就用哪个（否则自检过的不是将要跑的那个）。
        probe = workbench or self.workbench_factory(root)
        probe.prepare()

    def register(self):
        return self.store.register_consumer(self.consumer, 'dsh', self.now(), role='worker')

    # -- 状态 ---------------------------------------------------------------
    def held(self):
        """主人「下班」时挂起：不再领新活（正在跑的那件由 stop 事件收尾）。"""
        try:
            return bool(hold.read_state(self.home).get('active'))
        except (OSError, ValueError):
            return False  # 读不到就照常干活：挂起文件坏了不该让干活端永久停摆

    def stopping(self):
        return bool(self.kill_switch and self.kill_switch.is_set())

    # -- 主循环 -------------------------------------------------------------
    def tick(self, stop=None):
        """领一件活干完再回来。返回一份"这次发生了什么"的摘要（测试和日志都用它）。"""
        if self.busy:
            return {'skipped': 'busy'}
        if stop is not None and stop.is_set():
            return {'skipped': 'stopping'}
        if self.held():
            return {'skipped': 'held'}
        events = self.store.claim_events(self.consumer, self.now(), limit=1,
                                         lease_seconds=DEFAULT_LEASE_SECONDS, kind='work')
        if not events:
            return {'skipped': 'no_work'}
        event = events[0]
        self.busy = True
        try:
            return self.handle(event, stop)
        finally:
            self.busy = False

    def handle(self, event, stop=None):
        """处理一条已领到的 work 事件：开工、干活、把结论送出去、落账、收尾。

        顺序是合同，不是风格（见模块 docstring 与 ``_conclude``）：

        1. 干活前先看 ``work/<task_id>/result.json``：有，说明上一次**已经干完、只是没来得及
           发出去**——直接走"补发"，绝不重跑（重跑会再开一个工作树，也可能给出不同结论）；
        2. 干完之后先把它写进 ``result.json``（崩溃后仍能补发），再依次 入队 → 落账 → ack。
        """
        claim_token = event.get('claim_token')
        try:
            payload = json.loads(event.get('payload') or '{}')
        except ValueError:
            payload = {}
        task_id = payload.get('task_id') or ''
        task = self.store.get_task(task_id) if task_id else None
        if task is None or task.get('state') != 'running':
            # 任务已经不在 running（作废/被别人结案）：把事件 ack 掉，不硬干。
            self.store.ack_event(self.consumer, event['id'], self.now(), claim_token=claim_token)
            return {'task_id': task_id, 'result': 'stale', 'kind': 'stale'}

        attempt = int(payload.get('attempt') or task.get('attempts') or 1)
        recovered = self._load_result(task_id, attempt)
        if recovered is not None:
            return self._conclude(event, claim_token, task, recovered, recovered=True)

        self.store.set_task_executor(task_id, 'dsh-web@' + machine_name(), self.now())
        requirement = payload.get('requirement') or task.get('title') or ''
        hints = payload.get('hints') or []
        try:
            space = prepare_space(self.work_root, task_id)
        except WorkdirError as error:
            handoff = self._workdir_handoff(task_id, requirement, space_path(self.work_root, task_id),
                                            str(error))
            record = self._record(task, attempt, state='blocked', kind='workdir',
                                  message=str(error), handoff=handoff,
                                  space=str(space_path(self.work_root, task_id)))
            self._persist(task_id, attempt, record)
            summary = self._conclude(event, claim_token, task, record)
            summary['reason'] = error.reason
            return summary

        workbench = self.workbench_factory(space)
        prompt = self.prompt_builder(requirement, hints, space=space)
        heartbeat = _TaskHeartbeat(self.store, task_id,
                                   'dsh-web@' + machine_name(), now=self.now).start()
        progress = _ProgressNotice(self.store, self.consumer, task, now=self.now).start()
        lease = _LeaseHeartbeat(self.store, self.consumer, event, now=self.now).start()
        self._lease = lease
        try:
            result = workbench.run(prompt, task_id=task_id, requirement=requirement,
                                   stop=stop, needs=task.get('needs'))
        finally:
            heartbeat.stop()
            progress.stop()
            lease.stop()
        state = 'done' if result.ok else ('blocked' if result.kind in BLOCKED_KINDS else 'failed')
        kind = result.kind
        handoff, message = result.handoff, (result.text or result.kind)
        artifacts = list(result.artifacts or [])
        if result.ok:
            # 不再有"提交"这一步：这台机器可能没有 git（主人 2026-11-19 定）。
            # 产物就是文件，清单里有相对路径与大小，回执里说人话。
            count = len(artifacts)
            message = ((result.text or '').strip() or '干完了') + (
                '（产出 %d 个文件）' % count if count else '（跑完了，但没有产出文件）')
            if getattr(result, 'artifacts_truncated', False):
                message += '（产物很多，清单只列前 %d 个）' % count
            if getattr(result, 'artifacts_skipped', 0):
                message += '（另有 %d 个符号链接没算产物）' % result.artifacts_skipped
        record = self._record(task, attempt, state=state, kind=kind,
                              message=message, handoff=handoff,
                              space=str(space),
                              answer=result.text if result.ok else '',
                              artifacts=artifacts, duration=result.duration_seconds,
                              skipped_links=getattr(result, 'artifacts_skipped', 0))
        self._persist(task_id, attempt, record)
        return self._conclude(event, claim_token, task, record)

    # -- 结论的落地与投递 ------------------------------------------------
    def _record(self, task, attempt, *, state, kind, message, handoff,
                space=None, answer='', artifacts=(), duration=0.0, skipped_links=0):
        """把一次结局整理成一份可落盘、可重发的记录（``result-a<n>.json`` 的形状）。"""
        question = report.question_for(kind) if state == 'blocked' else None
        return {'task_id': task['id'], 'attempt': int(attempt or 1), 'state': state,
                'kind': kind, 'message': (message or '')[:400], 'answer': (answer or '')[:4000],
                'artifacts': list(artifacts or []), 'duration_seconds': float(duration or 0.0),
                'space': space, 'question': question, 'skipped_links': int(skipped_links or 0),
                'requirement': (task.get('title') or '')[:200],
                'handoff': None if handoff is None else {
                    'task_id': handoff.task_id, 'requirement': handoff.requirement,
                    'last_step': handoff.last_step,
                    'progress_lines': list(handoff.progress_lines or []),
                    'artifacts': list(handoff.artifacts or []),
                    'workspace': handoff.workspace, 'space': handoff.space,
                    'session_id': handoff.session_id,
                    'resume_command': handoff.resume_command, 'failure': handoff.failure},
                'at': self.now()}

    def _result_path(self, task_id, attempt):
        return self.home / 'work' / task_id / ('result-a%d.json' % int(attempt or 1))

    def _save_result(self, task_id, attempt, record):
        """先落盘再发：进程被杀也不丢"已经干出了什么"，重领时据此补发而不是重跑。

        落不了盘**不是**放弃汇报的理由：结论已经算出来了，人必须听得到。所以这里返回布尔，
        调用方据此在 note 里写明"结论没能落盘"（崩溃恢复能力降级，但结论照发、事件照 ack）。
        反过来若在这里抛出去，事件会被反复重领、主人什么也收不到——那才是静默失败。
        """
        try:
            path = self._result_path(task_id, attempt)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            os.chmod(str(tmp), 0o600)
            os.replace(str(tmp), str(path))
            return True
        except OSError:
            return False

    def _persist(self, task_id, attempt, record):
        """落盘；失败时把这件事写进 message（人要能看到"这次结论没留下凭据"）。"""
        if self._save_result(task_id, attempt, record):
            return True
        record['message'] = (record.get('message') or '') + '（结论没能落盘，崩溃后无法补发）'
        return False

    def _load_result(self, task_id, attempt):
        try:
            return json.loads(self._result_path(task_id, attempt).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    def _handoff(self, record):
        raw = record.get('handoff')
        if not isinstance(raw, dict):
            return None
        return workbench_module.Handoff(
            task_id=raw.get('task_id') or record.get('task_id') or '',
            requirement=raw.get('requirement') or '', last_step=raw.get('last_step') or '',
            progress_lines=list(raw.get('progress_lines') or []),
            artifacts=list(raw.get('artifacts') or []), workspace=raw.get('workspace') or '',
            space=raw.get('space'), session_id=raw.get('session_id') or '',
            resume_command=raw.get('resume_command') or '', failure=raw.get('failure') or '')

    def _binding_gap(self, task_id):
        """绑定闸门：这件活的结论**现在**还有收件人吗？空串表示还等着，否则返回原因。

        为什么不能只在领活时判断（那时已经判断过一次，见 ``handle``）：主人在活跑着的时候
        可以 ``feishu-bridge task state <id> cancelled``，而干活端是跑完之后才投递的。中间
        这段窗口里收件人已经没了——照发会让群里出现一句属于已作废活的"跑完了"，而紧接着的
        ``record_work_result`` 因为 CAS 只认 ``running`` 会静默返回 None：两边账都对不上，
        却没有一处报错（dsh-im 把这条叫 Binding Gate，投递那一刻才判）。
        """
        task = self.store.get_task(task_id)
        if task is None:
            return 'task-missing'
        state = task.get('state')
        if state != 'running':
            return 'task-%s' % (state or 'unknown')
        return ''

    def _upload_plan(self, record):
        """这次结论能不能回传文件：能就返回 ``[attach]``，不能就返回空表。

        门禁只有一条：**能力快照说 ``upload_file`` 是 verified**（服务进程探测出来的那份，
        写在 ``status.json`` 里）。不自己去探测，也不"先试一次看看"——每件活都先撞一次权限墙，
        既慢又吵。做不到时的替代方案是现成的：群里那句已经列了路径与大小（`report.group_done`）。
        """
        items = [item for item in (record.get('artifacts') or []) if isinstance(item, dict)]
        space = record.get('space')
        if not items or not space:
            return [], 0
        try:
            if not capabilities.can(self.home, 'upload_file'):
                return [], 0
        except Exception:  # noqa: BLE001 - 读不到快照就按"不能"处理（保守）
            return [], 0
        plan, skipped = [], 0
        for item in items:
            if len(plan) >= UPLOAD_LIMIT:
                break
            relative = item.get('path')
            if not isinstance(relative, str) or not relative:
                skipped += 1
                continue
            candidate = Path(space) / relative
            try:
                if candidate.is_symlink():
                    skipped += 1
                    continue
                resolved = candidate.resolve()
                info = resolved.stat()
            except OSError:
                skipped += 1
                continue
            if not resolved.is_file():
                skipped += 1
                continue
            plan.append({'path': str(resolved), 'name': resolved.name,
                         'bytes': int(info.st_size), 'sha256': item.get('sha256') or ''})
        if skipped:
            logging.info('artifact upload skipped %d of %d for task space=%s',
                         skipped, len(items), space)
        return plan, skipped

    def _queue_files(self, task_id, record, plan, origin_mid):
        """把回传计划排进 outbox（``kind='file'``，幂等键带 attempt）。返回排了几个。"""
        if not plan:
            return 0
        attempt = int(record.get('attempt') or 1)
        chat_id = (self.store.get_task(task_id) or {}).get('chat_id') or ''
        queued = 0
        for index, attach in enumerate(plan, 1):
            key = '%s:%s:%s:%d' % ('file', task_id, attempt, index)
            external_uuid = hashlib.sha256(key.encode('utf-8')).hexdigest()[:40]
            try:
                if origin_mid:
                    result = self.store.publish_file(self.consumer, self.now(), attach,
                                                    external_uuid, inbox_id=origin_mid)
                elif chat_id:
                    result = self.store.publish_file(self.consumer, self.now(), attach,
                                                    external_uuid, chat_id=chat_id)
                else:
                    continue
            except (LookupError, ValueError, sqlite3.Error) as error:
                # 排不进队列不算"活失败"：摘要已经发出、路径也在里面，人照样能自己取文件。
                logging.warning('file queue failed task=%s name=%s %s',
                                task_id, attach.get('name'), error)
                continue
            if isinstance(result, dict) and result.get('ok'):
                queued += 1
        return queued

    def _report(self, task_id, record, *, group_uuid, dm_uuid, dm_chat):
        """把群里那句（必要时还有私聊交接单）排进 outbox。幂等由 uuid 保证，重发不刷屏。"""
        gap = self._binding_gap(task_id)
        if gap:
            # 闸门关：不排队、不私聊、不改账本状态（那已经不归这次结论管了），只把原因交回去。
            return {'dm_sent': False, 'dm_chat': None, 'gated': gap}
        state, kind = record.get('state'), record.get('kind')
        handoff = self._handoff(record)
        handoff_path = 'work/%s/handoff.md' % task_id
        origin_mid = (self.store.get_task(task_id) or {}).get('origin_mid')
        if state == 'done':
            plan, skipped = self._upload_plan(record)
            body = report.group_done(answer=record.get('answer'),
                                     artifacts=record.get('artifacts'),
                                     duration_seconds=record.get('duration_seconds'),
                                     space=record.get('space'),
                                     skipped_links=record.get('skipped_links') or 0,
                                     files_out=len(plan), files_skipped=skipped)
            if origin_mid:
                self.store.publish_say(self.consumer, self.now(), body, group_uuid,
                                       inbox_id=origin_mid)
            else:
                chat_id = (self.store.get_task(task_id) or {}).get('chat_id')
                if chat_id:
                    self.store.publish_say(self.consumer, self.now(), body, group_uuid,
                                           chat_id=chat_id)
            # 摘要先进队列（seq 先），文件跟着排在后面——outbox 保证同一条消息按 seq 发。
            self._queue_files(task_id, record, plan, origin_mid)
            return {'dm_sent': False, 'dm_chat': None, 'files': len(plan)}
        dm_sent = bool(dm_chat)
        if state == 'blocked':
            body = report.group_blocked(kind=kind, dm_sent=dm_sent, handoff_path=handoff_path)
        else:
            body = report.group_failure(kind=kind,
                                        last_step=(handoff.last_step if handoff else None),
                                        dm_sent=dm_sent, handoff_path=handoff_path)
        if origin_mid:
            self.store.publish_say(self.consumer, self.now(), body, group_uuid, inbox_id=origin_mid)
        elif (self.store.get_task(task_id) or {}).get('chat_id'):
            self.store.publish_say(self.consumer, self.now(), body, group_uuid,
                                   chat_id=self.store.get_task(task_id)['chat_id'])
        if dm_sent:
            for index, piece in enumerate(report.dm_messages(handoff), 1):
                self.store.publish_say(self.consumer, self.now(), piece,
                                       '%s:%d' % (dm_uuid, index), chat_id=dm_chat)
        return {'dm_sent': dm_sent, 'dm_chat': dm_chat}

    def _conclude(self, event, claim_token, task, record, recovered=False):
        """**① 入队 → ② 落账 → ③ ack**。顺序不能反：

        * 先 ack 再发：进程在中间死掉，结论就永远留在账本里，主人永远看不到；
        * 先发再记：重领会再跑一遍（工作树已存在 → 变 blocked），或者记成"干完了"却没有凭据。

        每次结论的 uuid 带 ``attempt``（``report.result_uuids``）：同一件活被重派后是新结论，
        不能被上一次的幂等键吞掉；同一次结论重放则必须原样认出来。
        """
        task_id = record['task_id']
        attempt = int(record.get('attempt') or 1)
        uuids = report.result_uuids(task_id, attempt)
        dm_chat = report.dm_chat_for(self.store, task)
        if getattr(getattr(self, '_lease', None), 'lost', False):
            # 租约已被别人接管：再投递/落账就是两个进程写同一件活。结论留在 result.json，
            # 让接管方按既有"补发"路径处理（2026-12-01 圆桌 P1）。
            logging.warning('task %s 的租约已丢失：不再投递/落账，交给接管方补发', task_id)
            return {'task_id': task_id, 'result': 'lease_lost', 'kind': 'lease_lost'}
        try:
            delivery = self._report(task_id, record, group_uuid=uuids['group'],
                                    dm_uuid=uuids['dm'], dm_chat=dm_chat)
        except (LookupError, ValueError, OSError, RuntimeError, sqlite3.Error) as error:
            # ``sqlite3.Error`` 也在这里：账本写不进去时（库锁/磁盘满）同样不能 ack，
            # 否则结论丢了；让它走事件重试这条降级路径。
            # 关键：**不能先把任务置 failed**——`handle()` 重领时看到非 running 会把事件当
            # stale ack 掉，已生成的结论就永久丢了（2026-12-17 走查）。保持 running、只记一笔
            # note，让 30 秒后的重领走 result.json 补发；只有事件重试到 dead 才落 failed。
            fail_state = self.store.fail_event(self.consumer, event['id'], self.now(),
                                               'report enqueue failed', retry_delay=30,
                                               claim_token=claim_token)
            if fail_state == 'dead':
                self.store.record_work_result(
                    task_id, state='failed', now=self.now(),
                    note='结论多次没能送到飞书：%s；结论保留在 work/%s/result-a%s.json'
                         % (type(error).__name__, task_id, attempt))
                return {'task_id': task_id, 'result': 'failed', 'kind': 'report_failed',
                        'attempt': attempt, 'dead': True}
            if fail_state == 'pending':
                self.store.note_task(
                    task_id,
                    '结论已经生成，但投递失败（%s）；30 秒后重领补发，结果在 work/%s/result-a%s.json'
                    % (type(error).__name__, task_id, attempt),
                    self.now())
            else:
                # 事件已经不在本消费者手里（租约丢失/被接管）：结论留在 result.json，
                # 由接管方补发；本进程不再写任务状态。
                logging.warning('report failed and event %s no longer held by %s',
                                event['id'], self.consumer)
            return {'task_id': task_id, 'result': 'retry', 'kind': 'report_failed',
                    'attempt': attempt, 'fail_state': fail_state}
        state = record.get('state')
        if delivery.get('gated'):
            # 绑定闸门关上：群里那句和私聊交接单都不发（收件人已经不是这件活了），但**必须留痕**，
            # 否则这就是一次"悄悄什么都没做"。事件照 ack（结论已经在 result.json 里，重领也没意义）。
            self.store.note_task(task_id,
                                 '结论没有投递：这件活已经不在跑了（%s），结论保留在 work/%s/result-a%s.json'
                                 % (delivery['gated'], task_id, attempt),
                                 self.now())
            self.store.ack_event(self.consumer, event['id'], self.now(), claim_token=claim_token)
            logging.info('work result gated: task=%s gap=%s attempt=%s', task_id, delivery['gated'], attempt)
            return {'task_id': task_id, 'result': state, 'kind': record.get('kind'),
                    'attempt': attempt, 'recovered': recovered, 'gated': delivery['gated'],
                    'dm_sent': False}
        note = '结论：%s。%s' % (state, (record.get('message') or '').strip()[:300])
        handoff = self._handoff(record)
        if handoff is not None:
            note += '（交接单：work/%s/handoff.md）' % task_id
        if record.get('duration_seconds'):
            note += '用时 %.0f 秒。' % record['duration_seconds']
        self.store.record_work_result(task_id, state=state, now=self.now(), note=note,
                                      artifacts=record.get('artifacts'),
                                      open_question=record.get('question'))
        self.store.ack_event(self.consumer, event['id'], self.now(), claim_token=claim_token)
        return {'task_id': task_id, 'result': state, 'kind': record.get('kind'),
                'attempt': attempt, 'recovered': recovered,
                'dm_sent': delivery.get('dm_sent'),
                'duration_seconds': record.get('duration_seconds')}

    def _workdir_handoff(self, task_id, requirement, space, failure):
        """工作目录开不出来时的交接包：至少让人知道"本来要在哪干活、为什么没干成"。"""
        return workbench_module.Handoff(
            task_id=task_id, requirement=requirement or '', last_step='准备干活',
            progress_lines=['领到活', '准备建工作目录'], artifacts=[],
            workspace=str(space), space=str(space), session_id=task_id,
            resume_command='', failure=failure)

    def run(self, stop=None):
        """常驻循环：没有活就睡一会儿。``stop`` 置位后退。"""
        stop = stop or threading.Event()
        while not (stop.is_set() or self.stopping()):
            try:
                summary = self.tick(stop)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                # 干线出错（账本写不进去/锁超时等）：只记类型，别把堆栈刷进日志；
                # 事件本身的租约会让它在过期后被重新领走。sqlite3.Error 以前没被接住，
                # 一次库锁会把整个干活端进程打崩（2026-12-17 走查）。
                summary = {'error': type(error).__name__}
            if summary.get('skipped') and not (stop.is_set() or self.stopping()):
                stop.wait(POLL_SECONDS)
        return True
