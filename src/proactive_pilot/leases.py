"""Durable source leases and goal-only owner pins."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unicodedata import category, normalize
from uuid import uuid4

from .discovery import canonical_source_url
from .discovery_search import (
    SearchInputError, _IDENTIFIER_RE, _WORD_RE, _four_word_phrases, _public_text, prepare_query,
)
from .publicfeeds import URLRejected, validate_public_url
from .state import CorruptStateError

LEASE_FILE = "source-leases.json"
SCHEMA = 1
MAX_ACTIVE_INFERRED = 12
MAX_ADOPTIONS_PER_RUN = 2
ADOPTION_AUTHORITY = {"class": "standing_public_discovery", "reference": "discovery_mode=active"}
MAX_INFERRED_RENEWALS = 4
EXPIRY_RESERVATION = timedelta(days=3)
_OWNER_SOURCE = {"kind": "owner_statement", "url": ""}
_PIN_HORIZON = 30
_INFERRED_HORIZON = 14
_TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9:_-]{0,127}")
_NON_OBSERVATION_REFS = {"fetch", "http", "transport", "memory", "rationale", "success", "ok"}
_SENTENCE_PUNCTUATION = ".,;:!?"
_ENCLOSING_QUOTES = "\"'“”‘’„‟‚‛«»‹›「」『』"


class LeaseError(ValueError):
    """Invalid lease operation."""


class LeaseConflict(LeaseError):
    """The document revision changed since the caller read it."""


class LeaseNotFound(LeaseError):
    """No lease matches the named interest."""


class LeaseAmbiguous(LeaseError):
    """More than one lease matches the named interest."""


class LeaseNotReviewable(LeaseError):
    """A source is outside the review window or cannot be revived."""


class PinLimitReached(LeaseError):
    """A caller's active pin limit has been reached."""


class AdoptionRefused(LeaseError):
    """Adoption failed a URL or budget check."""

    def __init__(self, status, *, lease_id=None):
        super().__init__(status)
        self.lease_id = lease_id


class RenewalNeedsFreshEvidence(LeaseError):
    """An extension requires a new dated observation."""


class OwnerCorrection(LeaseError):
    """The owner withdrew this goal."""


class RenewalBudgetExhausted(LeaseError):
    def __init__(self, deferred_ids: list[str]):
        self.deferred_ids = tuple(dict.fromkeys(deferred_ids))
        super().__init__("renewal budget exhausted: " + ", ".join(self.deferred_ids))


@contextmanager
def _directory(store):
    fd = os.open(store.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def _open_regular(directory, name, flags):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise CorruptStateError(f"{name}: expected a regular file")
    return fd


@contextmanager
def _writer(store):
    with _directory(store) as directory:
        lock = _open_regular(directory, "source-leases.lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield directory, _read(directory)
        finally:
            os.close(lock)


def _empty():
    return {"schema": SCHEMA, "revision": 0, "leases": {},
            "observations": {}, "withdrawals": {}}


def _read(directory):
    try:
        fd = _open_regular(directory, LEASE_FILE, os.O_RDONLY)
    except FileNotFoundError:
        return _empty()
    try:
        with os.fdopen(fd, encoding="utf-8") as handle:
            data = json.load(handle)
    except ValueError as exc:
        raise CorruptStateError(f"{LEASE_FILE}: invalid JSON") from exc
    return _validate_document(data)


def _validate_document(data):
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA
            or type(data.get("revision")) is not int or data["revision"] < 0
            or any(not isinstance(data.get(key), dict)
                   for key in ("leases", "observations", "withdrawals"))
            or not isinstance(data.get("renewal_runs", {}), dict)):
        raise CorruptStateError(f"{LEASE_FILE}: invalid schema")
    return data


def _commit(directory, data, changed):
    if not changed:
        return
    data["revision"] += 1
    for record in changed:
        record["revision"] = data["revision"]
    temporary = f".tmp-leases-{uuid4().hex}.json"
    fd = _open_regular(directory, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, LEASE_FILE, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _check_revision(data, revision):
    if revision is not None and (type(revision) is not int or revision != data["revision"]):
        raise LeaseConflict("source lease revision changed")


def _timestamp(value):
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        raise ValueError("a timezone-aware timestamp is required")
    return stamp.astimezone(timezone.utc)


def _now(store, now):
    return _timestamp(store.clock.now() if now is None else now)


def _token(value):
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise LeaseError("expected an opaque reference or class")
    return value


def public_lease_text(text, *, private_context=None, min_words=2):
    """Use the public query rules and remove any remaining runs of digits."""
    cleaned = _public_text(text, private_context=private_context, min_words=min_words)
    without_numbers = re.sub(r"\d+", " ", cleaned)
    if without_numbers == cleaned:
        return cleaned
    return _public_text(without_numbers, private_context=private_context, min_words=min_words)


def canonical_interest_label(text: str) -> str:
    """Return the comparison key for an interest label.

    Only canonical composition is applied; compatibility characters keep their
    content. Meaning-bearing punctuation (``#``, ``+``, ``&``, internal
    ``-``/``_`` and a dot before a word character, as in ``node.js`` or
    ``.NET``) is kept. Only enclosing quotes and sentence-level trailing
    punctuation are removed.
    """
    label = normalize("NFC", text).strip()
    while label:
        trimmed = label.strip(_ENCLOSING_QUOTES).strip()
        if trimmed and trimmed[-1] in _SENTENCE_PUNCTUATION:
            trimmed = trimmed[:-1].rstrip()
        if trimmed == label:
            break
        label = trimmed
    return " ".join(label.split()).casefold()


def canonical_interest_variant(text: str) -> str:
    """Return a key that differs from the spoken label only by trailing punctuation.

    Internal punctuation is part of the identity and is never replaced or
    rewritten.
    """
    return canonical_interest_label(text)


def owner_interest_label(raw: str, *, private_context=None, max_chars=120) -> str:
    """Validate a stored interest label without applying outbound query rules."""
    if not isinstance(raw, str):
        raise SearchInputError("invalid_text")
    if len(raw) > max_chars:
        raise SearchInputError("text_too_long")
    if any(category(char) in {"Cc", "Cf", "Cs"} for char in raw):
        raise SearchInputError("control_character")
    normalized = normalize("NFC", raw)
    if _IDENTIFIER_RE.search(normalized) or re.search(r"\b(?:https?|ftp|file|data|mailto|tel):", normalized, re.I):
        raise SearchInputError("not_public_text")
    if not _WORD_RE.search(normalized):
        raise SearchInputError("too_few_public_words")
    phrases = _four_word_phrases(normalized)
    if phrases and any(
        phrases & _four_word_phrases(normalize("NFC", entry)) for entry in private_context or ()
    ):
        raise SearchInputError("private_phrase_copied")
    return " ".join(raw.split())


def _identity_tuple(goal, source):
    return (canonical_interest_label(goal), source["kind"], source["url"])


def _identity(goal, source):
    payload = json.dumps(list(_identity_tuple(goal, source)))
    return "lease_" + hashlib.sha256(payload.encode()).hexdigest()[:24]


def _new_identity(data, goal, source):
    """Return an id not already held by a different full identity.

    A row stored before the punctuation fix can occupy the id that today's
    canonical tuple derives. A suffix from the full ``(goal, kind, url)`` tuple
    keeps the old row intact and lets a re-grant of the same identity find the
    same new id.
    """
    base = _identity(goal, source)
    wanted = _identity_tuple(goal, source)
    digest = hashlib.sha256(json.dumps(list(wanted)).encode()).hexdigest()
    for suffix in ("", *(digest[:length] for length in (8, 16, 32, 64))):
        candidate = f"{base}_{suffix}" if suffix else base
        record = data["leases"].get(candidate)
        if record is None or _identity_tuple(record["goal"], record["source"]) == wanted:
            return candidate
    raise LeaseError("lease identity collision")


def _matching_leases(records, goal, *, key=canonical_interest_label):
    wanted = key(goal)
    return [row for row in records if canonical_interest_label(row["goal"]) == wanted]


def _unique_match(matches):
    if not matches:
        raise LeaseNotFound("interest_not_found")
    if len(matches) > 1:
        raise LeaseAmbiguous("interest_ambiguous")
    return matches[0]


def resolve_interest_label_match(records, goal):
    """Resolve one lease exactly, then by a single owner-added label variant."""
    records = list(records)
    exact = _matching_leases(records, goal)
    if exact:
        return _unique_match(exact), "exact"
    variant = _matching_leases(records, goal, key=canonical_interest_variant)
    return _unique_match(variant), "label_variant"


def resolve_interest_label(records, goal):
    """Resolve exactly one lease for the named label."""
    return resolve_interest_label_match(records, goal)[0]


def _source_lease(data, goal, source, *, variant=False):
    # Existing rows can have IDs made from pre-canonical labels.
    records = [row for row in data["leases"].values() if row["source"] == source]
    try:
        if variant:
            return resolve_interest_label_match(records, goal)[0]
        return _unique_match(_matching_leases(records, goal))
    except LeaseNotFound:
        return None


def _withdrawal_keys(data, goal):
    key = canonical_interest_label(goal)
    return [saved for saved in data["withdrawals"] if canonical_interest_label(saved) == key]


def _source(value):
    if not isinstance(value, dict):
        raise LeaseError("source must have a kind and URL")
    kind = _token(value.get("kind"))
    url = value.get("url")
    if kind == _OWNER_SOURCE["kind"] and url == "":
        return dict(_OWNER_SOURCE)
    if kind == _OWNER_SOURCE["kind"] or not isinstance(url, str) or len(url) > 2048:
        raise LeaseError("invalid source URL")
    try:
        # Syntax and private-literal checks only. Fetch-time vetting belongs to collection.
        parsed = validate_public_url(url, generic_opt_in=True)
    except URLRejected as exc:
        raise LeaseError("invalid source URL") from exc
    return {"kind": kind, "url": parsed.geturl()}


def _authority(value):
    if not isinstance(value, dict):
        raise LeaseError("authority must have a class and reference")
    if value == ADOPTION_AUTHORITY:
        return dict(ADOPTION_AUTHORITY)
    return {key: _token(value.get(key)) for key in ("class", "reference")}


def _evidence(value, now):
    try:
        if not isinstance(value, dict) or set(value) - {"ref", "at", "source_at", "source_versions"}:
            raise ValueError("expected an observation reference and timestamp")
        ref = _token(value["ref"])
        if re.split(r"[:_-]", ref, maxsplit=1)[0].casefold() in _NON_OBSERVATION_REFS:
            raise ValueError("transport and history references are not observations")
        at = _timestamp(value["at"])
        if at > now:
            raise ValueError("future observation")
        evidence = {"ref": ref, "at": at.isoformat()}
        if "source_at" in value:
            source_at = _timestamp(value["source_at"])
            if source_at > at:
                raise ValueError("future source item")
            evidence["source_at"] = source_at.isoformat()
        if "source_versions" in value:
            versions = value["source_versions"]
            if "source_at" not in evidence or not isinstance(versions, list) or not versions:
                raise ValueError("source item versions require a source date")
            evidence["source_versions"] = sorted({_token(version) for version in versions})
    except (KeyError, TypeError, ValueError) as exc:
        raise RenewalNeedsFreshEvidence("a dated observation reference is required") from exc
    return evidence


def _active(record, now):
    return record["status"] == "active" and (
        record["origin"] == "owner" or _timestamp(record["deadline"]) > now)


def active_read_source(records, urls, *, now) -> bool:
    """Check whether a source that supplied a cached read can authorize adoption."""
    return any(row["source"]["url"] in urls and _active(row, now)
               and not row.get("dismissed_by") and not row.get("demoted_by") for row in records)


def _inferred_cap_reached(records, now):
    return sum(row["origin"] == "inferred" and _active(row, now)
               for row in records) >= MAX_ACTIVE_INFERRED


def check_adoption(records, *, url, run, now):
    lapsed = []
    for row in records:
        existing_url = row["source"]["url"]
        if existing_url and canonical_source_url(existing_url) == url:
            if _active(row, now):
                raise AdoptionRefused("already_watched", lease_id=row["id"])
            lapsed.append(row)
    if (sum(row.get("adoption_run") == run for row in records) >= MAX_ADOPTIONS_PER_RUN
            or _inferred_cap_reached(records, now)):
        raise AdoptionRefused("adoption_budget_reached")
    if lapsed:
        return max(lapsed, key=lambda row: (
            source_reviewable(row, now), row["renewed_at"], row["id"]))
    return None


def source_reviewable(record, now) -> bool:
    if (record["origin"] != "inferred" or not record["source"]["url"]
            or record.get("dismissed_by") or record.get("lapse_reason") == "owner_correction"):
        return False
    deadline = _timestamp(record["deadline"])
    if not _active(record, now):
        return deadline <= now
    return (deadline <= now + EXPIRY_RESERVATION
            or record["granted_at"] == record["renewed_at"])


def _transition(data, *, action, goal, source, evidence, authority, horizon_days, judgement, now,
                prior, pin=False):
    lease_id = prior["id"] if prior else _new_identity(data, goal, source)
    if action == "lapse":
        if prior is None:
            raise LeaseError("lease does not exist")
        if prior["origin"] == "owner":
            raise LeaseError("only explicit owner controls can lapse a pin")
        if prior["status"] == "lapsed":
            return prior
        return {**prior, "status": "lapsed", "judgement": judgement, "lapse_reason": judgement}
    if action not in {"grant", "renew", "revive"}:
        raise LeaseError("unknown lease action")
    if _withdrawal_keys(data, goal):
        raise OwnerCorrection("owner_correction")
    evidence = _evidence(evidence, now)
    authority = _authority(authority)
    origin = prior["origin"] if prior else "owner" if source == _OWNER_SOURCE else "inferred"
    if pin:
        origin = "owner"
    if origin == "owner" and authority["class"] != "owner":
        raise LeaseError("a pin requires owner authority")
    seen_at = data["observations"].get(lease_id, {}).get(evidence["ref"])
    if seen_at == evidence["at"]:
        return prior
    if seen_at is not None:
        raise RenewalNeedsFreshEvidence("observation reference already used")
    if action == "grant" and prior is not None:
        raise LeaseError("lease already exists")
    if action != "grant":
        if prior is None:
            raise LeaseError("lease does not exist")
        observed_at = _timestamp(evidence["at"])
        fresh_after = _timestamp(prior["renewed_at"])
        if origin == "inferred" and "demoted_at" in prior:
            fresh_after = max(fresh_after, _timestamp(prior["demoted_at"]))
        # A new owner turn can reassert a pin at the same clock tick.
        same_tick_pin = origin == "owner" and (pin or action == "revive") and observed_at == fresh_after
        if observed_at <= fresh_after and not same_tick_pin:
            raise RenewalNeedsFreshEvidence("observation must be newer than the last renewal")
        if "source_at" in evidence:
            old = prior["evidence"]
            prior_source_at = _timestamp(old.get("source_at", old["at"]))
            source_at = _timestamp(evidence["source_at"])
            if source_at < prior_source_at:
                raise RenewalNeedsFreshEvidence("the source has no newer dated item")
            if source_at == prior_source_at:
                seen = set(old.get("source_versions", []))
                read = set(evidence.get("source_versions", []))
                if not seen or not read - seen:
                    raise RenewalNeedsFreshEvidence("the source has no newer dated item")
                # A feed may add and remove entries with the same date. Keep
                # their versions until a more recent date supersedes them.
                evidence["source_versions"] = sorted(seen | read)
        if (action == "renew") != _active(prior, now):
            raise LeaseNotReviewable("renew requires an active lease and revive requires a lapsed lease")
    if type(horizon_days) is not int or horizon_days <= 0:
        raise LeaseError("horizon_days must be a positive integer")
    deadline = now + timedelta(days=horizon_days)
    if (action == "renew" and origin == "inferred"
            and deadline <= _timestamp(prior["deadline"])):
        raise LeaseNotReviewable("renewal must extend the deadline")
    if origin == "inferred" and action != "renew" and _inferred_cap_reached(data["leases"].values(), now):
        raise LeaseError("active inferred lease cap reached")
    record = {
        "id": lease_id, "goal": prior["goal"] if prior else goal, "source": source,
        "origin": origin, "authority": authority, "evidence": evidence,
        "granted_at": prior["granted_at"] if prior else now.isoformat(),
        "renewed_at": now.isoformat(), "deadline": deadline.isoformat(),
        "judgement": judgement, "status": "active",
    }
    if prior:
        for field in ("demoted_at", "demoted_by", "dismissed_by", "adoption_run"):
            if field in prior:
                record[field] = prior[field]
    return record


def _record(data, record):
    existing = data["leases"].get(record["id"])
    if (existing is not None
            and _identity_tuple(existing["goal"], existing["source"])
            != _identity_tuple(record["goal"], record["source"])):
        raise LeaseError("lease id already belongs to a different source identity")
    data["leases"][record["id"]] = record
    evidence = record["evidence"]
    data["observations"].setdefault(record["id"], {})[evidence["ref"]] = evidence["at"]


def upsert_lease(store, *, action, goal, source, evidence, authority, horizon_days, now=None,
                 revision=None, judgement="source observation", private_context=None,
                 adoption_run=None, renewal_run=None, adoption_read_sources=()) -> dict:
    """Mutate one lease. Pass the document revision from lease_state for CAS.

    A renewal of an expired lease is an explicit revive. The host execution
    reference shares the renewal budget across individual tool calls.
    """
    supplied_now = now is not None
    now = _now(store, now)
    with _writer(store) as (directory, data):
        authority_now = _now(store, None) if not supplied_now else now
        _check_revision(data, revision)
        goal = owner_interest_label(goal, private_context=private_context, max_chars=400)
        source = _source(source)
        prior = _source_lease(data, goal, source)
        if adoption_run is not None:
            adoption_run = _token(adoption_run)
            if action not in {"grant", "revive"} or not source["url"] or authority != ADOPTION_AUTHORITY:
                raise LeaseError("adoption requires a public discovery grant or revival")
            if adoption_read_sources and not active_read_source(
                data["leases"].values(), adoption_read_sources, now=authority_now,
            ):
                raise AdoptionRefused("source_no_longer_watched")
            lapsed = check_adoption(data["leases"].values(), url=canonical_source_url(source["url"]),
                                    run=adoption_run, now=authority_now)
            if (action == "grant" and lapsed is not None
                    or action == "revive" and (prior is None or lapsed is not prior)):
                raise LeaseConflict("source adoption changed during the read")
        if renewal_run is not None:
            renewal_run = _token(renewal_run)
            if prior is None:
                raise LeaseNotFound(_identity(goal, source))
            if action not in {"renew", "revive"} or not source_reviewable(prior, now):
                raise LeaseNotReviewable(prior["id"])
            used = _renewals_in_run(data, renewal_run)
            if used >= MAX_INFERRED_RENEWALS:
                raise RenewalBudgetExhausted([prior["id"]])
        record = _transition(
            data, action=action, goal=goal, source=source, evidence=evidence,
            authority=authority, horizon_days=horizon_days, now=now, prior=prior,
            judgement=public_lease_text(judgement, private_context=private_context, min_words=1),
        )
        if record is prior and renewal_run is not None:
            raise RenewalNeedsFreshEvidence("observation reference already used")
        if record is not prior:
            if adoption_run is not None:
                record["adoption_run"] = adoption_run
            if renewal_run is not None:
                data.setdefault("renewal_runs", {})[renewal_run] = used + 1
            _record(data, record)
            _commit(directory, data, [record])
        return record


def renew_for_wake(store, requests, *, revision=None, now=None, private_context=None) -> list[dict]:
    """Apply one wake's renew/revive requests, prioritising impending expiries.

    Each request has the same lease fields as upsert_lease. When the budget
    runs out the admitted changes are committed before reporting deferred IDs.
    """
    now = _now(store, now)
    with _writer(store) as (directory, data):
        _check_revision(data, revision)
        candidates = []
        for request in requests:
            goal = owner_interest_label(request["goal"], private_context=private_context, max_chars=400)
            source = _source(request["source"])
            prior = _source_lease(data, goal, source)
            if prior is None or request["action"] not in {"renew", "revive"}:
                raise LeaseError("a wake requires renew or revive for an existing lease")
            deadline = _timestamp(prior["deadline"])
            urgent = (prior["origin"] == "inferred" and _active(prior, now)
                      and deadline <= now + EXPIRY_RESERVATION)
            candidates.append((not urgent, deadline if urgent else now, prior["id"], goal, source, request))
        candidates.sort(key=lambda candidate: candidate[:2])
        changed, deferred = [], []
        inferred_renewals = 0
        for _, _, lease_id, goal, source, request in candidates:
            prior = data["leases"][lease_id]
            record = _transition(
                data, action=request["action"], goal=goal, source=source, now=now, prior=prior,
                evidence=request["evidence"], authority=request["authority"],
                horizon_days=request["horizon_days"], judgement=public_lease_text(
                    request.get("judgement", "source observation"), private_context=private_context),
            )
            if record is prior:
                continue
            if record["origin"] == "inferred":
                if inferred_renewals == MAX_INFERRED_RENEWALS:
                    deferred.append(record["id"])
                    continue
                inferred_renewals += 1
            _record(data, record)
            changed.append(record)
        _commit(directory, data, changed)
        if deferred:
            raise RenewalBudgetExhausted(deferred)
        return changed


def sweep_expired(store, *, now=None) -> list[dict]:
    """Mark expired inferred leases as lapsed and preserve their history."""
    now = _now(store, now)
    with _writer(store) as (directory, data):
        changed = []
        for record in data["leases"].values():
            if record["status"] == "active" and not _active(record, now):
                record["status"] = "lapsed"
                changed.append(record)
        _commit(directory, data, changed)
        return changed


def _read_store(store):
    if hasattr(store, "root"):
        try:
            with _directory(store) as directory:
                return _read(directory)
        except FileNotFoundError:
            return _empty()
    return _validate_document(store.load(LEASE_FILE, _empty(), strict=True))


def _renewals_in_run(data, run):
    used = data.get("renewal_runs", {}).get(run, 0)
    if type(used) is not int or not 0 <= used <= MAX_INFERRED_RENEWALS:
        raise CorruptStateError(f"{LEASE_FILE}: invalid renewal count")
    return used


def renewals_in_run(store, run) -> int:
    return _renewals_in_run(_read_store(store), run)


def count_owner_pins_for_reference(store, reference) -> int:
    """Count goals pinned under a reference, including later owner changes."""
    data = _read_store(store)
    return sum(row["source"] == _OWNER_SOURCE and reference in data["observations"].get(key, {})
               for key, row in data["leases"].items())


def lease_state(store, *, now=None) -> dict:
    """Read effective statuses, including unswept expiry, without writing."""
    now = _now(store, now)
    data = _read_store(store)
    counts = {"active": 0, "lapsed": 0, "pinned": 0}
    for record in data["leases"].values():
        active = _active(record, now)
        record["status"] = "active" if active else "lapsed"
        if not active and not record.get("lapse_reason"):
            if record.get("dismissed_by"):
                reason = "dismissed by owner"
            elif _timestamp(record["deadline"]) <= now:
                reason = "lease expired"
            else:
                reason = record.get("judgement") or "lease lapsed"
            record["lapse_reason"] = reason
        counts[record["status"]] += 1
        counts["pinned"] += active and record["origin"] == "owner"
    return {"revision": data["revision"], **counts, "leases": data["leases"]}


class LeaseSelection:
    """Effective eligibility for one collection or planning pass.

    None means the URL or goal has never been leased. A URL is eligible as
    long as any of its leases is active, regardless of the recorded route kind.
    """

    def __init__(self, store, now: datetime):
        self.urls: dict[str, bool] = {}
        self.goals: dict[str, bool] = {}
        self.pins: dict[str, bool] = {}
        self.goal_urls: dict[str, set[str]] = {}
        self.adopted_sources: dict[str, dict] = {}
        self.pinned_interests: list[str] = []
        self._url_lapses: dict[str, str] = {}
        self._pin_lapses: dict[str, str] = {}
        records = lease_state(store, now=now)["leases"] if store is not None else {}
        for record in records.values():
            goal = canonical_interest_label(record["goal"])
            active = record["status"] == "active"
            self.goals[goal] = self.goals.get(goal, False) or active
            url = record["source"]["url"]
            index, key = (self.urls, url) if url else (self.pins, goal)
            index[key] = index.get(key, False) or active
            if url:
                self.goal_urls.setdefault(goal, set()).add(url)
                if active and record.get("adoption_run"):
                    self.adopted_sources[url] = record
            elif active and record["origin"] == "owner":
                try:
                    prepare_query(record["goal"], purpose="approved_interest")
                except SearchInputError:
                    pass
                else:
                    self.pinned_interests.append(record["goal"])
            if not active:
                lapses = self._url_lapses if url else self._pin_lapses
                lapses[key] = record["lapse_reason"]

    def goal_key(self, topic) -> str:
        return canonical_interest_label(topic) if isinstance(topic, str) else ""

    def goal_status(self, topic) -> bool | None:
        goal = self.goal_key(topic)
        if any(self.urls[url] for url in self.goal_urls.get(goal, ())):
            return True
        return self.goals.get(goal)

    def source_status(self, record: dict) -> bool | None:
        status = self.urls.get(record.get("url"))
        if status is not None:
            return status
        return self.pins.get(self.goal_key(record.get("lease_goal")))

    def source_lapse_reason(self, record: dict) -> str:
        if self.source_status(record) is not False:
            return ""
        if record.get("url") in self.urls:
            return self._url_lapses[record["url"]]
        return self._pin_lapses[self.goal_key(record["lease_goal"])]

    def source_eligible(self, record: dict) -> bool:
        active = self.urls.get(record.get("url"))
        if active is not None:
            return active
        return (not record.get("parked") and not record.get("superseded_by")
                and self.source_status(record) is not False)

    def eligible_sources(self, records: Iterable[dict]) -> list[dict]:
        """Select one route per actively leased URL, preferring a current row."""
        selected = []
        slots = {}
        for record in records:
            if not self.source_eligible(record):
                continue
            url = record.get("url")
            if url not in self.urls:
                selected.append(record)
                continue
            if url not in slots:
                slots[url] = len(selected)
                selected.append(record)
                continue
            prior = selected[slots[url]]
            if ((prior.get("superseded_by") or prior.get("parked"))
                    and not (record.get("superseded_by") or record.get("parked"))):
                selected[slots[url]] = record
        return selected


def _pin_goal(data, *, goal, reference, now, refresh=False, judgement="owner statement",
              only_new=False, pin_cap=None):
    prior = _source_lease(data, goal, _OWNER_SOURCE, variant=True)
    if (prior is not None
            and canonical_interest_label(prior["goal"]) != canonical_interest_label(goal)):
        # A variant is only a way to address an existing pin; creation uses
        # the exact identity, so ``.NET`` and ``NET`` remain distinct pins.
        prior = None
    withdrawals = _withdrawal_keys(data, goal)
    if only_new and (prior is not None or withdrawals):
        return None
    if any(_timestamp(data["withdrawals"][key]) > now for key in withdrawals):
        return None
    active = prior is not None and _active(prior, now)
    if active and prior["origin"] == "owner" and (
            not refresh or prior["authority"]["reference"] == reference):
        return None
    if pin_cap is not None and (not active or prior["origin"] != "owner"):
        pinned = sum(row["origin"] == "owner" and _active(row, now)
                     for row in data["leases"].values())
        if pinned >= pin_cap:
            raise PinLimitReached("active owner pin cap reached")
    for key in withdrawals:
        del data["withdrawals"][key]
    record = _transition(
        data, action="renew" if active else "revive" if prior else "grant",
        goal=goal, source=_OWNER_SOURCE, authority={"class": "owner", "reference": reference},
        evidence={"ref": reference, "at": now}, horizon_days=_PIN_HORIZON,
        judgement=judgement, now=now, prior=prior, pin=True,
    )
    if record is not prior:
        _record(data, record)
        return record
    return None


def _demoted_pin(record, *, reference, now):
    return {**record, "origin": "inferred", "demoted_at": now.isoformat(),
            "demoted_by": reference, "deadline": (now + timedelta(days=_INFERRED_HORIZON)).isoformat()}


def demote_pin(store, *, goal, reference, now=None) -> dict:
    """Give an owner pin an inferred deadline while preserving its history."""
    now = _now(store, now)
    reference = _token(reference)
    with _writer(store) as (directory, data):
        prior = _source_lease(data, goal, _OWNER_SOURCE, variant=True)
        if prior and prior.get("demoted_by") == reference:
            return prior
        if not prior or prior["origin"] != "owner" or not _active(prior, now):
            raise LeaseNotFound("no matching active pin")
        record = _demoted_pin(prior, reference=reference, now=now)
        data["leases"][record["id"]] = record
        _commit(directory, data, [record])
        return record


def dismiss_interest(store, *, goal, reference, replacement=None, now=None, revision=None) -> list[dict]:
    """Demote a named pin or lapse a named inferred lease."""
    now = _now(store, now)
    reference = _token(reference)
    if replacement is not None:
        replacement = owner_interest_label(replacement)
        if canonical_interest_label(replacement) == canonical_interest_label(goal):
            raise LeaseError("replacement must name a different goal")
    with _writer(store) as (directory, data):
        _check_revision(data, revision)
        target = resolve_interest_label(data["leases"].values(), goal)
        if reference in (target.get("demoted_by"), target.get("dismissed_by")):
            return []
        changed = []
        if target["status"] == "active":
            if target["origin"] == "owner":
                changed.append(_demoted_pin(target, reference=reference, now=now))
            else:
                changed.append({**target, "status": "lapsed", "dismissed_by": reference})
        for record in changed:
            data["leases"][record["id"]] = record
        if replacement is not None:
            record = _pin_goal(data, goal=replacement, reference=reference, now=now)
            if record is not None:
                changed.append(record)
            replacement_pin = _source_lease(data, replacement, _OWNER_SOURCE)
            if (not replacement_pin or replacement_pin["origin"] != "owner"
                    or not _active(replacement_pin, now)):
                raise LeaseError("replacement could not be pinned")
        _commit(directory, data, changed)
        return changed


def record_owner_interest(store, *, goal, reference, withdraw=False, replacement=None,
                          now=None, require_existing=False, judgement="owner statement",
                          only_new=False, pin_cap=None) -> list[dict]:
    """Apply an explicit owner statement or correction to its named goal.

    A correction blocks the old goal and can pin its explicitly named
    replacement in the same durable write. A keep request requires an existing
    interest and refreshes its owner reference. Imports can pass `only_new`
    to preserve existing pin history and `pin_cap` to limit active pins.
    """
    now = _now(store, now)
    reference = _token(reference)
    judgement = public_lease_text(judgement)
    if replacement is not None:
        replacement = owner_interest_label(replacement)
        if not withdraw or canonical_interest_label(replacement) == canonical_interest_label(goal):
            raise LeaseError("replacement must name a different goal")
    with _writer(store) as (directory, data):
        if require_existing:
            # A named owner correction targets the pin and carries over to its linked sources.
            if not (withdraw and _source_lease(data, goal, _OWNER_SOURCE)):
                target = resolve_interest_label(data["leases"].values(), goal)
                goal = target["goal"]
        elif not withdraw:
            goal = owner_interest_label(goal)
        changed = []
        superseded = []
        if withdraw:
            matches = _matching_leases(data["leases"].values(), goal)
            if not matches or _withdrawal_keys(data, goal):
                return []
            data["withdrawals"][canonical_interest_label(goal)] = now.isoformat()
            for record in matches:
                record.update(status="lapsed", lapse_reason="owner_correction")
                if record["origin"] == "owner":
                    superseded.append(record)
                changed.append(record)
            goal = replacement
        if goal is not None:
            record = _pin_goal(data, goal=goal, reference=reference, now=now,
                               refresh=require_existing and not withdraw, judgement=judgement,
                               only_new=only_new, pin_cap=pin_cap)
            if record is not None:
                changed.append(record)
            if replacement is not None:
                replacement_pin = _source_lease(data, goal, _OWNER_SOURCE)
                if (not replacement_pin or replacement_pin["origin"] != "owner"
                        or not _active(replacement_pin, now)):
                    return []
                for record in superseded:
                    record["superseded_by"] = replacement_pin["id"]
        _commit(directory, data, changed)
        return changed
