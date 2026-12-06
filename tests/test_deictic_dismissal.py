"""Offline coverage for notice-bound dismissals and atomic interest corrections."""
from __future__ import annotations

import sys
from contextvars import ContextVar
from datetime import timedelta
from types import SimpleNamespace

import pytest

from test_interest_tool import GOAL, SESSION, _pin, foreground  # noqa: F401 - shared fixture

from proactive_pilot import deliveries, leases
from proactive_pilot.clock import SeededClock
from secretary import secretary_responsibilities as responsibilities
from secretary.secretary_conversation import make_pre_llm_hook

OTHER_GOAL = "space weather"
DISMISSAL = "I don't want to see this."
DESTINATION = "telegram:owner"


@pytest.fixture
def two_pins(foreground, monkeypatch):
    store, ctx, call = foreground
    pin, other_pin = _pin(store), _pin(store, OTHER_GOAL)
    monkeypatch.setattr(responsibilities, "time", SimpleNamespace(
        time=lambda: store.clock.now().timestamp(),
    ))
    route = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_CHAT_ID": "owner",
             "HERMES_SESSION_CHAT_TYPE": "dm", "HERMES_SESSION_USER_ID": "owner",
             "HERMES_SESSION_ACTOR_ID": "owner"}
    event = ContextVar("native_event", default=None)
    monkeypatch.setitem(sys.modules, "gateway", SimpleNamespace(session_context=SimpleNamespace(
        bound_session_env=lambda key: route.get(key, ""), bound_turn_origin=lambda: None,
        _SESSION_TURN_EVENT=event,
    )))
    hook = make_pre_llm_hook(ctx)

    def prior_turn():
        hook(platform="telegram", user_message="Thanks.", session_id=SESSION, turn_id="previous")
        _advance(store)

    def emit_notice(goal, *, notice_id="notice-1", destination=DESTINATION,
                    status="emitted-unconfirmed", advance=True):
        message = f"New update about {goal} from today's feed."
        deliveries.record_emission(store, kind="portal-notice", message=message, topic=goal,
                                   notice_id=notice_id, destination=destination, status=status)
        if advance:
            _advance(store)
        return message

    return store, pin, other_pin, prior_turn, emit_notice, event, call


def _advance(store):
    store.clock = SeededClock((store.clock.now() + timedelta(seconds=1)).isoformat())


def test_deictic_with_no_reference_refuses_and_leaves_both_pins(two_pins):
    store, _, _, prior_turn, _, _, call = two_pins
    prior_turn()
    before = leases.lease_state(store)
    result = call(DISMISSAL, platform="telegram")
    assert result["error"] == "deictic_unresolved"
    assert "name the interest" in result["note"]
    assert leases.lease_state(store) == before


def test_deictic_with_one_matching_notice_demotes_only_that_pin(two_pins):
    store, pin, other_pin, prior_turn, emit, _, call = two_pins
    prior_turn()
    emit(GOAL)
    result = call(DISMISSAL, platform="telegram", interest=OTHER_GOAL)
    assert result["lease_ids"] == [pin["id"]]
    records = leases.lease_state(store)["leases"]
    assert records[pin["id"]]["origin"] == "inferred"
    assert records[other_pin["id"]] == other_pin


@pytest.mark.parametrize("newer_notice", [False, True])
def test_stale_notice_reference_is_refused(two_pins, newer_notice):
    store, _, _, prior_turn, emit, _, call = two_pins
    if newer_notice:
        prior_turn()
        emit(GOAL)
        emit(OTHER_GOAL, notice_id="notice-2")
    else:
        emit(GOAL)
        prior_turn()
    before = (store.root / leases.LEASE_FILE).read_bytes()

    result = call(DISMISSAL, platform="telegram", notice_reference="notice-1")

    assert result["error"] == "notice_not_in_reply_context"
    assert (store.root / leases.LEASE_FILE).read_bytes() == before


@pytest.mark.parametrize("quoted", [False, True])
def test_reply_context_reference_demotes_only_that_notice(two_pins, quoted):
    store, pin, other_pin, prior_turn, emit, event, call = two_pins
    prior_turn()
    if quoted:
        quote = emit(GOAL)
        emit(OTHER_GOAL, notice_id="notice-2")
        event.set(SimpleNamespace(reply_to_message_id="delivered-message", reply_to_text=quote, text=DISMISSAL))
        text = f'[Replying to: "{quote}"]\n\n{DISMISSAL}'
    else:
        emit(OTHER_GOAL, notice_id="notice-2")
        emit(GOAL)
        text = DISMISSAL
    result = call(text, platform="telegram", interest="this", notice_reference="notice-1")
    assert result["lease_ids"] == [pin["id"]]
    records = leases.lease_state(store)["leases"]
    assert records[pin["id"]]["origin"] == "inferred"
    assert records[other_pin["id"]] == other_pin


@pytest.mark.parametrize("same_subject", [False, True])
def test_deictic_with_two_candidate_notices_refuses(two_pins, same_subject):
    store, _, _, prior_turn, emit, _, call = two_pins
    prior_turn()
    emit(GOAL, advance=False)
    emit(GOAL if same_subject else OTHER_GOAL, notice_id="notice-2")
    before = leases.lease_state(store)
    assert call(DISMISSAL, platform="telegram")["error"] == "deictic_ambiguous"
    assert leases.lease_state(store) == before


def test_deictic_with_unknown_reference_refuses(two_pins):
    store, pin, _, prior_turn, emit, _, call = two_pins
    prior_turn()
    emit(GOAL)
    before = leases.lease_state(store)
    for turn_id, ref in enumerate(("invented-id", pin["id"])):
        result = call(DISMISSAL, platform="telegram", turn_id=str(turn_id), notice_reference=ref)
        assert result["error"] == "deictic_unresolved"
    assert leases.lease_state(store) == before


def test_named_interest_still_demotes(two_pins):
    store, pin, other_pin, _, _, _, call = two_pins
    result = call(f"I don't want to see {GOAL}.", platform="telegram", notice_reference="unknown")
    assert result["lease_ids"] == [pin["id"]]
    records = leases.lease_state(store)["leases"]
    assert records[pin["id"]]["origin"] == "inferred"
    assert records[other_pin["id"]] == other_pin


@pytest.mark.parametrize("native_reply", [False, True])
def test_unrelated_attachment_dismissal_does_not_touch_a_second_pin(two_pins, native_reply):
    store, _, _, prior_turn, emit, event, call = two_pins
    prior_turn()
    emit(OTHER_GOAL)
    before = leases.lease_state(store)
    text = DISMISSAL
    if native_reply:
        event.set(SimpleNamespace(reply_to_message_id="screenshot-message", reply_to_text="A screenshot",
                                  text=text))
        text = f'[Replying to: "A screenshot"]\n\n{text}'
    else:
        text = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {}}]
    result = call(text, platform="telegram", interest=OTHER_GOAL, notice_reference="notice-1")
    assert result["error"] == ("notice_not_in_reply_context" if native_reply else "deictic_unresolved")
    assert leases.lease_state(store) == before


def test_failed_replacement_leaves_the_original_pin(two_pins):
    store, _, _, _, _, _, call = two_pins
    before = leases.lease_state(store)
    text = f"I don't want to see {GOAL}, look out for everything instead."
    assert not call(text, platform="telegram", replacement="everything")["ok"]
    assert not call(text, platform="telegram", turn_id="omitted-replacement")["ok"]
    assert leases.lease_state(store) == before


@pytest.mark.parametrize("correction", [f"Change {GOAL} to everything.",
                                        f"Watch that stuff instead of {GOAL}.",
                                        f"I'm interested in *, not {GOAL}."])
def test_conversation_correction_cannot_withdraw_without_a_valid_replacement(two_pins, correction):
    store, _, _, _, _, _, call = two_pins
    before = leases.lease_state(store)
    call(correction, platform="telegram")
    assert leases.lease_state(store) == before


def test_native_reply_selects_its_notice_over_recency(two_pins):
    store, pin, other_pin, prior_turn, emit, event, call = two_pins
    quote = emit(GOAL)
    prior_turn()
    emit(OTHER_GOAL, notice_id="notice-2")
    event.set(SimpleNamespace(reply_to_message_id="delivered-message", reply_to_text=quote, text=DISMISSAL))
    result = call(f'[Replying to: "{quote}"]\n\n{DISMISSAL}', platform="telegram", interest="this")
    assert result["lease_ids"] == [pin["id"]]
    assert leases.lease_state(store)["leases"][other_pin["id"]] == other_pin


def test_deictic_notice_subject_mapping_to_multiple_leases_refuses(two_pins):
    store, _, _, prior_turn, emit, _, call = two_pins
    prior_turn()
    leases.upsert_lease(
        store, action="grant", goal=GOAL, source={"kind": "rss", "url": "https://example.com/feed"},
        evidence={"ref": "published:1", "at": store.clock.now()},
        authority={"class": "publisher", "reference": "candy-feed"}, horizon_days=7,
    )
    emit(GOAL)
    before = leases.lease_state(store)
    assert call(DISMISSAL, platform="telegram")["error"] == "interest_ambiguous"
    assert leases.lease_state(store) == before


def test_deictic_notice_without_an_exact_topic_refuses(two_pins):
    store, _, _, prior_turn, _, _, call = two_pins
    prior_turn()
    deliveries.record_emission(store, kind="alert", message=f"New update about {GOAL}.",
                               notice_id="notice-1", destination=DESTINATION)
    _advance(store)
    before = (store.root / leases.LEASE_FILE).read_bytes()

    assert call(DISMISSAL, platform="telegram", notice_reference="notice-1")["error"] == "interest_not_found"
    assert (store.root / leases.LEASE_FILE).read_bytes() == before


@pytest.mark.parametrize("source", ["before_previous_turn", "another_destination", "queued"])
def test_deictic_fallback_requires_a_new_emission_for_this_owner(two_pins, source):
    store, _, _, prior_turn, emit, _, call = two_pins
    if source == "before_previous_turn":
        emit(GOAL)
        prior_turn()
    else:
        prior_turn()
        if source == "another_destination":
            emit(GOAL, destination="telegram:someone-else")
        else:
            emit(GOAL, status="queued")
    before = leases.lease_state(store)
    assert call(DISMISSAL, platform="telegram")["error"] == "deictic_unresolved"
    assert leases.lease_state(store) == before
