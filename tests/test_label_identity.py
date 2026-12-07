"""Offline coverage for canonical interest labels across owner controls."""
from __future__ import annotations

import pytest

from test_interest_tool import SESSION, _pin, foreground  # noqa: F401 - shared fixture

from proactive_pilot import leases, legacy_topics
from proactive_pilot.discovery_search import SearchInputError, prepare_query
from secretary.secretary_conversation import make_pre_llm_hook


def test_interest_identity_keeps_numbers_words_and_case():
    identity = leases.interest_identity
    alias = leases.interest_alias
    assert identity('  “Apollo　11  News!”  ') == "Apollo 11 News"
    assert alias('  “Apollo　11  News!”  ') == "apollo 11 news"
    assert identity("'Straße \t 9 updates'.") == "Straße 9 updates"
    assert alias("'Straße \t 9 updates'.") == "straße 9 updates"
    assert alias("Straße 9 updates") != alias("Strasse 9 updates")
    assert identity("Apollo 11 news") != identity("Apollo news")


def test_stop_watching_the_right_pin_of_two_similar_labels(foreground):
    store, ctx, _ = foreground
    result = legacy_topics.migrate_topics(store, config={"topics": ["Apollo 11 news", "Apollo news"]})
    assert len(result["migrated"]) == 2
    numbered, plain = sorted(leases.lease_state(store)["leases"].values(), key=lambda row: row["goal"])

    hook = make_pre_llm_hook(ctx)
    hook(platform="cli", user_message="Stop watching Apollo 11 news.",
         session_id=SESSION, turn_id="stop-numbered")

    rows = leases.lease_state(store)["leases"]
    assert rows[numbered["id"]]["lapse_reason"] == "owner_correction"
    assert rows[numbered["id"]]["goal"] == "Apollo 11 news"
    assert rows[plain["id"]] == plain


def test_named_tool_dismissal_keeps_similar_pin(foreground):
    store, _, call = foreground
    numbered = _pin(store, "Apollo 11 News")
    plain = _pin(store, "Apollo News")

    result = call("I don't want to see “APOLLO 11 news!”.", interest="apollo 11 news")

    assert result["lease_ids"] == [numbered["id"]]
    rows = leases.lease_state(store)["leases"]
    assert rows[numbered["id"]]["origin"] == "inferred"
    assert rows[numbered["id"]]["goal"] == "Apollo 11 News"
    assert rows[plain["id"]] == plain


def test_sanitised_only_target_refuses_in_tool_and_conversation(foreground):
    store, ctx, call = foreground
    _pin(store, "Apollo news")
    before = (store.root / leases.LEASE_FILE).read_bytes()

    text = "I don't want to see Apollo 11 news."
    assert call(text, interest="Apollo news")["error"] == "interest_not_found"
    assert call(text, interest="Apollo 11 news", turn_id="exact")["error"] == "interest_not_found"
    hook = make_pre_llm_hook(ctx)
    result = hook(platform="cli", user_message="Stop watching Apollo 11 news.",
                  session_id=SESSION, turn_id="stop")
    assert "interest_not_found" in result["context"]
    assert (store.root / leases.LEASE_FILE).read_bytes() == before


def test_migrated_single_word_label_is_manageable_and_not_searchable(foreground):
    store, _, call = foreground
    result = legacy_topics.migrate_topics(store, config={"topics": ["Astronomy"]})
    assert len(result["migrated"]) == 1
    pin, = leases.lease_state(store)["leases"].values()
    selection = leases.LeaseSelection(store, store.clock.now())
    assert pin["goal"] == "Astronomy"
    assert selection.goal_status("astronomy") is True
    assert selection.pinned_interests == []
    with pytest.raises(SearchInputError, match="too_few_public_words"):
        prepare_query(pin["goal"], purpose="approved_interest")

    result = call("I don't want to see astronomy.", interest="Astronomy")
    assert result["lease_ids"] == [pin["id"]]
    assert leases.lease_state(store)["leases"][pin["id"]]["origin"] == "inferred"
    result = call("Can you watch astronomy again?", action="keep", interest="Astronomy", turn_id="keep")
    assert result["lease_ids"] == [pin["id"]]
    restored = leases.lease_state(store)["leases"][pin["id"]]
    assert (restored["origin"], restored["goal"]) == ("owner", "Astronomy")


def test_ambiguous_target_refuses_and_mutates_nothing(foreground):
    store, ctx, call = foreground
    pin = _pin(store, "Apollo 11 news")
    data = store.load(leases.LEASE_FILE, {}, strict=True)
    duplicate = {**pin, "id": "lease_old", "goal": "“Apollo 11 news”."}
    data["leases"][duplicate["id"]] = duplicate
    store.save(leases.LEASE_FILE, data)
    before = (store.root / leases.LEASE_FILE).read_bytes()

    assert call("I don't want to see Apollo 11 news.", interest=pin["goal"])["error"] == "interest_ambiguous"
    assert call("Can you watch Apollo 11 news again?", action="keep", interest=pin["goal"],
                turn_id="keep")["error"] == "interest_ambiguous"
    hook = make_pre_llm_hook(ctx)
    result = hook(platform="cli", user_message="Stop watching Apollo 11 news.",
                  session_id=SESSION, turn_id="stop")
    assert "interest_ambiguous" in result["context"]
    assert (store.root / leases.LEASE_FILE).read_bytes() == before


def test_import_deduplicates_canonical_labels(foreground):
    store, _, _ = foreground
    result = legacy_topics.migrate_topics(
        store, config={"topics": ["Apollo 11 News", "“APOLLO 11 news!”.", "Apollo News"]})
    assert [entry["topic"] for entry in result["migrated"]] == ["Apollo 11 News", "Apollo News"]
    assert [entry["reason"] for entry in result["skipped"]] == ["duplicate"]
    assert leases.lease_state(store)["pinned"] == 2


def test_meaning_bearing_punctuation_is_part_of_the_identity():
    canonical = leases.canonical_interest_label
    assert canonical("Learning C#") == "learning c#"
    assert canonical("Learning C") == "learning c"
    assert canonical("Learning C#") != canonical("Learning C")
    assert canonical("node.js") == "node.js"
    assert canonical("C++") == "c++"
    assert canonical("AT&T") == "at&t"
    assert canonical("snake_case-name 42") == "snake_case-name 42"
    assert canonical("Learning C#.") == "learning c#"


def test_leading_dot_is_kept_when_it_begins_a_name():
    canonical = leases.canonical_interest_label
    variant = leases.canonical_interest_variant
    assert canonical("Learning .NET") == "learning .net"
    assert variant("Learning .NET") == "learning .net"
    assert variant("Learning .NET.") == "learning .net"
    assert variant("Learning NET") == "learning net"
    assert variant("Learning .NET") != variant("Learning NET")
    assert variant("node.js") == "node.js"
    assert variant("Learning C#.") == "learning c#"


@pytest.mark.parametrize(("first", "second"), [
    ("Learning .NET", "Learning NET"),
    ("Learning NET", "Learning .NET"),
])
def test_leading_dot_pin_identity_is_distinct_in_either_order(foreground, first, second):
    store, _, _ = foreground
    first_pin = _pin(store, first)
    second_pin = _pin(store, second)

    assert first_pin["id"] != second_pin["id"]
    rows = leases.lease_state(store)["leases"]
    assert {rows[first_pin["id"]]["goal"], rows[second_pin["id"]]["goal"]} == {first, second}


def test_dismissing_absent_dot_net_leaves_the_net_pin_unchanged(foreground):
    store, _, call = foreground
    net = _pin(store, "Learning NET")
    before = (store.root / leases.LEASE_FILE).read_bytes()

    text = "I don't want to see Learning .NET."
    result = call(text, interest="Learning .NET")

    assert result["error"] == "interest_not_found"
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    assert leases.lease_state(store)["leases"][net["id"]] == net



def test_dismissing_plain_c_with_only_csharp_stored_refuses_and_changes_nothing(foreground):
    store, ctx, call = foreground
    pin = _pin(store, "Learning C#")
    before = (store.root / leases.LEASE_FILE).read_bytes()

    result = call("I don't want to see Learning C.", interest="Learning C", turn_id="plain-c")
    assert result["error"] == "interest_not_found"
    assert (store.root / leases.LEASE_FILE).read_bytes() == before

    hook = make_pre_llm_hook(ctx)
    result = hook(platform="cli", user_message="Stop watching Learning C.",
                  session_id=SESSION, turn_id="stop-plain-c")
    assert "interest_not_found" in result["context"]
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    assert leases.lease_state(store)["leases"][pin["id"]] == pin


def test_c_and_csharp_pins_coexist_and_are_individually_addressable(foreground):
    store, _, call = foreground
    plain = _pin(store, "Learning C")
    sharp = _pin(store, "Learning C#")
    assert len(leases.lease_state(store)["leases"]) == 2

    result = call("I don't want to see Learning C.", interest="Learning C", turn_id="dismiss-c")
    assert result["lease_ids"] == [plain["id"]]
    rows = leases.lease_state(store)["leases"]
    assert rows[plain["id"]]["origin"] == "inferred"
    assert rows[sharp["id"]] == sharp

    result = call("I don't want to see Learning C#.", interest="Learning C#",
                  turn_id="dismiss-csharp")
    assert result["lease_ids"] == [sharp["id"]]
    rows = leases.lease_state(store)["leases"]
    assert rows[plain["id"]]["origin"] == "inferred"
    assert rows[sharp["id"]]["origin"] == "inferred"


def test_import_preserves_a_genuine_c_and_csharp_pair(foreground):
    store, _, _ = foreground
    result = legacy_topics.migrate_topics(
        store, config={"topics": ["Learning C", "Learning C#"]})
    assert [entry["topic"] for entry in result["migrated"]] == ["Learning C", "Learning C#"]
    assert result["skipped"] == []
    assert leases.lease_state(store)["pinned"] == 2


def test_sentence_punctuation_the_owner_adds_still_matches(foreground):
    store, _, call = foreground
    pin = _pin(store, "Learning C#")
    result = call("I don't want to see Learning C#!", interest="Learning C#.",
                  turn_id="trailing-punctuation")
    assert result["lease_ids"] == [pin["id"]]

    pin = leases.record_owner_interest(
        store, goal="Learning C#", reference="conversation:repin")[0]
    result = call("I don't want to see Learning C#...", interest="Learning C#",
                  turn_id="trailing-punctuation-again")
    assert result["lease_ids"] == [pin["id"]]


def test_internal_punctuation_is_never_a_label_variant(foreground):
    store, _, call = foreground
    stored = _pin(store, "Model A B")
    before = (store.root / leases.LEASE_FILE).read_bytes()

    assert leases.canonical_interest_variant("Model A:B") == "model a:b"
    assert leases.canonical_interest_variant("Model A:B.") == "model a:b"

    result = call("I don't want to see Model A:B.", interest="Model A:B",
                  turn_id="internal-colon")
    assert result["error"] == "interest_not_found"
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    assert leases.lease_state(store)["leases"][stored["id"]] == stored


def test_content_folding_never_matches_an_interest(foreground):
    store, ctx, call = foreground
    sharp = _pin(store, "Learning Maße")
    ligature = _pin(store, "Learning ﬁle")
    before = (store.root / leases.LEASE_FILE).read_bytes()

    assert leases.interest_identity("Learning Maße") == "Learning Maße"
    assert leases.interest_identity("Learning ﬁle") == "Learning ﬁle"
    assert leases.interest_alias("Learning Maße") != leases.interest_alias("Learning Masse")
    assert leases.interest_alias("Learning ﬁle") != leases.interest_alias("Learning file")

    assert call("I don't want to see Learning Masse.", interest="Learning Masse",
                turn_id="folding-masse")["error"] == "interest_not_found"
    assert call("I don't want to see Learning file.", interest="Learning file",
                turn_id="folding-ligature")["error"] == "interest_not_found"
    hook = make_pre_llm_hook(ctx)
    result = hook(platform="cli", user_message="Stop watching Learning Masse.",
                  session_id=SESSION, turn_id="stop-masse")
    assert "interest_not_found" in result["context"]
    assert (store.root / leases.LEASE_FILE).read_bytes() == before
    rows = leases.lease_state(store)["leases"]
    assert rows[sharp["id"]] == sharp
    assert rows[ligature["id"]] == ligature


def test_case_only_target_matches_by_alias_and_is_labelled(foreground):
    store, _, call = foreground
    pin = _pin(store, "Learning NET")

    result = call("I don't want to see learning NET.", interest="learning NET",
                  turn_id="case-only")

    assert result["lease_ids"] == [pin["id"]]
    assert result["match"] == result["matched_by"] == "alias"
    row = leases.lease_state(store)["leases"][pin["id"]]
    assert row["goal"] == "Learning NET"
    assert row["origin"] == "inferred"


def test_case_variant_creation_reports_the_existing_pin(foreground):
    store, _, call = foreground
    pin = _pin(store, "Learning NET")

    result = call("Can you watch learning NET again?", action="keep",
                  interest="learning NET", turn_id="case-creation")

    assert result["lease_ids"] == [pin["id"]]
    assert result["lease_id"] == pin["id"]
    assert "already watching Learning NET, matched by case" in result["message"]
    assert list(leases.lease_state(store)["leases"]) == [pin["id"]]


def test_nfc_keeps_compatibility_content_distinct(foreground):
    canonical = leases.canonical_interest_label
    assert canonical("Learning m²") == "learning m²"
    assert canonical("Learning m2") == "learning m2"
    assert canonical("Learning m²") != canonical("Learning m2")

    store, _, _ = foreground
    superscript = _pin(store, "Learning m²")
    plain = _pin(store, "Learning m2")
    assert superscript["id"] != plain["id"]
    rows = leases.lease_state(store)["leases"]
    assert rows[superscript["id"]]["goal"] == "Learning m²"
    assert rows[plain["id"]]["goal"] == "Learning m2"


def test_variant_match_never_overrides_an_exact_match_for_another_pin(foreground):
    store, _, call = foreground
    punctuated = _pin(store, "Learning, C#")
    plain = _pin(store, "Learning C#")

    result = call("I don't want to see Learning, C#.", interest="Learning, C#",
                  turn_id="exact-wins")
    assert result["lease_ids"] == [punctuated["id"]]
    rows = leases.lease_state(store)["leases"]
    assert rows[punctuated["id"]]["origin"] == "inferred"
    assert rows[plain["id"]] == plain
