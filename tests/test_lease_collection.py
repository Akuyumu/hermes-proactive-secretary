"""Offline collection and reconciliation tests using a seeded clock."""
from __future__ import annotations

import json
import socket
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proactive_pilot import adaptive, discovery, interestproposal, leases, publicfeeds, watchstore
from proactive_pilot.clock import SeededClock
from proactive_pilot.state import StateStore

GOAL = "coastal wind forecasts"
ACTIVE = "https://wind.example/active.xml"
LAPSED = "https://wind.example/lapsed.xml"
POLICY = {"generic_websites_opt_in": True, "discovery_topics_cap": 0,
          "feed_max_sources_per_run": 4, "adaptive_fetch_max_sources_per_run": 4}


@pytest.fixture
def store(tmp_path, monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr(socket, "create_connection", reject)
    return StateStore(tmp_path / "var", SeededClock("2026-12-01T00:00:00+00:00"))


def advance(store, **delta):
    store.clock = SeededClock((store.clock.now() + timedelta(**delta)).isoformat())
    return store.clock.now()


def set_lease(store, url, *, kind="rss", action="grant", goal=GOAL, days=7,
              ref="observation-1", at=None):
    return leases.upsert_lease(
        store, action=action, goal=goal, source={"kind": kind, "url": url},
        evidence={"ref": ref, "at": at or store.clock.now()},
        authority={"class": "publisher", "reference": "wind-service"},
        horizon_days=days, judgement="dated forecast from the publisher")


def add_feed(registry, store, url, *, cadence=60):
    assert publicfeeds.registry_add(registry, kind="rss", url=url, interest=GOAL,
                                   provenance="fixture", now=store.clock.now(),
                                   cadence_minutes=cadence, generic_opt_in=True)
    return registry["sources"][publicfeeds._source_id("rss", url)]


class FakeRoute:
    def __init__(self, store):
        self.store = store
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        date = self.store.clock.now().isoformat()
        if url.startswith("https://api.github.com/"):
            body = json.dumps({"items": [{"full_name": "wind/forecasts", "pushed_at": date,
                                          "html_url": "https://github.com/wind/forecasts"}]})
            return publicfeeds.FetchResponse(200, {"content-type": "application/json"},
                                             body.encode(), url)
        body = f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
          <id>{url}</id><title>Coastal wind forecast</title><updated>{date}</updated>
          <link href="{url}"/></entry></feed>'''
        return publicfeeds.FetchResponse(200, {"content-type": "application/atom+xml"},
                                         body.encode(), url)


def collect_feeds(store, fetcher, **policy):
    return publicfeeds.collect_public_feeds({**POLICY, **policy}, store.clock,
                                            store=store, fetcher=fetcher)


@pytest.mark.parametrize("cadence", [60, 2880], ids=["due", "cached"])
def test_active_lease_is_read_and_lapsed_lease_makes_no_request(store, cadence):
    registry = publicfeeds.new_registry()
    add_feed(registry, store, ACTIVE)
    old = add_feed(registry, store, LAPSED, cadence=cadence)
    set_lease(store, ACTIVE)
    set_lease(store, LAPSED, days=1)
    publicfeeds.save_registry(store, registry)
    fetcher = FakeRoute(store)
    assert len(collect_feeds(store, fetcher)) == 2
    assert sorted(fetcher.calls) == sorted([ACTIVE, LAPSED])

    registry = publicfeeds.load_registry(store)
    old = registry["sources"][old["id"]]
    assert old["cache_items"]
    if cadence == 60:
        old.update(stale_reason="feed not found", failures=6)
    publicfeeds.save_registry(store, registry)
    fetcher.calls.clear()
    # Use the effective deadline without relying on a separate sweep.
    advance(store, days=1)
    repairs = []

    class SearchRoute:
        def search(self, query):
            repairs.append(query)
            pytest.fail("a lapsed source must not schedule replacement search")

    results = publicfeeds.collect_public_feeds(
        {**POLICY, "public_source_maintenance_enabled": True,
         "adaptive_broad_discovery_enabled": True},
        store.clock, store=store, fetcher=fetcher, search_bridge=SearchRoute())
    assert fetcher.calls == [ACTIVE]
    assert [res.name for res in results] == [f"feed:{publicfeeds._source_id('rss', ACTIVE)}"]
    assert repairs == []
    assert publicfeeds.load_registry(store)["sources"][old["id"]] == old


def _add_watch(store, *, days=1):
    now = store.clock.now()
    return watchstore.apply_action(
        store, {"action": "add", "public_topic": GOAL, "scope": "github",
                "provenance": "owner", "expires_at": (now + timedelta(days=days)).isoformat()}, now)


def _github_url(query):
    return adaptive.query_urls(query, "github")[0][1]


@pytest.mark.parametrize("origin", ["owner watch", "inferred goal"])
def test_expired_lease_is_dormant_not_retired(store, origin):
    policy = {**POLICY, "adaptive_inferred_goals_enabled": origin == "inferred goal",
              "inferred_goals_ttl_days": 1}
    if origin == "inferred goal":
        data = interestproposal.empty_inferred_registry()
        watch = interestproposal.add_inferred_goal(
            data, {"topic": GOAL, "scope": "github"}, policy, store.clock.now())
        interestproposal.save_inferred_registry(store, data)

        def load():
            return interestproposal.load_inferred_registry(store, strict=True)["goals"][watch["id"]]
    else:
        watch = _add_watch(store)

        def load():
            return watchstore.load_watchstore(store, strict=True)["watches"][watch["id"]]

    url = _github_url(GOAL)
    lease = set_lease(store, url, kind="github_search", days=1)
    fetcher = FakeRoute(store)
    prepared = adaptive.prepare_adaptive_plan(policy, store.clock, store=store)
    summary = adaptive.collect_adaptive(policy, store.clock, store=store, fetcher=fetcher,
                                        prepared=prepared)
    assert summary["results"][0].items
    assert fetcher.calls == [url]
    before = load()
    assert before["plan"]["queries"] == [GOAL]
    registry = adaptive.load_adaptive_registry(store)
    coverage = adaptive.load_coverage(store)
    assert next(iter(registry["sources"].values()))["cache_items"]

    advance(store, days=1)
    assert leases.sweep_expired(store)[0]["id"] == lease["id"]
    fetcher.calls.clear()
    prepared = adaptive.prepare_adaptive_plan(policy, store.clock, store=store)
    assert prepared["status"] == "no_active_watch"
    summary = adaptive.collect_adaptive(policy, store.clock, store=store, fetcher=fetcher,
                                        prepared=prepared)
    assert summary["results"] == []
    assert fetcher.calls == []
    assert load() == {**before, "status": "dormant", "updated_at": store.clock.now().isoformat()}
    assert adaptive.load_adaptive_registry(store) == registry
    assert adaptive.load_coverage(store) == coverage
    dormant = leases.lease_state(store)["leases"][lease["id"]]
    for field in ("goal", "evidence", "judgement"):
        assert dormant[field] == lease[field]

    revived = set_lease(store, url, kind="github_search", action="revive", ref="observation-2")
    assert revived["id"] == lease["id"]
    prepared = adaptive.prepare_adaptive_plan(policy, store.clock, store=store)
    summary = adaptive.collect_adaptive(policy, store.clock, store=store, fetcher=fetcher,
                                        prepared=prepared)
    assert fetcher.calls == [url]
    assert summary["results"][0].items


@pytest.mark.parametrize("same_url", [False, True])
def test_plan_revision_supersedes_instead_of_deleting(store, same_url):
    watch = _add_watch(store)
    before = _github_url(GOAL)
    set_lease(store, before, kind="github_search")
    fetcher = FakeRoute(store)
    adaptive.collect_adaptive(POLICY, store.clock, store=store, fetcher=fetcher)
    original = adaptive.load_adaptive_registry(store)["sources"]
    old_id, old = next(iter(original.items()))
    assert old["cache_items"]

    topic = GOAL if same_url else "offshore wave forecasts"
    watchstore.apply_action(store, {"action": "change", "id": watch["id"],
                                    "public_topic": topic}, store.clock.now())
    advance(store, hours=8)
    fetcher.calls.clear()
    adaptive.collect_adaptive(POLICY, store.clock, store=store, fetcher=fetcher)
    sources = adaptive.load_adaptive_registry(store)["sources"]
    assert len(sources) == 2
    new_id = sources[old_id]["superseded_by"]
    assert new_id != old_id
    assert sources[new_id]["supersedes"] == [old_id]
    assert sources[new_id]["plan_version"] == 2
    assert sources[old_id]["plan_version"] == 1
    assert before in fetcher.calls
    assert fetcher.calls.count(before) == 1
    if not same_url:
        assert _github_url(topic) in fetcher.calls


def test_discovered_reconciliation_retains_evidence_and_links_replacement(store):
    set_lease(store, LAPSED, days=1)
    now = store.clock.now()
    registry = adaptive.new_adaptive_registry()
    plan = {"watch_id": "wind-watch", "watch_version": 1}
    policy = {**POLICY, "adaptive_registry_limit": 1, "native_search_max_discovered_sources": 1}

    def resolver(host):
        assert host == "wind.example"
        return ["93.184.216.34"]

    discovery.ensure_discovered_sources(registry, plan, [{"kind": "rss", "url": LAPSED}],
                                         policy, now, resolver=resolver,
                                         leases=leases.LeaseSelection(store, now))
    old_id = publicfeeds._source_id("rss", LAPSED)
    old = registry["sources"][old_id]
    old["cache_items"] = [{"title": "dated forecast", "published": now.isoformat()}]
    evidence = list(old["cache_items"])
    now = advance(store, days=1)
    plan["watch_version"] = 2
    discovery.ensure_discovered_sources(registry, plan, [{"kind": "rss", "url": ACTIVE}],
                                         policy, now, resolver=resolver,
                                         leases=leases.LeaseSelection(store, now))
    assert old["cache_items"] == evidence
    new_id = old["superseded_by"]
    assert registry["sources"][new_id]["url"] == ACTIVE
    assert registry["sources"][new_id]["supersedes"] == [old_id]


def test_capacity_pressure_never_evicts_a_live_source(store):
    watch = _add_watch(store)
    pin = leases.record_owner_interest(store, goal=GOAL, reference="owner:pin")[0]
    policy = {**POLICY, "adaptive_registry_limit": 2}
    registry = adaptive.new_adaptive_registry()
    set_lease(store, _github_url("offshore wave forecasts"), kind="github_search", days=60)
    active_plan = {"watch_id": "other-watch", "watch_version": 1, "scope": "github",
                   "queries": ["offshore wave forecasts"]}
    adaptive.ensure_adaptive_sources(registry, active_plan, policy, store.clock.now())
    adaptive.save_adaptive_registry(store, registry)
    fetcher = FakeRoute(store)
    adaptive.collect_adaptive(policy, store.clock, store=store, fetcher=fetcher)
    before = adaptive.load_adaptive_registry(store)["sources"]
    assert {rec["url"] for rec in before.values()} == {_github_url(GOAL), _github_url("offshore wave forecasts")}
    assert any(rec.get("lease_goal") == GOAL for rec in before.values())

    watchstore.apply_action(store, {"action": "change", "id": watch["id"],
                                    "public_topic": "marine weather forecasts"}, store.clock.now())
    advance(store, days=31)
    fetcher.calls.clear()
    diagnostic = None
    for _ in range(2):
        adaptive.collect_adaptive(policy, store.clock, store=store, fetcher=fetcher)
        after = adaptive.load_adaptive_registry(store)
        assert after["sources"].keys() == before.keys()
        assert after["capacity_diagnostic"].endswith("registry full: no lapsed slot")
        if diagnostic is None:
            diagnostic = after["capacity_diagnostic"]
        assert after["capacity_diagnostic"] == diagnostic
        advance(store, minutes=1)
    assert (store.root / adaptive.ADAPTIVE_REGISTRY).read_text().count("registry full: no lapsed slot") == 1
    assert leases.lease_state(store)["leases"][pin["id"]]["status"] == "active"
    assert fetcher.calls == [_github_url(GOAL)]


def test_ordinary_capacity_reuses_a_dormant_slot_and_preserves_revival(store):
    registry = publicfeeds.new_registry()
    original = add_feed(registry, store, LAPSED)
    lease = set_lease(store, LAPSED, days=1)
    publicfeeds.save_registry(store, registry)
    policy = {"max_public_registry": 1, "feed_seed_sources": [{"kind": "rss", "url": ACTIVE}]}
    fetcher = FakeRoute(store)

    collect_feeds(store, fetcher, **policy)
    full = publicfeeds.load_registry(store)
    assert list(full["sources"]) == [original["id"]]
    assert full["capacity_diagnostic"].endswith("registry full: no lapsed slot")
    assert fetcher.calls == [LAPSED]

    advance(store, days=1)
    collect_feeds(store, fetcher, **policy)
    registry = publicfeeds.load_registry(store)
    assert registry["sources"][original["id"]] == full["sources"][original["id"]]
    assert fetcher.calls == [LAPSED, ACTIVE]
    assert set_lease(store, LAPSED, action="revive", ref="fresh-observation")["id"] == lease["id"]
    advance(store, hours=1)
    fetcher.calls.clear()
    collect_feeds(store, fetcher, **policy)
    assert sorted(fetcher.calls) == sorted([LAPSED, ACTIVE])
    assert publicfeeds.load_registry(store)["sources"].keys() == registry["sources"].keys()


def test_shared_source_survives_while_any_lease_is_active(store):
    registry = publicfeeds.new_registry()
    row = add_feed(registry, store, ACTIVE)
    publicfeeds.save_registry(store, registry)
    first = set_lease(store, ACTIVE, days=1)
    set_lease(store, ACTIVE, goal="offshore wave forecasts", kind="web_page", days=2)
    fetcher = FakeRoute(store)
    advance(store, days=1)
    assert collect_feeds(store, fetcher)[0].items
    assert fetcher.calls == [ACTIVE]
    advance(store, days=1)
    assert collect_feeds(store, fetcher) == []
    assert fetcher.calls == [ACTIVE]
    assert row["id"] in publicfeeds.load_registry(store)["sources"]
    assert set_lease(store, ACTIVE, action="revive", ref="observation-2")["id"] == first["id"]
    assert collect_feeds(store, fetcher)[0].items
    assert fetcher.calls == [ACTIVE, ACTIVE]


def test_revival_by_fresh_observation_is_read_again(store):
    registry = publicfeeds.new_registry()
    add_feed(registry, store, LAPSED)
    publicfeeds.save_registry(store, registry)
    lease = set_lease(store, LAPSED, days=1)
    fetcher = FakeRoute(store)
    assert collect_feeds(store, fetcher)[0].items
    advance(store, days=2)
    assert collect_feeds(store, fetcher) == []
    with pytest.raises(leases.RenewalNeedsFreshEvidence):
        set_lease(store, LAPSED, action="revive", ref="old-observation", at=lease["renewed_at"])
    assert collect_feeds(store, fetcher) == []
    assert fetcher.calls == [LAPSED]
    revived = set_lease(store, LAPSED, action="revive", ref="fresh-observation")
    assert revived["id"] == lease["id"]
    assert collect_feeds(store, fetcher)[0].items
    assert fetcher.calls == [LAPSED, LAPSED]


def test_non_lease_managed_sources_behave_as_before(store):
    set_lease(store, LAPSED, days=1)
    advance(store, days=2)
    policy = {"feed_seed_sources": [{"kind": "rss", "url": ACTIVE, "cadence_minutes": 60}]}
    fetcher = FakeRoute(store)
    fresh, = collect_feeds(store, fetcher, **policy)
    assert fresh.items and not fresh.cached
    advance(store, minutes=10)
    cached, = collect_feeds(store, fetcher, **policy)
    assert cached.cached and cached.items == fresh.items and cached.checked_at == fresh.checked_at
    assert fetcher.calls == [ACTIVE]
    advance(store, minutes=50)
    fresh, = collect_feeds(store, fetcher, **policy)
    assert fresh.items and not fresh.cached
    assert fetcher.calls == [ACTIVE, ACTIVE]
