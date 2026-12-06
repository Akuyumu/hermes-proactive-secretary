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
    assert settings == {"user_config": "{}"}
    assert json.loads(config_path.read_text()) == {"schema": 1, "version": 0}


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
    assert json.loads(path.read_text()) == {}
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    rows = _rows(store)
    assert [row["outcome"] for row in rows] == ["pending", "completed", "already_migrated"]
    assert len({row["input_fingerprint"] for row in rows}) == 1
    assert len({row["run_id"] for row in rows}) == 1
    assert rows[1]["entries"] == rows[2]["entries"]
    assert legacy_topics.migrated_count(store.root) == 1


def test_old_unscoped_completion_does_not_authorize_cleanup(store):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [OTHER_TOPIC]}))
    leases.record_owner_interest(store, goal=TOPIC, reference=legacy_topics.MIGRATION_ID)
    _journal(store).write_text(json.dumps({"migration_id": legacy_topics.MIGRATION_ID,
                                          "outcome": "completed", "migrated": 1}) + "\n")

    _run_settings(store)

    assert json.loads(path.read_text()) == {}
    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    assert _rows(store)[-1]["entries"][0]["topic"] == OTHER_TOPIC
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


def test_one_word_label_is_pinned_and_survives_cleanup(store, plugin, monkeypatch):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": ["astronomy"], "timezone": "UTC"}))

    _run_settings(store)

    assert json.loads(path.read_text()) == {"timezone": "UTC"}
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


def test_invalid_label_is_preserved_in_the_journal_before_deletion(store, monkeypatch):
    path = store.root.parent / "user_config.json"
    invalid = ["https://example.test/word", "local owner@example.test", "call +65 8123 4567",
               "archive 123456", "first\nsecond", "x" * 121, "!", 42]
    labels = ["planet 9", *invalid]
    path.write_text(json.dumps({"public_interests": labels}))
    atomic_write = legacy_topics._atomic_write

    def check_journal(candidate, payload, **kwargs):
        pending, completed = _rows(store)
        assert json.loads(pending["input_value"]) == labels
        assert [entry["topic"] for entry in completed["entries"]] == labels
        assert [entry["disposition"] for entry in completed["entries"]] == [
            "pinned", *["invalid_label"] * len(invalid),
        ]
        return atomic_write(candidate, payload, **kwargs)

    monkeypatch.setattr(legacy_topics, "_atomic_write", check_journal)
    _run_settings(store)

    assert json.loads(path.read_text()) == {}
    assert _pin_goals(store) == {"planet 9"}


@pytest.mark.parametrize("restart", [False, True])
def test_changed_value_between_completion_and_cleanup_is_migrated_not_deleted(store, monkeypatch, restart):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [TOPIC]}))
    remove = legacy_topics._remove_settings

    def edit_before_cleanup(*args, **kwargs):
        assert _rows(store)[-1]["outcome"] == "completed"
        path.write_text(json.dumps({"public_interests": [OTHER_TOPIC], "timezone": "UTC"}))
        monkeypatch.setattr(legacy_topics, "_remove_settings", remove)
        if restart:
            raise OSError("synthetic interruption before cleanup")
        return remove(*args, **kwargs)

    monkeypatch.setattr(legacy_topics, "_remove_settings", edit_before_cleanup)
    if restart:
        with pytest.raises(OSError, match="synthetic interruption"):
            _run_settings(store)
        assert json.loads(path.read_text())["public_interests"] == [OTHER_TOPIC]
    _run_settings(store)

    assert json.loads(path.read_text()) == {"timezone": "UTC"}
    assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
    completed = [row for row in _rows(store) if row["outcome"] == "completed"]
    assert [row["entries"][0]["topic"] for row in completed] == [TOPIC, OTHER_TOPIC]
    assert len({row["run_id"] for row in completed}) == 2
    assert [row["input_fingerprint"] for row in completed] == [
        hashlib.sha256(json.dumps([label], separators=(",", ":")).encode()).hexdigest()
        for label in (TOPIC, OTHER_TOPIC)
    ]


def test_file_edit_after_staging_cleanup_gets_its_own_fingerprint(store, monkeypatch):
    path = store.root.parent / "user_config.json"
    original = f'[{json.dumps(TOPIC)}, 42]'
    revised = f'[\n  {json.dumps(TOPIC)}, 42.0\n]'
    path.write_text(f'{{"public_interests": {original}}}')
    atomic_write = legacy_topics._atomic_write

    def write_after_edit(candidate, payload, *, before_replace):
        def edit_before_replace():
            path.write_text(f'{{"public_interests": {revised}, "timezone": "UTC"}}')
            assert before_replace() is False
            return False

        monkeypatch.setattr(legacy_topics, "_atomic_write", atomic_write)
        return atomic_write(candidate, payload, before_replace=edit_before_replace)

    monkeypatch.setattr(legacy_topics, "_atomic_write", write_after_edit)
    _run_settings(store)

    assert json.loads(path.read_text()) == {"timezone": "UTC"}
    assert _pin_goals(store) == {TOPIC}
    pending = [row for row in _rows(store) if row["outcome"] == "pending"]
    assert [row["input_value"] for row in pending] == [original, revised]
    assert [row["input_fingerprint"] for row in pending] == [
        hashlib.sha256(value.encode()).hexdigest() for value in (original, revised)
    ]


def test_crash_after_pinning_before_cleanup_is_recoverable(store, monkeypatch):
    path = store.root.parent / "user_config.json"
    path.write_text(json.dumps({"public_interests": [TOPIC, OTHER_TOPIC]}))
    append = legacy_topics._append

    def fail_before_completion(handle, **row):
        if row["outcome"] == "completed":
            assert _pin_goals(store) == {TOPIC, OTHER_TOPIC}
            raise OSError("synthetic interruption after pinning")
        return append(handle, **row)

    with monkeypatch.context() as patch:
        patch.setattr(legacy_topics, "_append", fail_before_completion)
        with pytest.raises(OSError, match="synthetic interruption"):
            _run_settings(store)

    assert json.loads(path.read_text())["public_interests"] == [TOPIC, OTHER_TOPIC]
    assert [entry["topic"] for entry in _rows(store)[0]["entries"]] == [TOPIC, OTHER_TOPIC]
    before = (store.root / leases.LEASE_FILE).read_bytes()
    _run_settings(store)

    assert json.loads(path.read_text()) == {}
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
    assert json.loads(paths.policy_path().read_text()) == {"timezone": "UTC"}
    assert _pin_goals(store) == {TOPIC}
    completed = _rows(store)[-1]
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
    assert json.loads(path.read_text()) == {}
    assert json.loads(path.with_name("policy.json").read_text()) == {}
    assert _rows(store)[-1]["entries"] == [{"topic": OTHER_TOPIC, "disposition": "shadowed",
                                           "provenance": "policy.json", "reason": "shadowed"}]


def test_field_is_deleted_only_after_every_entry_is_accounted(store, monkeypatch):
    path = store.root.parent / "user_config.json"
    labels = [TOPIC, OTHER_TOPIC]
    path.write_text(json.dumps({"public_interests": labels}))
    append = legacy_topics._append

    def leave_incomplete_completion(handle, **row):
        if row["outcome"] == "completed":
            append(handle, **{**row, "entries": row["entries"][:1]})
            raise OSError("synthetic incomplete completion")
        return append(handle, **row)

    with monkeypatch.context() as patch:
        patch.setattr(legacy_topics, "_append", leave_incomplete_completion)
        with pytest.raises(OSError, match="synthetic incomplete completion"):
            _run_settings(store)

    atomic_write = legacy_topics._atomic_write

    def check_completion(candidate, payload, **kwargs):
        row = _rows(store)[-1]
        assert row["outcome"] == "completed"
        assert row["run_id"] != _rows(store)[1]["run_id"]
        assert [entry["topic"] for entry in row["entries"]] == labels
        assert all(entry["disposition"] == "already_recorded" for entry in row["entries"])
        return atomic_write(candidate, payload, **kwargs)

    assert json.loads(path.read_text())["public_interests"] == labels
    monkeypatch.setattr(legacy_topics, "_atomic_write", check_completion)
    _run_settings(store)
    assert json.loads(path.read_text()) == {}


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


def test_upgraded_config_has_the_key_removed_after_migration(plugin):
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
    assert settings == {
        "user_config": json.dumps({"mail": {"accounts": ["owner"]}}),
        "discovery_inferred_goals": True,
    }
    assert json.loads(paths.user_config_path().read_text()) == {
        "version": 0, "timezone": "Asia/Singapore",
    }
    current = StateStore(paths.state_dir(), SeededClock("2026-12-02T00:00:00+00:00"))
    assert _pin_goals(current) == {TOPIC}
    rows = _rows(current)
    assert [row["outcome"] for row in rows] == ["pending", "completed"] * 3
    assert [row["entries"][0]["disposition"] for row in rows[1::2]] == ["pinned", "shadowed", "shadowed"]
    assert len({row["input_path"] for row in rows}) == 3
    journal_before = _journal(current).read_bytes()
    package.register(ctx)
    assert _journal(current).read_bytes() == journal_before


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


def test_real_host_settings_delete_only_the_retired_values(tmp_path, monkeypatch, store):
    host = pytest.importorskip("hermes_cli.plugins_context", exc_type=ImportError)
    from hermes_cli import config as host_config
    from hermes_cli.plugins_manifest import PluginManifest

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(host_config, "get_config_path", lambda: path)
    pid = "hermes-proactive-secretary"
    path.write_text(
        "plugins:\n  entries:\n"
        f"    {pid}:\n"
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
    ctx = host.PluginContext(PluginManifest(name=pid), None)
    assert ctx.get_config("public_interests") == [TOPIC]

    legacy_topics.migrate_settings(
        native=ctx, path=tmp_path / "user_config.json", state_dir=store.root, clock=store.clock)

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
