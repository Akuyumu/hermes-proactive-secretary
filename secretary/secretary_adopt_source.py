"""Turn a verified public read into a recurring source lease."""
from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import urljoin
from uuid import uuid4

from proactive_pilot import discovery, leases, publicfeeds
from proactive_pilot.clock import Clock
from proactive_pilot.contextsnapshot import context_texts, load_context_snapshot
from proactive_pilot.discovery_search import (
    SearchInputError,
    journaled_urls,
    receipt_urls,
    record_public_read,
)
from proactive_pilot.policy import load_policy
from proactive_pilot.state import StateStore
from proactive_pilot.userconfig import ConfigError, load_user_config
from proactive_pilot.watchstore import MAX_TOPIC_CHARS, WatchError, validate_public_topic

from .. import paths
from .secretary_followups import _turn_is_private_human
from .secretary_portal_notices import _host_identity
from .secretary_responsibilities import latest_turn

TOOL_NAME = "secretary_adopt_source"
MAX_REASON = 160
TOOL_DESCRIPTION = (
    "Adopt a result of one public read as a watch. Pass the receipt for the read that "
    "produced the URL. The plugin checks the URL, fetches it once to prove it parses, "
    "and starts a normal lease. This tool cannot adopt a link the owner sent privately. "
    "The owner needs to ask for that source by name."
)
TOOL_SCHEMA = {
    "name": TOOL_NAME,
    "description": TOOL_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "The public URL produced by the read."},
            "goal": {"type": "string", "description": "The public interest this source serves."},
            "reason": {"type": "string", "maxLength": MAX_REASON,
                       "description": "A short reason in public wording."},
            "evidence_receipt": {"type": "string", "description": "Receipt ID of the public read."},
        },
        "required": ["url", "goal", "reason", "evidence_receipt"],
        "additionalProperties": False,
    },
}


def _discovery_active(store, ctx):
    try:
        loaded = load_user_config(store.root.parent / "user_config.json", native=ctx)
    except ConfigError:
        return False
    return loaded.config["adaptive"]["mode"] == "active"


def _refused(code):
    return {"ok": False, "status": code, "error_class": code}


def _private_context(store, ctx, session_id, now):
    private = context_texts(load_context_snapshot(store, now, strict=True))
    if session_id and (turn := latest_turn(ctx, session_id=session_id)):
        if turn.get("text") and _turn_is_private_human(turn):
            private.append(turn["text"])
    return private


def _dispatch(args, ctx, *, session_id, fallback_run):
    if (not isinstance(args, dict) or set(args) != set(TOOL_SCHEMA["parameters"]["required"])
            or any(not isinstance(value, str) for value in args.values())):
        return _refused("invalid_args")
    store = StateStore(paths.state_dir(), Clock())
    if not _discovery_active(store, ctx):
        return _refused("discovery_not_enabled")

    now = store.clock.now()
    records = leases.lease_state(store, now=now)["leases"].values()
    receipt = args["evidence_receipt"]
    refs = journaled_urls(store, receipt)
    if not refs:
        links = publicfeeds.leased_read_links(store, records, {receipt}).get(receipt, [])
        refs = set(receipt_urls(links))
    if not refs:
        return _refused("evidence_unknown")
    try:
        url = discovery.adoption_url(args["url"])
        if hashlib.sha256(url.encode()).hexdigest() not in refs:
            return _refused("evidence_unknown")
    except discovery.DiscoveryRejected:
        return _refused("url_rejected")

    private = _private_context(store, ctx, session_id, now)
    public = {}
    for field, limit in (("goal", MAX_TOPIC_CHARS), ("reason", MAX_REASON)):
        try:
            original = args[field]
            topic = validate_public_topic(original, max_chars=limit)
            canonical = leases.public_lease_text(original, private_context=private)
            if len(original) > limit or canonical != topic:
                return _refused(f"invalid_{field}")
            public[field] = canonical
        except SearchInputError as exc:
            return _refused("private_phrase_copied" if str(exc) == "private_phrase_copied"
                            else f"invalid_{field}")
        except WatchError:
            return _refused(f"invalid_{field}")

    get_execution = getattr(ctx, "current_cron_execution", None)
    execution = get_execution() if callable(get_execution) else None
    run_id = getattr(execution, "execution_id", None)
    run = hashlib.sha256(str(run_id or session_id or fallback_run).encode()).hexdigest()
    try:
        prior = leases.check_adoption(records, url=url, run=run, now=now)
        if prior and not leases.source_reviewable(prior, now):
            return _refused("not_reviewable")
        if prior and leases.renewals_in_run(store, run) >= leases.MAX_INFERRED_RENEWALS:
            raise leases.RenewalBudgetExhausted([prior["id"]])
        url = discovery.vet_discovered_url(url)
        kind, count, evidence, error = publicfeeds.probe_public_source(
            url, load_policy(store.root.parent / "policy.json"), store.clock,
            kind=prior["source"]["kind"] if prior else None)
        if error:
            return _refused(error)
        lease = leases.upsert_lease(
            store, action="revive" if prior else "grant",
            goal=prior["goal"] if prior else public["goal"],
            source=prior["source"] if prior else {"kind": kind, "url": url},
            authority=leases.ADOPTION_AUTHORITY, evidence=evidence, horizon_days=14,
            judgement=public["reason"], adoption_run=run, renewal_run=run if prior else None,
        )
    except discovery.DiscoveryRejected:
        return _refused("url_rejected")
    except leases.AdoptionRefused as exc:
        status = str(exc)
        if status == "already_watched":
            return {"ok": True, "status": status, "url": url, "lease_id": exc.lease_id}
        return _refused(status)
    except leases.OwnerCorrection:
        return _refused("owner_correction")
    except leases.RenewalNeedsFreshEvidence:
        return _refused("needs_fresh_evidence")
    except leases.RenewalBudgetExhausted as exc:
        return {**_refused("renewal_budget_reached"), "deferred_ids": list(exc.deferred_ids)}
    except (leases.LeaseConflict, leases.LeaseNotReviewable):
        return _refused("not_reviewable")
    return {"ok": True, "status": "revived" if prior else "adopted", "lease_id": lease["id"],
            "url": url, "item_count": count}


def _public_read_result(ctx, *, tool_name, result, status, **_kwargs):
    """Attach a receipt to the native portal's successful public web reads."""
    if status != "ok" or tool_name not in {"web_search", "web_extract"}:
        return None
    try:
        _, refusal = _host_identity(ctx)
        if refusal is not None:
            return None
        body = json.loads(result) if isinstance(result, str) else result
        if tool_name == "web_search":
            if body.get("success") is not True:
                return None
            urls = [row.get("url") for row in body["data"]["web"][:50]]
        else:
            urls = []
            for row in body["results"][:50]:
                if row.get("error") or row.get("blocked_by_policy") or not row.get("content"):
                    continue
                try:
                    base = discovery.adoption_url(row["url"])
                except discovery.DiscoveryRejected:
                    continue
                urls.append(base)
                content = row["content"]
                links = [url for _, url in publicfeeds._MARKDOWN_LINK_RE.findall(content)]
                links.extend(url for url, _ in publicfeeds._ANCHOR_RE.findall(content))
                urls.extend(urljoin(base, url) for url in links[:50])
        store = StateStore(paths.state_dir(), Clock())
        if _discovery_active(store, ctx) and (receipt := record_public_read(store, route=tool_name, urls=urls)):
            return json.dumps({**body, "evidence_receipt": receipt}, ensure_ascii=False)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A public read remains usable when receipt creation is unavailable.
        pass
    return None


def register_tool(ctx: Any) -> dict:
    register = getattr(ctx, "register_tool", None)
    if not callable(register):
        return {"adopt_source_tool": False}

    fallback_run = uuid4().hex

    def handler(args: dict, session_id: Any = None, **_kwargs: Any) -> str:
        try:
            result = _dispatch(args, ctx, session_id=session_id, fallback_run=fallback_run)
        except Exception:
            result = _refused("adoption_unavailable")
        return json.dumps(result)

    register(TOOL_NAME, "secretary", TOOL_SCHEMA, handler, description=TOOL_DESCRIPTION, emoji="")
    register_hook = getattr(ctx, "register_hook", None)
    if callable(register_hook):
        register_hook("transform_tool_result", lambda **kwargs: _public_read_result(ctx, **kwargs))
    return {"adopt_source_tool": True}
