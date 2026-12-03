"""入站附件：把消息里的图片/文件真的下到本机，再把路径交给模型（借 dsh-im 的产物入口）。

为什么要有它：在这之前，用户发一张截图并 @ 我，模型看到的是
``[image 消息：当前未读取附件内容，请说明问题]``——**人以为我看得见，其实我什么都没看**。
诚实的占位符比骗人强，但更好的是真的读进来。

三条边界（都是踩过的方向）：

* **下载只发生在桥进程**（它才有 lark-cli 与身份）；消费者进程只拿到路径。消费者是
  ``read-only`` 沙箱，读得到、写不了——这正是我们要的。
* **字节是不可信输入**：只落到 ``<bridge home>/inbound/<消息 id>/`` 下，文件名自己重写
  （不用对方给的名字直接用），目录 0700，超量/超大直接删掉并如实报错。
* **下载失败不许静默**：拿到几个就说几个，失败的写进 ``attachments_error``，提示词里也会说
  "这条消息带了附件但没读到"——让人知道我看过的是残缺的。

本模块是纯函数（除了 ``download_all`` 会用传进来的 transport 写文件）：不读配置、不起子进程。
"""

import os
import re
import shutil
import time

#: 一条消息最多处理几个附件（再多就不是"看个东西"，是批量灌数据）。
MAX_ATTACHMENTS = 5
#: 单个附件上限。平台侧还有自己的限制，这里只挡"一眼就知道不该下载"的巨物。
MAX_BYTES = 30 * 1024 * 1024
#: 一条消息的附件总量上限。
MAX_TOTAL_BYTES = 60 * 1024 * 1024
#: 入站附件默认保留天数（超过就由服务的心跳清掉）。
KEEP_DAYS = 7

_SAFE_NAME = re.compile(r'[^A-Za-z0-9._-]+')
_IMAGE_EXT = {'png': '.png', 'jpg': '.jpg', 'jpeg': '.jpeg', 'webp': '.webp', 'gif': '.gif'}


def _content(message):
    body = message.get('body') or {}
    raw = body.get('content')
    if isinstance(raw, dict):
        return raw
    try:
        import json
        value = json.loads(raw) if isinstance(raw, str) else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _post_blocks(value):
    """post 消息既可能是 ``{"title":…, "content":[[…]]}``，也可能按语言再包一层。"""
    if not isinstance(value, dict):
        return []
    if isinstance(value.get('content'), list):
        return [block for line in value['content'] if isinstance(line, list) for block in line]
    for nested in value.values():
        if isinstance(nested, dict) and isinstance(nested.get('content'), list):
            return [block for line in nested['content'] if isinstance(line, list)
                    for block in line]
    return []


def attachments_of(message):
    """从一条飞书消息里挑出可下载的附件：``[{kind, key, name}]``（按出现顺序，最多 5 个）。"""
    if not isinstance(message, dict) or message.get('deleted'):
        return []
    msg_type = message.get('msg_type')
    content = _content(message)
    found = []

    def add(kind, key, name=None):
        if isinstance(key, str) and key and len(found) < MAX_ATTACHMENTS:
            found.append({'kind': kind, 'key': key, 'name': name if isinstance(name, str) else None})

    if msg_type == 'image':
        add('image', content.get('image_key'))
    elif msg_type == 'file':
        add('file', content.get('file_key'), content.get('file_name'))
    elif msg_type in ('audio', 'media'):
        add('file', content.get('file_key'), content.get('file_name') or content.get('duration'))
    elif msg_type == 'post':
        for block in _post_blocks(content):
            if not isinstance(block, dict):
                continue
            if block.get('tag') == 'img':
                add('image', block.get('image_key'))
            elif block.get('tag') in ('media', 'file'):
                add('file', block.get('file_key'), block.get('file_name'))
    return found


def safe_name(name, kind, index):
    """给落盘文件起个**我们自己的**名字：只留安全字符，永远不带路径。

    为什么不信对方给的文件名：它会被拼进路径。``../../.ssh/id_rsa`` 这种名字在真机上就是
    "把下载写到工作目录外面"的入口——不校验的话，一次 @ 就够。
    """
    candidate = name if isinstance(name, str) else ''
    candidate = os.path.basename(candidate.replace('\\', '/'))
    candidate = _SAFE_NAME.sub('_', candidate).strip('._')
    if not candidate:
        # 对方没给名字（图片、语音都没有）：我们自己起名，并带上像样的扩展名——
        # 模型靠扩展名判断"这是张图还是一条语音"。
        candidate = 'attachment-%d%s' % (index, '.png' if kind == 'image' else '.bin')
    if len(candidate) > 80:
        stem, ext = os.path.splitext(candidate)
        candidate = stem[:72] + ext[:8]
    if kind == 'image' and '.' not in candidate:
        # 图片必须有扩展名（否则不少读取工具不认）；文件保留原样，别替对方编类型。
        candidate += '.png'
    if candidate.startswith('-'):
        # `-rf.csv` 会被 lark-cli 当成选项（--file -rf.csv）。名字是我们造的，加个前缀就完了。
        candidate = '_' + candidate
    return candidate


#: `message_text()` / `_visible()` 给"附件还没读"的占位符，两份都要认：
#: 只有附件的消息是 ``[image 消息：当前未读取附件内容…]``（`message_text`），
#: 富文本里内联的图片是 ``[图片，尚未读取像素]``（`_visible`）——2026-11-30 真机实测发现的第二份。
_PLACEHOLDER_RES = (
    re.compile(r'\[[^\]]*消息：当前未读取附件内容[^\]]*\]'),
    re.compile(r'\[图片，尚未读取像素\]'),
)
#: 整条正文**就是**那个占位符（只有附件的消息）时换成一句话；否则只替换正文里出现的那一处。
_WHOLE_PLACEHOLDER = re.compile(r'^\[[^\]]*消息：当前未读取附件内容[^\]]*\]$')


def replace_placeholder(text):
    """附件已经下到本机时，把"未读取附件内容"换成事实描述。

    只在**真的拿到了附件**时调用（调用方负责），所以不会出现"说已下载、其实没有"。
    """
    if not isinstance(text, str):
        return text
    if _WHOLE_PLACEHOLDER.match(text.strip()):
        return '（这条消息只带了附件，已经下到本机，见下面的「附件」段）'
    # 富文本里图片是**混在正文中间**的（`@我\n看这张\n[图片，尚未读取像素]`）：
    # 只替换那一处，正文一个字都不动。
    replaced = text
    for pattern in _PLACEHOLDER_RES:
        replaced = pattern.sub('（图片已下到本机，见「附件」段）', replaced)
    return replaced.strip()


def inbound_root(home):
    return os.path.join(str(home), 'inbound')


def message_dir(home, message_id):
    """一条消息一个目录（名字用消息 id 的安全子集，避免拼出路径）。

    两处必须自己挡住（不能指望调用方"消息 id 一定长成 om_xxx"）：

    * ``.`` / ``..`` 这种"看起来是安全子集"的名字，会让目录变成 ``<home>/inbound/..`` = **home 本身**，
      随后在 home 里落文件、chmod，甚至覆盖 ``state.sqlite3``；
    * 名字里带 ``/`` 的情况已被 `_SAFE_NAME` 抹掉，但点号不在白名单之外。
    """
    token = _SAFE_NAME.sub('_', str(message_id or '')).strip('.') or 'unknown'
    return os.path.join(inbound_root(home), token[:80])


def download_all(transport, home, message_id, attachments, *, directory_id=None, now=None,
                 max_bytes=MAX_BYTES, total_bytes=MAX_TOTAL_BYTES):
    """把附件下到 ``<home>/inbound/<消息 id>/``，返回 ``(staged, error)``。

    ``message_id`` 是**资源所在的那条消息**（下载 API 要它）；``directory_id`` 是落盘目录名
    （默认同 ``message_id``）——引用别人消息里的附件时这两个不是同一条消息。

    ``staged``：``[{kind, name, path, bytes}]``（只含真的下成功的）。
    ``error``：失败摘要（没人失败就是空串）。**一个失败不连累其余**——能看几个是几个。
    """
    staged, problems = [], []
    root = inbound_root(home)
    directory = message_dir(home, directory_id or message_id)
    try:
        # makedirs 的 mode 只作用于**叶子**：父目录 inbound/ 会按 umask 建成 0755，
        # 于是消息目录名（含消息 id）对同机其他账号可枚举。两处都收紧到 0700。
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        _clear_partials(directory)
    except OSError as error:
        return [], '附件目录建不出来：%s' % error
    used = 0
    taken = set()
    for index, item in enumerate(attachments or [], 1):
        name = safe_name(item.get('name'), item.get('kind'), index)
        if name in taken:
            # 同一条消息里两个附件同名：不加序号就会后者覆盖前者，模型以为读了两张图。
            name = '%d-%s' % (index, name)
        taken.add(name)
        try:
            path = transport.download_resource(message_id, item.get('key'), item.get('kind'),
                                               directory, name)
        except Exception as error:  # noqa: BLE001 - 下载失败只降级，不能让这条消息不回
            problems.append('%s 下载失败（%s）' % (name, type(error).__name__))
            continue
        if not path:
            problems.append('%s 这个渠道不支持下载附件' % name)
            continue
        # 兜底断言：无论身份实现返回什么，落盘点都必须在消息目录里（符号链接/相对路径都挡）。
        if os.path.dirname(os.path.realpath(path)) != os.path.realpath(directory):
            problems.append('%s 落到了附件目录外面，已删除' % name)
            _unlink(path)
            continue
        try:
            info = os.lstat(path)
        except OSError:
            problems.append('%s 下载后找不到文件' % name)
            continue
        if not os.path.isfile(path) or os.path.islink(path):
            problems.append('%s 不是普通文件' % name)
            _unlink(path)
            continue
        if info.st_size > max_bytes or used + info.st_size > total_bytes:
            problems.append('%s 太大（%.1f MB）没保留' % (name, info.st_size / (1024.0 * 1024.0)))
            _unlink(path)
            continue
        # 目录是 0700，但文件本身的权限继承 lark-cli 的 umask（常见 0644）：收紧成 0600，
        # 入站内容属于私聊数据，不该让同机其他账号读到。
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        used += info.st_size
        staged.append({'kind': item.get('kind'), 'name': name, 'path': path,
                       'bytes': int(info.st_size)})
    return staged, '；'.join(problems)


def _clear_partials(directory):
    """清掉上一轮超时/中断留下的临时文件（`tmp*` 与实际名字之外的残渣）。

    为什么要有：下载超时后 lark-cli 可能留下半截文件；下一次 `download_resource` 用
    "目录里多出哪些新文件"来判断产物名，旧残渣会让判断失败（多出 2 个 → 返回 None，
    错误还会被写成"渠道不支持下载"）。
    """
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=False) and entry.name.endswith('.part'):
                os.unlink(entry.path)
        except OSError:
            continue


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def cleanup(home, keep_days=KEEP_DAYS, now=None):
    """清掉过期的附件目录（按目录 mtime）。返回删了几个目录。"""
    root = inbound_root(home)
    if not os.path.isdir(root):
        return 0
    now = time.time() if now is None else float(now)
    cutoff = now - max(0.0, float(keep_days)) * 86400.0
    removed = 0
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                continue
            shutil.rmtree(entry.path, ignore_errors=True)
            if not os.path.exists(entry.path):
                removed += 1
        except OSError:
            continue
    return removed
