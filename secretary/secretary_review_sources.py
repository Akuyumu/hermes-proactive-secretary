"""Review public source leases and extend them on fresh collector evidence."""
from __future__ import annotations

import hmac
import json
import os
import secrets
from base64 import urlsafe_b64decode, urlsafe_b64encode
from bisect import bisect_right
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
from .secretary_adopt_source import MAX_REASON, _attested_run, _discovery_active, _private_context, _refused

REVIEW_NAME = "secretary_review_sources"
RENEW_NAME = "secretary_renew_source"
_REVIEW_PAGE_SIZE = 10
_REVIEW_CURSOR_KEY = secrets.token_bytes(32)
REVIEW_SCHEMA = {
    "name": REVIEW_NAME,
    "description": "List public source leases that need review in read-only pages of up to ten.",
    "parameters": {
        "type": "object",
        "properties": {
            "cursor": {"type": "string", "description": "The next_cursor from the previous page. Omit to start a review."},
        },
        "additionalProperties": False,
    },
}
RENEW_SCHEMA = {
    "name": RENEW_NAME,
    "description": (
        "With public discovery active, renew or revive a reviewable lease during an owned portal run. The collector reads it "
        "once and requires new dated evidence. Explain why the source is worth keeping in short public wording."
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


def _cursor_signature(root, payload):
    return hmac.digest(_REVIEW_CURSOR_KEY, os.fsencode(root) + b"\0" + payload.encode("ascii"), "sha256").hex()


def _review_key(deadline, lease_id, as_of):
    until_deadline = datetime.fromisoformat(deadline) - as_of
    if until_deadline <= timedelta(0):
        return (1, -until_deadline, lease_id)
    if until_deadline <= leases.EXPIRY_RESERVATION:
        return (0, until_deadline, lease_id)
    return (2, until_deadline, lease_id)


def _review(args):
    if not isinstance(args, dict) or set(args) - REVIEW_SCHEMA["parameters"]["properties"].keys():
        return json.dumps(_refused("invalid_args"))
    store = _store()
    now = store.clock.now()
    as_of = now
    after = None
    if "cursor" in args:
        cursor = args["cursor"]
        if not isinstance(cursor, str) or not cursor.isascii():
            return json.dumps(_refused("invalid_cursor"))
        payload, _, signature = cursor.partition(".")
        if not hmac.compare_digest(signature, _cursor_signature(store.root, payload)):
            return json.dumps(_refused("invalid_cursor"))
        deadline, lease_id, started_at = json.loads(urlsafe_b64decode(payload))
        as_of = datetime.fromisoformat(started_at)
        after = _review_key(deadline, lease_id, as_of)

    # Keep the deadline ordering relative to the start of the pass. Resume
    # from the signed pair even if the boundary lease has since been renewed.
    def sort_key(row):
        return _review_key(row["deadline"], row["id"], as_of)

    records = leases.lease_state(store, now=now)["leases"].values()
    candidates = sorted(
        (row for row in records if leases.source_reviewable(row, now)),
        key=sort_key,
    )
    start = bisect_right(candidates, after, key=sort_key) if after is not None else 0
    page = candidates[start:start + _REVIEW_PAGE_SIZE]
    remaining = len(candidates) - start - len(page)
    next_cursor = None
    if remaining:
        last = page[-1]
        payload = urlsafe_b64encode(json.dumps([last["deadline"], last["id"], as_of.isoformat()]).encode()).decode("ascii")
        next_cursor = f"{payload}.{_cursor_signature(store.root, payload)}"
    rows = [
        {"lease_id": row["id"], "goal": row["goal"], "source": row["source"],
         "status": row["status"], "deadline": row["deadline"],
         "last_evidence": {key: row["evidence"][key] for key in ("ref", "at", "source_at")
                           if key in row["evidence"]},
         "judgement": row["judgement"]}
        for row in page
    ]
    pagination = {"next_cursor": next_cursor, "remaining": remaining}
    if not rows:
        return json.dumps({"ok": True, "status": "empty", "leases": [], **pagination})
    return ('{"ok": true, "status": "ok", "leases": [\n'
            + ",\n".join(json.dumps(row) for row in rows) + "\n], " + json.dumps(pagination)[1:])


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
    run = _attested_run(ctx)
    if run is None:
        return _refused("unattested_execution")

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
