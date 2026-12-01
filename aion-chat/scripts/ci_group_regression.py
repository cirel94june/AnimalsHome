"""Group regression runner: external music SDK is deliberately unavailable in CI.

Never import this module from the application. Any attempted SDK operation
fails explicitly; this is not a replacement implementation of the SDK.
"""
import importlib.util
import sys
import types
from functools import wraps


def unavailable(*args, **kwargs):
    raise AssertionError("Group regression attempted to call the external music SDK")


def blocked_decorator(func):
    # Declaring a decorated API is harmless; invoking it is not.
    @wraps(func)
    def blocked(*args, **kwargs):
        return unavailable(*args, **kwargs)
    return blocked


def install_music_stub():
    if importlib.util.find_spec("pyncm") is not None:
        return
    root = types.ModuleType("pyncm")
    root.__path__ = []
    root.Session = type("Session", (), {"request": unavailable})
    root.GetCurrentSession = unavailable
    apis = types.ModuleType("pyncm.apis")
    apis.__path__ = []
    apis.WeapiCryptoRequest = blocked_decorator
    root.apis = apis
    sys.modules[root.__name__] = root
    sys.modules[apis.__name__] = apis
    for name in ("login", "cloudsearch", "track", "playlist", "user"):
        module = types.ModuleType("pyncm.apis." + name)
        module.__getattr__ = lambda attr: unavailable if not attr.startswith("__") else (_ for _ in ()).throw(AttributeError(attr))
        setattr(apis, name, module)
        sys.modules[module.__name__] = module


if __name__ == "__main__":
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    install_music_stub()
    import pytest
    raise SystemExit(pytest.main(["-q", "test_test_discovery_safety.py", "test_group_post.py"]))
