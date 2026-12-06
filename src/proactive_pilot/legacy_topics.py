"""One-time import of owner-configured legacy topics as goal-only pins."""
from __future__ import annotations

import fcntl
import json
import os
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from . import leases
from .discovery_search import SearchInputError, _journal_opener
from .userconfig import ConfigError, NATIVE_SETTINGS_KEY

JOURNAL_NAME = "legacy-topics-migration.jsonl"
MIGRATION_ID = "legacy-topics-v1"
MIGRATION_PIN_CAP = 12
_JUDGEMENT = "migrated from legacy topics"
_MISSING = object()


def _decode(value):
    if isinstance(value, str):
        try:
            return json.loads(value) if value.strip() else []
        except ValueError as exc:
            raise ConfigError("legacy topics are not valid JSON") from exc
    return value


def _topic_values(value):
    value = _decode(value)
    if isinstance(value, dict):
        return _topic_values(value.get("topics", _MISSING))
    if value is _MISSING:
        return None
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError("legacy topics must be a list")
    return value


def _entries(config):
    sources = [("", config)]
    if isinstance(config, dict):
        sources.extend((key, config.get(key, {}))
                       for key in (NATIVE_SETTINGS_KEY, "user_config.json"))
    found = False
    for source, blob in sources:
        blob = _decode(blob)
        field = "public_interests"
        if isinstance(blob, dict):
            field = "public_interests" if "public_interests" in blob else "topics"
            blob = blob.get(field, _MISSING)
        values = _topic_values(blob)
        if values is None:
            continue
        if not found and not values:
            # An explicit clear takes precedence over older copies.
            return
        found = True
        for topic in values:
            yield {"topic": topic, "provenance": source or field}


def effective_topics(user_config: dict) -> list[dict]:
    """Read the ordered topic entries from raw settings and the loaded file."""
    seen = set()
    entries = []
    for entry in _entries(user_config):
        topic = entry["topic"]
        if isinstance(topic, str):
            key = " ".join(topic.split()).casefold()
            if key in seen:
                continue
            seen.add(key)
        entries.append(entry)
    return entries


@contextmanager
def _open_journal(state_dir, *, write):
    path = Path(state_dir) / JOURNAL_NAME
    try:
        handle = open(path, "a+" if write else "r", encoding="utf-8", opener=_journal_opener)
    except FileNotFoundError:
        if write:
            raise
        yield None
        return
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        handle.seek(0)
        yield handle


def _completed_count(handle, *, repair_tail=False):
    if handle is None:
        return None
    count = None
    while True:
        offset = handle.tell()
        line = handle.readline()
        if not line:
            return count
        if not line.endswith("\n"):
            # A process may have stopped in the middle of appending a row.
            if repair_tail:
                handle.truncate(offset)
            return count
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("invalid legacy topics journal row")
        if row.get("migration_id") == MIGRATION_ID and row.get("outcome") == "completed":
            count = row.get("migrated")
            if type(count) is not int or count < 0:
                raise ValueError("invalid legacy topics migration count")


def _append(handle, **row):
    if handle is not None:
        handle.write(json.dumps({"migration_id": MIGRATION_ID, **row}) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def migrated_count(state_dir) -> int:
    """Read the completed migration count, including pins since dismissed."""
    with _open_journal(state_dir, write=False) as handle:
        return _completed_count(handle) or 0


def _pin_topics(store, entries, result, *, now):
    seen = set()
    for entry in entries:
        try:
            goal = leases.public_lease_text(entry["topic"])
            if goal != " ".join(entry["topic"].split()):
                raise SearchInputError("not_public_text")
            key = goal.casefold()
            if key in seen:
                result["skipped"].append({**entry, "reason": "duplicate"})
                continue
            seen.add(key)
            pins = leases.record_owner_interest(
                store, goal=goal, reference=MIGRATION_ID, judgement=_JUDGEMENT,
                now=now, only_new=True, pin_cap=MIGRATION_PIN_CAP,
            )
        except SearchInputError as exc:
            result["skipped"].append({**entry, "reason": str(exc)})
        except leases.PinLimitReached:
            result["skipped"].append({**entry, "reason": "pin_cap_reached"})
        else:
            if pins:
                result["migrated"].append({**entry, "topic": goal})
            else:
                result["skipped"].append({**entry, "reason": "already_recorded"})


def migrate_topics(store, *, config, now=None, journal=True) -> dict:
    """Pin eligible topics once, recording intent before writing any leases.

    With journaling disabled, existing pin history still prevents repeat writes
    for the same topics, but a new completion row is never persisted.
    """
    result = {"migration_id": MIGRATION_ID, "outcome": "empty", "migrated": [], "skipped": []}
    entries = list(_entries(config))
    if not entries:
        return result

    now = store.clock.now() if now is None else now
    at = now if isinstance(now, str) else now.isoformat()
    # Keep the journal locked through completion so concurrent starts cannot
    # both claim the import. A lone pending row allows a retry after failure.
    with _open_journal(store.root, write=journal) as handle:
        completed = _completed_count(handle, repair_tail=journal)
        writer = handle if journal else None
        if completed is not None:
            result["outcome"] = "already_migrated"
            _append(writer, at=at, outcome=result["outcome"], migrated=completed)
            return result

        _append(writer, at=at, outcome="pending", topics=len(entries))
        _pin_topics(store, entries, result, now=now)
        result["outcome"] = "completed"
        if writer is not None:
            count = leases.count_owner_pins_for_reference(store, MIGRATION_ID)
            _append(writer, at=at, outcome=result["outcome"], migrated=count,
                    skipped=dict(Counter(entry["reason"] for entry in result["skipped"])))
    return result
