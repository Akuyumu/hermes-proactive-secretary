"""Offline coverage of the retired topic field and read-only discovery status."""
from __future__ import annotations

import importlib
import json
import subprocess
from datetime import timedelta
from types import SimpleNamespace

import pytest
import yaml

from test_legacy_topics import ROOT, TOPIC, offline, plugin, store
from proactive_pilot import discovery_search, leases, publicfeeds, source_truth, userconfig

FIELD = "public_interests"
SOURCE = {"kind": "github_releases", "url": "https://api.github.com/repos/example/wind/releases"}


def test_schema_no_longer_declares_the_field():
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    assert FIELD not in manifest["config_schema"]
    assert FIELD not in userconfig.NATIVE_FLAT_FIELDS
    assert FIELD not in json.loads((ROOT / "policy/user-config.example.json").read_text())
    assert manifest["config_schema"]["discovery_inferred_goals"]["default"] is False


def test_no_module_outside_the_migration_reads_the_old_key():
    command = ["rg", "--files-with-matches", "--fixed-strings", "--hidden",
               "--glob", "!.git", "--glob", "!tests/**", FIELD, "."]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True)
    assert sorted(path.removeprefix("./") for path in result.stdout.splitlines()) == [
        "src/proactive_pilot/legacy_topics.py",
    ]


def test_fresh_install_creates_no_such_key(plugin):
    package, paths = plugin
    cli = importlib.import_module(f"{package.__name__}.secretary.secretary_cli")
    assert cli._ensure_user_config()["action"] == "written"
    config = json.loads(paths.user_config_path().read_text())
    native = {}
    userconfig.project_native_settings(native, config)
    assert FIELD not in config
    assert FIELD not in native
    assert FIELD not in config["advanced"]["onboarding_provenance"]["baseline"]
    assert not (paths.state_dir() / "legacy-topics-migration.jsonl").exists()


def test_onboarding_ignores_retired_scope_in_saved_interview(plugin):
    package, _ = plugin
    onboarding = importlib.import_module(f"{package.__name__}.secretary.secretary_onboarding")
    scope = {"task_lists": ["Inbox"], FIELD: [TOPIC]}
    decided = ["scope:task_lists", f"scope:{FIELD}"]
    raw = {"source_scope": scope, "decided": decided,
           "applied": {"source_scope": scope, "decided": decided}}
    state = SimpleNamespace(get=lambda key: raw)
    service = onboarding.OnboardingService(state=state)

    inspected = service.inspect()["state"]
    assert FIELD not in json.dumps(inspected)
    assert inspected["source_scope"]["task_lists"] == ["Inbox"]
    assert inspected["applied"]["decided"] == ["scope:task_lists"]
    with pytest.raises(onboarding.OnboardingError, match="unknown source_scope keys"):
        service.update(source_scope={FIELD: [TOPIC]})


def _grant(store):
    return leases.upsert_lease(
        store, action="grant", goal=TOPIC, source=SOURCE,
        evidence={"ref": "observation-1", "at": store.clock.now()},
        authority={"class": "publisher", "reference": "forecast-office"},
        horizon_days=1,
    )


def test_settings_projection_shows_pins_and_health_not_topics(store, plugin):
    package, paths = plugin
    setup = importlib.import_module(f"{package.__name__}.secretary.secretary_setup_actions")
    paths.user_config_path().write_text(json.dumps({
        "adaptive": {"mode": "shadow"},
        FIELD: ["do not project this stored value"],
    }))
    leases.record_owner_interest(store, goal="public transit updates", reference="owner:keep")
    source = _grant(store)
    at = store.clock.now()
    for index in range(7):
        discovery_search._append_journal(store.root / discovery_search.JOURNAL_NAME, {
            "receipt": str(index), "outcome": "pending",
            "at": (at + timedelta(minutes=index)).isoformat(),
            "query": f"wind forecasts update {index} private@example.test",
        })
    discovery_search.record_public_read(
        store, route="web_search", urls=[SOURCE["url"]], provenance=discovery_search.SEARCH_RESULT)

    actions = setup.SetupActions(
        {}, config_path=paths.user_config_path(), preferences_path=paths.preferences_path(),
        backup_root=paths.data_root(), clock=lambda: at + timedelta(days=2),
    )
    before = {file: file.read_bytes() for file in store.root.iterdir()}
    payload = actions.settings()
    assert FIELD not in json.dumps(payload)
    assert "do not project" not in json.dumps(payload)
    discovery = payload["discovery"]
    assert discovery["mode"] == "shadow"
    assert discovery["leases"] == {"pinned": 1, "active": 1, "lapsed": 1}
    assert discovery["lapsed_sources"] == [
        {"id": source["id"], "goal": TOPIC, "status": "lapsed", "reason": "lease expired"},
    ]
    assert discovery["recent_searches"] == [
        {"receipt": str(index), "at": (at + timedelta(minutes=index)).isoformat(),
         "query": f"wind forecasts update {index}"}
        for index in range(6, 1, -1)
    ]
    with pytest.raises(setup.SetupActionError, match="Unknown setting"):
        actions.preview_settings(values={"discovery": discovery}, revision=payload["revision"])
    with pytest.raises(setup.SetupActionError, match="Unknown setting"):
        actions.preview_settings(values={FIELD: [TOPIC]}, revision=payload["revision"])
    assert {file: file.read_bytes() for file in store.root.iterdir()} == before


def test_seed_without_a_successful_read_is_not_healthy(store):
    now = store.clock.now()
    registry = {"sources": {}}
    publicfeeds.ensure_seed_sources(registry, {"feed_seed_sources": [SOURCE]}, now)
    seed, = registry["sources"].values()
    assert seed["seed"] is True
    config = {"sources": {"public_feeds": True}, "public_sources": [SOURCE]}
    untouched = source_truth.public_truth(config, {}, registry=registry, now=now)
    assert untouched["verified"] is False
    assert untouched["healthy_count"] == 0
    assert untouched["sources"][0]["status"] == source_truth.STATUS_UNVERIFIED
    assert "no successful read" in untouched["sources"][0]["reason"]

    seed["cache_at"] = now.isoformat()
    without_attempt = source_truth.public_truth(config, {}, registry=registry, now=now)
    assert without_attempt["healthy_count"] == 0
    assert without_attempt["sources"][0]["status"] == source_truth.STATUS_UNVERIFIED

    seed.update(cache_at=now.isoformat(), last_fetch_at=now.isoformat())
    read = source_truth.public_truth(config, {}, registry=registry, now=now)
    assert read["verified"] is True
    assert read["healthy_count"] == 1

    _grant(store)
    later = now + timedelta(days=2)
    seed.update(cache_at=later.isoformat(), last_fetch_at=later.isoformat())
    lapsed = source_truth.public_truth(
        config, {}, registry=registry, now=later, leases=leases.LeaseSelection(store, later),
    )
    assert lapsed["healthy_count"] == 0
    assert lapsed["status"] == "lapsed"
    assert lapsed["sources"][0]["status"] == "lapsed"
    assert lapsed["sources"][0]["reason"] == "lease expired"
