"""Interactive, per-user Mac installation of the personal assistant."""
import contextlib
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import install
from bridge import host, release, teach, access, assistant_login
from bridge.identity.factory import build_identity
from bridge.identity.base import TransportError

# 公司通道与首装判据只有一份实现：install.py（Mac 安装器在进入安装前直接调用它显示原因）。
CHANNEL_ENV = install.CHANNEL_ENV
CHANNEL_NAME = install.CHANNEL_NAME
channel_is_explicit = install.channel_is_explicit
company_channel = install.company_channel
model_access_problem = install.model_access_problem


def confirm(question):
    return input(question + ' [y/N] ').strip().lower() in {'y', 'yes', '是'}


def previous_install(home):
    path = home / 'config.json'
    if home.is_symlink() or any((home / key).is_symlink() for key in (
            'config.json', 'state.sqlite3', 'workspace.enabled', 'workspace.html')):
        raise ValueError('安装目录或数据文件是链接，已停止。请管理员核对。')
    if not path.exists():
        if any((home / key).exists() for key in ('state.sqlite3', 'teachings.jsonl', 'installation.json', 'memory.sqlite3')):
            raise ValueError('检测到历史数据但缺少配置。请恢复原账号配置后重试。')
        return {}
    cfg = json.loads(path.read_text())
    if not isinstance(cfg, dict) or not cfg.get('target_open_id') or (cfg.get('identity') or {}).get('mode', 'user') != 'user':
        raise ValueError('已有配置不属于个人账号助手，请使用原安装方式。')
    return cfg


def account(binary, cfg):
    if not Path(binary).is_file():
        raise ValueError('未找到飞书连接工具 lark-cli，请先让管理员准备好飞书应用和客户端。')
    owner = install.target_open_id_from_lark_cli(binary)
    if not owner and confirm('需要用本人飞书账号登录。现在连接飞书？'):
        subprocess.run(assistant_login.login_args(binary), check=True)
        owner = install.target_open_id_from_lark_cli(binary)
    if not owner or (cfg and cfg['target_open_id'] != owner):
        raise ValueError('未能确认原飞书账号，已停止。请用原账号登录。不同使用者请使用独立系统账号。')
    auth = build_identity(dict(target_open_id=owner, lark_binary=str(binary)))
    try:
        person = auth.identity()
        if auth.p2p_history_scope not in auth.user_scopes():
            raise ValueError('缺少本人私聊读取权限。请管理员审批后重新授权。')
    except TransportError as err:
        raise ValueError('飞书授权未通过。请检查应用可用范围、本人登录和消息权限。') from err
    return owner, person.get('userName') or '当前飞书用户'


def backup(home, app):
    parent = home.parent / (home.name + '-Backups')
    if parent.is_symlink():
        raise ValueError('备份根目录不应是链接。')
    parent.mkdir(mode=0o700, exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-setup-'), dir=parent))
    if app.exists():
        shutil.copytree(app, dest / 'launcher.before', symlinks=True)
    if not (home / 'config.json').exists():
        return dest
    for name in ('config.json', 'installation.json', 'teach.json', 'teachings.jsonl',
                 'knowledge-sync-state.json', 'workspace.enabled', 'bin/feishu-bridge'):
        if (home / name).is_file():
            shutil.copy2(home / name, dest / Path(name).name)
    for name in ('state.sqlite3', 'memory.sqlite3'):
        src = home / name
        if not src.is_file():
            continue
        with contextlib.closing(sqlite3.connect(src.as_uri() + '?mode=ro', uri=True)) as db, \
                contextlib.closing(sqlite3.connect(dest / name)) as copied:
            db.backup(copied)
            if copied.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('备份数据库校验失败，未安装。')
    return dest


def require_quiet(home):
    path = home / 'state.sqlite3'
    if not path.exists():
        return
    with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute("SELECT 1 FROM events WHERE state='leased' LIMIT 1").fetchone() or db.execute(
                "SELECT 1 FROM outbox WHERE state='send_started' LIMIT 1").fetchone():
            raise ValueError('正在交付任务，请等本轮结束再试。')


def launch_ready(home, rid):
    cli = str(home / 'bin/feishu-bridge')
    for _ in range(20):
        run = subprocess.run([cli, 'status'], capture_output=True, timeout=12)
        if run.returncode == 0:
            info = json.loads(run.stdout)
            if (info.get('authenticated') and info.get('process_running') and info.get('receiving_healthy')
                    and info.get('running_release') == info.get('installed_release') == rid
                    and (home / 'workspace.html').is_file()):
                return
        time.sleep(1)
    raise ValueError('服务版本、登录或工作台入口未通过复查。请运行连接与修复。')


def setup(mode):
    if sys.platform != 'darwin' or os.geteuid() == 0:
        raise ValueError('请登录本人 Mac 账号双击运行，无需管理员权限。')
    for key in ('SIGNATURE', 'TARGET_OPEN_ID', 'FEISHU_BRIDGE_HOME', 'LARK_BINARY', 'PYTHONPATH'):
        os.environ.pop(key, None)
    os.umask(0o077)
    home = host.default_home()
    app = Path.home() / 'Applications/飞书助理工作台.app'
    if app.is_symlink() or (app.exists() and not (app / 'Contents/Resources/Scripts/main.scpt').is_file()):
        raise ValueError('同名入口不是可更新的启动器，请先核对。')
    if app.exists():
        old = subprocess.run(['/usr/bin/osadecompile', str(app)], capture_output=True, check=True)
        if b'Library/Application Support/FeishuPersonalAgent/workspace.html' not in old.stdout:
            raise ValueError('已有同名应用，无法确认它是飞书助理入口。请先核对。')
    cfg = previous_install(home)
    binary = cfg.get('lark_binary') or host.default_lark_binary()
    print('1 / 3   检查本人账号、公司配置与本机连接')
    os.environ.pop('DEEPSEEK_API_KEY', None)  # A shell-only key is unavailable to LaunchAgents.
    channel = company_channel(Path.home()) if not cfg or channel_is_explicit() else None
    if not cfg and channel is None and sys.stdin.isatty():
        if not shutil.which('dsh') or not Path(binary).is_file():
            raise ValueError('请从公司软件中心安装 DSH 与飞书连接工具后重试。')
        print('浏览器将打开个人连接向导。请在本机完成飞书授权。')
        _,channel=assistant_login.wizard(assistant_login.company_origin())
    if cfg and mode=='repair' and access.identity(cfg):
        _,channel=assistant_login.wizard(access.desk_models.gateway(cfg).url.removesuffix('/v1'),cfg)
    if not cfg:
        # 首装门槛在登录飞书之前判定：提示直接出现在双击的安装窗口里，不写 setup.log。
        problem = model_access_problem(channel, shutil.which('dsh'), install.managed_credential_route())
        if problem:
            raise ValueError(problem)
        print('已找到公司模型通道（只引用路径，不读取或复制其中凭据）：', channel)
    if channel is not None:
        os.environ[CHANNEL_ENV] = str(channel)
    else:
        os.environ.pop(CHANNEL_ENV, None)
    from bridge import company
    import copy
    candidate=copy.deepcopy(cfg)
    company.provision(home,candidate,True)
    managed=access.identity(candidate)
    if managed:
        owner=assistant_login.verify_profile(candidate['assistant_channel'],binary)
        name='已核对的本人企业账号'
    else:
        if mode == 'repair':
            if not cfg:
                raise ValueError('请先双击「安装或升级」。')
            if confirm('如登录过期，是否重新登录原飞书账号？'):
                subprocess.run(assistant_login.login_args(binary),check=True)
        owner,name=account(binary,cfg)
    previous = cfg.get('release_id')
    target = release.release_id(ROOT, agentkit=False)
    print('已核对账号', name)
    if mode == 'repair' and target != previous:
        raise ValueError('修复包与已安装版本不同，请从匹配的安装包修复，或选择安装或升级。')
    print('2 / 3   确认使用范围')
    if cfg:
        print('将保留当前账号、工作目录、任务、知识及发送设置。服务将短暂重启。')
        if managed and mode=='repair':
            active = access.desk_models.gateway(candidate)
            print('重新绑定将采用公司最新可用型号', '、'.join(active.models), '默认',active.model)
            print('原选型会恢复为公司默认。原知识检索、提炼授权需重新确认。')
    else:
        print('将读取授权范围内的飞书消息并在本机保存。自动发送、任务执行和知识参考初始关闭。')
        print('打开工作台后可逐项确认。AI 处理会把必要材料发给已配置的模型。')
    if cfg and not (home / 'workspace.enabled').is_file():
        if not confirm('该账号尚未开启工作台。确认启用仅限本人使用的本机浏览器入口？'):
            print('已取消，原设置保持不变。')
            return
    if not confirm('确认使用这个账号继续？'):
        print('已取消。')
        return
    require_quiet(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    app.parent.mkdir(exist_ok=True)
    dest = backup(home, app)
    print('3 / 3   正在准备工作台。备份位置', dest)
    marker = home / 'workspace.enabled'
    existed = marker.exists()
    log = dest / 'setup.log'
    cli = str(home / 'bin/feishu-bridge')
    command = [sys.executable, '-B', str(ROOT / 'install.py'), '--verify']
    if not cfg or not host.service_path(install.DSH_CONSUMER_LABEL).exists():
        command.extend(['--with-dsh-consumer', '--dsh-workspace', str(Path.home() / 'FeishuAssistant' / 'Answers')])
    os.environ['FEISHU_RELEASE_KEEP'] = '0'
    with tempfile.TemporaryDirectory(dir=app.parent) as stage:
        new = Path(stage) / app.name
        runpy.run_path(str(ROOT / 'tools/workspace-mac.py'))['build'](new)
        subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(new)], check=True)
        require_quiet(home)
        observed=(assistant_login.verify_profile(candidate['assistant_channel'],binary)
                  if managed else install.target_open_id_from_lark_cli(binary))
        if (previous_install(home) != cfg or observed != owner
                or marker.exists() != existed):
            raise ValueError('账号或配置已变化，请重新确认。')
        if not existed:
            marker.touch(mode=0o600, exist_ok=False)
        try:
            # Pass the verified identity to the installer without putting it in process arguments.
            with log.open('w') as fp:
                subprocess.run(command, cwd=ROOT, env=dict(os.environ, TARGET_OPEN_ID=owner,
                               LARK_BINARY=binary), check=True, stdin=subprocess.DEVNULL,
                               stdout=fp, stderr=subprocess.STDOUT, timeout=300)
            launch_ready(home, target)
            if app.exists():
                app.rename(dest / 'previous-launcher')
            new.rename(app)
        except BaseException:
            if not app.exists() and (dest / 'previous-launcher').exists():
                (dest / 'previous-launcher').rename(app)
            if not existed:
                marker.unlink(missing_ok=True)
            if previous and previous != target and (home / 'current').resolve().name == target:
                with log.open('a') as fp:
                    subprocess.run([cli, 'rollback', '--to', previous], check=True, timeout=210,
                                   stdout=fp, stderr=subprocess.STDOUT)
                print('已切回原版本。')
            raise
    if managed and mode=='repair' and cfg:
        access.retire(cfg['assistant_channel'], candidate['assistant_channel'])
    if teach.read_config(home).get('enabled') is False and confirm('是否重新启用本人私聊通道？'):
        subprocess.run([cli, 'teach', 'enable', '--self'], stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['/usr/bin/open', str(app)], check=True)


if __name__ == '__main__':
    try:
        setup(sys.argv[1])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, EOFError) as error:
        print(str(error) if isinstance(error, ValueError) else '未完成。请核对连接、原账号及本机备份中的安装日志。不要发送配置或密钥。')
        sys.exit(1)
