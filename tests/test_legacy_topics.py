"""Offline tests for importing existing topic settings into owner pins."""
from __future__ import annotations

import argparse
import importlib.util
import json
import socket
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from proactive_pilot import data_migration, leases, legacy_topics, userconfig
from proactive_pilot.clock import SeededClock
from proactive_pilot.state import StateStore

TOPIC = "coastal wind forecasts"
OTHER_TOPIC = "local rail service"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("legacy topic migration must stay offline")

    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr(socket, "create_connection", reject)
    monkeypatch.setattr(socket.socket, "connect", reject)


@pytest.fixture
def store(tmp_path):
    return StateStore(tmp_path / "var", SeededClock("2026-12-01T00:00:00+00:00"))


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    name = "hermes_secretary_legacy_topics_test"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, package)
    spec.loader.exec_module(package)
    paths = importlib.import_module(f"{name}.paths")
    monkeypatch.setattr(paths, "data_root", lambda: tmp_path)
    monkeypatch.setattr(data_migration, "migrate_for_load", lambda: None)
    models = importlib.import_module(f"{name}.secretary.secretary_models")
    monkeypatch.setattr(models, "register_configured_models", lambda ctx: {})
    return package, paths


def _journal(store):
    return store.root / legacy_topics.JOURNAL_NAME


def _rows(store):
    return [json.loads(line) for line in _journal(store).read_text().splitlines()]


def test_flat_list_is_migrated_once_as_pins(store):
    config = {"public_interests": [TOPIC, OTHER_TOPIC]}
    result = legacy_topics.migrate_topics(store, config=config)
    assert result["migrated"] == [
        {"topic": goal, "provenance": "public_interests"} for goal in config["public_interests"]
    ]
    assert result["skipped"] == []
    state = leases.lease_state(store)
    assert state["pinned"] == 2
    for pin in state["leases"].values():
        assert pin["source"] == {"kind": "owner_statement", "url": ""}
        assert pin["authority"] == {"class": "owner", "reference": result["migration_id"]}
        assert pin["judgement"] == "migrated from legacy topics"
    assert {path.name for path in store.root.iterdir()} == {
        leases.LEASE_FILE, "source-leases.lock", legacy_topics.JOURNAL_NAME,
    }


def test_dict_and_blob_shapes_are_read_and_deduplicated(store):
    config_path = store.root.parent / "user_config.json"
    old_blob = {"schema": 1, "version": 0, "public_interests": [TOPIC.upper(), "urban forests"]}
    config_path.write_text(json.dumps(old_blob))
    config = userconfig.read_legacy_topic_settings(
        config_path, native={"public_interests": json.dumps({"topics": [TOPIC, OTHER_TOPIC]}),
                             "user_config": json.dumps({"topics": ["tidal currents", OTHER_TOPIC]})},
    )
    assert legacy_topics.effective_topics(config) == [
        {"topic": TOPIC, "provenance": "public_interests"},
        {"topic": OTHER_TOPIC, "provenance": "public_interests"},
        {"topic": "tidal currents", "provenance": "user_config"},
        {"topic": "urban forests", "provenance": "user_config.json"},
    ]
    result = legacy_topics.migrate_topics(store, config=config)
    assert result["migrated"] == legacy_topics.effective_topics(config)
    assert result["skipped"] == [
        {"topic": OTHER_TOPIC, "provenance": "user_config", "reason": "duplicate"},
        {"topic": TOPIC.upper(), "provenance": "user_config.json", "reason": "duplicate"},
    ]
    assert json.loads(config_path.read_text()) == old_blob


@pytest.mark.parametrize("config", [
    {}, {"topics": []}, {"public_interests": None},
    {"public_interests": [], "user_config.json": {"public_interests": [TOPIC]}},
])
def test_empty_or_missing_migrates_nothing_and_creates_nothing(tmp_path, config):
    store = SimpleNamespace(root=tmp_path / "var", clock=SeededClock("2026-12-01T00:00:00+00:00"))
    assert legacy_topics.effective_topics(config) == []
    result = legacy_topics.migrate_topics(store, config=config)
    assert result["outcome"] == "empty"
    assert result["migrated"] == result["skipped"] == []
    assert legacy_topics.migrated_count(store.root) == 0
    assert list(tmp_path.iterdir()) == []


def test_second_run_is_idempotent(store):
    config = {"topics": [TOPIC]}
    legacy_topics.migrate_topics(store, config=config)
    leases.demote_pin(store, goal=TOPIC, reference="owner:dismiss")
    before = (store.root / leases.LEASE_FILE).read_bytes()
    result = legacy_topics.migrate_topics(store, config={"topics": [TOPIC, OTHER_TOPIC]})
    assert result["outcome"] == "already_migrated"
    assert result["migrated"] == []
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    assert [row["outcome"] for row in _rows(store)] == ["pending", "completed", "already_migrated"]
    assert legacy_topics.migrated_count(store.root) == 1


def test_journal_row_precedes_the_lease_write(store, monkeypatch):
    record = leases.record_owner_interest

    def check_journal(*args, **kwargs):
        assert not (store.root / leases.LEASE_FILE).exists()
        assert _rows(store)[0]["outcome"] == "pending"
        assert _rows(store)[0]["migration_id"] == kwargs["reference"]
        assert stat.S_IMODE(_journal(store).stat().st_mode) == 0o600
        return record(*args, **kwargs)

    monkeypatch.setattr(leases, "record_owner_interest", check_journal)
    legacy_topics.migrate_topics(store, config={"topics": [TOPIC]})
    assert [row["outcome"] for row in _rows(store)] == ["pending", "completed"]


def test_failed_journal_sync_prevents_a_pin(store, monkeypatch):
    def fail(_fd):
        raise OSError("synthetic journal write failure")

    monkeypatch.setattr(legacy_topics.os, "fsync", fail)
    with pytest.raises(OSError, match="synthetic journal write failure"):
        legacy_topics.migrate_topics(store, config={"topics": [TOPIC]})
    assert leases.lease_state(store)["pinned"] == 0


def test_partial_import_retries_without_reviving_a_demoted_pin(store, monkeypatch):
    refreshed_topic = "urban forests"
    config = {"topics": [TOPIC, refreshed_topic, OTHER_TOPIC]}
    record = leases.record_owner_interest

    def fail_second(*args, **kwargs):
        if kwargs["goal"] == OTHER_TOPIC:
            raise OSError("synthetic lease write failure")
        return record(*args, **kwargs)

    monkeypatch.setattr(leases, "record_owner_interest", fail_second)
    with pytest.raises(OSError, match="synthetic lease write failure"):
        legacy_topics.migrate_topics(store, config=config)
    leases.demote_pin(store, goal=TOPIC, reference="owner:dismiss")
    record(store, goal=refreshed_topic, reference="owner:keep", require_existing=True)
    with _journal(store).open("a") as handle:
        handle.write('{"migration_id": "legacy-topics-v1", "outcome":')

    monkeypatch.setattr(leases, "record_owner_interest", record)
    result = legacy_topics.migrate_topics(store, config=config)
    assert [entry["topic"] for entry in result["migrated"]] == [OTHER_TOPIC]
    assert leases.lease_state(store)["pinned"] == 2
    assert legacy_topics.migrated_count(store.root) == 3
    assert [row["outcome"] for row in _rows(store)] == ["pending", "pending", "completed"]


def test_invalid_or_duplicate_topic_is_reported_as_skipped(store):
    url = "https://private.example/identifier"
    config = {"topics": [TOPIC, " coastal  WIND forecasts ", url, 42, f"{OTHER_TOPIC} {url}"]}
    result = legacy_topics.migrate_topics(store, config=config)
    assert [row["topic"] for row in result["migrated"]] == [TOPIC]
    assert [(row["topic"], row["reason"]) for row in result["skipped"]] == [
        (" coastal  WIND forecasts ", "duplicate"), (url, "too_few_public_words"),
        (42, "invalid_text"), (f"{OTHER_TOPIC} {url}", "not_public_text"),
    ]
    assert url not in _journal(store).read_text()


def test_cap_counts_existing_pins_and_reports_overflow(store, monkeypatch):
    monkeypatch.setattr(legacy_topics, "MIGRATION_PIN_CAP", 2)
    pin = leases.record_owner_interest(store, goal=TOPIC, reference="owner:keep")[0]
    result = legacy_topics.migrate_topics(
        store, config={"topics": [TOPIC, OTHER_TOPIC, "public transit"]})
    assert [entry["topic"] for entry in result["migrated"]] == [OTHER_TOPIC]
    assert [entry["reason"] for entry in result["skipped"]] == [
        "already_recorded", "pin_cap_reached",
    ]
    assert leases.lease_state(store)["leases"][pin["id"]] == pin


def test_startup_failure_logs_and_continues(plugin, monkeypatch, capsys):
    package, _ = plugin
    registered = []
    ctx = SimpleNamespace(get_config={"public_interests": [TOPIC]}.get,
                          register_cli_command=lambda **spec: registered.append(spec["name"]))

    def fail(*args, **kwargs):
        raise OSError("synthetic startup migration failure")

    monkeypatch.setattr(legacy_topics, "migrate_topics", fail)
    package.register(ctx)
    assert registered == ["secretary"]
    assert "legacy topics migration failed (OSError)" in capsys.readouterr().err


def test_startup_imports_file_topics_and_status_only_reads(plugin, monkeypatch, capsys):
    package, paths = plugin
    paths.user_config_path().write_text(json.dumps({"version": 0, "public_interests": [TOPIC]}))
    ctx = SimpleNamespace(register_cli_command=lambda **spec: None)
    package.register(ctx)
    journal = paths.state_dir() / legacy_topics.JOURNAL_NAME
    before = journal.read_bytes()

    cli = importlib.import_module(f"{package.__name__}.secretary.secretary_cli")
    monkeypatch.setattr(cli, "detect_capabilities", lambda: {})
    monkeypatch.setattr(cli, "_backend", lambda: None)
    monkeypatch.setattr(cli.secretary_status, "collect", lambda *args, **kwargs: {"health_incident": {}})
    assert cli.status_command(argparse.Namespace(json=False)) == 0
    assert "  legacy topics: 1 migrated" in capsys.readouterr().out.splitlines()
    assert journal.read_bytes() == before
