"""Offline tests for importing existing topic settings into owner pins."""
from __future__ import annotations

import argparse
import hashlib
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

from proactive_pilot import adaptive, data_migration, leases, legacy_topics
from proactive_pilot.clock import SeededClock
from proactive_pilot.discovery_search import SearchInputError, prepare_query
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


@pytest.fixture
def host_settings(tmp_path, monkeypatch):
    host = pytest.importorskip("hermes_cli.plugins_context", exc_type=ImportError)
    from hermes_cli import config as host_config
    from hermes_cli.plugins_manifest import PluginManifest

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(host_config, "get_config_path", lambda: path)
    ctx = host.PluginContext(PluginManifest(name="hermes-proactive-secretary"), None)
    return ctx, path, host_config


def _journal(store):
    return store.root / legacy_topics.JOURNAL_NAME


def _rows(store):
    return [json.loads(line) for line in _journal(store).read_text().splitlines()]


def _run_settings(store, *, native=None, path=None):
    path = path or store.root.parent / "user_config.json"
    legacy_topics.migrate_settings(native=native, path=path, state_dir=store.root, clock=store.clock)


def _pin_goals(store):
    return {row["goal"] for row in leases.lease_state(store)["leases"].values()
            if row["origin"] == "owner" and row["status"] == "active"}


def _enable_host_unset(monkeypatch, ctx, host_config):
    calls = []

    def unset_config(self, key):
        calls.append(key)
        path = host_config.get_config_path()
        raw = host_config.read_user_config_raw(path)
        segments = key.split(".")
        for _, _, settings in legacy_topics._host_sections(self, path, raw):
            target = settings
            for segment in segments[:-1]:
                target = target.get(segment) if isinstance(target, dict) else None
                if target is None:
                    break
            else:
                if isinstance(target, dict) and segments[-1] in target:
                    del target[segments[-1]]
                    host_config.atomic_config_replace(path, raw)
                    return
        raise AssertionError(f"host unset could not remove {key}")

    monkeypatch.setattr(type(ctx), "unset_config", unset_config, raising=False)
    return calls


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


def test_dict_and_blob_shapes_keep_the_effective_setting(store):
    config_path = store.root.parent / "user_config.json"
    old_blob = {"schema": 1, "version": 0, "public_interests": [TOPIC.upper(), "urban forests"]}
    config_path.write_text(json.dumps(old_blob))
    settings = {"public_interests": json.dumps({"topics": [TOPIC, OTHER_TOPIC]}),
                "user_config": json.dumps({"public_interests": ["tidal currents", OTHER_TOPIC]})}
    _run_settings(store, native=settings)
    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    completed = [row for row in _rows(store) if row["outcome"] == "completed"]
    assert [(entry["topic"], entry["provenance"], entry["disposition"])
            for row in completed for entry in row["entries"]] == [
        (TOPIC, "public_interests", "pinned"),
        (OTHER_TOPIC, "public_interests", "pinned"),
        ("tidal currents", "user_config", "shadowed"),
        (OTHER_TOPIC, "user_config", "shadowed"),
        (TOPIC.upper(), "user_config.json", "shadowed"),
        ("urban forests", "user_config.json", "shadowed"),
    ]
    assert json.loads(settings["user_config"])["public_interests"] == ["tidal currents", OTHER_TOPIC]
    assert json.loads(config_path.read_text()) == old_blob


@pytest.mark.parametrize("config", [
    {}, {"topics": []}, {"public_interests": None},
    {"public_interests": [], "user_config.json": {"public_interests": [TOPIC]}},
])
def test_empty_or_missing_migrates_nothing_and_creates_nothing(tmp_path, config):
    store = SimpleNamespace(root=tmp_path / "var", clock=SeededClock("2026-12-01T00:00:00+00:00"))
    result = legacy_topics.migrate_topics(store, config=config)
    assert result["outcome"] == "empty"
    assert result["migrated"] == result["skipped"] == []
    assert legacy_topics.migrated_count(store.root) == 0
    assert list(tmp_path.iterdir()) == []


def test_second_run_with_unchanged_input_journals_already_migrated(store):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [TOPIC]}))
    with pytest.MonkeyPatch.context() as patch:
        def stop_before_cleanup(*args, **kwargs):
            raise OSError("synthetic interruption after completion")

        patch.setattr(legacy_topics, "_remove_settings", stop_before_cleanup)
        with pytest.raises(OSError, match="synthetic interruption"):
            _run_settings(store)
    leases.demote_pin(store, goal=TOPIC, reference="owner:dismiss")
    before = (store.root / leases.LEASE_FILE).read_bytes()
    _run_settings(store)
    assert json.loads(path.read_text()) == {"public_interests": [TOPIC]}
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    rows = _rows(store)
    assert [row["outcome"] for row in rows] == [
        "pending", "completed", "already_migrated", "cleanup_deferred",
    ]
    assert len({row["input_fingerprint"] for row in rows}) == 1
    assert len({row["run_id"] for row in rows[:-1]}) == 1
    assert rows[1]["entries"] == rows[2]["entries"]
    assert legacy_topics.migrated_count(store.root) == 1


def test_old_unscoped_completion_does_not_authorize_cleanup(store):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [OTHER_TOPIC]}))
    leases.record_owner_interest(store, goal=TOPIC, reference=legacy_topics.MIGRATION_ID)
    _journal(store).write_text(json.dumps({"migration_id": legacy_topics.MIGRATION_ID,
                                          "outcome": "completed", "migrated": 1}) + "\n")

    _run_settings(store)

    assert json.loads(path.read_text()) == {"public_interests": [OTHER_TOPIC]}
    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    assert _rows(store)[-2]["entries"][0]["topic"] == OTHER_TOPIC
    assert legacy_topics.migrated_count(store.root) == 2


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
        (" coastal  WIND forecasts ", "duplicate"), (url, "not_public_text"),
        (42, "invalid_text"), (f"{OTHER_TOPIC} {url}", "not_public_text"),
    ]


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


def test_one_word_label_is_pinned_and_survives_cleanup(store, plugin, monkeypatch, host_settings):
    ctx, _, host_config = host_settings
    _enable_host_unset(monkeypatch, ctx, host_config)
    ctx.set_config("public_interests", ["astronomy"])
    ctx.set_config("timezone", "UTC")

    _run_settings(store, native=ctx)

    assert ctx.get_config("public_interests") is None
    assert ctx.get_config("timezone") == "UTC"
    assert _pin_goals(store) == {"astronomy"}
    now = store.clock.now()
    selection = leases.LeaseSelection(store, now)
    assert selection.goal_status("Astronomy") is True
    with pytest.raises(SearchInputError, match="too_few_public_words"):
        prepare_query("astronomy", purpose="approved_interest")
    assert adaptive._prepare_interest_plan(
        {}, store.clock, store=store, planner=None, now=now, leases=selection) is None
    assert not (store.root / adaptive.INTEREST_STATE).exists()

    package, paths = plugin
    monkeypatch.setattr(paths, "state_dir", lambda: store.root)
    monkeypatch.setattr("proactive_pilot.clock.Clock", lambda: store.clock)
    conversation = importlib.import_module(f"{package.__name__}.secretary.secretary_conversation")
    conversation._owner_interest_turn("cli", "Follow observational astronomy instead of astronomy",
                                      chat_type="", is_shared=False, parent_session_id="",
                                      session_id="owner", turn_id="expand")
    assert _pin_goals(store) == {"observational astronomy"}
    assert leases.LeaseSelection(store, now).pinned_interests == ["observational astronomy"]


def test_invalid_label_is_preserved_in_the_journal_before_deletion(store, monkeypatch, host_settings):
    ctx, _, host_config = host_settings
    _enable_host_unset(monkeypatch, ctx, host_config)
    invalid = ["https://example.test/word", "local owner@example.test", "call +65 8123 4567",
               "archive 123456", "first\nsecond", "x" * 121, "!", 42]
    labels = ["planet 9", *invalid]
    ctx.set_config("public_interests", labels)
    atomic_write = host_config.atomic_config_replace

    def check_journal(candidate, payload, **kwargs):
        pending, completed = _rows(store)
        assert json.loads(pending["input_value"]) == labels
        assert [entry["topic"] for entry in completed["entries"]] == labels
        assert [entry["disposition"] for entry in completed["entries"]] == [
            "pinned", *["invalid_label"] * len(invalid),
        ]
        return atomic_write(candidate, payload, **kwargs)

    monkeypatch.setattr(host_config, "atomic_config_replace", check_journal)
    _run_settings(store, native=ctx)

    assert ctx.get_config("public_interests") is None
    assert _pin_goals(store) == {"planet 9"}


@pytest.mark.parametrize("restart", [False, True])
def test_changed_value_between_completion_and_cleanup_is_migrated_not_deleted(
        store, monkeypatch, restart, host_settings):
    ctx, _, host_config = host_settings
    _enable_host_unset(monkeypatch, ctx, host_config)
    ctx.set_config("public_interests", [TOPIC])
    remove = legacy_topics._remove_settings

    def edit_before_cleanup(*args, **kwargs):
        assert _rows(store)[-1]["outcome"] == "completed"
        ctx.set_config("public_interests", [OTHER_TOPIC])
        ctx.set_config("timezone", "UTC")
        monkeypatch.setattr(legacy_topics, "_remove_settings", remove)
        if restart:
            raise OSError("synthetic interruption before cleanup")
        return remove(*args, **kwargs)

    monkeypatch.setattr(legacy_topics, "_remove_settings", edit_before_cleanup)
    if restart:
        with pytest.raises(OSError, match="synthetic interruption"):
            _run_settings(store, native=ctx)
        assert ctx.get_config("public_interests") == [OTHER_TOPIC]
    _run_settings(store, native=ctx)

    assert ctx.get_config("public_interests") is None
    assert ctx.get_config("timezone") == "UTC"
    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    completed = [row for row in _rows(store) if row["outcome"] == "completed"]
    assert [row["entries"][0]["topic"] for row in completed] == [TOPIC, OTHER_TOPIC]
    assert len({row["run_id"] for row in completed}) == 2
    assert [row["input_fingerprint"] for row in completed] == [
        hashlib.sha256(json.dumps([label], separators=(",", ":")).encode()).hexdigest()
        for label in (TOPIC, OTHER_TOPIC)
    ]


def test_file_edit_after_completion_gets_its_own_fingerprint(store, monkeypatch):
    path = store.root.parent / "user_config.json"
    original = f'[{json.dumps(TOPIC)}, 42]'
    revised = f'[\n  {json.dumps(TOPIC)}, 42.0\n]'
    path.write_text(f'{{"public_interests": {original}}}')
    migrate = legacy_topics._migrate_inputs

    def edit_after_migration(*args, **kwargs):
        result = migrate(*args, **kwargs)
        path.write_text(f'{{"public_interests": {revised}, "timezone": "UTC"}}')
        monkeypatch.setattr(legacy_topics, "_migrate_inputs", migrate)
        return result

    monkeypatch.setattr(legacy_topics, "_migrate_inputs", edit_after_migration)
    _run_settings(store)

    assert path.read_text() == f'{{"public_interests": {revised}, "timezone": "UTC"}}'
    assert _pin_goals(store) == {TOPIC}
    pending = [row for row in _rows(store) if row["outcome"] == "pending"]
    assert [row["input_value"] for row in pending] == [original, revised]
    assert [row["input_fingerprint"] for row in pending] == [
        hashlib.sha256(value.encode()).hexdigest() for value in (original, revised)
    ]


def test_concurrent_save_between_read_and_cleanup_is_not_lost(store, monkeypatch, host_settings):
    ctx, _, _ = host_settings
    ctx.set_config("user_config", {"public_interests": [TOPIC], "timezone": "UTC"})
    saved = {"public_interests": [OTHER_TOPIC], "timezone": "Asia/Singapore"}
    remove = legacy_topics._remove_settings

    def save_before_cleanup(*args, **kwargs):
        ctx.set_config("user_config", saved)
        return remove(*args, **kwargs)

    monkeypatch.setattr(legacy_topics, "_remove_settings", save_before_cleanup)
    _run_settings(store, native=ctx)

    assert ctx.get_config("user_config") == saved
    assert _pin_goals(store) == {TOPIC}
    _run_settings(store, native=ctx)
    assert ctx.get_config("user_config") == saved
    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    deferred = [row for row in _rows(store) if row["outcome"] == "cleanup_deferred"]
    assert deferred and {row["reason"] for row in deferred} == {"no_cross_process_remove"}


def test_unrelated_local_save_between_read_and_cleanup_is_not_lost(store, monkeypatch):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [TOPIC], "timezone": "UTC"}))
    saved = {"public_interests": [OTHER_TOPIC], "timezone": "Asia/Singapore"}
    remove = legacy_topics._remove_settings

    def save_before_cleanup(*args, **kwargs):
        path.write_text(json.dumps(saved))
        return remove(*args, **kwargs)

    monkeypatch.setattr(legacy_topics, "_remove_settings", save_before_cleanup)
    _run_settings(store)

    assert json.loads(path.read_text()) == saved
    assert _pin_goals(store) == {TOPIC}
    _run_settings(store)
    assert json.loads(path.read_text()) == saved
    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    deferred = [row for row in _rows(store) if row["outcome"] == "cleanup_deferred"]
    assert {row["reason"] for row in deferred} == {"no_shared_settings_lock"}


def test_deferral_rows_are_written_once_across_two_loads(store):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [TOPIC], "timezone": "UTC"}))

    _run_settings(store)
    deferred = [row for row in _rows(store) if row["outcome"] == "cleanup_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["reason"] == "no_shared_settings_lock"
    before = _journal(store).read_bytes()

    _run_settings(store)

    assert _journal(store).read_bytes() == before
    assert [row for row in _rows(store) if row["outcome"] == "cleanup_deferred"] == deferred


def test_host_locked_unset_is_used_and_read_back(store, monkeypatch, host_settings):
    ctx, path, host_config = host_settings
    ctx.set_config("public_interests", [TOPIC])
    calls = _enable_host_unset(monkeypatch, ctx, host_config)

    _run_settings(store, native=ctx)

    assert calls == ["public_interests"]
    assert ctx.get_config("public_interests", "missing") == "missing"
    assert "public_interests" not in path.read_text()
    assert not [row for row in _rows(store) if row["outcome"] == "cleanup_deferred"]


def test_cleanup_defers_when_no_shared_lock_exists(store):
    path = store.root.parent / "user_config.json"
    policy = path.with_name("policy.json")
    contents = b'{"public_interests": ["urban forests"], "timezone": "UTC"}\n'
    for candidate in (path, policy):
        candidate.write_bytes(contents)
    settings = {"public_interests": [TOPIC], "user_config": {"public_interests": [OTHER_TOPIC]}}

    def reject_write(*args):
        pytest.fail("unlocked native settings were changed")

    native = SimpleNamespace(get_config=settings.get, set_config=reject_write, unset_config=reject_write)
    _run_settings(store, native=native)

    assert path.read_bytes() == policy.read_bytes() == contents
    assert settings == {"public_interests": [TOPIC], "user_config": {"public_interests": [OTHER_TOPIC]}}
    assert _pin_goals(store) == {TOPIC}
    deferred = [row for row in _rows(store) if row["outcome"] == "cleanup_deferred"]
    assert [row["input_source"] for row in deferred] == ["policy", "user_config", "native", "native"]
    assert {row["reason"] for row in deferred} == {"no_shared_settings_lock"}


def test_unlocked_policy_defers_native_cleanup_to_keep_precedence(store, host_settings):
    ctx, _, _ = host_settings
    ctx.set_config("public_interests", [TOPIC])
    policy = store.root.parent / "policy.json"
    policy.write_text(json.dumps({"public_interests": [OTHER_TOPIC]}))

    for _ in range(2):
        _run_settings(store, native=ctx)

    assert ctx.get_config("public_interests") == [TOPIC]
    assert _pin_goals(store) == {TOPIC}
    assert _rows(store)[-1]["outcome"] == "cleanup_deferred"
    assert _rows(store)[-1]["reason"] == "lower_precedence_cleanup_deferred"


@pytest.mark.parametrize("old_journal", [False, True])
def test_shadowed_value_that_becomes_effective_is_pinned(store, monkeypatch, old_journal):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [TOPIC]}))
    policy = path.with_name("policy.json")
    policy.write_text(json.dumps({"public_interests": [OTHER_TOPIC]}))

    def stop_before_cleanup(*args, **kwargs):
        raise OSError("synthetic interruption before cleanup")

    with monkeypatch.context() as patch:
        patch.setattr(legacy_topics, "_remove_settings", stop_before_cleanup)
        with pytest.raises(OSError, match="synthetic interruption"):
            _run_settings(store)
    previous = _rows(store)[-1]
    assert previous["effective_source"] == "user_config"
    assert previous["entries"][0]["disposition"] == "shadowed"
    if old_journal:
        rows = [{key: value for key, value in row.items()
                 if key not in {"input_source", "effective_source", "effective_input_path"}}
                for row in _rows(store)]
        _journal(store).write_text("".join(json.dumps(row) + "\n" for row in rows))
    path.unlink()

    _run_settings(store)

    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    event, pending, completed, deferred = _rows(store)[-4:]
    assert [row["outcome"] for row in (event, pending, completed, deferred)] == [
        "precedence_changed", "pending", "completed", "cleanup_deferred",
    ]
    assert event["previous_run_id"] == previous["run_id"]
    assert event["run_id"] == completed["run_id"] != previous["run_id"]
    assert completed["effective_source"] == "policy"
    assert completed["input_fingerprint"] == previous["input_fingerprint"]
    assert completed["entries"][0]["disposition"] == "pinned"


def test_completion_is_not_reused_across_a_precedence_change(store):
    native = {"public_interests": [TOPIC], "user_config": {"public_interests": [OTHER_TOPIC]}}
    policy = store.root.parent / "policy.json"
    policy.write_text(json.dumps({"public_interests": ["urban forests"]}))
    _run_settings(store, native=native)
    del native["public_interests"]

    _run_settings(store, native=native)

    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    rows = _rows(store)
    events = [row for row in rows if row["outcome"] == "precedence_changed"]
    assert [row["input_source"] for row in events] == ["native", "policy"]
    for event, disposition in zip(events, ("pinned", "shadowed")):
        assert event["effective_source"] == event["previous_effective_source"] == "native"
        assert event["effective_input_path"] != event["previous_effective_input_path"]
        completed = [row for row in rows if row["outcome"] == "completed"
                     and row["input_path"] == event["input_path"]]
        assert [row["entries"][0]["disposition"] for row in completed] == ["shadowed", disposition]
        assert len({row["input_fingerprint"] for row in completed}) == 1


def test_repeated_runs_remain_idempotent_under_the_new_completion_key(store):
    policy = store.root.parent / "policy.json"
    policy.write_text(json.dumps({"public_interests": [OTHER_TOPIC]}))
    native = {"public_interests": [TOPIC]}
    _run_settings(store, native=native)
    _run_settings(store)
    stable = _journal(store).read_bytes()
    leases.demote_pin(store, goal=OTHER_TOPIC, reference="owner:dismiss")
    before = (store.root / leases.LEASE_FILE).read_bytes()

    for _ in range(3):
        _run_settings(store)

    assert _journal(store).read_bytes() == stable
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    rows = [row for row in _rows(store) if row["input_source"] == row["effective_source"] == "policy"]
    assert [row["outcome"] for row in rows if row["outcome"] != "cleanup_deferred"] == [
        "precedence_changed", "pending", "completed",
    ]
    assert len({row["run_id"] for row in rows if "run_id" in row}) == 1
    assert legacy_topics.migrated_count(store.root) == 2


def test_crash_after_pinning_before_cleanup_is_recoverable(store, monkeypatch, host_settings):
    ctx, _, host_config = host_settings
    _enable_host_unset(monkeypatch, ctx, host_config)
    ctx.set_config("public_interests", [TOPIC, OTHER_TOPIC])
    append = legacy_topics._append

    def fail_before_completion(handle, **row):
        if row["outcome"] == "completed":
            assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
            raise OSError("synthetic interruption after pinning")
        return append(handle, **row)

    with monkeypatch.context() as patch:
        patch.setattr(legacy_topics, "_append", fail_before_completion)
        with pytest.raises(OSError, match="synthetic interruption"):
            _run_settings(store, native=ctx)

    assert ctx.get_config("public_interests") == [TOPIC, OTHER_TOPIC]
    assert [entry["topic"] for entry in _rows(store)[0]["entries"]] == [TOPIC, OTHER_TOPIC]
    before = (store.root / leases.LEASE_FILE).read_bytes()
    _run_settings(store, native=ctx)

    assert ctx.get_config("public_interests") is None
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    assert [entry["disposition"] for entry in _rows(store)[-1]["entries"]] == [
        "already_recorded", "already_recorded",
    ]


def test_policy_only_install_is_migrated_with_its_source_recorded(plugin):
    package, paths = plugin
    paths.policy_path().write_text(json.dumps({"public_interests": [TOPIC], "timezone": "UTC"}))

    package.register(SimpleNamespace(register_cli_command=lambda **spec: None))

    store = StateStore(paths.state_dir(), SeededClock("2026-12-02T00:00:00+00:00"))
    assert not paths.user_config_path().exists()
    assert json.loads(paths.policy_path().read_text()) == {"public_interests": [TOPIC], "timezone": "UTC"}
    assert _pin_goals(store) == {TOPIC}
    completed = _rows(store)[-2]
    assert completed["input_path"] == str(paths.policy_path())
    assert completed["entries"] == [{"topic": TOPIC, "disposition": "pinned", "provenance": "policy.json"}]


@pytest.mark.parametrize("native", [{"public_interests": [TOPIC]},
                                    {"user_config": {"public_interests": [TOPIC]}}, None])
def test_precedence_prefers_native_settings_over_policy(store, native):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": ["urban forests"]}))
    path.with_name("policy.json").write_text(json.dumps({"public_interests": [OTHER_TOPIC]}))
    expected = {TOPIC} if native else {"urban forests"}

    _run_settings(store, native=native)
    _run_settings(store, native=native)

    assert _pin_goals(store) == expected
    assert json.loads(path.read_text()) == {"public_interests": ["urban forests"]}
    assert json.loads(path.with_name("policy.json").read_text()) == {"public_interests": [OTHER_TOPIC]}
    row = next(row for row in _rows(store)
               if row["outcome"] == "completed" and row["input_source"] == "policy")
    assert row["entries"] == [{"topic": OTHER_TOPIC, "disposition": "shadowed",
                               "provenance": "policy.json", "reason": "shadowed"}]


def test_field_is_deleted_only_after_every_entry_is_accounted(store, monkeypatch, host_settings):
    ctx, _, host_config = host_settings
    _enable_host_unset(monkeypatch, ctx, host_config)
    labels = [TOPIC, OTHER_TOPIC]
    ctx.set_config("public_interests", labels)
    append = legacy_topics._append

    def leave_incomplete_completion(handle, **row):
        if row["outcome"] == "completed":
            append(handle, **{**row, "entries": row["entries"][:1]})
            raise OSError("synthetic incomplete completion")
        return append(handle, **row)

    with monkeypatch.context() as patch:
        patch.setattr(legacy_topics, "_append", leave_incomplete_completion)
        with pytest.raises(OSError, match="synthetic incomplete completion"):
            _run_settings(store, native=ctx)

    atomic_write = host_config.atomic_config_replace

    def check_completion(candidate, payload, **kwargs):
        row = _rows(store)[-1]
        assert row["outcome"] == "completed"
        assert row["run_id"] != _rows(store)[1]["run_id"]
        assert [entry["topic"] for entry in row["entries"]] == labels
        assert all(entry["disposition"] == "already_recorded" for entry in row["entries"])
        return atomic_write(candidate, payload, **kwargs)

    assert ctx.get_config("public_interests") == labels
    monkeypatch.setattr(host_config, "atomic_config_replace", check_completion)
    _run_settings(store, native=ctx)
    assert ctx.get_config("public_interests") is None


def test_explicit_policy_import_uses_journal_without_rewriting_source(plugin, capsys):
    package, paths = plugin
    cli = importlib.import_module(f"{package.__name__}.secretary.secretary_cli")
    cli.set_native_context(None)
    source = paths.data_root() / "archived-policy.json"
    original = json.dumps({"public_interests": [TOPIC], "timezone": "UTC"})
    source.write_text(original)
    command = argparse.Namespace(action="migrate", from_policy=str(source), json=True, dry_run=True)

    assert cli.configure_command(command) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"]
    assert not paths.state_dir().exists()
    command.dry_run = False
    assert cli.configure_command(command) == 0
    assert json.loads(capsys.readouterr().out)["ok"]

    assert source.read_text() == original
    assert "public_interests" not in json.loads(paths.user_config_path().read_text())
    store = StateStore(paths.state_dir(), SeededClock("2026-12-02T00:00:00+00:00"))
    assert _pin_goals(store) == {TOPIC}
    assert _rows(store)[-1]["input_path"] == str(source)


def test_failed_migration_leaves_the_key_in_place(plugin, monkeypatch, capsys):
    package, paths = plugin
    registered = []
    settings = {"public_interests": [TOPIC], "user_config": {"public_interests": [OTHER_TOPIC]}}
    original_file = json.dumps({"public_interests": [TOPIC]})
    paths.user_config_path().write_text(original_file)
    ctx = SimpleNamespace(get_config=settings.get, unset_config=settings.__delitem__,
                          set_config=settings.__setitem__,
                          register_cli_command=lambda **spec: registered.append(spec["name"]))

    def fail(*args, **kwargs):
        raise OSError("synthetic startup migration failure")

    monkeypatch.setattr(legacy_topics, "_migrate_inputs", fail)
    package.register(ctx)
    assert registered == ["secretary"]
    assert "legacy topics migration failed (OSError)" in capsys.readouterr().err
    assert settings == {"public_interests": [TOPIC], "user_config": {"public_interests": [OTHER_TOPIC]}}
    assert paths.user_config_path().read_text() == original_file


def test_upgraded_config_with_unlocked_writers_retains_retired_values(plugin):
    package, paths = plugin
    original = {"version": 0, "public_interests": [TOPIC], "timezone": "Asia/Singapore"}
    paths.user_config_path().write_text(json.dumps(original))
    settings = {
        "public_interests": [TOPIC],
        "user_config": json.dumps({"public_interests": [OTHER_TOPIC], "mail": {"accounts": ["owner"]}}),
        "discovery_inferred_goals": True,
    }
    ctx = SimpleNamespace(get_config=settings.get, unset_config=settings.__delitem__,
                          set_config=settings.__setitem__, register_cli_command=lambda **spec: None)
    package.register(ctx)
    assert settings["public_interests"] == [TOPIC]
    assert json.loads(settings["user_config"])["public_interests"] == [OTHER_TOPIC]
    assert json.loads(paths.user_config_path().read_text()) == original
    current = StateStore(paths.state_dir(), SeededClock("2026-12-02T00:00:00+00:00"))
    assert _pin_goals(current) == {TOPIC}
    rows = [row for row in _rows(current) if row["outcome"] != "cleanup_deferred"]
    assert [row["outcome"] for row in rows] == ["pending", "completed"] * 3
    assert [row["entries"][0]["disposition"] for row in rows[1::2]] == ["pinned", "shadowed", "shadowed"]
    assert len({row["input_path"] for row in rows}) == 3
    package.register(ctx)
    assert _pin_goals(current) == {TOPIC}


def test_explicitly_cleared_setting_skips_migration_and_preserves_older_values(plugin):
    package, paths = plugin
    original = json.dumps({"public_interests": [TOPIC]})
    paths.user_config_path().write_text(original)
    settings = {"public_interests": []}
    ctx = SimpleNamespace(get_config=settings.get, unset_config=settings.__delitem__,
                          register_cli_command=lambda **spec: None)
    package.register(ctx)
    assert settings == {"public_interests": []}
    assert paths.user_config_path().read_text() == original
    assert not paths.state_dir().exists()


def test_real_host_settings_delete_only_the_retired_values(store, monkeypatch, host_settings):
    ctx, path, host_config = host_settings
    _enable_host_unset(monkeypatch, ctx, host_config)
    path.write_text(
        "plugins:\n  entries:\n"
        f"    {ctx.plugin_id}:\n"
        "      settings:\n"
        "        timezone: UTC  # keep this comment\n"
        f"        public_interests: [{TOPIC}]\n"
        "        user_config:\n"
        f"          public_interests: [{OTHER_TOPIC}]\n"
        "          notification:\n"
        "            daily_normal_cap: 5\n"
        "    sibling-plugin:\n"
        "      settings:\n"
        "        enabled: true\n"
    )
    assert ctx.get_config("public_interests") == [TOPIC]

    _run_settings(store, native=ctx)

    assert ctx.get_config("public_interests", "missing") == "missing"
    assert ctx.get_config("user_config") == {"notification": {"daily_normal_cap": 5}}
    assert ctx.get_config("timezone") == "UTC"
    config = host_config.read_user_config_raw(path)
    assert config["plugins"]["entries"]["sibling-plugin"] == {"settings": {"enabled": True}}
    assert "# keep this comment" in path.read_text()
    assert "public_interests" not in path.read_text()
    assert _pin_goals(store) == {TOPIC}
    assert _rows(store)[-1]["entries"][0]["disposition"] == "shadowed"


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
