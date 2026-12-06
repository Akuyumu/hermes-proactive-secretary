"""Offline coverage for destination kinds, validation and delivery read-back."""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from proactive_pilot import userconfig  # noqa: E402


def _load_plugin_package():
    name = "hermes_proactive_secretary_destination_kinds_test"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    module.__path__ = [str(ROOT)]
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_PKG = _load_plugin_package()
sc = importlib.import_module(f"{_PKG.__name__}.secretary.secretary_cli")
cron_mod = importlib.import_module(f"{_PKG.__name__}.cron")
paths = importlib.import_module(f"{_PKG.__name__}.paths")
secretary_models = importlib.import_module(
    f"{_PKG.__name__}.secretary.secretary_models")


@pytest.mark.parametrize("destination,kind", [
    ("", "local"),
    ("local", "local"),
    ("telegram:638184361", "chat"),
    ("bot-chat", "bot-chat"),
    ("bot-chat:research", "bot-chat"),
    ("bot-chat,telegram:1", "composed"),
])
def test_destination_kind_classifies_supported_forms(destination, kind):
    assert userconfig.destination_kind(destination) == kind


def test_destination_rejects_empty_bot_chat_profile_and_whitespace():
    for destination in ("bot-chat:", "bot-chat:,telegram:1", "bot-chat: research"):
        with pytest.raises(userconfig.ConfigError):
            userconfig.validate_config(
                {"notification": {"destination": destination}})
    with pytest.raises(userconfig.ConfigError):
        userconfig.validate_config(
            {"notification": {"destination": "bot chat"}})


def test_destination_kind_appears_in_the_validation_error():
    with pytest.raises(userconfig.ConfigError) as bot_error:
        userconfig.validate_config(
            {"notification": {"destination": "bot-chat:"}})
    assert "bot-chat" in str(bot_error.value)
    with pytest.raises(userconfig.ConfigError) as chat_error:
        userconfig.validate_config(
            {"notification": {"destination": "telegram:1;rm -rf /"}})
    assert "chat" in str(chat_error.value)


def _loaded(destination: str) -> SimpleNamespace:
    config = userconfig.default_config()
    config["notification"]["destination"] = destination
    return SimpleNamespace(present=True, source="native", config=config)


def _job_states(deliver: str) -> dict:
    row = {"id": "job-1", "name": cron_mod.MONITORING_JOB_NAME,
           "state": "active", "deliver": deliver}
    return {
        "available": True,
        "state": "owned",
        "error": "",
        "portal_schedule": "",
        "jobs": [row],
        "owned": [row],
        "foreign": [],
        "missing": [],
        "optional": [],
        "legacy": [],
    }


def _caps() -> dict:
    return {
        "himalaya_mail": False,
        "productivity_secretary": False,
        "secretary_src": "",
        "secretary_src_candidates": [],
        "secretary_src_env": "SECRETARY_SRC",
        "calendar_tasks": False,
        "public_sources": True,
        "monitoring": "full",
        "routed_retrieval": {"firecrawl": {}, "native_render_fallback": {}},
        "truth": {},
    }


def test_doctor_reports_effective_delivery_and_drift(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv(paths.DATA_ENV, str(tmp_path / "data"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sc, "get_native_context", lambda: None)
    monkeypatch.setattr(sc, "detect_capabilities", _caps)
    monkeypatch.setattr(sc, "_is_paused", lambda: False)
    monkeypatch.setattr(
        sc.secretary_status, "layout_diagnostic", lambda _root: "")

    from proactive_pilot import native_runtime
    monkeypatch.setattr(native_runtime, "bound_model_lane_status", lambda _ctx: {})
    monkeypatch.setattr(
        secretary_models, "effective_route_status",
        lambda *_args, **_kwargs: {
            "route_configured": False, "strict_active": False, "blockers": [],
            "configured_model_calls_allowed": False,
        })

    for configured, job_deliver, marker in (
            ("telegram:1", "bot-chat", "drifted"),
            ("bot-chat", "bot-chat", "in sync")):
        monkeypatch.setattr(
            sc, "_authoritative_config",
            lambda value=configured: _loaded(value))
        monkeypatch.setattr(
            sc, "_job_states", lambda value=job_deliver: _job_states(value))
        capsys.readouterr()
        assert sc.doctor_command(argparse.Namespace(json=True, data_dir=None)) == 0
        payload = json.loads(capsys.readouterr().out)
        check = next(c for c in payload["checks"]
                     if c["check"] == "user_config_valid")
        assert marker in check["detail"]
        assert payload["delivery"]["jobs_target"] == job_deliver
        assert payload["delivery"]["in_sync"] is (marker == "in sync")
        assert payload["delivery"]["drift"] is (marker == "drifted")


def test_bot_chat_destination_reaches_the_job_spec():
    specs = cron_mod.build_job_specs(deliver="bot-chat")
    assert specs
    assert all(spec.deliver == "bot-chat" for spec in specs)
