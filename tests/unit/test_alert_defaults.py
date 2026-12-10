"""
test_alert_defaults.py
Unit tests for the alert defaults bound at import (partial(send, kind)): each sends critical, so a function called
without its alert still reaches the critical channel
"""

#Standard Library
from functools import partial
import importlib
import inspect

#Local Imports
import notifications
from app.startup import report_crash
from notifications.sender import Notifier
from tests.unit.src_modules import module_names

CRITICAL = "100000000000000001"
HEALTH = "100000000000000002"
ROUTES = {"paper": {"critical": CRITICAL, "health": HEALTH}}

def send_defaults() -> dict:
    """Return {"module.function.parameter": default} for every parameter defaulting to a partial of send"""
    found = {}
    for name in module_names():
        module = importlib.import_module(name)
        functions = [(f"{name}.{key}", value) for key, value in vars(module).items()
                     if inspect.isfunction(value) and value.__module__ == name]
        for key, cls in vars(module).items():
            if inspect.isclass(cls) and cls.__module__ == name:
                functions += [(f"{name}.{key}.{method}", value) for method, value in vars(cls).items()
                              if inspect.isfunction(value)]
        for where, function in functions:
            for parameter in inspect.signature(function).parameters.values():
                default = parameter.default
                if isinstance(default, partial) and default.func is notifications.send:
                    found[f"{where}.{parameter.name}"] = default
    return found

def test_every_send_default_sends_critical():
    """Bind every alert default to the critical kind, so a caller that leaves it out still alerts critical"""
    defaults = send_defaults()

    kinds = {where: default.args for where, default in defaults.items()}

    assert "app.startup.report_crash.notify" in kinds
    assert {where: args for where, args in kinds.items() if args != ("critical",)} == {}

def test_crash_report_with_its_default_alert_reaches_the_critical_channel(monkeypatch):
    """Post a crash reported without a notify (as main and fill_stream do) to the critical channel"""
    calls = []

    def post(url, json=None, headers=None, timeout=None):
        calls.append(url.split("/channels/")[1].split("/")[0])
        return type("Response", (), {"status_code": 200, "ok": True})()

    monkeypatch.setattr(notifications, "_notifier", Notifier(environment="paper", token="bot-token", routes=ROUTES,
                                                             http_post=post, sleep=lambda s: None))

    report_crash("bot", RuntimeError("bad key"), entered=lambda: False)

    assert calls == [CRITICAL]
