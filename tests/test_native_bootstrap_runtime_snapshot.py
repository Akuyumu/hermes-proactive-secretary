"""Runtime snapshot against the public MCP readiness API (Hermes v1.0.0).

No Hermes runtime, network, model, credential or home state is touched: the
host modules the bootstrap reads are replaced with in-memory fakes and restored
after each test.
"""
from __future__ import annotations

import contextlib
import hashlib
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from proactive_pilot.native_bootstrap import bootstrap_native, runtime_snapshot  # noqa: E402

_MISSING = object()
_CTX = types.SimpleNamespace(plugin_id="secretary", _mcp_allowlist=lambda _: ["srv"])


def _mod(name, **attrs):
    module = types.ModuleType(name)
    module.__path__ = []
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


@contextlib.contextmanager
def fake_host(*, status, ready, awaiting=(), reconnecting=False,
              discovered=("srv_tool",), include_ready=True, registry_scope=_MISSING,
              not_connected=()):
    saved = {}

    def install(name, module):
        saved[name] = sys.modules.get(name, _MISSING)
        sys.modules[name] = module

    def get_mcp_status(configured=None, **kwargs):
        return [{"name": "srv", "status": status}] if status else []

    def discover_mcp_tools(allowed_mcp_names=None):
        return list(discovered)

    discovery = _mod(
        "tools.mcp_tool_discovery",
        get_mcp_status=get_mcp_status,
        mcp_servers_awaiting_connect=lambda: list(awaiting),
        mcp_server_reconnecting=lambda name: bool(reconnecting),
        discover_mcp_tools=discover_mcp_tools,
        _connect_cooldown_active=lambda name: False,
        _owner_secret_scope=contextlib.nullcontext,
        _config=types.SimpleNamespace(_load_mcp_config=lambda: {"srv": {"enabled": True}}),
        mcp_server_enabled=lambda cfg: cfg.get("enabled", True),
        _resolve_server_lazy=lambda name, cfg: cfg.get("lazy", False),
        mcp_servers_not_connected=lambda: list(not_connected),
    )
    if include_ready:
        discovery.mcp_servers_ready = ready if callable(ready) else (lambda: list(ready))
    if registry_scope is not _MISSING:
        discovery._models = types.SimpleNamespace(
            _mcp_registry_scope=registry_scope
            if callable(registry_scope) else (lambda: registry_scope))

    install("tools", _mod("tools"))
    install("tools.mcp_tool_discovery", discovery)
    install("hermes_constants", _mod(
        "hermes_constants", process_hermes_home_is_pinned=lambda: False))
    install("hermes_cli", _mod("hermes_cli"))
    install("hermes_cli.config", _mod(
        "hermes_cli.config", load_config=lambda: {"mcp_servers": {}, "mcp": {}}))
    try:
        yield discovery
    finally:
        for name, old in saved.items():
            if old is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


class RuntimeSnapshotPublicReadinessTests(unittest.TestCase):
    def test_ready_server_is_dispatchable_and_bootstrap_is_ready(self):
        with fake_host(status="connected", ready=["srv"]):
            snapshot = runtime_snapshot("srv")
            report = bootstrap_native(_CTX, "srv")
        self.assertTrue(snapshot["ledger_available"])
        self.assertTrue(snapshot["dispatchable"])
        self.assertFalse(snapshot["connecting"])
        self.assertEqual(snapshot["scope_hash"], hashlib.sha256(
            str(["srv"]).encode()).hexdigest())
        self.assertTrue(report["ok"])
        self.assertEqual(report["reason"], "ready")

    def test_failed_server_preserves_native_connect_failure(self):
        with fake_host(status="failed", ready=[], discovered=()):
            snapshot = runtime_snapshot("srv")
            report = bootstrap_native(_CTX, "srv")
        self.assertTrue(snapshot["connect_error_present"])
        self.assertFalse(snapshot["dispatchable"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "native_connect_failed_not_connected")

    def test_missing_readiness_api_fails_closed(self):
        with fake_host(status="configured", ready=[], include_ready=False):
            snapshot = runtime_snapshot("srv")
            report = bootstrap_native(_CTX, "srv")
        self.assertFalse(snapshot["ledger_available"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "dispatch_ledger_unavailable")

    def test_scope_hash_is_stable_when_ready_list_grows(self):
        ready = []

        def scope():
            return ["registry", "scope"]

        with fake_host(status="connected", ready=lambda: list(ready),
                       registry_scope=scope):
            before = runtime_snapshot("firecrawl")
            ready.append("firecrawl")
            after = runtime_snapshot("firecrawl")
        self.assertEqual(before["scope_hash"], after["scope_hash"])

    def test_scope_hash_changes_when_registry_scope_changes(self):
        scopes = iter([["scope", "one"], ["scope", "two"]])
        with fake_host(status="connected", ready=["srv"],
                       registry_scope=lambda: next(scopes)):
            before = runtime_snapshot("srv")
            after = runtime_snapshot("srv")
        self.assertNotEqual(before["scope_hash"], after["scope_hash"])


if __name__ == "__main__":
    unittest.main()
