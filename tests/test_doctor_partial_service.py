"""Offline CLI coverage for the shared service and lane report."""

import argparse
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_model_capability_health import OldHostCtx, ROUTES, models, sc
from proactive_pilot import gws_calendar, native_runtime, userconfig


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setenv(sc.paths.DATA_ENV, str(tmp_path / "data"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    cron = sc.cron_mod
    jobs = [
        {"id": "collection", "name": cron.MONITORING_JOB_NAME, "state": "active"},
        {"id": "portal", "name": cron.PORTAL_JOB_NAME, "state": "active",
         "schedule": "0 9 * * *"},
        {"id": "reminders", "name": cron.REMINDER_JOB_NAME, "state": "active"},
    ]
    backend = cron.InMemoryCronBackend(jobs)
    cron.save_job_ownership(sc.paths.job_ownership_path(), {
        "jobs": {job["name"]: job for job in jobs}
    })
    config = userconfig.default_config()
    config["preparation"]["enabled"] = True
    ctx = OldHostCtx({**ROUTES, "user_config": config})
    route = {"route_configured": True, "strict_active": False, "blockers": []}
    caps = {
        "himalaya_mail": True, "productivity_secretary": False, "monitoring": "full",
        "truth": {
            "mail": {"configured": True, "last_success_at": "2026-12-06T09:00:00+00:00",
                     "status": "verified-fresh"},
            "public": {"configured": True, "last_success_at": "2026-12-05T09:00:00+00:00",
                       "status": "configured-stale"},
        },
    }
    monkeypatch.setattr(sc, "_backend", lambda: backend)
    monkeypatch.setattr(sc, "detect_capabilities", lambda: caps)
    monkeypatch.setattr(sc, "get_native_context", lambda: ctx)
    monkeypatch.setattr(models, "_read_public_auxiliary", lambda: None)
    monkeypatch.setattr(native_runtime, "bound_model_lane_status", lambda _: route)
    monkeypatch.setattr(gws_calendar, "readiness_report", lambda _: {"ready": False})
    return SimpleNamespace(ctx=ctx, config=config, route=route, backend=backend)


def run_json(command, capsys):
    code = command(argparse.Namespace(json=True))
    return code, json.loads(capsys.readouterr().out)


def test_partial_service_when_judgment_blocked_but_portal_healthy(service, capsys):
    code, doctor = run_json(sc.doctor_command, capsys)
    assert code == 1
    assert doctor["service_state"] == "partial"
    assert [row["id"] for row in doctor["lanes"]] == [
        "collection_lane", "portal_lane", "reminders_lane", "preparation_lane",
    ]
    collection, portal, reminders, _ = doctor["lanes"]
    assert collection["ok"] and portal["ok"] and reminders["ok"]
    assert "full mode" in collection["detail"]
    assert "freshest recorded source mail is verified-fresh" in collection["detail"]
    assert "oldest recorded source public is configured-stale" in collection["detail"]
    assert "0 9 * * *" in portal["detail"]
    assert "independent of model capability" in portal["detail"]
    assert doctor["failed"] == ["model_capability"]
    model = next(row for row in doctor["checks"] if row["check"] == "model_capability")
    assert model["critical"] and not model["ok"]
    assert model["detail"].startswith("background judgment blocked:")
    assert model["detail"].endswith(
        "portal and requested reminders are unaffected; background judgment will resume "
        "once a supported judgment route is chosen"
    )
    assert sc.doctor_command(argparse.Namespace(json=False)) == 1
    lines = capsys.readouterr().out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("[ok] collection_lane:"))
    assert [line.split(":", 1)[0] for line in lines[start:start + 6]] == [
        "[ok] collection_lane", "[ok] portal_lane", "[ok] reminders_lane",
        "[ok] preparation_lane", "[FAIL] model_capability", "[off] model_strict_capability",
    ]


def test_full_service_when_every_lane_and_judgment_healthy(service, capsys):
    service.route["strict_active"] = True
    code, doctor = run_json(sc.doctor_command, capsys)
    assert code == 0
    assert doctor["service_state"] == "full"
    assert all(row["ok"] and row["state"] == "ok" for row in doctor["lanes"])


def test_blocked_service_when_config_invalid(service, capsys):
    service.route["strict_active"] = True
    service.ctx.settings["user_config"] = {"version": -1}
    code, doctor = run_json(sc.doctor_command, capsys)
    assert code == 1
    assert doctor["service_state"] == "blocked"
    assert doctor["failed"] == ["user_config_valid"]
    _, status = run_json(sc.status_command, capsys)
    assert status["service_state"] == "blocked"


def test_lane_report_makes_no_model_call(service, monkeypatch, capsys):
    llm = Mock(side_effect=AssertionError("no model call"))
    llm.complete_structured.side_effect = AssertionError("no model call")
    binder = Mock(side_effect=AssertionError("no model binding"))
    monkeypatch.setattr(service.ctx, "llm", llm)
    monkeypatch.setattr(native_runtime, "bind_model_lane", binder)
    _, doctor = run_json(sc.doctor_command, capsys)
    _, status = run_json(sc.status_command, capsys)
    assert doctor["service_state"] == status["service_state"] == "partial"
    assert llm.mock_calls == []
    binder.assert_not_called()


def test_status_and_doctor_share_one_service_state(service, monkeypatch, capsys):
    native_rows = service.backend.list_jobs()
    native_rows[1]["schedule"] = {"kind": "cron", "value": "0 9 * * *"}
    monkeypatch.setattr(service.backend, "list_jobs_for_status", lambda: native_rows,
                        raising=False)
    report = Mock(wraps=sc.secretary_status.lane_report)
    monkeypatch.setattr(sc.secretary_status, "lane_report", report)
    _, doctor = run_json(sc.doctor_command, capsys)
    _, status = run_json(sc.status_command, capsys)
    assert report.call_count == 2
    assert doctor["service_state"] == status["service_state"] == "partial"
    assert doctor["lanes"] == status["lanes"]


def test_disabled_preparation_is_off(service, capsys):
    service.route["strict_active"] = True
    service.config["preparation"]["enabled"] = False
    code, doctor = run_json(sc.doctor_command, capsys)
    assert code == 0
    assert doctor["service_state"] == "partial"
    assert doctor["lanes"][-1] == {
        "id": "preparation_lane", "ok": False, "state": "off",
        "detail": "off (not enabled)",
    }


def test_missing_collection_blocks_service_without_changing_exit_code(service, capsys):
    service.route["strict_active"] = True
    service.backend.jobs.pop(0)
    code, doctor = run_json(sc.doctor_command, capsys)
    assert code == 0
    assert doctor["service_state"] == "blocked"
    assert doctor["lanes"][0]["state"] == "fail"


def test_paused_portal_and_reminders_are_off(service, capsys):
    service.route["strict_active"] = True
    for job in service.backend.jobs[1:]:
        job["state"] = "paused"
    code, doctor = run_json(sc.doctor_command, capsys)
    assert code == 0
    assert doctor["service_state"] == "partial"
    _, portal, reminders, _ = doctor["lanes"]
    assert portal["state"] == reminders["state"] == "off"
    assert not portal["ok"] and not reminders["ok"]
    assert "0 9 * * *" in portal["detail"]
