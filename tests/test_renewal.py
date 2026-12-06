"""Offline lease lifecycle through the registered tools and the real collector."""
from __future__ import annotations

import importlib
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

import test_portal_lifecycle as portal_lifecycle
from test_adopt_source import GOAL, REASON, URL, env, search_hit  # noqa: F401 - shared fixture

from proactive_pilot import leases, publictransport
from proactive_pilot.collectors import Budget
from proactive_pilot.contextsnapshot import update_context_entry
from proactive_pilot.main import collect_public_and_adaptive


@pytest.fixture
def sources(env, monkeypatch):
    package = env.tool.__package__
    tools = importlib.import_module(f"{package}.secretary_review_sources")
    monkeypatch.setattr(tools, "Clock", lambda: env.store.clock)
    handlers = {}
    env.ctx.register_tool = lambda name, category, schema, handler, **kw: handlers.update({name: handler})
    tools.register_tool(env.ctx)

    publication = SimpleNamespace(at=None, extra_entry=False)

    def fetch(url, **kwargs):
        response = env.fetch(url, **kwargs)
        if publication.at is None:
            return response
        current = env.store.clock.now().isoformat().encode()
        date = publication.at.isoformat().encode()
        body = response.body.replace(current, date)
        if publication.extra_entry:
            body = body.replace(b"</feed>", b"""<entry><id>later-bulletin</id>
                <title>Coastal winds shifted</title><updated>""" + date + b"</updated></entry></feed>")
        return replace(response, body=body)

    monkeypatch.setattr(publictransport.PinnedHTTPSTransport, "fetch", lambda self, url, **kw: fetch(url, **kw))

    def advance(days):
        env.store.clock._now += timedelta(days=days)
        return env.store.clock.now()

    def adopt(*urls):
        ids = []
        for index, url in enumerate(urls):
            env.execution.execution_id = f"adoption-wake-{env.store.clock.now().isoformat()}-{index // 2}"
            result = env.adopt(search_hit(env.store, url), url)
            assert result["status"] == "adopted", result
            ids.append(result["lease_id"])
        return ids

    def renew(lease_id, *, observation=REASON, **kwargs):
        return json.loads(handlers[tools.RENEW_NAME]({
            "lease_id": lease_id, "observation": observation, **kwargs,
        }))

    def review_raw(**kwargs):
        return handlers[tools.REVIEW_NAME](kwargs)

    def collected():
        return collect_public_and_adaptive(
            {"feeds_enabled": False, "adaptive_mode": "active"}, env.store.clock, store=env.store,
            context=[], public_budget=Budget(10), public_fetcher=fetch)

    return SimpleNamespace(
        env=env, store=env.store, path=env.store.root / leases.LEASE_FILE, calls=env.calls,
        publication=publication, execution=env.execution, advance=advance, adopt=adopt, renew=renew,
        review_raw=review_raw, review=lambda **kwargs: json.loads(review_raw(**kwargs)), collected=collected,
    )


def test_review_lists_expiring_and_lapsed_leases_only(sources):
    assert sources.review() == {
        "ok": True, "status": "empty", "leases": [], "next_cursor": None, "remaining": 0,
    }
    assert not sources.path.exists()
    lapsed, expiring, current = sources.adopt(
        URL, "https://wind.example/tides.xml", "https://wind.example/waves.xml")
    # All fresh grants need their first judgement, even with time left.
    assert {row["lease_id"] for row in sources.review()["leases"]} == {lapsed, expiring, current}
    sources.advance(11)
    assert sources.renew(expiring, horizon_days=7)["status"] == "renewed"
    assert sources.renew(current, horizon_days=30)["status"] == "renewed"
    sources.advance(4)
    before = sources.path.read_bytes()
    call_count = len(sources.calls)
    raw = sources.review_raw()
    rows = json.loads(raw)["leases"]
    assert [(row["lease_id"], row["status"]) for row in rows] == [(expiring, "active"), (lapsed, "lapsed")]
    assert sum('"lease_id"' in line for line in raw.splitlines()) == len(rows)
    assert set(rows[0]) == {
        "lease_id", "goal", "source", "status", "deadline", "last_evidence", "judgement",
    }
    assert rows[0]["goal"] == GOAL
    assert rows[0]["judgement"] == REASON
    assert "Coastal wind forecast" not in raw
    assert sources.path.read_bytes() == before
    assert len(sources.calls) == call_count
    assert current not in raw
    sources.adopt(*(f"https://wind.example/extra/{index}.xml" for index in range(9)))
    assert len(sources.review()["leases"]) == 10


def test_review_paginates_through_every_lease_exactly_once(sources):
    lease_ids = []
    for batch in (range(10), range(10, 20), range(20, 25)):
        lease_ids.extend(sources.adopt(*(f"https://wind.example/review/{index}.xml" for index in batch)))
        sources.advance(14)

    before = sources.path.read_bytes()
    sources.calls.clear()
    first = sources.review()
    second = sources.review(cursor=first["next_cursor"])
    third = sources.review(cursor=second["next_cursor"])
    pages = [first, second, third]

    assert all(page["ok"] for page in pages)
    assert [len(page["leases"]) for page in pages] == [10, 10, 5]
    assert [page["remaining"] for page in pages] == [15, 5, 0]
    assert third["next_cursor"] is None
    reviewed = [row["lease_id"] for page in pages for row in page["leases"]]
    assert sorted(reviewed) == sorted(lease_ids)
    assert sources.path.read_bytes() == before
    assert sources.calls == []


def test_review_ordering_is_stable_and_deadline_first(sources):
    old_lapse, soon_a, soon_b, later, current = sources.adopt(
        *(f"https://wind.example/order/{name}.xml" for name in ("old", "a", "b", "later", "current")))
    sources.advance(3)
    recent_lapses = sources.adopt("https://wind.example/order/recent-a.xml", "https://wind.example/order/recent-b.xml")
    sources.advance(2)
    expiring_first_grant, = sources.adopt("https://wind.example/order/first-grant.xml")
    sources.advance(6)
    for lease_id, horizon in ((soon_a, 7), (soon_b, 7), (later, 9), (current, 30)):
        assert sources.renew(lease_id, horizon_days=horizon)["status"] == "renewed"
    sources.advance(5)
    earlier_first_grant, = sources.adopt("https://wind.example/order/earlier-first-grant.xml")
    sources.advance(1)
    newest_first_grants = sources.adopt("https://wind.example/order/fresh-a.xml", "https://wind.example/order/fresh-b.xml")

    expected = [*sorted([soon_a, soon_b]), expiring_first_grant, later,
                *sorted(recent_lapses), old_lapse, earlier_first_grant, *sorted(newest_first_grants)]
    first = sources.review()
    assert [row["lease_id"] for row in first["leases"]] == expected
    assert first["next_cursor"] is None
    assert sources.review() == first


def test_invalid_cursor_refuses(sources):
    sources.adopt(*(f"https://wind.example/invalid-cursor/{index}.xml" for index in range(11)))
    cursor = sources.review()["next_cursor"]
    tampered = ("A" if cursor[0] != "A" else "B") + cursor[1:]
    for invalid in (None, 10, "", "unknown", "é", tampered):
        assert sources.review(cursor=invalid) == {
            "ok": False, "status": "invalid_cursor", "error_class": "invalid_cursor",
        }
    assert sources.review(cursor=cursor)["ok"]


def test_review_continues_when_the_boundary_lease_is_renewed_and_other_leases_lapse(sources):
    lease_ids = sorted(sources.adopt(*(f"https://wind.example/resume/{index}.xml" for index in range(11))))
    sources.advance(11)
    first = sources.review()
    assert [row["lease_id"] for row in first["leases"]] == lease_ids[:10]
    assert sources.renew(lease_ids[9])["status"] == "renewed"
    sources.advance(3)
    final = sources.review(cursor=first["next_cursor"])
    row, = final["leases"]
    assert (row["lease_id"], row["status"]) == (lease_ids[10], "lapsed")
    assert final["next_cursor"] is None
    assert final["remaining"] == 0


def test_renewal_requires_a_real_read_not_a_repeated_rationale(sources):
    lease_id, = sources.adopt(URL)
    first = sources.review()["leases"][0]["last_evidence"]["ref"]
    sources.publication.at = sources.store.clock.now()
    sources.advance(11)
    before = sources.path.read_bytes()
    sources.calls.clear()
    assert sources.renew(lease_id)["status"] == "needs_fresh_evidence"
    assert [url for url, _ in sources.calls] == [URL]
    assert sources.path.read_bytes() == before

    sources.publication.at = None
    result = sources.renew(lease_id)
    assert result["status"] == "renewed"
    assert result["item_count"] == 1
    assert result["receipt"].startswith("observation:")
    assert result["receipt"] != first
    assert result["deadline"] == (sources.store.clock.now() + timedelta(days=14)).isoformat()
    assert [url for url, _ in sources.calls] == [URL, URL]
    assert sources.review()["status"] == "empty"

    # The same material still fails on the next review, even with different wording.
    sources.publication.at = sources.store.clock.now()
    sources.advance(11)
    assert sources.renew(lease_id, observation="Marine operations still need these bulletins")[
        "status"] == "needs_fresh_evidence"
    sources.publication.extra_entry = True
    result = sources.renew(lease_id, observation="Relevant")
    assert result["status"] == "renewed"
    assert result["item_count"] == 2
    sources.advance(11)
    sources.publication.extra_entry = False
    assert sources.renew(lease_id)["status"] == "needs_fresh_evidence"


def test_two_calls_in_one_run_share_the_budget(sources):
    ids = sources.adopt(*(f"https://wind.example/feed/{index}.xml" for index in range(6)))
    sources.advance(11)
    sources.execution.execution_id = "shared-renewal-wake"
    sources.calls.clear()
    for lease_id in ids[:4]:
        assert sources.renew(lease_id)["status"] == "renewed"
    before = sources.path.read_bytes()
    for lease_id in ids[4:]:
        assert sources.renew(lease_id) == {
            "ok": False, "status": "renewal_budget_reached", "error_class": "renewal_budget_reached",
            "deferred_ids": [lease_id],
        }
    assert len(sources.calls) == 4
    assert sources.path.read_bytes() == before
    sources.execution.execution_id = "another-renewal-wake"
    assert sources.renew(ids[-1])["status"] == "renewed"


def test_revive_a_lapsed_lease_and_collection_reads_it_again(sources):
    lease_id, = sources.adopt(URL)
    assert sources.collected()[0].items[0]["link"] == URL
    assert sources.review()["leases"][0]["lease_id"] == lease_id
    sources.advance(11)
    renewed = sources.renew(lease_id)
    assert renewed["status"] == "renewed"
    sources.advance(14)
    row, = sources.review()["leases"]
    assert row["lease_id"] == lease_id and row["status"] == "lapsed"
    assert row["last_evidence"]["ref"] == renewed["receipt"]
    sources.calls.clear()
    assert sources.collected() == []
    assert sources.calls == []

    revived = sources.renew(lease_id, horizon_days=7)
    assert revived["status"] == "revived"
    assert revived["lease_id"] == lease_id
    assert revived["deadline"] == (sources.store.clock.now() + timedelta(days=7)).isoformat()
    assert revived["receipt"] != renewed["receipt"]
    assert sources.collected()[0].items[0]["link"] == URL
    assert [url for url, _ in sources.calls] == [URL, URL]


def test_lapsed_url_can_be_re_adopted(sources):
    lease_id, = sources.adopt(URL)
    sources.advance(14)
    sources.execution.execution_id = "readopt-wake"
    receipt = search_hit(sources.store, URL)
    result = sources.env.adopt(receipt, goal="offshore wave forecasts")
    assert result["status"] == "revived"
    assert result["lease_id"] == lease_id
    assert sources.env.adopt(receipt)["status"] == "already_watched"
    assert sources.review()["status"] == "empty"
    assert sources.collected()[0].items[0]["interest"] == GOAL


def test_refusals_are_named_and_mutate_nothing(sources):
    lease_id, = sources.adopt(URL)
    sources.advance(11)
    private = "Sapphire lantern behind closed doors"
    update_context_entry(sources.store, {"kind": "note", "text": private,
                                         "source": "assistant:knowledge"}, sources.store.clock.now())
    sources.calls.clear()
    before = sources.path.read_bytes()
    for attempted, expected in (
        (lambda: sources.renew("lease_missing"), "lease_not_found"),
        (lambda: sources.renew(lease_id, evidence_receipt="invented"), "invalid_args"),
        (lambda: sources.renew(lease_id, observation=private), "invalid_observation"),
        (lambda: sources.renew(lease_id, observation="a" * 161), "invalid_args"),
        (lambda: sources.renew(lease_id, horizon_days=6), "invalid_args"),
    ):
        result = attempted()
        assert result == {"ok": False, "status": expected, "error_class": expected}
        assert sources.path.read_bytes() == before
    assert sources.calls == []
    assert private not in sources.review_raw()

    sources.env.route.dated = False
    assert sources.renew(lease_id)["status"] == "needs_fresh_evidence"
    sources.env.route.dated = True
    assert sources.path.read_bytes() == before

    assert sources.renew(lease_id)["status"] == "renewed"
    before = sources.path.read_bytes()
    sources.calls.clear()
    assert sources.renew(lease_id)["status"] == "not_reviewable"
    assert sources.path.read_bytes() == before
    assert sources.calls == []


@pytest.mark.parametrize("with_portal", [False, True])
def test_upgrade_reconciles_the_owned_portal_prompt(tmp_path, monkeypatch, with_portal):
    sc, cron, portal, paths = (portal_lifecycle.sc, portal_lifecycle.cron_mod,
                              portal_lifecycle.portal, portal_lifecycle.paths)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(paths.DATA_ENV, str(tmp_path / "data"))
    monkeypatch.setattr(sc, "_run_offline_checks", portal_lifecycle._fast_checks)
    monkeypatch.setattr(sc, "get_native_context", lambda: None)
    backend = portal_lifecycle._TouchBackend()
    current_prompt = portal.PROMPT
    old_prompt = "The portal work instructions from before source review."
    setup = portal_lifecycle._parse("setup", "--json", "--with-portal",
                                    "--portal-schedule", "0 9 * * *")
    monkeypatch.setattr(portal, "PROMPT", old_prompt)
    rc, installed = portal_lifecycle._capture_stdout(sc.setup_command, setup, backend=backend)
    assert rc == 0, installed
    old_job = next(row for row in backend.list_jobs() if row["name"] == cron.PORTAL_JOB_NAME)
    assert old_job["prompt"] == old_prompt

    writes = []
    update_prompt = backend.update_prompt

    def track_update(job_id, prompt):
        writes.append(job_id)
        return update_prompt(job_id, prompt)

    monkeypatch.setattr(backend, "update_prompt", track_update)
    monkeypatch.setattr(portal, "PROMPT", current_prompt)
    upgrade_args = ["--with-portal"] if with_portal else []
    upgrade = portal_lifecycle._parse("setup", "--json", *upgrade_args)
    backend.calls.clear()
    rc, updated = portal_lifecycle._capture_stdout(sc.setup_command, upgrade, backend=backend)
    assert rc == 0, updated
    assert updated["changed_jobs"] == [cron.PORTAL_JOB_NAME]
    assert updated["portal_prompt"]["action"] == "updated"
    new_job = next(row for row in backend.list_jobs() if row["id"] == old_job["id"])
    assert "`secretary_review_sources`" in new_job["prompt"]
    assert "pass each `next_cursor` back as `cursor`" in new_job["prompt"]
    assert "`secretary_renew_source`" in new_job["prompt"]
    assert new_job == {**old_job, "prompt": current_prompt}
    assert set(backend.calls) == {"list"}
    ownership_after = paths.job_ownership_path().read_bytes()

    backend.calls.clear()
    rc, repeated = portal_lifecycle._capture_stdout(sc.setup_command, upgrade, backend=backend)
    assert rc == 0, repeated
    assert repeated["changed_jobs"] == []
    assert repeated["portal_prompt"]["action"] == "already-present"
    assert new_job in backend.list_jobs()
    assert paths.job_ownership_path().read_bytes() == ownership_after
    assert set(backend.calls) == {"list"}
    assert writes == [old_job["id"]]
