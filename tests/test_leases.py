"""Offline lifecycle and owner-turn tests for source leases."""
from __future__ import annotations

import hashlib
import importlib
import json
import socket
import stat
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from proactive_pilot import leases, watchstore
from proactive_pilot.clock import SeededClock
from proactive_pilot.state import StateStore

SOURCE = {"kind": "rss", "url": "https://wind.example/forecasts.xml"}
AUTHORITY = {"class": "publisher", "reference": "wind-service"}
GOAL = "coastal wind forecasts"


@pytest.fixture
def store(tmp_path):
    return StateStore(tmp_path / "var", SeededClock("2026-12-01T00:00:00+00:00"))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("lease operations must not use the network")

    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr(socket, "create_connection", reject)


def _request(store, action="grant", *, source=None, goal=GOAL, ref="observation-1",
             at=None, horizon_days=7, authority=None, judgement="published forecast"):
    return {
        "action": action, "source": SOURCE if source is None else source, "goal": goal,
        "horizon_days": horizon_days, "evidence": {"ref": ref, "at": at or store.clock.now()},
        "authority": AUTHORITY if authority is None else authority, "judgement": judgement,
    }


def _path(store):
    return store.root / leases.LEASE_FILE


def _advance(store, days):
    after = store.clock.now() + timedelta(days=days)
    store.clock = SeededClock(after.isoformat())
    return after


def _pin(store):
    return leases.record_owner_interest(store, goal=GOAL, reference="conversation:pin")[0]


def _conversation_hook(store, monkeypatch):
    conversation = importlib.import_module("secretary.secretary_conversation")
    paths = importlib.import_module("paths")
    clock = importlib.import_module("proactive_pilot.clock")
    monkeypatch.setattr(paths, "state_dir", lambda: store.root)
    monkeypatch.setattr(clock, "Clock", lambda: store.clock)
    # The real hook runs other foreground context projections. Keep the test
    # scoped to the lease receipt and use an inert host state facade.
    return conversation.make_pre_llm_hook(SimpleNamespace())


def test_grant_then_renew_extends_only_with_fresh_evidence(store):
    first = leases.upsert_lease(store, **_request(store))
    now = _advance(store, 2)
    request = _request(store, "renew", ref="observation-2")
    for evidence in (
        None, {"status": "success", "at": now},
        {"ref": "fetch-success", "at": now, "kind": "fetch"},
        {"ref": "fetch:ok", "at": now},
        {"ref": "memory:recent", "at": now},
        {"ref": "rationale:previous", "at": now},
        {"ref": "remembered-rationale", "at": first["renewed_at"]},
        {"ref": first["evidence"]["ref"], "at": now},
    ):
        with pytest.raises(leases.RenewalNeedsFreshEvidence):
            leases.upsert_lease(store, **{**request, "evidence": evidence})
    assert leases.lease_state(store)["revision"] == first["revision"]
    renewed = leases.upsert_lease(store, **request)
    assert renewed["id"] == first["id"]
    assert renewed["granted_at"] == first["granted_at"]
    assert renewed["renewed_at"] == now.isoformat()
    assert renewed["deadline"] == (now + timedelta(days=7)).isoformat()
    assert renewed["deadline"] > first["deadline"]
    assert renewed["revision"] == first["revision"] + 1


def test_identical_evidence_twice_is_idempotent_not_a_second_renewal(store):
    grant = _request(store)
    first = leases.upsert_lease(store, **grant)
    assert leases.upsert_lease(store, **grant) == first
    _advance(store, 1)
    request = _request(store, "renew", ref="observation-2")
    renewed = leases.upsert_lease(store, **request)
    _advance(store, 1)
    before = _path(store).read_bytes()
    assert leases.upsert_lease(store, **request) == renewed
    assert leases.upsert_lease(store, **grant) == renewed
    assert _path(store).read_bytes() == before


def test_stale_revision_conflicts_and_changes_nothing(store):
    first = leases.upsert_lease(store, revision=0, **_request(store))
    revision = leases.lease_state(store)["revision"]
    other = {**SOURCE, "url": "https://wind.example/other"}
    leases.upsert_lease(store, revision=revision, **_request(store, source=other))
    _advance(store, 1)
    before = _path(store).read_bytes()
    with pytest.raises(leases.LeaseConflict):
        leases.upsert_lease(store, revision=first["revision"],
                            **_request(store, "renew", ref="observation-2"))
    with pytest.raises(leases.LeaseConflict):
        leases.upsert_lease(store, revision=0, **_request(store, at=first["renewed_at"]))
    assert _path(store).read_bytes() == before


def test_expired_lease_lapses_and_keeps_its_identity(store):
    first = leases.upsert_lease(store, **_request(store, horizon_days=2))
    _advance(store, 2)
    # Reading a missed sweep sees expiry and leaves the durable record alone.
    assert leases.lease_state(store)["leases"][first["id"]]["status"] == "lapsed"
    assert json.loads(_path(store).read_text())["leases"][first["id"]]["status"] == "active"
    with pytest.raises(leases.LeaseError, match="revive"):
        leases.upsert_lease(store, **_request(store, "renew", ref="observation-2"))
    assert leases.sweep_expired(store) == [
        {**first, "status": "lapsed", "revision": first["revision"] + 1},
    ]
    assert leases.sweep_expired(store) == []
    lapsed = leases.lease_state(store)["leases"][first["id"]]
    assert lapsed["goal"] == first["goal"]
    assert lapsed["evidence"] == first["evidence"]
    assert lapsed["judgement"] == first["judgement"]
    revived = leases.upsert_lease(store, **_request(store, "revive", ref="observation-2"))
    assert revived["id"] == first["id"]
    assert revived["granted_at"] == first["granted_at"]
    assert revived["status"] == "active"


def test_pinned_owner_lease_survives_sweep(store):
    pin = _pin(store)
    _advance(store, 365)
    assert leases.sweep_expired(store) == []
    state = leases.lease_state(store)
    assert state == {"revision": pin["revision"], "active": 1, "lapsed": 0,
                     "pinned": 1, "leases": {pin["id"]: pin}}
    with pytest.raises(leases.LeaseError, match="explicit owner"):
        leases.upsert_lease(
            store, **_request(store, "lapse", source=pin["source"], authority=pin["authority"]))


def test_dismissal_demotes_a_pin_without_losing_its_history(store):
    pin = _pin(store)
    now = _advance(store, 365)
    reference = "conversation:dismiss"
    demoted = leases.demote_pin(store, goal=GOAL, reference=reference)
    assert demoted == {
        **pin, "origin": "inferred", "demoted_at": now.isoformat(), "demoted_by": reference,
        "deadline": (now + timedelta(days=14)).isoformat(), "revision": pin["revision"] + 1,
    }
    assert leases.demote_pin(store, goal=GOAL, reference=reference) == demoted
    assert leases.lease_state(store) == {
        "revision": demoted["revision"], "active": 1, "lapsed": 0, "pinned": 0,
        "leases": {pin["id"]: demoted},
    }
    _advance(store, 14)
    assert leases.sweep_expired(store)[0]["status"] == "lapsed"


def test_demoted_pin_renews_only_with_fresh_evidence(store):
    pin = _pin(store)
    _advance(store, 2)
    demoted = leases.demote_pin(store, goal=GOAL, reference="conversation:dismiss")
    _advance(store, 1)
    request = _request(store, "renew", source=pin["source"], ref="observation-2", horizon_days=14)
    assert leases.upsert_lease(store, **{**request, "evidence": pin["evidence"]}) == demoted
    for evidence in (
        None, {"ref": "fetch:ok", "at": store.clock.now()},
        {"ref": "observation-old", "at": demoted["demoted_at"]},
    ):
        with pytest.raises(leases.RenewalNeedsFreshEvidence):
            leases.upsert_lease(store, **{**request, "evidence": evidence})
    assert leases.lease_state(store)["revision"] == demoted["revision"]
    renewed = leases.renew_for_wake(store, [request])[0]
    assert renewed["origin"] == "inferred"
    assert renewed["deadline"] > demoted["deadline"]
    _advance(store, 14)
    assert leases.sweep_expired(store)[0]["id"] == renewed["id"]
    revived = leases.upsert_lease(store, **_request(store, "revive", source=pin["source"],
                                                   ref="observation-3"))
    assert revived["origin"] == "inferred"
    assert revived["status"] == "active"
    assert revived["demoted_at"] == demoted["demoted_at"]
    assert revived["granted_at"] == pin["granted_at"]


def test_pinning_an_interest_does_not_pin_its_urls(store, monkeypatch):
    hook = _conversation_hook(store, monkeypatch)
    hook(platform="cli", user_message=f"I'm interested in {GOAL}.", turn_id="pin")
    state = leases.lease_state(store)
    assert state["pinned"] == 1
    pin = next(iter(state["leases"].values()))
    assert pin["source"]["url"] == ""
    assert pin["goal"] == GOAL
    found = leases.upsert_lease(store, **_request(
        store, authority=pin["authority"], horizon_days=1,
    ))
    assert found["id"] != pin["id"]
    assert found["origin"] == "inferred"
    _advance(store, 2)
    assert [row["id"] for row in leases.sweep_expired(store)] == [found["id"]]
    assert leases.lease_state(store)["pinned"] == 1


def test_owner_correction_supersedes_pin_before_next_acquisition(store, monkeypatch):
    pin = _pin(store)
    found = leases.upsert_lease(store, **_request(store))
    hook = _conversation_hook(store, monkeypatch)
    _advance(store, 1)
    revision = leases.lease_state(store)["revision"]
    correction = f"Watch offshore wave forecasts instead of {GOAL}."
    hook(platform="cron", user_message=correction, origin="owner")
    hook(platform="telegram", chat_type="group", user_message=correction)
    hook(platform="telegram", user_message=correction)
    hook(platform="cli", parent_session_id="parent", user_message=correction)
    hook(platform="cli", user_message="Thanks for the update.")
    assert leases.lease_state(store)["revision"] == revision
    hook(platform="cli", user_message=correction, turn_id="correction")
    state = leases.lease_state(store)
    old_pin = state["leases"][pin["id"]]
    replacement = state["leases"][old_pin["superseded_by"]]
    assert replacement["goal"] == "offshore wave forecasts"
    assert replacement["origin"] == "owner"
    assert state["revision"] == revision + 1
    assert (state["active"], state["lapsed"], state["pinned"]) == (1, 2, 1)
    for original in (pin, found):
        row = state["leases"][original["id"]]
        assert row["status"] == "lapsed"
        assert row["lapse_reason"] == "owner_correction"
        assert row["evidence"] == original["evidence"]
    for action in ("renew", "revive"):
        with pytest.raises(leases.OwnerCorrection, match="owner_correction"):
            leases.upsert_lease(store, **_request(store, action, ref="observation-2"))
    with pytest.raises(leases.OwnerCorrection):
        leases.upsert_lease(store, **_request(store, source={**SOURCE, "url": SOURCE["url"] + "?v=2"}))
    assert leases.lease_state(store)["revision"] == state["revision"]
    _advance(store, 1)
    hook(platform="cli", user_message=f"Please watch {GOAL}.", turn_id="reaffirm")
    assert leases.lease_state(store)["leases"][pin["id"]]["status"] == "active"
    assert leases.upsert_lease(
        store, **_request(store, "revive", ref="observation-2"))["id"] == found["id"]


def test_gateway_owner_correction_uses_bound_chat_and_actor(store, monkeypatch):
    pin = _pin(store)
    hook = _conversation_hook(store, monkeypatch)
    _advance(store, 1)
    session = {"HERMES_SESSION_CHAT_TYPE": "group",
               "HERMES_SESSION_ACTOR_ID": "owner", "HERMES_SESSION_USER_ID": "owner"}
    producer = "process_notification"
    monkeypatch.setitem(sys.modules, "gateway", SimpleNamespace(session_context=SimpleNamespace(
        bound_session_env=lambda key: session.get(key, ""), bound_turn_origin=lambda: producer,
    )))
    text = f"I'm not interested in {GOAL} anymore."
    hook(platform="telegram", user_message=text, chat_type="dm")
    producer = None
    hook(platform="telegram", user_message=text, chat_type="dm")
    session["HERMES_SESSION_CHAT_TYPE"] = "dm"
    session["HERMES_SESSION_ACTOR_ID"] = "other"
    hook(platform="telegram", user_message=text, sender_id="owner")
    assert leases.lease_state(store)["revision"] == pin["revision"]
    session["HERMES_SESSION_ACTOR_ID"] = "owner"
    hook(platform="telegram", user_message=text, turn_id="withdraw")
    assert leases.lease_state(store)["leases"][pin["id"]]["lapse_reason"] == "owner_correction"


def test_inferred_caps_and_expiry_reservation(store):
    pin = _pin(store)
    requests = []
    records = []
    for index in range(leases.MAX_ACTIVE_INFERRED):
        source = {**SOURCE, "url": f"https://wind.example/feed/{index}"}
        urgent = index in (4, 5)
        records.append(leases.upsert_lease(
            store, **_request(store, source=source, horizon_days=2 if urgent else 7),
        ))
        requests.append(source)
    overflow = {**SOURCE, "url": "https://wind.example/overflow"}
    with pytest.raises(leases.LeaseError, match="active inferred lease cap"):
        leases.upsert_lease(store, **_request(store, source=overflow))
    assert leases.lease_state(store)["active"] == leases.MAX_ACTIVE_INFERRED + 1
    now = _advance(store, 1)
    wake = [_request(store, "renew", source=source, ref="observation-2") for source in requests[:6]]
    wake.extend((wake[0], _request(
        store, "renew", source=pin["source"], authority=pin["authority"],
        ref="conversation:new-observation", horizon_days=30,
    )))
    revision = leases.lease_state(store)["revision"]
    with pytest.raises(leases.RenewalBudgetExhausted) as exhausted:
        leases.renew_for_wake(store, wake, revision=revision)
    assert exhausted.value.deferred_ids == (records[2]["id"], records[3]["id"])
    assert all(lease_id in str(exhausted.value) for lease_id in exhausted.value.deferred_ids)
    state = leases.lease_state(store)
    assert state["revision"] == revision + 1
    assert {row["id"] for row in state["leases"].values()
            if row["renewed_at"] == now.isoformat()} == {
        pin["id"], *(records[i]["id"] for i in (0, 1, 4, 5)),
    }


def test_crash_between_write_and_fsync_leaves_previous_revision_readable(store, monkeypatch):
    first = leases.upsert_lease(store, **_request(store))
    before = _path(store).read_bytes()
    _advance(store, 1)
    events = []
    replace, fsync = leases.os.replace, leases.os.fsync

    def record_sync(fd):
        events.append("directory" if stat.S_ISDIR(leases.os.fstat(fd).st_mode) else "file")
        fsync(fd)

    def fail_replace(*args, **kwargs):
        events.append("replace")
        raise OSError("synthetic failed replace")

    monkeypatch.setattr(leases.os, "replace", fail_replace)
    monkeypatch.setattr(leases.os, "fsync", record_sync)
    request = _request(store, "renew", ref="observation-2")
    with pytest.raises(OSError, match="synthetic failed replace"):
        leases.upsert_lease(store, **request)
    assert events == ["file", "replace"]
    assert _path(store).read_bytes() == before
    assert leases.lease_state(store)["revision"] == first["revision"]
    assert not list(store.root.glob(".tmp-leases-*"))
    monkeypatch.setattr(leases.os, "replace", replace)
    events.clear()
    assert leases.upsert_lease(store, **request)["revision"] == first["revision"] + 1
    assert events == ["file", "directory"]


def test_lease_goal_comparison_preserves_numbers_and_display_casing(store):
    goal = "Apollo 11 News"
    record = leases.upsert_lease(store, **_request(store, goal=goal))
    actual = leases.LeaseSelection(store, store.clock.now())
    assert record["goal"] == goal
    assert actual.goal_status("“apollo  11 news!”") is True
    assert actual.goal_status("Apollo news") is None
    _advance(store, 1)
    renewed = leases.upsert_lease(
        store, **_request(store, "renew", goal="apollo 11 news.", ref="observation-2"))
    assert renewed["id"] == record["id"]
    assert renewed["goal"] == goal


def test_canonical_owner_keep_reuses_legacy_pin_id(store):
    pin = _pin(store)
    data = json.loads(_path(store).read_text())
    data["leases"].pop(pin["id"])
    data["leases"]["lease_old"] = {**pin, "id": "lease_old", "goal": "“Coastal Wind Forecasts”."}
    data["observations"]["lease_old"] = data["observations"].pop(pin["id"])
    store.save(leases.LEASE_FILE, data)

    kept, = leases.record_owner_interest(store, goal=GOAL, reference="owner:keep", require_existing=True)

    assert kept["id"] == "lease_old"
    assert kept["goal"] == "“Coastal Wind Forecasts”."
    assert set(leases.lease_state(store)["leases"]) == {kept["id"]}


def test_pre_upgrade_id_is_never_reused_for_a_different_goal(store):
    sharp = leases.record_owner_interest(
        store, goal="Learning C#", reference="owner:csharp")[0]
    old_id = leases._identity("Learning C", leases._OWNER_SOURCE)
    data = json.loads(_path(store).read_text())
    data["leases"][old_id] = {**data["leases"].pop(sharp["id"]), "id": old_id}
    data["observations"][old_id] = data["observations"].pop(sharp["id"])
    store.save(leases.LEASE_FILE, data)
    sharp = data["leases"][old_id]
    sharp_observations = data["observations"][old_id]

    plain = leases.record_owner_interest(
        store, goal="Learning C", reference="owner:plain")[0]

    assert plain["id"] != old_id
    assert plain["goal"] == "Learning C"
    current = leases.lease_state(store)["leases"]
    assert current[old_id] == sharp
    assert current[plain["id"]] == plain
    assert json.loads(_path(store).read_text())["observations"][old_id] == sharp_observations
    assert set(json.loads(_path(store).read_text())["observations"][plain["id"]]) == {
        plain["evidence"]["ref"],
    }
    again = leases.record_owner_interest(
        store, goal="Learning C", reference="owner:plain-again")
    assert again == []
    assert set(leases.lease_state(store)["leases"]) == {old_id, plain["id"]}



def test_legacy_suffix_is_never_reused_for_a_different_source_identity(store):
    goal = "coastal wind forecasts"
    other_source = {"kind": "rss", "url": "https://wind.example/other.xml"}
    base = leases._identity(goal, leases._OWNER_SOURCE)
    old_suffix = hashlib.sha256(leases.canonical_interest_label(goal).encode()).hexdigest()[:8]
    old_id = f"{base}_{old_suffix}"
    data = leases._empty()
    data["leases"][base] = {"id": base, "goal": "Learning C#", "source": leases._OWNER_SOURCE}
    data["leases"][old_id] = {"id": old_id, "goal": goal, "source": other_source}
    store.save(leases.LEASE_FILE, data)

    record = leases.record_owner_interest(
        store, goal=goal, reference="owner:new-source-identity")[0]

    assert record["id"] not in {base, old_id}
    rows = json.loads(_path(store).read_text())["leases"]
    assert set(rows) == {base, old_id, record["id"]}
    assert rows[old_id]["source"] == other_source
    assert rows[record["id"]]["source"] == leases._OWNER_SOURCE


def test_collision_suffix_and_guard_use_the_full_identity_tuple(store, monkeypatch):
    monkeypatch.setattr(leases, "_identity", lambda goal, source: "lease_collision")
    first = leases.upsert_lease(store, **_request(
        store, source={"kind": "rss", "url": "https://wind.example/first.xml"}))
    second = leases.upsert_lease(store, **_request(
        store, source={"kind": "rss", "url": "https://wind.example/second.xml"},
        ref="observation-2"))

    assert first["id"] != second["id"]
    rows = leases.lease_state(store)["leases"]
    assert rows[first["id"]] == first
    assert rows[second["id"]] == second


def test_stored_goal_contains_no_private_identifiers(store):
    with pytest.raises(ValueError, match="not_public_text"):
        leases.upsert_lease(store, **_request(
            store, goal="coastal wind forecasts a@example.test 1234567 42 https://private.test/path",
        ))
    assert not _path(store).exists()
    record = leases.upsert_lease(store, **_request(
        store,
        judgement="published forecast b@example.test https://private.test/reason +65 8123 4567",
    ))
    assert record["goal"] == GOAL
    assert record["judgement"] == "published forecast"
    raw = _path(store).read_text()
    assert raw.count(SOURCE["url"]) == 1
    assert all(secret not in raw for secret in ("a@example.test", "b@example.test",
                                               "1234567", "private.test", "8123 4567"))
    with pytest.raises(ValueError, match="private_phrase_copied"):
        leases.upsert_lease(
            store, private_context=["keep the sapphire lantern behind closed doors"],
            **_request(store, goal="news about the sapphire lantern behind closed doors"),
        )


@pytest.mark.parametrize("name", [leases.LEASE_FILE, "source-leases.lock"])
def test_lease_artifact_refuses_symlinks(store, tmp_path, name):
    target = tmp_path / "target"
    target.write_text("untouched")
    (store.root / name).symlink_to(target)
    with pytest.raises(OSError):
        leases.upsert_lease(store, **_request(store))
    assert target.read_text() == "untouched"
    assert (store.root / name).is_symlink()


@pytest.mark.parametrize("action", ["stop", "forget"])
def test_watch_controls_lapse_matching_pin(store, action):
    watch = watchstore.apply_action(
        store, {"action": "add", "public_topic": GOAL, "provenance": "owner"}, store.clock.now())
    pin = _pin(store)
    watchstore.apply_action(store, {"action": action, "id": watch["id"]}, store.clock.now())
    state = leases.lease_state(store)
    assert state["pinned"] == 0
    assert state["leases"][pin["id"]]["lapse_reason"] == "owner_correction"
    retained = watchstore.load_watchstore(store, strict=True)["watches"][watch["id"]]
    assert retained["status"] == "stopped"
    assert retained["public_topic"] == watch["public_topic"]
