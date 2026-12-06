"""Offline coverage for remembered owner-facing alert text."""
from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import paths
from proactive_pilot import alertrefs, deliveries, main, tentative
from proactive_pilot.clock import SeededClock
from secretary import secretary_conversation as conversation

STAMP = "2026-12-06T10:00:00+00:00"


class MemoryState(dict):
    set = dict.__setitem__


def test_alert_context_includes_bounded_said_text():
    state = MemoryState()
    message = "Meeting\n\tstarts  soon. " + "x" * 260
    row = alertrefs.remember_alert(
        state, signature="meeting", kind="calendar", destination="telegram:owner",
        emitted_at=STAMP, message=message)
    line, = alertrefs.alert_context(state)
    expected = ("Meeting starts soon. " + "x" * 260)[:240]
    assert row["said"] == expected
    assert line.startswith(f'{row["ref"]} kind=calendar said="{expected}" candidate=')
    assert f" destination=telegram:owner emitted_at={STAMP}" in line
    assert line.splitlines() == [line]
    assert len(line) <= 400

    crowded = alertrefs.remember_alert(
        state, signature="crowded", kind="calendar", destination="d" * 128,
        candidate_refs=[{"ref": "c" * 128, "version": "v" * 64}] * 3,
        emitted_at=STAMP, message='"' * 240)
    line, = alertrefs.alert_context(state, ref=crowded["ref"])
    head, _, quoted = line.partition(" said=")
    said, end = json.JSONDecoder().raw_decode(quoted)
    assert head == f'{crowded["ref"]} kind=calendar'
    assert said and crowded["said"].startswith(said)
    assert quoted[end:].startswith(" candidate=")
    assert f" destination={crowded['destination']} emitted_at={STAMP}" in line
    assert len(line) <= 400


def test_alert_context_omits_said_for_legacy_rows():
    state = MemoryState({alertrefs.STATE_KEY: [{
        "ref": "sec-123456abcdef", "kind": "calendar",
        "candidates": [{"ref": "evt:42", "version": "v1"}],
        "destination": "telegram:owner", "emitted_at": STAMP,
    }]})
    assert alertrefs.alert_context(state) == [
        "sec-123456abcdef kind=calendar candidate=evt:42@v1 "
        f"destination=telegram:owner emitted_at={STAMP} delivery=emitted-unconfirmed"
    ]


def test_alert_context_strips_control_and_quotes():
    state = MemoryState()
    short_url = "https://example.test/info"
    long_url = "https://example.test/" + "z" * 140
    row = alertrefs.remember_alert(
        state, signature="quote", kind="reminder",
        message=f'\x00Bring\x1b  "notes"\u0085from \\draft\u202e\n{long_url}\t{short_url}')
    line, = alertrefs.alert_context(state)
    assert row["said"] == f'Bring "notes" from \\draft {short_url}'
    assert rf' said="Bring \"notes\" from \\draft {short_url}" candidate=' in line
    assert "https://example.test/zzz" not in line


def test_remember_alert_never_raises_on_bad_message(monkeypatch, capsys):
    class BadMessage:
        def __str__(self):
            raise AssertionError("must not stringify message payloads")

    state = MemoryState()
    args = SimpleNamespace(native_ctx=SimpleNamespace(state=state))
    clock = SeededClock(STAMP, timezone_name="UTC")
    policy = {"preparation_scopes": ["conversation"]}
    monkeypatch.setattr(tentative, "claim_notice", Mock(return_value={"artifact_ref": "draft"}))
    monkeypatch.setattr(tentative, "index_lock", lambda: nullcontext(True))
    monkeypatch.setattr(tentative, "mark_notice", Mock())

    for bad in (None, BadMessage(), "x" * 1201, " \t\x00"):
        def remember_bad_message(facade, *, message, **kwargs):
            assert message.startswith("A private tentative portal draft")
            return alertrefs.remember_alert(facade, message=bad, **kwargs)

        monkeypatch.setattr(main, "remember_alert", remember_bad_message)
        state.clear()
        result = main._maybe_emit_tentative_notice(args, Mock(), {}, policy, clock, True, "")
        row, = state[alertrefs.STATE_KEY]
        assert "said" not in row
        assert result == 0
        assert capsys.readouterr().out.endswith(f' Reference {row["ref"]}.\n')


def test_hook_context_mentions_said_when_present(monkeypatch, tmp_path):
    state = MemoryState()
    ctx = SimpleNamespace(state=state)
    monkeypatch.setattr(paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(deliveries, "summary_since", Mock(return_value={
        "count": 1, "newest": STAMP,
    }))
    hook = conversation.make_pre_llm_hook(ctx)
    kwargs = {"platform": "telegram", "user_message": "Why this reminder?",
              "session_id": "s1", "is_first_turn": True}
    alertrefs.remember_alert(
        state, signature="reminder", kind="reminder", destination="telegram:owner",
        emitted_at=STAMP, message='Bring "notes" to the meeting.')
    context = hook(**kwargs)["context"]
    assert '[Proactive Secretary context]' in context
    assert r'kind=reminder said="Bring \"notes\" to the meeting."' in context
    assert "Recent proactive notices in this profile: 1 delivered" in context
    assert "hermes secretary deliveries" not in context

    alertrefs.remember_alert(state, signature="newer", kind="reminder", emitted_at=STAMP)
    context = hook(**kwargs)["context"]
    assert 'said="' in context  # The older alert still has text.
    assert "hermes secretary deliveries --since" in context
