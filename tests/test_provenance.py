"""Offline regressions for public read provenance and the search journal."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from datetime import timedelta
from unittest.mock import Mock

import pytest

from test_adopt_source import GOAL, REASON, URL, env, search_hit
from proactive_pilot import discovery_search as search, leases
from proactive_pilot.contextsnapshot import CONTEXT_FILE, update_context_entry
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
