"""Offline tool-to-lease checks using a fake search and a fake collector route."""
from __future__ import annotations

import importlib
import importlib.util
import json
import socket
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from proactive_pilot import discovery_search, leases, publicfeeds, publictransport
from proactive_pilot.clock import SeededClock
from proactive_pilot.collectors import Budget
from proactive_pilot.contextsnapshot import update_context_entry
from proactive_pilot.main import collect_public_and_adaptive
from proactive_pilot.planner_observations import PlannerObservationJournal
from proactive_pilot.searchbridge import FakeSearchBridge, SearchHit, SearchOutcome
from proactive_pilot.state import StateStore

URL = "https://wind.example/forecast.xml"
GOAL = "coastal wind forecasts"
REASON = "Dated bulletins track changes in marine conditions"


@pytest.fixture
def env(tmp_path, monkeypatch):
    def resolve(host, port, *, proto):
        assert host.endswith(".example")
        address = {"private.example": "192.168.0.7", "multicast.example": "224.0.0.1"}.get(host, "8.8.8.8")
        return [(socket.AF_INET, socket.SOCK_STREAM, proto, "", (address, port))]

    def reject(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", reject)
    store = StateStore(tmp_path / "var", SeededClock("2026-12-01T00:00:00+00:00"))
    package = "hermes_secretary_adopt_source_test"
    spec = importlib.util.spec_from_file_location(
        package, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    monkeypatch.setitem(sys.modules, package, importlib.util.module_from_spec(spec))
    tool = importlib.import_module(f"{package}.secretary.secretary_adopt_source")
    monkeypatch.setattr(tool.paths, "state_dir", lambda: store.root)
    monkeypatch.setattr(tool, "Clock", lambda: store.clock)
    cron = importlib.import_module(f"{package}.cron")
    ownership = store.root.parent / "cron_job_ownership.json"
    monkeypatch.setattr(tool.paths, "job_ownership_path", lambda: ownership)
    cron.save_job_ownership(ownership, {"jobs": {
        cron.PORTAL_JOB_NAME: {"id": "job-1", "name": cron.PORTAL_JOB_NAME},
    }})

    calls = []
    route = SimpleNamespace(dated=True, status=200)

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        date = store.clock.now().isoformat() if route.dated else ""
        body = f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
          <id>forecast</id><title>Coastal wind forecast</title><updated>{date}</updated>
          <link href="{URL}"/></entry></feed>'''
        return publicfeeds.FetchResponse(route.status, {"content-type": "application/atom+xml"},
                                        body.encode(), url)

    monkeypatch.setattr(publictransport.PinnedHTTPSTransport, "fetch", lambda self, url, **kw: fetch(url, **kw))
    settings = {"discovery_mode": "active"}
    execution = SimpleNamespace(job_id="job-1", job_name=cron.PORTAL_JOB_NAME,
                                execution_id="portal-run-1", profile="owner")
    handlers, hooks = {}, {}
    ctx = SimpleNamespace(
        get_config=settings.get, current_cron_execution=lambda: execution, profile_name="owner",
        register_tool=lambda name, category, schema, handler, **kw: handlers.update({name: handler}),
        register_hook=lambda name, hook: hooks.update({name: hook}),
    )
    tool.register_tool(ctx)

    def adopt(receipt, url=URL, *, goal=GOAL, reason=REASON, session_id=None):
        return json.loads(handlers[tool.TOOL_NAME]({"url": url, "goal": goal, "reason": reason,
                                                   "evidence_receipt": receipt}, session_id=session_id))

    return SimpleNamespace(store=store, tool=tool, ctx=ctx, adopt=adopt, calls=calls, fetch=fetch, route=route,
                           settings=settings, execution=execution, hooks=hooks, handlers=handlers)


def search_hit(store, *urls):
    hits = [SearchHit("Dated wind bulletins", url) for url in urls]
    bridge = FakeSearchBridge(default=SearchOutcome(GOAL, "ok", hits))
    return discovery_search.run_search(GOAL, store=store, route=bridge)["receipt"]


def test_adopt_a_search_hit_grants_an_inferred_lease_and_collection_reads_it(env):
    receipt = search_hit(env.store, "https://WIND.example:443/forecast.xml#bulletin")
    result = env.adopt(receipt)
    assert result == {"ok": True, "status": "adopted", "lease_id": result["lease_id"],
                      "url": URL, "item_count": 1}
    lease = leases.lease_state(env.store)["leases"][result["lease_id"]]
    assert lease["source"] == {"kind": "rss", "url": URL}
    assert lease["origin"] == "inferred"
    assert lease["authority"] == {"class": "standing_public_discovery", "reference": "discovery_mode=active"}
    assert lease["evidence"]["ref"].startswith("observation:")
    assert lease["evidence"]["at"] == env.store.clock.now().isoformat()
    assert lease["deadline"] == (env.store.clock.now() + timedelta(days=14)).isoformat()
    assert lease["judgement"] == REASON
    assert [url for url, _ in env.calls] == [URL]
    assert env.calls[0][1]["timeout"] <= 5
    assert env.calls[0][1]["max_bytes"] == publicfeeds.DEFAULT_MAX_BYTES

    env.calls.clear()
    policy = {"discovery_topics_cap": 0, "generic_websites_opt_in": False}
    fresh, = publicfeeds.collect_public_feeds(policy, env.store.clock, store=env.store)
    assert fresh.items[0]["title"] == "Coastal wind forecast"
    assert [url for url, _ in env.calls] == [URL]
    assert publicfeeds.collect_public_feeds(
        policy, env.store.clock, store=env.store, now=env.store.clock.now() + timedelta(days=14)) == []
    assert [url for url, _ in env.calls] == [URL]


def test_unknown_receipt_is_refused_without_a_fetch(env):
    unrelated = search_hit(env.store, "https://wind.example/unrelated.xml")
    discovery_search._append_journal(env.store.root / discovery_search.JOURNAL_NAME, {
        "receipt": "unfinished-read", "outcome": "pending", "url_refs": discovery_search.receipt_urls([URL]),
    })
    for receipt in ("made-up-receipt", unrelated, "unfinished-read"):
        assert env.adopt(receipt)["status"] == "evidence_unknown"
    assert env.calls == []
    assert leases.lease_state(env.store)["leases"] == {}


def test_active_discovery_collects_the_adopted_source_with_ordinary_feeds_off(env):
    receipt = search_hit(env.store, URL)
    assert env.adopt(receipt)["ok"]
    env.calls.clear()
    unrelated = "https://wind.example/unrelated.xml"
    registry = publicfeeds.new_registry()
    publicfeeds.registry_add(registry, url=unrelated, kind="rss", provenance="fixture",
                             interest=GOAL, now=env.store.clock.now(),
                             cadence_minutes=60, generic_opt_in=True)
    publicfeeds.save_registry(env.store, registry)

    result, = collect_public_and_adaptive(
        {"feeds_enabled": False, "adaptive_mode": "active"}, env.store.clock, store=env.store,
        context=[], public_budget=Budget(10), public_fetcher=env.fetch)
    assert result.items[0]["title"] == "Coastal wind forecast"
    assert [url for url, _ in env.calls] == [URL]


def test_dated_public_html_can_be_adopted(env, monkeypatch):
    url = "https://wind.example/reports"
    date = env.store.clock.now().isoformat()

    def fetch(self, url, **kwargs):
        body = f'<title>Wind bulletin</title><meta content="{date}" property="article:published_time">'
        return publicfeeds.FetchResponse(200, {"content-type": "text/html"}, body.encode(), url)

    monkeypatch.setattr(publictransport.PinnedHTTPSTransport, "fetch", fetch)
    receipt = search_hit(env.store, url)
    assert env.adopt(receipt, url)["item_count"] == 1
    result, = publicfeeds.collect_public_feeds({"discovery_topics_cap": 0}, env.store.clock,
                                               store=env.store)
    assert result.items[0]["date"] == date


@pytest.mark.parametrize("url", ["https://127.0.0.1/feed", "https://8.8.8.8/feed",
                                 "https://local.internal/feed", "ftp://wind.example/forecast.xml"])
def test_private_or_ip_url_is_refused(env, url):
    receipt = search_hit(env.store, URL)
    assert env.adopt(receipt, url)["status"] == "url_rejected"
    assert env.calls == []


@pytest.mark.parametrize("host", ["private.example", "multicast.example"])
def test_public_read_link_that_resolves_to_non_public_dns_is_refused(env, host):
    url = f"https://{host}/forecast.xml"
    receipt = discovery_search.record_public_read(
        env.store, route="web_extract", urls=[url], provenance=discovery_search.FOUND_IN_CONTENT)
    assert env.adopt(receipt, url)["status"] == "url_rejected"
    assert env.calls == []


@pytest.mark.parametrize("http_status,expected", [(200, "unparseable_source"), (503, "probe_failed")])
def test_unparseable_probe_grants_nothing(env, http_status, expected):
    env.route.dated = False
    env.route.status = http_status
    receipt = search_hit(env.store, URL)
    assert env.adopt(receipt)["status"] == expected
    assert [url for url, _ in env.calls] == [URL]
    assert leases.lease_state(env.store)["leases"] == {}


def test_second_adoption_of_the_same_url_is_idempotent(env):
    receipt = search_hit(env.store, URL)
    assert env.adopt(receipt)["status"] == "adopted"
    before = (env.store.root / leases.LEASE_FILE).read_bytes()
    assert env.adopt(receipt, "https://WIND.example:443/forecast.xml#other",
                     goal="offshore wave forecasts")["status"] == "already_watched"
    assert [url for url, _ in env.calls] == [URL]
    assert (env.store.root / leases.LEASE_FILE).read_bytes() == before


@pytest.mark.parametrize("field", ["goal", "reason"])
def test_goal_with_private_phrase_is_refused(env, field):
    update_context_entry(env.store, {"kind": "note", "text": "Sapphire lantern behind closed doors",
                                     "source": "assistant:knowledge"}, env.store.clock.now())
    receipt = search_hit(env.store, URL)
    assert env.adopt(receipt, **{field: "sapphire lantern behind closed doors"})["status"] == "private_phrase_copied"
    assert env.calls == []


def _grant(store, url):
    return leases.upsert_lease(
        store, action="grant", goal=GOAL, source={"kind": "rss", "url": url},
        evidence={"ref": "publisher-observation", "at": store.clock.now()},
        authority={"class": "publisher", "reference": "wind-service"}, horizon_days=7)


def test_adoption_budget_and_inferred_cap_are_enforced(env):
    urls = [f"https://wind.example/feed/{i}.xml" for i in range(4)]
    receipt = search_hit(env.store, *urls)
    assert env.adopt(receipt, urls[0])["ok"]
    assert env.adopt(receipt, urls[1])["ok"]
    assert env.adopt(receipt, urls[2])["status"] == "adoption_budget_reached"
    assert [url for url, _ in env.calls] == urls[:2]

    env.execution.execution_id = "portal-run-2"
    assert env.adopt(receipt, urls[2])["ok"]
    for i in range(leases.MAX_ACTIVE_INFERRED - 3):
        _grant(env.store, f"https://wind.example/existing/{i}.xml")
    assert env.adopt(receipt, urls[3])["status"] == "adoption_budget_reached"
    assert [url for url, _ in env.calls] == urls[:3]
    assert leases.lease_state(env.store)["active"] == leases.MAX_ACTIVE_INFERRED


@pytest.mark.parametrize("mode", ["disabled", "shadow"])
def test_discovery_disabled_refuses_adoption(env, mode):
    env.settings["discovery_mode"] = mode
    assert env.adopt("does-not-exist")["status"] == "discovery_not_enabled"
    assert env.calls == []


def test_recorded_read_from_an_existing_lease_can_supply_a_url(env):
    parent = "https://wind.example/parent.xml"
    _grant(env.store, parent)
    policy = {"generic_websites_opt_in": True, "discovery_topics_cap": 0,
              "feed_seed_sources": [{"kind": "rss", "url": parent}]}
    result, = publicfeeds.collect_public_feeds(policy, env.store.clock, store=env.store, fetcher=env.fetch)
    receipt = result.items[0]["ref"]
    PlannerObservationJournal(env.store, "owner-local").record([
        {"kind": "feed", "source": result.name, "ref": receipt, "version": "forecast"},
    ])
    notices = importlib.import_module(f"{env.tool.__package__}.secretary_portal_notices")
    observation, = notices._observations_receipt()["observations"]
    assert observation["public_read"] == {"urls": [parent, URL], "evidence_receipt": receipt}
    assert env.adopt(receipt, parent)["status"] == "already_watched"
    assert env.adopt(receipt)["status"] == "adopted"
    assert [url for url, _ in env.calls] == [parent, URL]
    env.store.clock._now += timedelta(days=7)
    assert env.adopt(receipt, parent)["status"] == "provenance_not_eligible"
    assert [url for url, _ in env.calls] == [parent, URL]
    assert env.adopt(search_hit(env.store, parent), parent)["status"] == "revived"
    assert [url for url, _ in env.calls] == [parent, URL, parent]


def test_portal_public_connector_read_is_journaled_but_private_read_is_not(env):
    transform = env.hooks["transform_tool_result"]
    page = "https://wind.example/news"
    body = json.dumps({"results": [{"url": page, "content": f"[Feed]({URL})"}]})
    assert transform(tool_name="mcp_gmail_read", result=body, status="ok") is None
    assert not (env.store.root / discovery_search.JOURNAL_NAME).exists()
    public_result = json.loads(transform(tool_name="web_extract", args={"urls": [page]}, result=body, status="ok"))
    assert env.adopt(public_result["evidence_receipt"])["status"] == "adopted"
