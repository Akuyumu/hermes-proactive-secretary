"""One-time import of owner-configured legacy topics as goal-only pins."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import leases
from .discovery_search import SearchInputError, _journal_opener
from .state import StateStore, _atomic_write
from .userconfig import (
    ConfigError, NATIVE_SETTINGS_KEY, _classify_native, _native_getter, _UNSET,
)

# Migration allowlist: src/proactive_pilot/legacy_topics.py is the sole module
# allowed to reference the retired setting.
_FIELD = "public_interests"
RETIRED_CONFIG_FIELDS = frozenset({_FIELD})
JOURNAL_NAME = "legacy-topics-migration.jsonl"
MIGRATION_ID = "legacy-topics-v1"
MIGRATION_PIN_CAP = 12
_JUDGEMENT = "migrated from legacy topics"
_MISSING = object()
_ACCOUNTED = {"pinned", "duplicate", "already_recorded", "invalid_label", "pin_cap_reached", "shadowed"}
_JSON_WHITESPACE = re.compile(r"[ \t\r\n]*")


def _serialise(value):
    # Fingerprint the whole field, preserving types, order, and string content.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _fingerprint(serialised):
    return hashlib.sha256(serialised.encode("utf-8")).hexdigest()


def _field_serialised(document):
    """Find the exact field token in an already parsed JSON object."""
    decode = json.JSONDecoder().raw_decode
    skip_space = _JSON_WHITESPACE.match
    offset = skip_space(document, skip_space(document).end() + 1).end()
    serialised = None
    while True:
        key, end = decode(document, offset)
        start = skip_space(document, skip_space(document, end).end() + 1).end()
        _, end = decode(document, start)
        if key == _FIELD:
            if serialised is not None:
                raise ConfigError("duplicate legacy topics field")
            serialised = document[start:end]
        offset = skip_space(document, end).end()
        if document[offset] == "}":
            return serialised
        offset = skip_space(document, offset + 1).end()


def _topic_values(value):
    if isinstance(value, str):
        try:
            return _topic_values(json.loads(value)) if value.strip() else []
        except json.JSONDecodeError as exc:
            raise ConfigError("legacy topics are not valid JSON") from exc
    if isinstance(value, dict) and "topics" in value:
        return _topic_values(value["topics"])
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError("legacy topics must be a list")
    return value


@dataclass(frozen=True)
class _Input:
    input_path: str
    provenance: str
    serialised: str

    @property
    def identity(self):
        return self.input_path, _fingerprint(self.serialised)

    def entries(self):
        return [{"topic": topic, "provenance": self.provenance}
                for topic in _topic_values(json.loads(self.serialised))]


def _native_blob(value):
    state, blob = _classify_native(value)
    if state == "invalid":
        raise ConfigError(f"invalid native user_config setting: {blob}")
    return blob or {}


def _native_inputs(settings, prefix):
    inputs = []
    if _FIELD in settings:
        inputs.append(_Input(prefix + _FIELD, _FIELD, _serialise(settings[_FIELD])))
    raw = settings.get(NATIVE_SETTINGS_KEY, _UNSET)
    blob = _native_blob(raw)
    if _FIELD in blob:
        serialised = _field_serialised(raw.strip()) if isinstance(raw, str) else _serialise(blob[_FIELD])
        inputs.append(_Input(prefix + f"{NATIVE_SETTINGS_KEY}.{_FIELD}",
                             NATIVE_SETTINGS_KEY, serialised))
    return inputs


def _host_path(native):
    if native is None or isinstance(native, Mapping):
        return None
    try:
        from hermes_cli.plugins_context import PluginContext
    except ImportError:
        return None
    if isinstance(native, PluginContext):
        from hermes_cli import config as host_config

        return host_config.get_config_path()
    return None


def _host_sections(native, path, raw):
    from hermes_cli.plugins_state import _plugin_settings_entry

    entry = _plugin_settings_entry(raw, native.plugin_id) or {}
    for section in ("settings", "config"):
        settings = entry.get(section)
        if isinstance(settings, MutableMapping):
            key_path = f"plugins.entries.{native.plugin_id}.{section}."
            yield f"{path.absolute()}#{key_path}", key_path, settings


def _adapter_settings(getter):
    if getter is None:
        return {}
    settings = {}
    for key in (_FIELD, NATIVE_SETTINGS_KEY):
        value = getter(key, _UNSET)
        if value is not _UNSET:
            settings[key] = value
    return settings


def _read_file_topics(path):
    try:
        raw = path.read_bytes()
        document = raw.decode("utf-8")
        if not document.strip():
            return None
        blob = json.loads(document)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read legacy topics from {path}: {exc}") from exc
    if not isinstance(blob, dict) or _FIELD not in blob:
        return None
    item = _Input(str(path.absolute()), path.name, _field_serialised(document))
    return item, blob, raw


def _read_settings(path, native, policy_path):
    """Read the retired field from highest to lowest precedence."""
    host_path = _host_path(native)
    if host_path is None:
        inputs = _native_inputs(_adapter_settings(_native_getter(native)), "native:")
    else:
        from hermes_cli import config as host_config

        raw = host_config.read_user_config_raw(host_path)
        inputs = [item for prefix, _, settings in _host_sections(native, host_path, raw)
                  for item in _native_inputs(settings, prefix)]
        # The host consults both sections for a flat key before the opaque blob.
        inputs.sort(key=lambda item: item.provenance == NATIVE_SETTINGS_KEY)

    for candidate in dict.fromkeys((path, policy_path)):
        saved = _read_file_topics(candidate)
        if saved is not None:
            item, _, _ = saved
            inputs.append(item)
    return inputs


def _native_replacement(settings, prefix, completed):
    inputs = _native_inputs(settings, prefix)
    if any(item.identity not in completed for item in inputs):
        return None
    updates = {}
    if any(item.provenance == NATIVE_SETTINGS_KEY for item in inputs):
        raw = settings[NATIVE_SETTINGS_KEY]
        blob = _native_blob(raw)
        del blob[_FIELD]
        updates[NATIVE_SETTINGS_KEY] = json.dumps(blob) if isinstance(raw, str) else blob
    if _FIELD in settings:
        updates[_FIELD] = _MISSING
    return updates


def _apply_native_updates(updates, setter, unsetter):
    for key, value in updates.items():
        if value is _MISSING:
            if callable(unsetter):
                unsetter(key)
        elif callable(setter):
            setter(key, value)


def _remove_native(native, completed):
    path = _host_path(native)
    if path is None:
        getter = _native_getter(native)
        if getter is None:
            return True
        if isinstance(native, MutableMapping):
            setter, unsetter = native.__setitem__, native.__delitem__
        else:
            setter = getattr(native, "set_config", None)
            unsetter = getattr(native, "unset_config", None)
        for key in (NATIVE_SETTINGS_KEY, _FIELD):
            value = getter(key, _UNSET)
            if value is _UNSET:
                continue
            updates = _native_replacement({key: value}, "native:", completed)
            if updates is None:
                return False
            _apply_native_updates(updates, setter, unsetter)
        return True

    from hermes_cli import config as host_config, managed_scope
    from hermes_cli.plugins_state import _locked_plugin_state

    # Use the host writer's locks for the comparison and replacement.
    with _locked_plugin_state(path), host_config._CONFIG_LOCK:
        raw = host_config.read_user_config_raw(path)
        changed = False
        for prefix, key_path, settings in _host_sections(native, path, raw):
            updates = _native_replacement(settings, prefix, completed)
            if updates is None:
                return False
            if not updates:
                continue
            if host_config.is_managed() or any(
                    managed_scope.is_key_managed(key_path + key) for key in updates):
                raise PermissionError("legacy topic settings are managed")
            _apply_native_updates(updates, settings.__setitem__, settings.__delitem__)
            changed = True
        if changed:
            host_config.atomic_config_replace(path, raw)
    return True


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


def _remove_file_topics(path, completed):
    saved = _read_file_topics(path)
    if saved is None:
        return True
    item, blob, raw = saved
    if item.identity not in completed:
        return False
    del blob[_FIELD]

    def unchanged():
        # Recheck after the replacement is written and synced. Changes to
        # sibling settings also need a fresh read before rewriting the file.
        try:
            return path.read_bytes() == raw
        except FileNotFoundError:
            return False

    return _atomic_write(path, blob, before_replace=unchanged)


def _remove_settings(native, path, policy_path, completed, *, clean_policy):
    # Keep the effective source in place until the lower-precedence copies
    # have been cleaned up, so a retry cannot promote a shadowed copy.
    paths = (policy_path, path) if clean_policy else (path,)
    for candidate in dict.fromkeys(paths):
        if not _remove_file_topics(candidate, completed):
            return False
    return _remove_native(native, completed)


def migrate_settings(*, native, path, state_dir, clock, policy_path=None, clean_policy=True):
    """Account for persisted topics and remove only the journalled values."""
    path = Path(path)
    policy_path = Path(policy_path) if policy_path is not None else path.with_name("policy.json")
    inputs = _read_settings(path, native, policy_path)
    if not inputs or not inputs[0].entries():
        return
    store = StateStore(state_dir, clock)
    with _open_journal(store.root, write=True) as handle:
        inputs = _read_settings(path, native, policy_path)
        while inputs and inputs[0].entries():
            _, completed = _migrate_inputs(store, inputs, handle, now=clock.now())
            current = _read_settings(path, native, policy_path)
            if current == inputs and _remove_settings(
                    native, path, policy_path, completed, clean_policy=clean_policy):
                return
            inputs = _read_settings(path, native, policy_path)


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
        if write and os.fstat(handle.fileno()).st_size == 0:
            # Persist the journal name and a possibly newly created state directory.
            for parent in (path.parent, path.parent.parent):
                directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        handle.seek(0)
        yield handle


def _read_journal(handle, *, repair_tail=False):
    completed = {}
    pending = set()
    count = 0
    if handle is None:
        return completed, count
    handle.seek(0)
    while True:
        offset = handle.tell()
        line = handle.readline()
        if not line:
            return completed, count
        if not line.endswith("\n"):
            if repair_tail:
                handle.truncate(offset)
            return completed, count
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("invalid legacy topics journal row")
        if row.get("migration_id") != MIGRATION_ID:
            continue
        run = tuple(row.get(key) for key in ("input_path", "input_fingerprint", "run_id"))
        scoped = all(isinstance(part, str) for part in run)
        if row.get("outcome") == "pending" and scoped:
            value = row.get("input_value")
            if isinstance(value, str) and _fingerprint(value) == run[1]:
                pending.add(run)
        if row.get("outcome") != "completed":
            continue
        migrated = row.get("migrated")
        if type(migrated) is not int or migrated < 0:
            raise ValueError("invalid legacy topics migration count")
        count = max(count, migrated)
        # Unscoped legacy completion rows are only useful for reporting.
        if scoped and run in pending:
            completed[run[:2]] = row


def _append(handle, **row):
    handle.write(json.dumps({"migration_id": MIGRATION_ID, **row}) + "\n")
    handle.flush()
    os.fsync(handle.fileno())


def migrated_count(state_dir) -> int:
    """Read the completed migration count, including pins since dismissed."""
    with _open_journal(state_dir, write=False) as handle:
        return _read_journal(handle)[1]


def _pin_topic(store, topic, seen, *, now):
    try:
        goal = leases.owner_interest_label(topic)
    except SearchInputError as exc:
        return "invalid_label", str(exc), None
    key = leases.canonical_interest_label(goal)
    if key in seen:
        return "duplicate", "duplicate", None
    seen.add(key)
    try:
        pins = leases.record_owner_interest(
            store, goal=goal, reference=MIGRATION_ID, judgement=_JUDGEMENT,
            now=now, only_new=True, pin_cap=MIGRATION_PIN_CAP,
        )
    except leases.PinLimitReached:
        return "pin_cap_reached", "pin_cap_reached", None
    except leases.LeaseAmbiguous:
        return "already_recorded", "already_recorded", None
    if pins:
        return "pinned", None, goal
    return "already_recorded", "already_recorded", None


def _accounted(entries, recorded):
    return isinstance(recorded, list) and len(entries) == len(recorded) and all(
        isinstance(saved, dict) and saved.get("disposition") in _ACCOUNTED
        and _serialise({key: saved[key] for key in entry if key in saved}) == _serialise(entry)
        for entry, saved in zip(entries, recorded)
    )


def _migrate_inputs(store, inputs, handle, *, now):
    result = {"migration_id": MIGRATION_ID, "outcome": "already_migrated", "migrated": [], "skipped": []}
    prior, count = _read_journal(handle, repair_tail=True)
    completed = set()
    at = now if isinstance(now, str) else now.isoformat()
    seen = set()
    for index, item in enumerate(inputs):
        entries = item.entries()
        input_path, fingerprint = item.identity
        scope = {"input_path": input_path, "input_fingerprint": fingerprint, "at": at}
        previous = prior.get(item.identity)
        if previous and _accounted(entries, previous.get("entries")):
            _append(handle, **scope, run_id=previous["run_id"], outcome="already_migrated",
                    entries=previous["entries"], migrated=count)
        else:
            run_id = uuid4().hex
            _append(handle, **scope, run_id=run_id, outcome="pending",
                    input_value=item.serialised,
                    entries=[{**entry, "disposition": "pending"} for entry in entries])
            dispositions = []
            for entry in entries:
                if index == 0:
                    disposition, reason, goal = _pin_topic(store, entry["topic"], seen, now=now)
                else:
                    disposition, reason, goal = "shadowed", "shadowed", None
                accounted = {**entry, "disposition": disposition}
                if reason is not None:
                    accounted["reason"] = reason
                    result["skipped"].append({**entry, "reason": reason})
                else:
                    result["migrated"].append({**entry, "topic": goal})
                dispositions.append(accounted)
            if not _accounted(entries, dispositions):
                raise ValueError("incomplete legacy topics migration")
            result["outcome"] = "completed"
            count = max(count, leases.count_owner_pins_for_reference(store, MIGRATION_ID))
            _append(handle, **scope, run_id=run_id, outcome="completed",
                    entries=dispositions, migrated=count)
        completed.add(item.identity)
    return result, completed


def migrate_topics(store, *, config, now=None) -> dict:
    """Import a supplied legacy list through the same journal and pin writer."""
    field = _FIELD
    value = config
    if isinstance(config, dict):
        field = _FIELD if _FIELD in config else "topics"
        value = config.get(field)
    item = _Input(f"supplied:{field}", field, _serialise(value))
    if not item.entries():
        return {"migration_id": MIGRATION_ID, "outcome": "empty", "migrated": [], "skipped": []}
    with _open_journal(store.root, write=True) as handle:
        result, _ = _migrate_inputs(store, [item], handle, now=store.clock.now() if now is None else now)
    return result
