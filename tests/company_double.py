"""测试用 company 通道替身：只做权限判定与伪模型，绝不联网。

生产代码只认 `bridge/company.py`；单测通过
`with installed(FakeCompany(...))` 同时替换 `bridge.company` 模块与属性，
让 `from . import company` 拿到替身，从而验证**真实新契约**
（`permitted(home, purpose)` / `complete(home, purpose, messages, timeout=...)`），
而不是绕过它去打补丁。
"""
import sys
from contextlib import contextmanager

_MISSING = object()


class FakeCompany:
    def __init__(self, permitted=True, content='[]', error=None):
        self.allowed = permitted
        self.content = content
        self.error = error
        self.permitted_calls = []
        self.complete_calls = []

    def permitted(self, home, purpose):
        self.permitted_calls.append((str(home), purpose))
        if callable(self.allowed):
            return bool(self.allowed(purpose))
        return bool(self.allowed)

    def complete(self, home, purpose, messages, timeout=120):
        self.complete_calls.append({'home': str(home), 'purpose': purpose,
                                    'messages': messages, 'timeout': timeout})
        if self.error is not None:
            raise self.error
        return self.content


@contextmanager
def installed(fake):
    """把 fake 同时装进 sys.modules 与 bridge 包属性，退出时原样恢复。"""
    import bridge
    previous_module = sys.modules.get('bridge.company', _MISSING)
    previous_attr = getattr(bridge, 'company', _MISSING)
    sys.modules['bridge.company'] = fake
    bridge.company = fake
    try:
        yield fake
    finally:
        if previous_module is _MISSING:
            sys.modules.pop('bridge.company', None)
        else:
            sys.modules['bridge.company'] = previous_module
        if previous_attr is _MISSING:
            try:
                delattr(bridge, 'company')
            except AttributeError:
                pass
        else:
            bridge.company = previous_attr
