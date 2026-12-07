"""Offline regressions for public read provenance and the search journal."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import Mock

import pytest

from test_adopt_source import GOAL, REASON, URL, _grant, env, search_hit
from proactive_pilot import discovery_search as search, leases, publicfeeds
from proactive_pilot.contextsnapshot import CONTEXT_FILE, update_context_entry
from proactive_pilot.planner_observations import PlannerObservationJournal
from proactive_pilot.searchbridge import FakeSearchBridge


def _extract_receipt(env, requested, rows):
    transformed = env.hooks["transform_tool_result"](
        tool_name="web_extract", args={"urls": requested}, status="ok", result={"results": rows})
    return json.loads(transformed)["evidence_receipt"]


def test_extract_argument_is_not_certifiable(env):
    receipt = _extract_receipt(env, [URL], [{"url": URL, "content": "Coastal wind bulletin"}])
    assert search.journaled_read(env.store, receipt) == ({}, set(search.receipt_urls([URL])))
    assert env.adopt(receipt)["status"] == "provenance_not_eligible"
    assert env.calls == []


def test_uncanonicalisable_target_makes_the_receipt_ineligible(env):
    page = "https://wind.example/reports"
    receipt = _extract_receipt(env, [page, "https://wind.example:not-a-port/"], [{
        "url": page, "content": f"[Wind forecast]({URL})",
    }])
    assert search.journaled_read(env.store, receipt, with_reason=True) == (
        {}, set(), "uncanonicalisable_target")
    result = env.adopt(receipt)
    assert result["ok"] is False
    assert result["status"] == result["error_class"] == "provenance_not_eligible"
    assert result["reason"] == "uncanonicalisable_target"
    assert "uncanonicalis" in result["message"].lower()
    assert env.calls == []


def _assert_ineligible(result, reason):
    assert result["ok"] is False
    assert result["status"] == result["error_class"] == "provenance_not_eligible"
    assert reason in result["message"].lower()


@pytest.mark.parametrize("tracking", ["utm_source=portal", "utm=portal", "ref=portal"])
def test_echo_with_tracking_params_is_not_eligible(env, tracking):
    page = "https://wind.example/reports"
    receipt = _extract_receipt(env, [f"{URL}?{tracking}", page], [
        {"url": page, "content": f"[Wind forecast]({URL})"},
    ])
    assert search.journaled_read(env.store, receipt)[0] == {}
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []


@pytest.mark.parametrize("target", [URL + "/", URL.replace("https:", "http:"),
                                    "http://www.wind.example:80/forecast.xml/#today"])
def test_echo_with_trailing_slash_or_scheme_change_is_not_eligible(env, target):
    receipt = _extract_receipt(env, [target], [{
        "url": target, "content": f'<a href="{URL}">Wind forecast</a>',
    }])
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []


def test_returned_page_cannot_certify_a_variant_of_its_own_url(env):
    receipt = _extract_receipt(env, ["https://wind.example/redirect"], [{
        "url": f"{URL}/?utm_source=redirect", "content": f"[Wind forecast]({URL})",
    }])
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []


def test_extract_target_with_encoded_unreserved_character_excludes_its_plain_self_link(env):
    target = "https://wind.example/%66orecast.xml"
    receipt = _extract_receipt(env, [target], [{
        "url": target, "content": f"[Wind forecast]({URL})",
    }])
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []


@pytest.mark.parametrize("target", [
    "https://%77ind.example/forecast.xml",
    "https://wind.example/%2e/forecast.xml",
])
def test_extract_target_with_encoded_host_or_dot_segment_excludes_the_plain_self_link(env, target):
    receipt = _extract_receipt(env, [target], [{
        "url": target, "content": f"[Wind forecast]({URL})",
    }])
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []


def test_search_result_row_matching_its_requested_url_in_encoded_form_is_not_eligible(env):
    encoded = "https://wind.example/%66orecast.xml"
    transformed = env.hooks["transform_tool_result"](
        tool_name="web_search", args={"query": GOAL}, status="ok",
        result={"success": True, "url": URL, "data": {"web": [{"url": encoded}]}})
    receipt = json.loads(transformed)["evidence_receipt"]
    assert search.journaled_read(env.store, receipt)[0] == {}
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []


@pytest.mark.parametrize("encoded", [
    "https://%77ind.example/forecast.xml",
    "https://wind.example/%2e/forecast.xml",
])
def test_search_result_matching_requested_url_in_encoded_host_or_dot_segment_is_not_eligible(env, encoded):
    transformed = env.hooks["transform_tool_result"](
        tool_name="web_search", args={"query": GOAL}, status="ok",
        result={"success": True, "url": URL, "data": {"web": [{"url": encoded}]}})
    receipt = json.loads(transformed)["evidence_receipt"]
    assert search.journaled_read(env.store, receipt)[0] == {}
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []



def test_bare_host_receipt_does_not_grant_its_www_host(env):
    receipt = search_hit(env.store, "https://wind.example/forecast.xml")
    result = env.adopt(receipt, "https://www.wind.example/forecast.xml")

    assert result["ok"] is False
    assert result["status"] == "evidence_unknown"
    assert env.calls == []
    assert leases.lease_state(env.store)["leases"] == {}


def test_iri_target_denies_its_percent_encoded_self_link(env):
    iri = "https://bücher.example/straße"
    encoded = "https://b%C3%BCcher.example/stra%C3%9Fe"
    receipt = _extract_receipt(env, [iri], [{
        "url": encoded, "content": f"[Bulletin]({encoded})",
    }])

    assert search.echo_key(iri) == search.echo_key(encoded)
    _assert_ineligible(env.adopt(receipt, iri), "not independently found")
    assert env.calls == []
    assert leases.lease_state(env.store)["leases"] == {}


@pytest.mark.parametrize("variant", [
    "HTTPS://WWW.WIND.example:443/forecast.xml/?utm_source=portal&FBCLID=1&gclid=2&ref=3&format=atom#top",
    "HTTP://wind.example:80/forecast.xml/?format=atom",
    "https://wind.example/forecast.xml?format=atom&utm_MEDIUM=email",
])
def test_echo_key_normalises_self_link_variants(variant):
    assert search.echo_key(variant) == f"{URL}?format=atom"
    assert search.echo_key("HTTPS://Wind.example:8443/Forecast?format=atom&part=1&part=2") == (
        "https://wind.example:8443/forecast?format=atom&part=1&part=2")


def test_resource_key_keeps_host_and_path_identity_strict():
    bare = "https://wind.example/forecast.xml"
    assert search.resource_key(bare) != search.resource_key(
        "https://www.wind.example/forecast.xml")
    assert search.resource_key(bare) != search.resource_key(
        "https://wind.example/Forecast.xml")
    assert search.resource_key(bare) != search.resource_key(
        "https://wind.example/forecast.xml/")
    assert search.resource_key(bare) != search.resource_key(
        "https://wind.example/other.xml")


def test_unversioned_grant_digest_from_an_older_release_grants_nothing(env):
    legacy = hashlib.sha256(search.resource_key(URL).encode()).hexdigest()
    search._append_journal(env.store.root / search.JOURNAL_NAME, {
        "receipt": "older-release", "outcome": "completed", "route": "native_web_search",
        "url_refs": {legacy: search.SEARCH_RESULT},
    })

    assert search.receipt_urls([URL]) == [f"v2:{legacy}"]
    assert env.adopt("older-release")["status"] == "evidence_unknown"
    assert env.calls == []
    assert leases.lease_state(env.store)["leases"] == {}


def test_resource_key_preserves_the_query_for_a_grant():
    assert search.resource_key("https://wind.example/x?ref=one") != search.resource_key(
        "https://wind.example/x?ref=two")
    assert search.resource_key("https://wind.example/x?b=2&a=1") != search.resource_key(
        "https://wind.example/x?a=1&b=2")


def test_resource_key_preserves_path_case_and_encoded_delimiters():
    assert search.resource_key("https://wind.example/Forecast") != search.resource_key(
        "https://wind.example/forecast")
    assert search.resource_key("https://wind.example/a%2Fb") != search.resource_key(
        "https://wind.example/a/b")
    assert search.resource_key("https://wind.example/?x=a%26b=c") != search.resource_key(
        "https://wind.example/?x=a&b=c")


def test_resource_key_treats_an_empty_path_as_root_and_keeps_a_trailing_slash():
    assert search.resource_key("https://wind.example") == search.resource_key(
        "https://wind.example/")
    assert search.resource_key("https://wind.example/x/") != search.resource_key(
        "https://wind.example/x")


def test_non_utf8_escaped_octet_still_grants_the_observed_url(env):
    url = "https://wind.example/%FF"
    receipt = search_hit(env.store, url)

    assert search.echo_key(url) == url
    assert env.adopt(receipt, url)["status"] == "adopted"
    assert [called for called, _ in env.calls] == [url]


def test_link_found_inside_fetched_content_is_adoptable(env):
    page = "https://wind.example/reports/daily"
    html_link = "https://wind.example/tides.xml"
    receipt = _extract_receipt(env, [page], [{
        "url": page,
        "content": '[Wind forecast](<../forecast.xml>) <a href="/tides.xml">Tides</a> '
                   '<a data-href="/metadata.xml">Metadata</a>',
    }])
    provenance, targets = search.journaled_read(env.store, receipt)
    assert provenance == dict.fromkeys(search.receipt_urls([URL, html_link]), "found_in_content")
    assert targets == set(search.receipt_urls([page]))
    assert env.adopt(receipt)["status"] == "adopted"
    assert [url for url, _ in env.calls] == [URL]


def test_search_result_url_is_adoptable(env):
    transformed = env.hooks["transform_tool_result"](
        tool_name="web_search", args={"query": GOAL}, status="ok",
        result={"success": True, "data": {"web": [{"url": URL}]}})
    receipt = json.loads(transformed)["evidence_receipt"]
    assert search.journaled_read(env.store, receipt) == (
        dict.fromkeys(search.receipt_urls([URL]), "search_result"), set())
    assert env.adopt(receipt)["status"] == "adopted"
    assert [url for url, _ in env.calls] == [URL]


@pytest.mark.parametrize("shape", ["provider_results", "native_results", "top_level_only", "query_arg"])
def test_search_receipt_never_certifies_its_own_query_url(env, shape):
    reported = "http://www.wind.example/forecast.xml/?gclid=123#top"
    other = "https://wind.example/tides.xml"
    rows = [{"url": URL}, {"url": other}]
    body = {"success": True, "url": reported}
    query = GOAL
    if shape == "provider_results":
        body["results"] = rows
    elif shape == "native_results":
        body["data"] = {"web": rows}
    elif shape == "query_arg":
        del body["url"]
        body["data"] = {"web": rows}
        query = reported

    transformed = env.hooks["transform_tool_result"](
        tool_name="web_search", args={"query": query}, status="ok", result=body)
    receipt = json.loads(transformed)["evidence_receipt"]
    refs, excluded = search.journaled_read(env.store, receipt)
    assert excluded == set(search.receipt_urls([URL], for_exclusion=True))
    _assert_ineligible(env.adopt(receipt), "not independently found")
    assert env.calls == []
    if shape == "top_level_only":
        assert refs == {}
    else:
        assert refs == dict.fromkeys(search.receipt_urls([other]), search.SEARCH_RESULT)
        assert env.adopt(receipt, other)["status"] == "adopted"


def _cached_read(env):
    parent = "https://wind.example/parent.xml"
    lease = _grant(env.store, parent)
    policy = {"generic_websites_opt_in": True, "discovery_topics_cap": 0,
              "feed_seed_sources": [{"kind": "rss", "url": parent}]}
    result, = publicfeeds.collect_public_feeds(policy, env.store.clock, store=env.store, fetcher=env.fetch)
    env.calls.clear()
    return lease, result


def test_lapsed_lease_read_is_not_adoption_authority(env):
    lease, result = _cached_read(env)
    receipt = result.items[0]["ref"]
    env.store.clock._now += timedelta(days=7)
    parent = lease["source"]["url"]

    _assert_ineligible(env.adopt(receipt), "source is no longer watched")
    _assert_ineligible(env.adopt(receipt, parent), "source is no longer watched")
    assert env.calls == []
    assert set(leases.lease_state(env.store)["leases"]) == {lease["id"]}

    PlannerObservationJournal(env.store, "owner-local").record([
        {"kind": "feed", "source": result.name, "ref": receipt, "version": "forecast"},
    ])
    notices = importlib.import_module(f"{env.tool.__package__}.secretary_portal_notices")
    observation, = notices._observations_receipt()["observations"]
    assert observation["public_read"] == {"urls": [parent, URL], "evidence_receipt": receipt}


@pytest.mark.parametrize("owner_action", ["withdraw", "dismiss"])
def test_withdrawn_lease_read_is_not_adoption_authority(env, owner_action):
    lease, result = _cached_read(env)
    if owner_action == "withdraw":
        leases.record_owner_interest(env.store, goal=GOAL, reference="owner-withdrawal", withdraw=True)
    else:
        leases.dismiss_interest(env.store, goal=GOAL, reference="owner-dismissal")

    _assert_ineligible(env.adopt(result.items[0]["ref"]), "source is no longer watched")
    assert env.calls == []
    assert set(leases.lease_state(env.store)["leases"]) == {lease["id"]}


def test_active_lease_read_is_still_eligible(env):
    lease, result = _cached_read(env)
    receipt = result.items[0]["ref"]
    assert env.adopt(receipt, lease["source"]["url"])["status"] == "already_watched"
    assert env.adopt(receipt)["status"] == "adopted"
    assert [url for url, _ in env.calls] == [URL]


def test_lease_that_expires_during_probe_cannot_authorize_adoption(env, monkeypatch):
    lease, result = _cached_read(env)
    probe = publicfeeds.probe_public_source

    def probe_then_expire(*args, **kwargs):
        probed = probe(*args, **kwargs)
        env.store.clock._now += timedelta(days=7)
        return probed

    monkeypatch.setattr(publicfeeds, "probe_public_source", probe_then_expire)
    _assert_ineligible(env.adopt(result.items[0]["ref"]), "source is no longer watched")
    assert set(leases.lease_state(env.store)["leases"]) == {lease["id"]}


def test_lease_that_expires_while_the_writer_waits_cannot_authorize_adoption(env, monkeypatch):
    lease, result = _cached_read(env)
    writer = leases._writer

    @contextmanager
    def expire_then_lock(store):
        env.store.clock._now += timedelta(days=7)
        with writer(store) as opened:
            yield opened

    monkeypatch.setattr(leases, "_writer", expire_then_lock)
    _assert_ineligible(env.adopt(result.items[0]["ref"]), "source is no longer watched")
    assert [url for url, _ in env.calls] == [URL]
    assert set(leases.lease_state(env.store)["leases"]) == {lease["id"]}


def test_privately_shared_url_cannot_be_adopted_via_extract(env):
    private_url = "https://wind.example/owner-bulletin.xml"
    page = "https://wind.example/reports"
    update_context_entry(env.store, {"kind": "note", "text": f"Read {private_url}",
                                     "source": "user-stated"}, env.store.clock.now())
    receipt = _extract_receipt(env, [page, {"href": "https://WIND.example:443/owner-bulletin.xml#now"}], [
        {"url": page, "content": f"[Owner bulletin]({private_url})"},
        {"url": "https://wind.example/redirect", "content": f"[Owner bulletin]({private_url})"},
    ])
    result = env.adopt(receipt, private_url)
    assert result["status"] == result["error_class"] == "provenance_not_eligible"
    assert "a link someone sent must be named by the owner" in result["message"].lower()
    assert private_url not in (env.store.root / search.JOURNAL_NAME).read_text()
    assert not leases.lease_state(env.store)["leases"]
    assert env.calls == []


def test_legacy_extract_receipts_are_ineligible_and_legacy_search_receipts_still_work(env):
    path = env.store.root / search.JOURNAL_NAME
    refs = search.receipt_urls([URL])
    search._append_journal(path, {"receipt": "old-extract", "outcome": "completed",
                                  "route": "web_extract", "url_refs": refs})
    search._append_journal(path, {"receipt": "old-search", "outcome": "pending", "route": "provided_bridge"})
    search._append_journal(path, {"receipt": "old-search", "outcome": "completed", "url_refs": refs})
    assert env.adopt("old-extract")["status"] == "provenance_not_eligible"
    assert env.calls == []
    assert env.adopt("old-search")["status"] == "adopted"


@pytest.mark.parametrize("route", ["web_search", "web_extract"])
def test_older_hook_receipts_without_exclusions_are_ineligible(env, route):
    search._append_journal(env.store.root / search.JOURNAL_NAME, {
        "receipt": "old-hook", "outcome": "completed", "route": route,
        "url_refs": dict.fromkeys(search.receipt_urls([URL]), search.SEARCH_RESULT),
    })
    _assert_ineligible(env.adopt("old-hook"), "not independently found")
    assert env.calls == []


@pytest.mark.parametrize("missing", ["host_getter", "execution_id", "owned_job"])
def test_missing_execution_attestation_refuses_rather_than_sharing_a_counter(env, monkeypatch, missing):
    review = importlib.import_module(f"{env.tool.__package__}.secretary_review_sources")
    monkeypatch.setattr(review, "Clock", lambda: env.store.clock)
    review.register_tool(env.ctx)
    lease_id = env.adopt(search_hit(env.store, URL))["lease_id"]
    env.store.clock._now += timedelta(days=12)
    candidate = "https://wind.example/waves.xml"
    receipt = search_hit(env.store, candidate)
    path = env.store.root / leases.LEASE_FILE
    before = path.read_bytes()
    env.calls.clear()

    if missing == "host_getter":
        del env.ctx.current_cron_execution
    elif missing == "execution_id":
        del env.execution.execution_id
    else:
        env.execution.job_id = "different-job"

    refusal = {"ok": False, "status": "unattested_execution", "error_class": "unattested_execution"}
    assert env.adopt(receipt, candidate, session_id="owner-session") == refusal
    assert json.loads(env.handlers[review.RENEW_NAME](
        {"lease_id": lease_id, "observation": REASON}, session_id="owner-session")) == refusal
    assert env.calls == []
    assert path.read_bytes() == before


def test_corrupt_context_snapshot_refuses_the_search(env, monkeypatch):
    tool = importlib.import_module(f"{env.tool.__package__}.secretary_discovery_search")
    tool.register_tool(env.ctx)
    (env.store.root / CONTEXT_FILE).write_text('{"entries":')
    build_bridge = Mock(side_effect=AssertionError("unexpected search dispatch"))
    monkeypatch.setattr(search, "build_native_bridge", build_bridge)

    result = json.loads(env.handlers[tool.TOOL_NAME]({"query": GOAL, "purpose": "discovery"}))
    assert result == {"outcome": "skipped", "results": [], "error_class": "context_unavailable"}
    assert not (env.store.root / search.JOURNAL_NAME).exists()
    build_bridge.assert_not_called()


def test_torn_journal_tail_is_repaired_or_refused(env):
    path = env.store.root / search.JOURNAL_NAME
    earlier = search_hit(env.store, URL)
    before = path.read_bytes()
    run_id = env.execution.execution_id
    receipt = hashlib.sha256(run_id.encode()).hexdigest()
    with path.open("ab") as journal:
        journal.write(f'{{"receipt": "{receipt}", "query": "'.encode() + b"x" * 5000 + b"\xc3")
    assert search.journaled_read(env.store, earlier)[0] == dict.fromkeys(search.receipt_urls([URL]), "search_result")
    assert len(search.recent_searches(env.store)) == 1
    bridge = FakeSearchBridge(default={"success": True, "data": {"web": []}})

    result = search._run_search(GOAL, store=env.store, route=bridge, limit=5,
                                purpose="research", run_id=run_id)
    assert result["outcome"] == "completed"
    assert bridge.calls == [GOAL]
    current = path.read_bytes()
    assert current.startswith(before)
    rows = [json.loads(line) for line in current.splitlines()]
    assert [(row["receipt"], row["outcome"]) for row in rows] == [
        (earlier, "pending"), (earlier, "completed"), (receipt, "pending"), (receipt, "completed"),
    ]


def test_first_journal_write_syncs_the_parent_directory(env, monkeypatch):
    parent = env.store.root.stat()
    fsync = os.fsync
    parent_syncs = []

    def track_fsync(fd):
        file = os.fstat(fd)
        if (file.st_dev, file.st_ino) == (parent.st_dev, parent.st_ino):
            parent_syncs.append(True)
        fsync(fd)

    monkeypatch.setattr(search.os, "fsync", track_fsync)
    search_hit(env.store, URL)
    search_hit(env.store, URL)
    assert parent_syncs == [True]
