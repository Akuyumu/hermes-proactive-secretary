"""One-time import of owner-configured legacy topics as goal-only pins."""
from __future__ import annotations

import fcntl
import json
import os
from collections import Counter
from collections.abc import MutableMapping
from contextlib import contextmanager
from pathlib import Path

from . import leases
from .discovery_search import SearchInputError, _journal_opener
from .state import StateStore, _atomic_write
from .userconfig import (
    ConfigError, NATIVE_SETTINGS_KEY, _native_getter, _read_config_file,
    _read_native_setting, _UNSET,
)

# Migration allowlist: src/proactive_pilot/legacy_topics.py is the sole module
# allowed to reference the retired setting.
_FIELD = "public_interests"
RETIRED_CONFIG_FIELDS = frozenset({_FIELD})
_USER_FILE = "user_config.json"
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
                       for key in (NATIVE_SETTINGS_KEY, _USER_FILE))
    found = False
    for source, blob in sources:
        blob = _decode(blob)
        field = _FIELD
        if isinstance(blob, dict):
            field = _FIELD if _FIELD in blob else "topics"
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


def _read_settings(path, native):
    """Read migration inputs before the normal configuration is validated."""
    config = {}
    getter = _native_getter(native)
    if getter is not None:
        flat = getter(_FIELD, _UNSET)
        if flat is not _UNSET:
            config[_FIELD] = flat
    state, blob = _read_native_setting(native)
    if state == "invalid":
        raise ConfigError(f"invalid native user_config setting: {blob}")
    if state == "ok":
        config[NATIVE_SETTINGS_KEY] = blob
    if path.exists():
        config[_USER_FILE] = _read_config_file(path)
    return config


def _without_topics(blob, expected):
    """Return a replacement only when the field still has the migrated value."""
    raw = _decode(blob)
    previous = _decode(expected)
    if not isinstance(raw, dict) or not isinstance(previous, dict):
        return _MISSING
    value = raw.get(_FIELD, _MISSING)
    if value != previous.get(_FIELD, _MISSING) or not _topic_values(value):
        return _MISSING
    cleaned = {key: value for key, value in raw.items() if key != _FIELD}
    return json.dumps(cleaned) if isinstance(blob, str) else cleaned


def _remove_native_fields(settings, config):
    removed = []
    value = settings.get(_FIELD, _MISSING)
    if value == config.get(_FIELD, _MISSING) and _topic_values(value):
        del settings[_FIELD]
        removed.append("native flat setting")
    blob = _without_topics(settings.get(NATIVE_SETTINGS_KEY), config.get(NATIVE_SETTINGS_KEY))
    if blob is not _MISSING:
        settings[NATIVE_SETTINGS_KEY] = blob
        removed.append("native user_config")
    return removed


def _remove_host_fields(native, config):
    from hermes_cli import config as host_config, managed_scope
    from hermes_cli.plugins_state import _locked_plugin_state, _plugin_settings_entry

    path = host_config.get_config_path()
    # PluginContext has a merge-only setter. Hold its writer lock for an
    # atomic replacement of the raw document so sibling settings survive.
    with _locked_plugin_state(path), host_config._CONFIG_LOCK:
        raw = host_config.read_user_config_raw(path)
        entry = _plugin_settings_entry(raw, native.plugin_id) or {}
        removed = []
        for section in ("settings", "config"):
            settings = entry.get(section)
            if not isinstance(settings, dict):
                continue
            prefix = f"plugins.entries.{native.plugin_id}.{section}."
            if host_config.is_managed() or any(
                    managed_scope.is_key_managed(prefix + key)
                    for key in (_FIELD, NATIVE_SETTINGS_KEY)):
                raise PermissionError("legacy topic settings are managed")
            removed.extend(_remove_native_fields(settings, config))
        if removed:
            host_config.atomic_config_replace(path, raw)
        return removed


def _remove_native(native, config):
    blob = config.get(NATIVE_SETTINGS_KEY) or {}
    if not (_topic_values(config.get(_FIELD, _MISSING))
            or _topic_values(blob.get(_FIELD, _MISSING))):
        return []
    if isinstance(native, MutableMapping):
        return _remove_native_fields(native, config)
    try:
        from hermes_cli.plugins_context import PluginContext
    except ImportError:
        PluginContext = ()
    if isinstance(native, PluginContext):
        return _remove_host_fields(native, config)

    removed = []
    getter = _native_getter(native)
    if getter is None:
        return removed
    # Small context adapters may expose deletion directly. Never use the
    # setter with null as a substitute for deleting a key.
    unset = getattr(native, "unset_config", None)
    value = getter(_FIELD, _MISSING)
    if callable(unset) and value == config.get(_FIELD, _MISSING) and _topic_values(value):
        unset(_FIELD)
        removed.append("native flat setting")
    setter = getattr(native, "set_config", None)
    if callable(setter):
        blob = _without_topics(getter(NATIVE_SETTINGS_KEY, None), config.get(NATIVE_SETTINGS_KEY))
        if blob is not _MISSING:
            setter(NATIVE_SETTINGS_KEY, blob)
            removed.append("native user_config")
    return removed


def preserve_unmigrated_settings(raw, payload):
    """Carry the opaque retired field across edits until startup can import it."""
    if isinstance(raw, dict) and _FIELD in raw:
        return {**payload, _FIELD: raw[_FIELD]}
    return payload


def preserve_unmigrated_file_settings(path, payload):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return payload
    return preserve_unmigrated_settings(raw, payload)


def migrate_settings(*, native, path, state_dir, clock):
    """Import saved settings at startup, then delete migrated config values."""
    path = Path(path)
    config = _read_settings(path, native)
    if not next(_entries(config), None):
        return
    store = StateStore(state_dir, clock)
    result = migrate_topics(store, config=config)
    if result["outcome"] not in {"completed", "already_migrated"}:
        return

    with _open_journal(store.root, write=True) as handle:
        at = clock.now().isoformat()
        removed = _remove_native(native, config)
        if removed:
            _append(handle, at=at, outcome="removed", settings=removed)
        if _USER_FILE in config and path.exists():
            blob = _without_topics(_read_config_file(path), config[_USER_FILE])
            if blob is not _MISSING:
                _atomic_write(path, blob)
                _append(handle, at=at, outcome="removed", settings=[_USER_FILE])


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
