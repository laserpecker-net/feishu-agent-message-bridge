"""Personal model preferences, restricted to the existing DSH provider and known models."""
from pathlib import Path
from typing import NamedTuple
import json
import re
import shutil
import subprocess

ROLES = ("replier", "worker")
MODELS = {"deepseek-flash": "DeepSeek Flash", "deepseek-v4-pro": "DeepSeek V4 Pro"}
PROVIDERS = {"deepseek-official": "DeepSeek 官方接口", "deepseek-account": "DeepSeek 账号"}


class Channel(NamedTuple):
    provider: str
    model: str
    url: str
    reference: str
    models: tuple


def gateway(cfg):
    """Optional administrator-provisioned snapshot of a trusted HTTPS chat channel."""
    if "assistant_channel" not in cfg:
        return None
    x = cfg["assistant_channel"]
    if (not isinstance(x,dict) or set(x) != {"provider","url","reference","models","default"}
            or not isinstance(x["provider"],str) or not re.fullmatch("[a-z][a-z0-9-]{1,62}",x["provider"])
            or x["provider"] in PROVIDERS or x["reference"] != x["provider"].upper().replace("-","_")+"_API_KEY"
            or not isinstance(x["url"],str) or not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?(?:/[a-zA-Z0-9_-]+)*/?",x["url"])
            or x["url"].split("/")[2].split(":")[0].lower().rstrip(".") in ("api.deepseek.com", "api.openai.com")
            or not isinstance(x["models"], list) or not 1 <= len(x["models"]) <= 32
            or not all(isinstance(v,str) and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._/-]{1,94}",v) for v in x["models"])
            or len(set(x["models"])) != len(x["models"]) or "auto" in x["models"]
            or x["default"] not in x["models"]):
        raise ValueError("公司网关配置异常，已停止调用。请联系管理员核对本机通道。")
    return Channel(x["provider"],x["default"],x["url"],x["reference"],tuple(x["models"]))


def read_channel(path):
    """Explicit private installer input. No keys, commands or browser-supplied URLs."""
    import os
    import stat
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("网关文件必须为本人专用的普通文件，请核对权限。")
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("网关文件过大。")
    value = json.loads(raw)
    gateway({"assistant_channel": value})
    return value


def gateway_patch(choice):
    entry = {"apiKeyEnv":choice.reference, "api":"openai-completions","baseURL":choice.url,
             "models":[{"id":choice.model, "name":choice.model, "input":["text"]}]}
    return "- id: llm-pi-ai\n  name: '@deepseek-ai/dsh-llm-pi-ai'\n  config: " + json.dumps(
        {"providers":{choice.provider:entry}},separators=(",",":"))+"\n"


def default_profile(binary=None):
    """Read only the selected provider/model in the composed profile, never expose the dump."""
    from . import workbench
    binary = binary or shutil.which("dsh")
    if not binary:
        return None
    try:
        proc = subprocess.run([str(binary), "headless", *workbench.extra_patch_args(), "--dump-config"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=5, text=True)
        if proc.returncode:
            return None
        blocks = re.findall(r"(?ms)^- id: agent-default-model\n(.*?)(?=^- |\Z)", proc.stdout)
        if len(blocks) != 1:
            return None
        fields = re.findall(r"(?m)^    (provider|model): ([a-zA-Z0-9._-]+)$", blocks[0])
        provider, model = (dict(fields).get(key) for key in ("provider", "model"))
        keys = re.findall(r"(?m)^    ([^ #:\n]+):", blocks[0])
        if len(keys) == len(fields) == 2 and provider in PROVIDERS and model in MODELS:
            return provider, model
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        pass
    return None


def preferences(cfg):
    from . import personal
    block = cfg.get(personal.KEY, {})
    if not isinstance(block, dict):
        raise ValueError("本机个人设置异常，请核对账号。")
    choices = block.get("models", {})
    channel = gateway(cfg)
    available = channel.models if channel else MODELS
    if not isinstance(choices, dict) or set(choices) - set(ROLES) or any(
            not isinstance(v, str) or v not in available for v in choices.values()):
        raise ValueError("本机模型配置异常，请联系管理员。")
    return {role: choices.get(role, "auto") for role in ROLES}


def displayed(cfg):
    try:
        return preferences(cfg)
    except ValueError:
        # Keep the settings page usable for recovery. Execution still fails closed.
        return None


def managed(cfg):
    from . import workbench
    block = cfg.get("workbench") or {}
    return bool(workbench.extra_patch_args() or set(workbench.extra_env()) - {"NODE_EXTRA_CA_CERTS"} or block.get("cli") or block.get("home")
                or block.get("launch", "direct") != "direct")


def state(cfg):
    from . import personal
    locked = managed(cfg)
    route = None if locked else gateway(cfg) or default_profile()
    return personal._version([cfg, route, locked]), route, locked


def describe(service):
    from . import personal
    cfg = personal.current(service)
    version, route, locked = state(cfg)
    provider, model = route[:2] if route else ("", "")
    custom = isinstance(route,Channel)
    selected = displayed(cfg)
    stale = (selected is None or (any(v != "auto" for v in selected.values())
             and (not route or cfg[personal.KEY].get("model_provider") != provider)))
    return dict(version=version, selected=selected, stale=stale,
                provider="公司 API 网关" if custom else PROVIDERS.get(provider, ""), default=model,
                gateway=custom, editable=bool(route and not locked), managed=locked,
                models={v:v for v in route.models} if custom else MODELS if route else {})


def configure(policy, value, route):
    values = value.split(",")
    available = route.models if isinstance(route,Channel) else MODELS
    if len(values) != len(ROLES) or any(v != "auto" and v not in available for v in values):
        raise ValueError("请选择列表内的模型。")
    chosen = {role: v for role, v in zip(ROLES, values) if v != "auto"}
    if not chosen:
        policy.pop("models", None)
        policy.pop("model_provider", None)
        return
    if not route:
        raise ValueError("无法确认可选模型，请重新检查或恢复设备默认。")
    policy.update(models=chosen, model_provider=route[0])


def selected(home, role, binary):
    """Read on every new run. A pin must never switch provider or relax sandbox policy."""
    from . import personal
    if home is None:
        return None
    if not (Path(home) / "config.json").is_file():
        if (Path(home) / "installation.json").exists():
            raise ValueError("无法读取已安装助理的模型设置，已停止调用。")
        return None
    cfg = personal.config(home)
    if not cfg:
        raise ValueError("无法核对模型设置，请检查本机配置。")
    choice = preferences(cfg)[role]
    channel = gateway(cfg)
    if ("company_required" in cfg or (Path(home) / "workspace.enabled").is_file()):
        from . import company
        company.ready(cfg)
    if channel and managed(cfg):
        raise ValueError("本机存在冲突的网关配置，未启动模型。")
    if choice == "auto":
        if channel:
            return channel
        return None
    block = cfg[personal.KEY]
    route = channel or default_profile(binary)
    if (not cfg.get("target_open_id") or cfg["target_open_id"] != block.get("owner")
            or not route or route[0] != block.get("model_provider") or managed(cfg)):
        raise ValueError("模型通道已变化，请在设置与连接中核对后再试。")
    return channel._replace(model=choice) if channel else (route[0], choice)


def record_call(home, role, model, ok):
    """Only the adapter can attest to a model return. No prompts, path or endpoint."""
    if not isinstance(model,Channel) or role not in (*ROLES, "mining", "digest") or not home:
        return
    from . import personal
    import os
    import tempfile
    import time
    temp = None
    try:
        cfg = personal.config(home)
        owner = cfg.get("target_open_id")
        route = gateway(cfg)
        if not owner or not route or route._replace(model=model.model) != model:
            return
        payload = dict(at=int(time.time()), ok=bool(ok), binding=personal._version([owner,model]))
        with tempfile.NamedTemporaryFile(dir=home,delete=False,mode="w",encoding="utf8") as out:
            temp = Path(out.name)
            json.dump(payload,out)
        os.replace(temp,Path(home)/("model-use-"+role+".json"))
    except (ValueError,OSError):
        pass  # Diagnostic IO cannot turn a completed generation into a retry.
    finally:
        if temp:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def seen(home,cfg,channel):
    from . import personal
    import time
    choices = displayed(cfg)
    evidence = {}
    if channel and choices and not managed(cfg):
        for role in (*ROLES, "mining", "digest"):
            actual = channel if choices.get(role,"auto")=="auto" else channel._replace(model=choices[role])
            try:
                event = json.loads((Path(home)/("model-use-"+role+".json")).read_text(encoding="utf8"))
                if (isinstance(event,dict) and event.get("binding")==personal._version([cfg["target_open_id"],actual])
                        and isinstance(event.get("ok"),bool)):
                    evidence[role] = time.strftime("%m-%d %H:%M",time.localtime(event["at"])) + (
                        " 模型已返回" if event["ok"] else " 调用未成功")
            except (KeyError,OSError,ValueError,TypeError,OverflowError):
                continue
    return evidence
