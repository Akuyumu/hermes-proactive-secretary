"""Offline tests for recording interest changes from the owner's current turn."""
from __future__ import annotations

import json
import socket
import sys
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import paths
from proactive_pilot import leases
from proactive_pilot.clock import SeededClock
from proactive_pilot.state import StateStore
from secretary import secretary_interest_tool as tool
from secretary.secretary_conversation import make_pre_llm_hook
from secretary.secretary_responsibilities import latest_turn

GOAL = "gummy bears"
SESSION = "owner-session"


@pytest.fixture
def foreground(tmp_path, monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("interest operations must not use the network")

    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr(socket, "create_connection", reject)
    store = StateStore(tmp_path / "var", SeededClock("2026-12-01T00:00:00+00:00"))
    monkeypatch.setattr(paths, "state_dir", lambda: store.root)
    monkeypatch.setattr("proactive_pilot.clock.Clock", lambda: store.clock)
    saved = {}
    ctx = SimpleNamespace(state=SimpleNamespace(get=saved.get, set=saved.__setitem__))
    hook = make_pre_llm_hook(ctx)
    host_turn = ContextVar("host_turn", default="")
    monkeypatch.setitem(sys.modules, "approval.context", SimpleNamespace(_approval_turn_id=host_turn))
    handler = tool.tool_handler(ctx)

    def call(text, *, action="dismiss", interest=GOAL, turn_id="turn-1", platform="cli", **params):
        hook(platform=platform, user_message=text, session_id=SESSION, turn_id=turn_id)
        token = host_turn.set(turn_id)
        try:
            return json.loads(handler({"action": action, "interest": interest, **params},
                                      session_id=SESSION))
        finally:
            host_turn.reset(token)

    return store, ctx, call


def _pin(store, goal=GOAL):
    return leases.record_owner_interest(store, goal=goal, reference="conversation:first")[0]


@pytest.mark.parametrize("request_text", ["Can you look out for gummy bears again?",
                                         "Please watch gummy bears again."])
def test_reasking_pins_the_interest_again(foreground, request_text):
    store, ctx, call = foreground
    pin = _pin(store)
    result = call("I don’t wanna see this.")
    assert result["error"] == "deictic_unresolved"
    assert leases.lease_state(store)["leases"][pin["id"]] == pin

    result = call("I don’t wanna see gummy bears.", turn_id="named-dismissal")
    assert result["status"] == "dismissed"
    assert result["lease_ids"] == [pin["id"]]
    demoted = leases.lease_state(store)["leases"][pin["id"]]
    assert demoted["origin"] == "inferred"
    assert demoted["demoted_by"] == latest_turn(ctx, session_id=SESSION)["ref"]
    assert demoted["status"] == "active"

    result = call(request_text, action="keep", turn_id="turn-2")
    assert result["status"] == "kept"
    assert result["lease_ids"] == [pin["id"]]
    assert set(leases.lease_state(store)["leases"]) == {pin["id"]}
    restored = leases.lease_state(store)["leases"][pin["id"]]
    assert restored["origin"] == "owner"
    assert restored["authority"]["reference"] == latest_turn(ctx, session_id=SESSION)["ref"]
    assert restored["granted_at"] == pin["granted_at"]
    assert restored["demoted_at"] == demoted["demoted_at"]
    assert restored["demoted_by"] == demoted["demoted_by"]
    assert not leases.sweep_expired(store, now=store.clock.now() + timedelta(days=365))


def test_thanks_and_silence_do_not_demote(foreground):
    store, _, call = foreground
    pin = _pin(store)
    assert call("", turn_id="empty")["error"] == "no_owner_message"
    for turn_id, reply in enumerate(("Thanks!", "Got it.", "Can you check my calendar?",
                                     "I don't want to see shipping prices.")):
        assert not call(reply, turn_id=str(turn_id))["ok"]
    assert leases.lease_state(store)["leases"][pin["id"]] == pin

    assert call("Please stop showing me gummy bears.", turn_id="dismiss")["ok"]
    before = leases.lease_state(store)
    assert call("", turn_id="silent-after-dismissal")["error"] == "no_owner_message"
    assert leases.lease_state(store) == before


@pytest.mark.parametrize("reply", ["Later 20", "Snooze this", "Don't show me this until tomorrow.",
                                   "I don't want to see this for now.", "Not now, thanks."])
def test_snooze_is_not_a_dismissal(foreground, reply):
    store, _, call = foreground
    pin = _pin(store)
    assert not call(reply)["ok"]
    assert leases.lease_state(store)["leases"][pin["id"]] == pin


def test_dismissal_of_unknown_interest_does_not_create_one(foreground):
    store, _, call = foreground
    _pin(store)
    before = leases.lease_state(store)
    assert call("I don't want to see sour candy.", interest="sour candy")["error"] == "interest_not_found"
    assert call("Can you watch sour candy again?", action="keep", interest="sour candy",
                turn_id="unknown-keep")["error"] == "interest_not_found"
    assert call("Don't show me this.", interest="  ", turn_id="empty-interest")["error"] == "invalid_interest"
    assert leases.lease_state(store) == before


def test_keep_request_phrased_as_a_question_is_refused(foreground):
    store, _, call = foreground
    pin = _pin(store, "coastal wind")
    leases.demote_pin(store, goal=pin["goal"], reference="owner:dismiss")
    before = (store.root / leases.LEASE_FILE).read_bytes()

    result = call("I'm interested in coastal wind?", action="keep", interest="coastal wind")

    assert result["error"] == "no_owner_keep_request"
    assert (store.root / leases.LEASE_FILE).read_bytes() == before


def test_dismissal_lapses_an_inferred_interest_and_accepts_a_named_replacement(foreground):
    store, ctx, call = foreground
    source = {"kind": "rss", "url": "https://example.com/feed.xml"}
    lease = leases.upsert_lease(
        store, action="grant", goal=GOAL, source=source,
        evidence={"ref": "published:1", "at": store.clock.now()},
        authority={"class": "publisher", "reference": "candy-feed"}, horizon_days=7,
    )
    text = "I don't want to see gummy bears, look out for sour candy instead."
    assert call(text, replacement="jelly beans")["error"] == "replacement_not_named"
    assert leases.lease_state(store)["leases"][lease["id"]] == lease
    assert call(text, replacement="sour candy", turn_id="replacement")["ok"]
    state = leases.lease_state(store)
    assert (state["active"], state["pinned"], state["lapsed"]) == (1, 1, 1)
    assert state["revision"] == lease["revision"] + 1
    reference = latest_turn(ctx, session_id=SESSION)["ref"]
    old = state["leases"][lease["id"]]
    new = next(row for row in state["leases"].values() if row["origin"] == "owner")
    assert old["dismissed_by"] == new["authority"]["reference"] == reference
    assert old["evidence"] == lease["evidence"]
    assert new["goal"] == "sour candy"


def test_tool_schema_and_description_state_the_dismissal_rule():
    registered = []
    ctx = SimpleNamespace(register_tool=lambda *args, **kwargs: registered.append(args))
    assert tool.register_tool(ctx) == {"interest_tool": True}
    [(name, toolset, schema, _)] = registered
    assert schema["name"] == name == "secretary_interest"
    assert toolset == "secretary"
    description = schema["description"].lower()
    assert all(word in description for word in (
        "only", "owner", "asks for it again", "acknowledgement", "thanks", "silence", "snooze",
    ))
    parameters = schema["parameters"]
    assert parameters["required"] == ["action", "interest"]
    assert parameters["properties"]["action"]["enum"] == ["keep", "dismiss"]
    assert parameters["properties"]["interest"]["maxLength"] == 120
    assert set(parameters["properties"]) == {"action", "interest", "replacement", "notice_reference"}
