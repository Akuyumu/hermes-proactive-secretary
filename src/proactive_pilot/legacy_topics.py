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
from .state import StateStore, remove_if_unchanged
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
_ACCOUNTED = {"pinned", "duplicate", "already_recorded", "invalid_label", "pin_cap_reached", "shadowed"}
_JSON_WHITESPACE = re.compile(r"[ \t\r\n]*")
_PRECEDENCE_FIELDS = ("input_source", "effective_source", "effective_input_path")


def _serialise(value):
    # Fingerprint the whole field, preserving types, order, and string content.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _fingerprint(serialised):
    return hashlib.sha256(serialised.encode("utf-8")).hexdigest()


def _precedence(row):
    return tuple(row.get(key) for key in _PRECEDENCE_FIELDS)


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
    source: str
    provenance: str
    serialised: str

    @property
    def identity(self):
        return self.input_path, _fingerprint(self.serialised)

    def scope(self, effective, at):
        input_path, fingerprint = self.identity
        return {"input_path": input_path, "input_fingerprint": fingerprint,
                "input_source": self.source, "effective_source": effective.source,
                "effective_input_path": effective.input_path, "at": at}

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
        inputs.append(_Input(prefix + _FIELD, "native", _FIELD, _serialise(settings[_FIELD])))
    raw = settings.get(NATIVE_SETTINGS_KEY, _UNSET)
    blob = _native_blob(raw)
    if _FIELD in blob:
        serialised = _field_serialised(raw.strip()) if isinstance(raw, str) else _serialise(blob[_FIELD])
        inputs.append(_Input(prefix + f"{NATIVE_SETTINGS_KEY}.{_FIELD}",
                             "native", NATIVE_SETTINGS_KEY, serialised))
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


def _host_inputs(sections):
    inputs = [item for prefix, _, settings in sections for item in _native_inputs(settings, prefix)]
    # The host consults both sections for a flat key before the opaque blob.
    inputs.sort(key=lambda item: item.provenance == NATIVE_SETTINGS_KEY)
    return inputs


def _adapter_settings(getter):
    if getter is None:
        return {}
    settings = {}
    for key in (_FIELD, NATIVE_SETTINGS_KEY):
        value = getter(key, _UNSET)
        if value is not _UNSET:
            settings[key] = value
    return settings


def _read_file_topics(path, source):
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
    return _Input(str(path.absolute()), source, path.name, _field_serialised(document))


def _read_settings(path, native, policy_path):
    """Read the retired field from highest to lowest precedence."""
    host_path = _host_path(native)
    if host_path is None:
        inputs = _native_inputs(_adapter_settings(_native_getter(native)), "native:")
    else:
        from hermes_cli import config as host_config

        raw = host_config.read_user_config_raw(host_path)
        inputs = _host_inputs(_host_sections(native, host_path, raw))

    for candidate in dict.fromkeys((path, policy_path)):
        item = _read_file_topics(candidate, "user_config" if candidate == path else "policy")
        if item is not None:
            inputs.append(item)
    return inputs


def _host_settings_lock(path):
    from hermes_cli import config as host_config, plugins_state

    plugin_lock = getattr(plugins_state, "_locked_plugin_state", None)
    config_lock = getattr(host_config, "_CONFIG_LOCK", None)
    if plugin_lock is None or config_lock is None:
        return None

    @contextmanager
    def locked():
        with plugin_lock(path), config_lock:
            yield

    return locked()


def _host_unsetter(native):
    """Find an explicit host writer for removing one plugin setting, if any."""
    from hermes_cli.plugins_context import PluginContext

    if not isinstance(native, PluginContext):
        return None
    for name in ("unset_config", "remove_config", "delete_config",
                 "unset_plugin_setting", "remove_plugin_setting",
                 "delete_plugin_setting"):
        method = getattr(native, name, None)
        if callable(method):
            return lambda key: method(key)

    modules = []
    for module_name in ("plugins_state", "plugins_settings", "config"):
        try:
            module = __import__(f"hermes_cli.{module_name}", fromlist=["*"])
        except ImportError:
            continue
        modules.append(module)
    for module in modules:
        for name in ("unset_plugin_setting", "remove_plugin_setting",
                     "delete_plugin_setting"):
            function = getattr(module, name, None)
            if callable(function):
                def unset(key, _function=function):
                    _function(native.plugin_id, tuple(key.split(".")))
                return unset
    return None


def _remove_host_topics(native, path, inputs, *, lock, unset=None):
    from hermes_cli import config as host_config, managed_scope

    expected = set(item.identity for item in inputs)
    if unset is not None:
        with lock as acquired:
            if acquired is False:
                return "cleanup_deferred"
            raw = host_config.read_user_config_raw(path)
            sections = list(_host_sections(native, path, raw))
            if set(item.identity for item in _host_inputs(sections)) != expected:
                return "stale"
            targets = []
            for _, key_path, settings in sections:
                if _FIELD in settings:
                    targets.append((key_path, _FIELD, _FIELD))
                raw_value = settings.get(NATIVE_SETTINGS_KEY, _UNSET)
                if raw_value is _UNSET:
                    continue
                blob = _native_blob(raw_value)
                if _FIELD not in blob:
                    continue
                if isinstance(raw_value, str):
                    # A JSON string has no host-addressable nested key.
                    return "cleanup_deferred"
                targets.append((key_path, NATIVE_SETTINGS_KEY,
                                f"{NATIVE_SETTINGS_KEY}.{_FIELD}"))
            for key_path, key, relative in targets:
                if host_config.is_managed() or managed_scope.is_key_managed(key_path + key):
                    raise PermissionError("legacy topic settings are managed")
                unset(relative)
            after = host_config.read_user_config_raw(path)
            if _host_inputs(_host_sections(native, path, after)):
                return "cleanup_deferred"
        return "removed"

    def read_for_removal(path):
        raw = host_config.read_user_config_raw(path)
        sections = list(_host_sections(native, path, raw))
        fingerprint = tuple(item.identity for item in _host_inputs(sections))

        def remove():
            for _, key_path, settings in sections:
                for key in (_FIELD, NATIVE_SETTINGS_KEY):
                    if key not in settings:
                        continue
                    raw_value = settings[key]
                    blob = _native_blob(raw_value) if key == NATIVE_SETTINGS_KEY else settings
                    if _FIELD not in blob:
                        continue
                    if host_config.is_managed() or managed_scope.is_key_managed(key_path + key):
                        raise PermissionError("legacy topic settings are managed")
                    del blob[_FIELD]
                    if key == NATIVE_SETTINGS_KEY:
                        settings[key] = json.dumps(blob) if isinstance(raw_value, str) else blob
            host_config.atomic_config_replace(path, raw)

        return fingerprint, remove

    return remove_if_unchanged(path, tuple(item.identity for item in inputs),
                               lock=lock, read_for_removal=read_for_removal)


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


def _journal_deferred(handle, seen, item, effective, at, reason):
    scope = item.scope(effective, at)
    key = ("cleanup_deferred", item.input_path, _fingerprint(item.serialised),
           _precedence(scope))
    if key in seen:
        return
    _append(handle, **scope, outcome="cleanup_deferred", reason=reason)
    seen.add(key)


def _remove_settings(native, inputs, handle, *, clean_policy, at):
    deferred = False
    _, _, seen = _read_journal(handle)
    for source in ("policy", "user_config", "native"):
        items = [item for item in inputs if item.source == source]
        if not items or (source == "policy" and not clean_policy):
            continue
        # The host context is the only source with a verified writer lock.
        host_path = _host_path(native) if source == "native" else None
        lock = _host_settings_lock(host_path) if host_path is not None else None
        if lock is not None and not deferred:
            unset = _host_unsetter(native)
            if unset is not None:
                outcome = _remove_host_topics(native, host_path, items, lock=lock, unset=unset)
                if outcome == "removed":
                    return "removed"
                if outcome == "stale":
                    return "stale"
            # No cross-process compare-and-remove: leave the retired value in
            # place. Nothing reads the field any more, so it stays inert.
            for item in items:
                _journal_deferred(handle, seen, item, inputs[0], at,
                                  "no_cross_process_remove")
            deferred = True
            continue
        # Keep higher-precedence values in place while lower copies remain.
        reason = "lower_precedence_cleanup_deferred" if lock is not None else "no_shared_settings_lock"
        for item in items:
            path, fingerprint = item.identity
            outcome = remove_if_unchanged(path, fingerprint, lock=None)
            _journal_deferred(handle, seen, item, inputs[0], at,
                              reason if outcome == "cleanup_deferred" else outcome)
        deferred = True
    return "cleanup_deferred" if deferred else "removed"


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
            now = clock.now()
            _migrate_inputs(store, inputs, handle, now=now)
            current = _read_settings(path, native, policy_path)
            if current == inputs:
                outcome = _remove_settings(native, inputs, handle, clean_policy=clean_policy,
                                           at=now.isoformat())
                if outcome != "stale":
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
    pending = {}
    seen = set()
    count = 0
    if handle is None:
        return completed, count, seen
    handle.seek(0)
    while True:
        offset = handle.tell()
        line = handle.readline()
        if not line:
            return completed, count, seen
        if not line.endswith("\n"):
            if repair_tail:
                handle.truncate(offset)
            return completed, count, seen
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("invalid legacy topics journal row")
        if row.get("migration_id") != MIGRATION_ID:
            continue
        run = tuple(row.get(key) for key in ("input_path", "input_fingerprint", "run_id"))
        scoped = all(isinstance(part, str) for part in run)
        precedence = _precedence(row)
        if (row.get("outcome") in ("already_migrated", "cleanup_deferred")
                and all(isinstance(run[index], str) for index in (0, 1))):
            seen.add((row["outcome"], run[0], run[1], precedence))
        if row.get("outcome") == "pending" and scoped:
            value = row.get("input_value")
            if isinstance(value, str) and _fingerprint(value) == run[1]:
                pending[run] = precedence
        if row.get("outcome") != "completed":
            continue
        migrated = row.get("migrated")
        if type(migrated) is not int or migrated < 0:
            raise ValueError("invalid legacy topics migration count")
        count = max(count, migrated)
        # Unscoped legacy completion rows are only useful for reporting.
        if scoped and pending.get(run) == precedence:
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
    matched_by = "exact"
    owner_rows = [row for row in leases.lease_state(store, now=now)["leases"].values()
                  if row["source"] == {"kind": "owner_statement", "url": ""}]
    try:
        _, matched_by = leases.resolve_interest_label_match(owner_rows, goal)
    except leases.LeaseNotFound:
        pass
    except leases.LeaseAmbiguous:
        return "already_recorded", "interest_ambiguous", None
    try:
        pins = leases.record_owner_interest(
            store, goal=goal, reference=MIGRATION_ID, judgement=_JUDGEMENT,
            now=now, only_new=True, pin_cap=MIGRATION_PIN_CAP,
        )
    except leases.PinLimitReached:
        return "pin_cap_reached", "pin_cap_reached", None
    except leases.LeaseAmbiguous:
        return "already_recorded", "interest_ambiguous", None
    if pins:
        return "pinned", "label_variant" if matched_by == "label_variant" else None, goal
    return ("already_recorded", "label_variant" if matched_by == "label_variant"
            else "already_recorded", None)


def _accounted(entries, recorded):
    return isinstance(recorded, list) and len(entries) == len(recorded) and all(
        isinstance(saved, dict) and saved.get("disposition") in _ACCOUNTED
        and _serialise({key: saved[key] for key in entry if key in saved}) == _serialise(entry)
        for entry, saved in zip(entries, recorded)
    )


def _migrate_inputs(store, inputs, handle, *, now):
    result = {"migration_id": MIGRATION_ID, "outcome": "already_migrated", "migrated": [], "skipped": []}
    prior, count, seen = _read_journal(handle, repair_tail=True)
    at = now if isinstance(now, str) else now.isoformat()
    dispositioned = set()
    effective = inputs[0]
    for item in inputs:
        entries = item.entries()
        scope = item.scope(effective, at)
        previous = prior.get(item.identity)
        accounted = previous and _accounted(entries, previous.get("entries"))
        same_precedence = accounted and _precedence(previous) == _precedence(scope)
        if same_precedence:
            identity = (item.input_path, _fingerprint(item.serialised), _precedence(scope))
            key = ("already_migrated", *identity)
            deferred_key = ("cleanup_deferred", *identity)
            if key not in seen and deferred_key not in seen:
                _append(handle, **scope, run_id=previous["run_id"], outcome="already_migrated",
                        entries=previous["entries"], migrated=count)
                seen.add(key)
        else:
            run_id = uuid4().hex
            if accounted and (previous.get("effective_source") or (
                    item is effective and any(entry["disposition"] == "shadowed"
                                              for entry in previous["entries"]))):
                _append(handle, **scope, run_id=run_id, outcome="precedence_changed",
                        previous_run_id=previous["run_id"],
                        previous_effective_source=previous.get("effective_source"),
                        previous_effective_input_path=previous.get("effective_input_path"))
            _append(handle, **scope, run_id=run_id, outcome="pending",
                    input_value=item.serialised,
                    entries=[{**entry, "disposition": "pending"} for entry in entries])
            dispositions = []
            for entry in entries:
                if item is effective:
                    disposition, reason, goal = _pin_topic(store, entry["topic"],
                                                           dispositioned, now=now)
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
    return result


def migrate_topics(store, *, config, now=None) -> dict:
    """Import a supplied legacy list through the same journal and pin writer."""
    field = _FIELD
    value = config
    if isinstance(config, dict):
        field = _FIELD if _FIELD in config else "topics"
        value = config.get(field)
    item = _Input(f"supplied:{field}", "supplied", field, _serialise(value))
    if not item.entries():
        return {"migration_id": MIGRATION_ID, "outcome": "empty", "migrated": [], "skipped": []}
    with _open_journal(store.root, write=True) as handle:
        return _migrate_inputs(store, [item], handle, now=store.clock.now() if now is None else now)
