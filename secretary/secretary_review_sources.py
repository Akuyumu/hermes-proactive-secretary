"""Review public source leases and extend them on fresh collector evidence."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from proactive_pilot import discovery, leases, publicfeeds
from proactive_pilot.clock import Clock
from proactive_pilot.discovery_search import SearchInputError
from proactive_pilot.policy import load_policy
from proactive_pilot.state import StateStore
from proactive_pilot.watchstore import WatchError, validate_public_topic

from .. import paths
from .secretary_adopt_source import MAX_REASON, _discovery_active, _private_context, _refused

REVIEW_NAME = "secretary_review_sources"
RENEW_NAME = "secretary_renew_source"
REVIEW_SCHEMA = {
    "name": REVIEW_NAME,
    "description": "List up to ten public source leases that need a review. This is read-only.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}
RENEW_SCHEMA = {
    "name": RENEW_NAME,
    "description": (
        "Renew or revive a reviewable source. The collector reads it once and requires new dated "
        "evidence. Explain why the source is worth keeping in short public wording."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "lease_id": {"type": "string", "description": "The lease ID from secretary_review_sources."},
            "observation": {"type": "string", "maxLength": MAX_REASON,
                            "description": "Why this source is still useful, in public wording."},
            "horizon_days": {"type": "integer", "minimum": 7, "maximum": 30, "default": 14},
        },
        "required": ["lease_id", "observation"],
        "additionalProperties": False,
    },
}


def _store():
    # The lease reader and writer only need these two values. Opening the
    # review tool on an empty install must not create a state directory.
    return SimpleNamespace(root=paths.state_dir(), clock=Clock())


def _review(args):
    if args != {}:
        return json.dumps(_refused("invalid_args"))
    store = _store()
    now = store.clock.now()
    records = leases.lease_state(store, now=now)["leases"].values()
    candidates = sorted(
        (row for row in records if leases.source_reviewable(row, now)),
        key=lambda row: (row["status"] == "lapsed", row["deadline"], row["id"]),
    )
    rows = [
        {"lease_id": row["id"], "goal": row["goal"], "source": row["source"],
         "status": row["status"], "deadline": row["deadline"],
         "last_evidence": {key: row["evidence"][key] for key in ("ref", "at", "source_at")
                           if key in row["evidence"]},
         "judgement": row["judgement"]}
        for row in candidates[:10]
    ]
    if not rows:
        return json.dumps({"ok": True, "status": "empty", "leases": []})
    return ('{"ok": true, "status": "ok", "leases": [\n'
            + ",\n".join(json.dumps(row) for row in rows) + "\n]}")


def _renew(args, ctx, session_id):
    fields = RENEW_SCHEMA["parameters"]
    if (not isinstance(args, dict) or set(args) - fields["properties"].keys()
            or not set(fields["required"]) <= args.keys()):
        return _refused("invalid_args")
    lease_id, observation = args["lease_id"], args["observation"]
    horizon = args.get("horizon_days", 14)
    if (not isinstance(lease_id, str) or not lease_id or not isinstance(observation, str)
            or len(observation) > MAX_REASON or type(horizon) is not int or not 7 <= horizon <= 30):
        return _refused("invalid_args")

    store = _store()
    now = store.clock.now()
    row = leases.lease_state(store, now=now)["leases"].get(lease_id)
    if row is None:
        return _refused("lease_not_found")
    if not leases.source_reviewable(row, now) or not _discovery_active(store, ctx):
        return _refused("not_reviewable")
    active = row["status"] == "active"
    deadline = datetime.fromisoformat(row["deadline"])
    if active and now + timedelta(days=horizon) <= deadline:
        return _refused("not_reviewable")
    get_execution = getattr(ctx, "current_cron_execution", None)
    execution = get_execution() if callable(get_execution) else None
    run_id = getattr(execution, "execution_id", None)
    if not isinstance(run_id, str) or not run_id:
        return _refused("not_reviewable")
    run = hashlib.sha256(run_id.encode()).hexdigest()

    try:
        if leases.renewals_in_run(store, run) >= leases.MAX_INFERRED_RENEWALS:
            raise leases.RenewalBudgetExhausted([lease_id])
        # Context and wording are checked locally. Only the stored public URL
        # goes through the collector.
        private = _private_context(StateStore(store.root, store.clock), ctx, session_id, now)
        judgement = leases.public_lease_text(observation, private_context=private, min_words=1)
        if judgement != validate_public_topic(observation, max_chars=MAX_REASON):
            return _refused("invalid_observation")
        source = row["source"]
        url = discovery.adoption_url(source["url"])
        _, count, evidence, error = publicfeeds.probe_public_source(
            url, load_policy(store.root.parent / "policy.json"), store.clock, kind=source["kind"])
        if error:
            return _refused("needs_fresh_evidence")
        now = store.clock.now()
        action = "renew" if active and deadline > now else "revive"
        renewed = leases.upsert_lease(
            store, action=action, goal=row["goal"], source=source,
            authority=row["authority"], evidence=evidence, horizon_days=horizon,
            judgement=judgement, renewal_run=run, now=now,
        )
    except (SearchInputError, WatchError):
        return _refused("invalid_observation")
    except leases.LeaseNotFound:
        return _refused("lease_not_found")
    except (leases.RenewalNeedsFreshEvidence, discovery.DiscoveryRejected):
        return _refused("needs_fresh_evidence")
    except leases.RenewalBudgetExhausted as exc:
        return {**_refused("renewal_budget_reached"), "deferred_ids": list(exc.deferred_ids)}
    except leases.LeaseError:
        return _refused("not_reviewable")
    return {"ok": True, "status": "renewed" if action == "renew" else "revived", "lease_id": lease_id,
            "deadline": renewed["deadline"], "receipt": renewed["evidence"]["ref"], "item_count": count}


def register_tool(ctx: Any) -> dict:
    register = getattr(ctx, "register_tool", None)
    if not callable(register):
        return {"source_review_tools": False}

    def review(args: dict, **_kwargs: Any) -> str:
        try:
            return _review(args)
        except Exception:
            return json.dumps(_refused("review_unavailable"))

    def renew(args: dict, session_id: Any = None, **_kwargs: Any) -> str:
        try:
            return json.dumps(_renew(args, ctx, session_id))
        except Exception:
            return json.dumps(_refused("renewal_unavailable"))

    register(REVIEW_NAME, "secretary", REVIEW_SCHEMA, review, description=REVIEW_SCHEMA["description"], emoji="")
    register(RENEW_NAME, "secretary", RENEW_SCHEMA, renew, description=RENEW_SCHEMA["description"], emoji="")
    return {"source_review_tools": True}
