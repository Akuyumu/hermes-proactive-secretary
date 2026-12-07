"""Turn a verified public read into a recurring source lease."""
from __future__ import annotations

import hashlib
import html
import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

from proactive_pilot import discovery, leases, publicfeeds
from proactive_pilot.clock import Clock
from proactive_pilot.contextsnapshot import context_texts, load_context_snapshot
from proactive_pilot.discovery_search import (
    FOUND_IN_CONTENT,
    LEASED_READ,
    SEARCH_RESULT,
    SearchInputError,
    canonical_url_ref,
    journaled_read,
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
_ELIGIBLE_PROVENANCE = (SEARCH_RESULT, FOUND_IN_CONTENT, LEASED_READ)
_MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\((?:<([^<>\n]+)>|([^()<>\s]+))\)")
TOOL_DESCRIPTION = (
    "With public discovery active during an owned portal run, adopt a URL from a public search result, a link found in fetched "
    "public content, or a read of an existing leased source. Pass the receipt issued by the plugin "
    "within this profile's trust boundary. The plugin vets the URL and makes one bounded probe "
    "before granting or reviving a lease. Privately shared links and extract targets are ineligible. "
    "A private share alone is not evidence, but the owner can still name the link as a source."
)
TOOL_SCHEMA = {
    "name": TOOL_NAME,
    "description": TOOL_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "The public URL with eligible receipt provenance."},
            "goal": {"type": "string", "description": "The public interest this source serves."},
            "reason": {"type": "string", "maxLength": MAX_REASON,
                       "description": "A short reason in public wording."},
            "evidence_receipt": {"type": "string", "description": "Plugin-issued receipt ID for the eligible public read."},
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


def _refused(code, *, message=None, reason=None):
    result = {"ok": False, "status": code, "error_class": code}
    if reason:
        result["reason"] = reason
    if message:
        result["message"] = message
    return result


def _private_context(store, ctx, session_id, now):
    private = context_texts(load_context_snapshot(store, now, strict=True))
    if session_id and (turn := latest_turn(ctx, session_id=session_id)):
        if turn.get("text") and _turn_is_private_human(turn):
            private.append(turn["text"])
    return private


def _attested_run(ctx):
    identity, refusal = _host_identity(ctx)
    if refusal is None:
        return hashlib.sha256(identity["execution_id"].encode()).hexdigest()
    return None


def _dispatch(args, ctx, *, session_id):
    if (not isinstance(args, dict) or set(args) != set(TOOL_SCHEMA["parameters"]["required"])
            or any(not isinstance(value, str) for value in args.values())):
        return _refused("invalid_args")
    run = _attested_run(ctx)
    if run is None:
        return _refused("unattested_execution")
    store = StateStore(paths.state_dir(), Clock())
    if not _discovery_active(store, ctx):
        return _refused("discovery_not_enabled")

    now = store.clock.now()
    records = leases.lease_state(store, now=now)["leases"].values()
    receipt = args["evidence_receipt"]
    refs, excluded, ineligible = journaled_read(store, receipt, with_reason=True)
    if ineligible:
        return _refused("provenance_not_eligible", reason=ineligible, message=(
            "This read cannot be used because one of its targets is uncanonicalisable "
            "(uncanonicalisable_target)."))
    cached_reads = [] if refs or excluded else list(publicfeeds.iter_leased_reads(store, records, {receipt}))
    if not refs and not excluded and not cached_reads:
        return _refused("evidence_unknown")
    try:
        url = discovery.adoption_url(args["url"])
    except discovery.DiscoveryRejected:
        return _refused("url_rejected")
    try:
        ref = canonical_url_ref(url)
    except ValueError:
        return _refused("url_rejected")
    read_sources = {source for _, source, urls in cached_reads if ref in receipt_urls(urls)}
    provenance = LEASED_READ if read_sources else refs.get(ref)
    if (ref in excluded or excluded.intersection(receipt_urls([url], for_exclusion=True))
            or (provenance is not None and provenance not in _ELIGIBLE_PROVENANCE)):
        return _refused("provenance_not_eligible", message=(
            "This URL was not independently found. "
            "A link someone sent must be named by the owner before it can be watched."))
    if provenance == LEASED_READ and not leases.active_read_source(records, read_sources, now=now):
        return _refused("provenance_not_eligible", message="The source is no longer watched.")
    if provenance is None:
        return _refused("evidence_unknown")

    private = _private_context(store, ctx, session_id, now)
    public = {}
    for field, limit in (("goal", MAX_TOPIC_CHARS), ("reason", MAX_REASON)):
        try:
            original = args[field]
            topic = validate_public_topic(original, max_chars=limit)
            validate = leases.owner_interest_label if field == "goal" else leases.public_lease_text
            if len(original) > limit or validate(original, private_context=private) != topic:
                return _refused(f"invalid_{field}")
            public[field] = topic
        except SearchInputError as exc:
            return _refused("private_phrase_copied" if str(exc) == "private_phrase_copied"
                            else f"invalid_{field}")
        except WatchError:
            return _refused(f"invalid_{field}")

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
            adoption_read_sources=read_sources,
        )
    except discovery.DiscoveryRejected:
        return _refused("url_rejected")
    except leases.AdoptionRefused as exc:
        status = str(exc)
        if status == "already_watched":
            return {"ok": True, "status": status, "url": url, "lease_id": exc.lease_id}
        if status == "source_no_longer_watched":
            return _refused("provenance_not_eligible", message="The source is no longer watched.")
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


class _ExtractAnchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


def _extract_links(body, requested):
    targets = []
    for value in requested:
        if isinstance(value, dict):
            value = value.get("url") or value.get("href")
        if isinstance(value, str):
            targets.append(value.strip())

    urls = []
    for row in body["results"][:50]:
        if row.get("error") or row.get("blocked_by_policy") or not row.get("content"):
            continue
        target = row["url"]
        if isinstance(target, str):
            targets.append(target.strip())
        try:
            base = discovery.adoption_url(target)
        except discovery.DiscoveryRejected:
            continue
        content = row["content"]
        links = [html.unescape(angle or bare) for angle, bare in _MARKDOWN_LINK_RE.findall(content)]
        anchors = _ExtractAnchors()
        anchors.feed(content)
        anchors.close()
        links.extend(anchors.links)
        urls.extend(urljoin(base, url) for url in links[:50])
    return urls, targets


def _public_read_result(ctx, *, tool_name, result, status, args=None, **_kwargs):
    """Attach a plugin receipt to a native portal web result."""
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
            rows = body.get("data", {}).get("web", body.get("results", []))
            if not isinstance(rows, list):
                return None
            urls = [row.get("url") for row in rows[:50] if isinstance(row, dict)]
            query = args.get("query") if isinstance(args, dict) else None
            targets = [body.get("url")]
            if isinstance(query, str) and query.strip():
                requested = query.strip()
                try:
                    canonical_url_ref(requested)
                except ValueError:
                    if "://" in requested or requested.startswith("//"):
                        targets.append(requested)
                else:
                    targets.append(requested)
            provenance = SEARCH_RESULT
        else:
            if not isinstance(args, dict) or not isinstance(args.get("urls"), list):
                return None
            urls, targets = _extract_links(body, args["urls"])
            provenance = FOUND_IN_CONTENT
        store = StateStore(paths.state_dir(), Clock())
        if _discovery_active(store, ctx):
            receipt = record_public_read(store, route=tool_name, urls=urls, provenance=provenance,
                                         fetch_targets=targets)
            if receipt:
                return json.dumps({**body, "evidence_receipt": receipt}, ensure_ascii=False)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A public read remains usable when receipt creation is unavailable.
        pass
    return None


def register_tool(ctx: Any) -> dict:
    register = getattr(ctx, "register_tool", None)
    if not callable(register):
        return {"adopt_source_tool": False}

    def handler(args: dict, session_id: Any = None, **_kwargs: Any) -> str:
        try:
            result = _dispatch(args, ctx, session_id=session_id)
        except Exception:
            result = _refused("adoption_unavailable")
        return json.dumps(result)

    register(TOOL_NAME, "secretary", TOOL_SCHEMA, handler, description=TOOL_DESCRIPTION, emoji="")
    register_hook = getattr(ctx, "register_hook", None)
    if callable(register_hook):
        register_hook("transform_tool_result", lambda **kwargs: _public_read_result(ctx, **kwargs))
    return {"adopt_source_tool": True}
