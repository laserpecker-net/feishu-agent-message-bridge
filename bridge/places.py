"""Owner-only desktop storage. Folder grants never become general agent tools."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

from . import personal, drive_source

EXTENSIONS = {'.txt', '.md', '.csv', '.tsv'}
MAX_BYTES = 128 * 1024
ROOTS = ('Documents', 'Desktop', 'Downloads', 'FeishuAssistant', 'feishu-work')
STALE = '目录或授权已变化，请重新选择。'


def _component(name):
    return (0 < len(name) <= 200 and not name.startswith(('.', '$'))
            and not name.endswith((' ', '.')) and not any(ord(c) < 32 or c in '/\\:' for c in name)
            and name.casefold() not in ('node_modules', 'library', 'secrets', 'credentials',
                                        'system volume information', 'windows', 'users', 'program files',
                                        'program files (x86)', 'programdata')
            and not name.casefold().endswith(('.app', '.photoslibrary', '.keychain-db')))


def _allowed(path, home, *, tree=False):
    base = Path.home().resolve()
    path = Path(path)
    if not path.is_absolute() or not path.is_relative_to(base):
        return False
    parts = path.relative_to(base).parts
    if (len(parts) < 2 and not tree) or (parts and parts[0] not in ROOTS):
        return False
    if any(not _component(x) for x in parts):
        return False
    root = Path(home).resolve()
    protected = (root, root.with_name(root.name + '-Backups'))
    return not any(_inside(path, p) if tree else overlap(path, p) for p in protected)


def _inside(path, parent):
    return Path(str(path).casefold()).is_relative_to(str(parent).casefold())


def overlap(a, b):
    a, b = Path(str(a).casefold()), Path(str(b).casefold())
    return a.is_relative_to(b) or b.is_relative_to(a)


@contextmanager
def _walk(home, path, allow_missing=False, *, tree=False):
    """Only visit a validated path, pinning each directory with a no-follow handle."""
    if not _allowed(path, home, tree=tree):
        raise ValueError('暂不支持这个位置。请在文稿、桌面或下载中选业务文件夹，或使用推荐位置。')
    base = Path.home().resolve()
    parts = path.relative_to(base).parts
    fd = os.open(base, DIR_FLAGS)
    try:
        if tree:
            _check_directory(fd)
        for i, part in enumerate(parts):
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not allow_missing:
                    raise
                yield fd, parts[i:]
                return
            os.close(fd)
            fd = child
            _check_directory(fd)
        yield fd, ()
    finally:
        os.close(fd)


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _check_directory(fd):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('这个文件夹或其上级可以被他人写入，或不属于本人。请换到个人专用文件夹。')
    return info


@contextmanager
def directory(home, entry):
    with _walk(home, Path(entry['path']), tree=entry.get('tree', False)) as (fd, _):
        info = os.fstat(fd)
        if (entry['dev'], entry['ino']) != (info.st_dev, info.st_ino):
            raise ValueError(STALE)
        yield fd


def _record(db, scope, key):
    row = db.execute('SELECT path,device,inode FROM desk_place WHERE scope=? AND id=?', (scope, key)).fetchone()
    if not row:
        raise ValueError(STALE)
    return dict(path=row[0], dev=int(row[1]), ino=int(row[2]), tree=key.startswith('tree-'))


def _version(db, scope):
    return personal._version([tuple(r) for r in db.execute(
        "SELECT id,path,device,inode,EXISTS(SELECT 1 FROM meta WHERE key='find:'||scope||':'||id) "
        "FROM desk_place WHERE scope=? ORDER BY id", (scope,))])


def _label(path):
    path = Path(path)
    base = Path.home().resolve()
    if path == base:
        return '~'
    return '~/' + str(path.relative_to(base)) if path.is_relative_to(base) else path.name


def default_root(cfg, home):
    return Path((cfg.get('worker') or {}).get('work_root') or Path(home) / 'work').expanduser()


def listing(db, scope, home, cfg):
    work = _label(default_root(cfg, home))
    sources = []
    for key, path in db.execute('SELECT id,path FROM desk_place WHERE scope=? ORDER BY rowid', (scope,)):
        if key == 'work':
            work = _label(path)
        else:
            opted=db.execute('SELECT 1 FROM meta WHERE key=?', ('find:'+scope+':'+key,)).fetchone()
            sources.append(dict(key=key, label=_label(path), tree=key.startswith('tree-'),suggest=bool(opted)))
    return dict(work=work, sources=sources, version=_version(db, scope),
                custom=bool(db.execute("SELECT 1 FROM desk_place WHERE scope=? AND id='work'", (scope,)).fetchone()),
                picker=sys.platform == 'darwin', drives=drive_source.available())


@contextmanager
def _default_directory(path, create=False):
    # Administrator-provisioned roots may be outside the picker (including
    # the application's own home). Only create a final, private directory.
    if not path.is_absolute():
        raise ValueError(STALE)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.parent, flags)
    try:
        if create:
            try:
                os.mkdir(path.name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        fd = os.open(path.name, flags, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError(STALE)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def bind(db, scope, home, task):
    """Freeze work location at dispatch. No new file permission for messaging jobs."""
    if db.execute("SELECT 1 FROM desk_place WHERE scope=? AND id='work'", (scope,)).fetchone():
        entry = _record(db, scope, 'work')
        handle = directory(home, entry)
        path = entry['path']
        prefix = ''
    else:
        path = str(default_root(personal.config(home), home))
        handle = _default_directory(Path(path), create=True)
        prefix = 'default:'
    with handle as fd:
        info = os.fstat(fd)
        db.execute('INSERT INTO desk_location VALUES(?,?,?,?)',
                   (task, path, prefix + str(info.st_dev), str(info.st_ino)))


def task_root(db, home, task, default, create=False):
    if db is None or not task.get('desk_local'):
        return default
    row = db.execute('SELECT path,device,inode FROM desk_location WHERE task=?', (task['id'],)).fetchone()
    if not row:
        return default
    if not re.fullmatch(r'tsk_[a-f0-9]{12}', task['id']):
        raise ValueError(STALE)
    if row[1].startswith('default:'):
        if str(default) != row[0]:
            raise ValueError('本机默认工作区已迁移，请先恢复原位置。')
        handle = _default_directory(Path(row[0]))
    else:
        handle = directory(home, dict(path=row[0], dev=int(row[1]), ino=int(row[2])))
    with handle as root:
        if row[1].startswith('default:'):
            info = os.fstat(root)
            if row[1] != 'default:' + str(info.st_dev) or row[2] != str(info.st_ino):
                raise ValueError(STALE)
        if create:
            fd = os.dup(root)
            try:
                for part in (task['id'], 'space'):
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
                    os.close(fd)
                    fd = child
                    info = os.fstat(fd)
                    if info.st_uid != os.getuid() or info.st_mode & 0o077:
                        raise ValueError(STALE)
            finally:
                os.close(fd)
    return Path(row[0])


def _target(raw, op):
    if drive_source.is_root(raw):
        if op != 'add':
            raise ValueError('Windows 数据盘只可用作只读资料区。')
        return Path(raw[0].upper() + ':\\'), '本机固定数据盘。仅按你打开的层级浏览，排除系统位置和链接。', True
    if (not raw or len(raw) > 1024 or any(ord(c) < 32 for c in raw)
            or (raw != '~' and not raw.startswith(('~/', '/'))) or '..' in Path(raw).parts):
        raise ValueError('请从选择器选取位置，或填写完整路径，例如 ~/Documents/业务资料。')
    base = Path.home().resolve()
    chosen = Path(raw).expanduser()
    if op == 'add':
        if chosen in (Path.home(), base):
            return base, '个人主目录。显示本层支持的文件和文稿、桌面、下载等指定入口，隐藏其他目录。', True
        if chosen.parent == base and chosen.name in ROOTS[:3]:
            return chosen, '使用这里已有的资料。可以逐层浏览，不会自动扫描子文件夹。', True
    if chosen == Path.home() or chosen == base:
        parent = base / 'FeishuAssistant'
        reason = '个人主目录包含私人数据。只使用下方专用文件夹，不授权主目录。'
    elif chosen.parent == base and chosen.name in ROOTS:
        parent = chosen
        reason = '这里是上级目录。只使用下方专用文件夹，其他文件不会被读取。'
    else:
        parent, reason = chosen, ''
    if op == 'work':
        return parent / '飞书助理任务', reason, False
    return (parent / '飞书助理资料' if reason else parent), reason, False


def _separate_drive(db, home, root):
    # Covers a custom default worker root or a migrated installation under DrvFS.
    mounted = Path('/mnt') / root[0].lower()
    if any(_inside(p, mounted) for p in [Path(home).resolve(), Path.home().resolve(), *_protected(db, home)]):
        raise ValueError('此盘包含助手运行目录或任务区，请选择其他资料盘。')


def _plan_or_save(service, scope, req, *, save):
    db = service.store.connection
    home = service.home
    cfg = personal.current(service)
    op = req['op'] if save else req.get('kind')
    version = _version(db, scope)
    if req.get('version') != version or (save and req.get('confirm') != personal.ACK):
        raise ValueError(STALE)
    if save and op in ('suggest','remove'):
        key=req['key']
        _record(db,scope,key)
        tag='find:'+scope+':'+key
        if op=='suggest':
            if key=='work' or req.get('enable') not in ('yes','no'):
                raise ValueError(STALE)
            if req['enable']=='yes':
                db.execute("INSERT OR IGNORE INTO meta VALUES(?,'true')",(tag,))
            else:
                db.execute('DELETE FROM meta WHERE key=?',(tag,))
            return
        db.execute('DELETE FROM meta WHERE key=?',(tag,))
        db.execute('DELETE FROM desk_place WHERE scope=? AND id=?', (scope, key))
        return
    if op not in ('add', 'work'):
        raise ValueError('请选择工作区或资料区。')
    path, reason, tree = _target(req.get('path',''), op)
    roots = [default_root(cfg, home)]
    prior = {}
    for value, dev, ino in db.execute('SELECT DISTINCT path,device,inode FROM desk_location'):
        if op == 'work' and value == str(path) and not dev.startswith('default:'):
            prior = dict(path=value, dev=int(dev), ino=int(ino))
        else:
            roots.append(value)
    sources = []
    for identity, value in db.execute('SELECT id,path FROM desk_place WHERE scope=?', (scope,)):
        if op == 'work' and identity.startswith('tree-') and _inside(path, value):
            continue  # Dedicated task folders are excluded from every tree read.
        (roots if identity == 'work' else sources).append(value)
    if any(overlap(path, p) for p in sources):
        raise ValueError('与已有资料区重复或嵌套。可直接浏览原位置，或先撤销重叠的资料区。')
    if any(_inside(path, p) if tree else overlap(path, p) for p in roots):
        raise ValueError('资料区与工作目录或已用任务目录冲突，请换个位置。')
    if op == 'add' and len(sources) >= 12:
        raise ValueError('最多添加 12 个资料目录。')
    if tree:
        if drive_source.is_root(str(path)):
            _separate_drive(db, home, str(path))
            dev, ino = drive_source.identity(str(path))
        else:
            with _walk(home, path, tree=True) as (fd, _):
                info = os.fstat(fd)
                dev, ino = info.st_dev, info.st_ino
        proof = personal._version([scope, version, op, 'tree', str(path), dev, ino])
        if not save:
            return dict(label=_label(path), create=False, reason=reason, proof=proof, tree=True)
        if req.get('proof') != proof:
            raise ValueError(STALE)
        db.execute('INSERT INTO desk_place VALUES(?,?,?,?,?)',
                   (scope, 'tree-' + uuid.uuid4().hex, str(path), str(dev), str(ino)))
        return
    with _walk(home, path, allow_missing=True) as (fd, missing):
        special = path.parent == Path.home().resolve() / 'FeishuAssistant'
        if missing and (prior or not (reason or op == 'work')
                        or len(missing) > (2 if special else 1)):
            raise ValueError('找不到这个文件夹，请重新选择已有的子文件夹，或使用推荐位置。')
        info = os.fstat(fd)
        if prior and (prior['dev'], prior['ino']) != (info.st_dev, info.st_ino):
            raise ValueError(STALE)
        if not missing and op == 'work' and (info.st_mode & 0o077 or (not prior and os.listdir(fd))):
            raise ValueError('同名工作区已包含其他文件或对他人开放。请另选位置。')
        proof = personal._version([scope, version, op, str(path), missing, info.st_dev, info.st_ino])
        if not save:
            return dict(label=_label(path), create=bool(missing), reason=reason, proof=proof)
        if req.get('proof') != proof:
            raise ValueError('位置或授权已变化，请返回重新核对。')
        # Only the fixed child (and, if necessary, the assistant's own parent)
        # may be created. An unexpected existing entry aborts instead of being adopted.
        current = os.dup(fd)
        try:
            for name in missing:
                os.mkdir(name, 0o700, dir_fd=current)
                child = os.open(name, DIR_FLAGS, dir_fd=current)
                os.close(current)
                current = child
                info = _check_directory(current)
            entry = dict(path=str(path), dev=info.st_dev, ino=info.st_ino)
            with directory(home, entry):
                key = 'work' if op == 'work' else uuid.uuid4().hex
                db.execute('INSERT OR REPLACE INTO desk_place VALUES(?,?,?,?,?)',
                           (scope, key, str(path), str(info.st_dev), str(info.st_ino)))
        finally:
            os.close(current)


def _safe_name(name):
    return _component(name) and Path(name).suffix.lower() in EXTENSIONS


def _valid(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
            and info.st_size <= MAX_BYTES)


def _parts(value):
    parts = value.split('/') if value else []
    if len(parts) > 24 or len(value) > 1024 or not all(map(_component, parts)):
        raise ValueError(STALE)
    return parts


def _protected(db, home):
    roots = [default_root(personal.config(home), home)]
    roots.extend(r[0] for r in db.execute(
        "SELECT path FROM desk_place WHERE id='work' UNION SELECT path FROM desk_location"))
    return roots


@contextmanager
def _level(home, entry, parts, permitted):
    with directory(home, entry) as root:
        fd = os.dup(root)
        try:
            for index, name in enumerate(parts):
                if not permitted(parts[:index+1]):
                    raise ValueError(STALE)
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                if _check_directory(fd).st_dev != entry['dev']:
                    raise ValueError(STALE)
            yield fd
        finally:
            os.close(fd)


def _read(db, home, entry, req):
    browse = req['op'] == 'list'
    parts = _parts(req.get('folder', '') if browse else req['name'])
    if not browse and (not parts or not _safe_name(parts[-1])):
        raise ValueError(STALE)
    if not entry['tree'] and len(parts) > int(not browse):
        raise ValueError(STALE)
    term = req.get('term', '').strip().casefold()
    if drive_source.is_root(entry['path']):
        if not entry['tree']:
            raise ValueError(STALE)
        _separate_drive(db, home, entry['path'])
        if browse:
            return drive_source.listing(entry, parts, term, _component, _safe_name, MAX_BYTES)
        data = drive_source.read(entry, parts, MAX_BYTES)
    else:
        protected = _protected(db, home) if entry['tree'] else []
        root = Path(entry['path'])

        def permitted(relative, *, file=False):
            if not entry['tree']:
                return file
            if '飞书助理任务' in relative:
                return False
            path = root.joinpath(*relative)
            if any(_inside(path, p) for p in protected):
                return False
            if file and path.parent == Path.home().resolve():
                return True
            return _allowed(path, home, tree=True)

        with _level(home, entry, parts if browse else parts[:-1], permitted) as fd:
            if browse:
                names, folders = [], []
                result = dict(names=names, folders=folders, limited=False)
                with os.scandir(fd) as files:
                    for i, f in enumerate(files):
                        if i >= 2000 or len(names)+len(folders) >= 40:
                            result['limited'] = True
                            break
                        if not _component(f.name) or term not in f.name.casefold():
                            continue
                        try:
                            info = f.stat(follow_symlinks=False)
                        except (FileNotFoundError, PermissionError):
                            continue
                        if info.st_dev != entry['dev']:
                            continue
                        relative = parts + [f.name]
                        if (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                                and not info.st_mode & 0o022 and permitted(relative)):
                            folders.append(f.name)
                        elif _safe_name(f.name) and _valid(info) and permitted(relative, file=True):
                            names.append(f.name)
                names.sort()
                folders.sort()
                return result
            if not permitted(parts, file=True):
                raise ValueError(STALE)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(parts[-1], flags, dir_fd=fd), 'rb') as f:
                info = os.fstat(f.fileno())
                if not _valid(info) or info.st_dev != entry['dev']:
                    raise ValueError('只能读取本人 128 KiB 内的普通文本文件。')
                data = f.read(MAX_BYTES+1)
    if len(data) > MAX_BYTES or b'\x00' in data:
        raise ValueError('请选择 UTF-8 小型文本文件。')
    try:
        value = data.decode('utf-8-sig')
    except UnicodeError:
        raise ValueError('请另存为 UTF-8 文本。') from None
    value = value.replace('\r\n','\n').replace('\r','\n')
    return dict(text=value[:6000], truncated=len(value) > 6000, fingerprint=hashlib.sha256(data).hexdigest())


def handle(service, req):
    try:
        return _handle(service, req)
    except PermissionError:
        raise ValueError('系统未允许访问这个位置。请核对文件夹访问权限，或使用推荐位置。') from None
    except FileNotFoundError:
        raise ValueError('原文件或文件夹已移动，请重新选择。') from None
    except (NotADirectoryError, FileExistsError):
        raise ValueError('位置发生变化、不是文件夹或包含链接，请重新选择真实文件夹。') from None
    except OSError:
        raise ValueError('该位置不可用，请检查目录、权限或链接后重选。') from None


def _handle(service, req):
    from . import desk_flow
    owner, chat, scope = desk_flow.identity(service)
    cfg = personal.current(service)
    db = service.store.connection
    op = req.get('op')
    if service.held() or service.stop.is_set():
        raise ValueError('请先恢复助手。')
    if op == 'info':
        result = listing(db, scope, service.home, cfg)
    elif op == 'pick' and sys.platform == 'darwin':
        try:
            proc = subprocess.run(['/usr/bin/osascript', '-e',
                                   'POSIX path of (choose folder with prompt "选择资料位置或任务存放位置")'],
                                  timeout=90, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            raise ValueError('选择已超时，请重试。') from None
        if proc.returncode and '-128' not in proc.stderr:
            raise ValueError('无法打开访达，请改用推荐位置或填写文件夹路径。')
        result = dict(path=proc.stdout.removesuffix('\n') if proc.returncode == 0 else '')
    elif op == 'plan':
        result = _plan_or_save(service, scope, req, save=False)
    elif op in ('work', 'add', 'remove','suggest'):
        with service.store._transaction():
            if desk_flow.identity(service) != (owner, chat, scope):
                raise ValueError(STALE)
            _plan_or_save(service, scope, req, save=True)
            result = listing(db, scope, service.home, cfg)
    elif op in ('list', 'preview'):
        if req.get('key') == 'work' or req.get('version') != _version(db, scope):
            raise ValueError(STALE)
        entry = _record(db, scope, req['key'])
        result = _read(db, service.home, entry, req)
        if req.get('version') != _version(db, scope):
            raise ValueError(STALE)
    else:
        raise ValueError('请从工作台选择目录操作。')
    if desk_flow.identity(service) != (owner, chat, scope):
        raise ValueError(STALE)
    return result


def _excerpt(db, scope, home, source, name, fingerprint, start, size):
    if source == 'work' or not (0 <= start < 6000 and 1 <= size <= 1800):
        raise ValueError('请选取 1 到 1800 字资料。')
    try:
        data = _read(db, home, _record(db, scope, source), dict(op='preview', name=name))
    except OSError:
        raise ValueError(STALE) from None
    if fingerprint != data['fingerprint'] or start + size > len(data['text']):
        raise ValueError('资料已更新，请重新查阅并授权。')
    return data['text'][start:start + size]


def attach(db, scope, home, task, req):
    if req.get('confirm') != personal.ACK or req.get('folderVersion') != _version(db, scope):
        raise ValueError(STALE)
    spec = (req['source'], req['name'], req['fingerprint'], int(req['start']), int(req['size']))
    _excerpt(db, scope, home, *spec)
    db.execute('INSERT INTO desk_excerpt VALUES(?,?,?,?,?,?)', (task, *spec))


def material(db, scope, home, task):
    row = db.execute('SELECT source,name,fingerprint,start,size FROM desk_excerpt WHERE task=?', (task,)).fetchone()
    return _excerpt(db, scope, home, *row) if row else ''
