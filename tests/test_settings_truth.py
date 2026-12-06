"""Offline checks for the read-only discovery and public source status projections."""
from __future__ import annotations

import importlib
import json

from test_legacy_topics import offline, plugin, store
from test_no_topic_field import SOURCE
from proactive_pilot import leases, publicfeeds, source_truth


def test_settings_show_pinned_labels_not_only_a_count(store, plugin):
    package, paths = plugin
    setup = importlib.import_module(f"{package.__name__}.secretary.secretary_setup_actions")
    paths.user_config_path().write_text(json.dumps({"adaptive": {"mode": "shadow"}}))
    labels = ["Winter ferry schedules", "Bicycle trail closures", "Coastal wind forecasts",
              "Local rail updates", "City library news", "Regional air quality", "River levels"]
    for index, label in enumerate(labels):
        leases.record_owner_interest(store, goal=label, reference=f"owner:pin-{index}")
    leases.dismiss_interest(store, goal="River levels", reference="owner:dismiss")
    actions = setup.SetupActions(
        {}, config_path=paths.user_config_path(), preferences_path=paths.preferences_path(),
        backup_root=paths.data_root(), clock=store.clock.now,
    )
    before = {path.name: path.read_bytes() for path in store.root.iterdir()}

    discovery = actions.settings()["discovery"]

    assert discovery["mode"] == "shadow"
    assert discovery["pinned_interests"] == sorted(labels[:-1])[:5]
    assert discovery["pinned_interests_remaining"] == 1
    assert discovery["leases"]["pinned"] == 6
    assert {path.name: path.read_bytes() for path in store.root.iterdir()} == before


def test_never_read_seed_is_not_reported_healthy(store):
    config = {"sources": {"public_feeds": True}, "public_sources": [SOURCE]}
    policy = {"feeds_enabled": True, "feed_seed_sources": [SOURCE]}
    now = store.clock.now()
    registry = {"sources": {}}
    publicfeeds.ensure_seed_sources(registry, policy, now)
    truth = source_truth.public_truth(config, {}, registry=registry, now=now)
    assert truth["status"] == source_truth.STATUS_UNVERIFIED
    assert truth["healthy_count"] == 0
    assert "no successful read" in truth["sources"][0]["reason"]

    def failed_fetch(*args, **kwargs):
        raise publicfeeds.FeedError("network unavailable")

    publicfeeds.collect_public_feeds(policy, store.clock, store=store, fetcher=failed_fetch)
    registry = publicfeeds.load_registry(store)
    seed, = registry["sources"].values()
    assert seed["last_fetch_at"] == now.isoformat()
    truth = source_truth.public_truth(config, {}, registry=registry, now=now)
    assert truth["verified"] is False
    assert truth["healthy_count"] == 0
