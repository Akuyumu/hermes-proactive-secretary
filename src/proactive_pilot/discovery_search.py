"""One journaled public search through the existing native search bridge."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections import deque
from datetime import datetime
from unicodedata import normalize
from urllib.parse import unquote_to_bytes, unquote_plus, urlsplit
from uuid import uuid4

from .discovery import DiscoveryRejected, vet_discovered_url
from .policy import load_policy
from .publicfeeds import canonical_host
from .searchbridge import (
    STATUS_EMPTY,
    STATUS_INVALID,
    STATUS_OK,
    STATUS_RATE_LIMITED,
    STATUS_UNSUPPORTED,
    build_native_bridge,
)

JOURNAL_NAME = "discovery-queries.jsonl"
MAX_LIMIT = 10
SEARCH_RESULT = "search_result"
FOUND_IN_CONTENT = "found_in_content"
LEASED_READ = "leased_read"
_URL_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PERCENT_ENCODED = re.compile(r"%([0-9A-Fa-f]{2})")
_PERCENT_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
_KEY_DIGEST_SCHEME = "v2:"
_WORD_RE = re.compile(r"[^\W_]+")
_IDENTIFIER_RE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*:)?//\S+"
    r"|(?:mailto:)?[\w.!#$%&'*+/=?^`{|}~+-]+@[\w-]+(?:\.[\w-]+)*"
    r"|(?<![\w.-])(?:[\w-]+\.)+[a-z]{2,63}(?![\w-])(?::\d+)?(?:[/?#]\S*)?"
    r"|(?<!\w)(?:tel:\s*)?\+?\(?\d(?:[ .()/\-]*\d){6,}(?:[ -]*(?:ext\.?|x|#) *\d+)?\)?(?!\w)"
    r"|@[\w-]+(?:\.[\w-]+)*"
    r"|\d{6,}",
    re.IGNORECASE,
)


class SearchInputError(ValueError):
    """Invalid public search input, with a fixed reason code."""


def _four_word_phrases(text: str) -> set[tuple[str, ...]]:
    words = _WORD_RE.findall(text.casefold())
    return set(zip(words, words[1:], words[2:], words[3:]))


def _public_text(raw: str, *, private_context: list[str] | None, min_words: int) -> str:
    if not isinstance(raw, str):
        raise SearchInputError("invalid_text")
    text = " ".join(raw.split())
    if not text:
        raise SearchInputError("empty_text")
    if len(text) > 400 or len(_WORD_RE.findall(text)) > 24:
        raise SearchInputError("text_too_long")
    cleaned = " ".join(token for token in _IDENTIFIER_RE.sub(" ", text).split()
                       if _WORD_RE.search(token))
    if len(_WORD_RE.findall(cleaned)) < min_words:
        raise SearchInputError("too_few_public_words")

    # As in the interest proposer, compare actual phrases from ephemeral
    # context so generic subjects can still pass without an entity blacklist.
    phrases = _four_word_phrases(text) | _four_word_phrases(cleaned)
    if phrases and any(phrases & _four_word_phrases(entry) for entry in private_context or []):
        raise SearchInputError("private_phrase_copied")
    return cleaned


def prepare_query(raw: str, *, purpose: str, private_context: list[str] | None = None) -> str:
    """Apply the same public-phrase rules for every purpose."""
    return _public_text(raw, private_context=private_context, min_words=2)


def _journal_opener(path: str, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("public read journal must be a regular file")
    return fd


def _normalize_percent_encoding(text: str) -> str:
    """Decode unreserved percent escapes and uppercase every other escape."""
    def replace(match):
        char = chr(int(match.group(1), 16))
        return char if char in _URL_UNRESERVED else f"%{match.group(1).upper()}"
    return _PERCENT_ENCODED.sub(replace, text)


def _decode_escaped_run(encoded: str) -> str:
    """Decode one run of percent escapes, keeping non-UTF-8 octets encoded."""
    data = unquote_to_bytes(encoded)
    parts = []
    index = 0
    while index < len(data):
        byte = data[index]
        if byte < 0x80:
            parts.append(chr(byte))
            index += 1
            continue
        if 0xC2 <= byte <= 0xDF:
            length = 2
        elif 0xE0 <= byte <= 0xEF:
            length = 3
        elif 0xF0 <= byte <= 0xF4:
            length = 4
        else:
            parts.append(encoded[index * 3:index * 3 + 3])
            index += 1
            continue
        candidate = data[index:index + length]
        try:
            parts.append(candidate.decode("utf-8", errors="strict"))
        except UnicodeDecodeError:
            parts.append(encoded[index * 3:index * 3 + 3])
            index += 1
        else:
            index += length
    return "".join(parts)


def _unquote_preserving_invalid(text: str) -> str:
    """Decode UTF-8 escapes while preserving octets that are not UTF-8."""
    parts = []
    cursor = 0
    for match in _PERCENT_RUN.finditer(text):
        parts.append(text[cursor:match.start()])
        parts.append(_decode_escaped_run(match.group(0)))
        cursor = match.end()
    parts.append(text[cursor:])
    return "".join(parts)


def _lower_preserving_escapes(text: str) -> str:
    """Lowercase text without changing any remaining percent escapes."""
    parts = []
    cursor = 0
    for match in _PERCENT_ENCODED.finditer(text):
        parts.append(text[cursor:match.start()].lower())
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(text[cursor:].lower())
    return "".join(parts)


def _remove_dot_segments(path: str) -> str:
    """Resolve ``.`` and ``..`` path segments as RFC 3986 section 5.2.4 says."""
    remaining = path
    output = ""
    while remaining:
        if remaining.startswith("../"):
            remaining = remaining[3:]
        elif remaining.startswith("./"):
            remaining = remaining[2:]
        elif remaining.startswith("/./"):
            remaining = "/" + remaining[3:]
        elif remaining == "/.":
            remaining = "/"
        elif remaining.startswith("/../"):
            remaining = "/" + remaining[4:]
            output = output.rsplit("/", 1)[0]
        elif remaining == "/..":
            remaining = "/"
            output = output.rsplit("/", 1)[0]
        elif remaining in {".", ".."}:
            remaining = ""
        else:
            boundary = remaining.find("/", 1 if remaining.startswith("/") else 0)
            if boundary < 0:
                output += remaining
                remaining = ""
            else:
                output += remaining[:boundary]
                remaining = remaining[boundary:]
    return output


def _canonical_url(url: str, *, echo: bool) -> str:
    """Normalize one URL for the requested relation."""
    if not isinstance(url, str) or any(char.isspace() for char in url):
        raise ValueError("expected a web URL")
    parsed = urlsplit(url)
    host_text = parsed.hostname or ""
    try:
        if echo:
            host_text = _unquote_preserving_invalid(host_text)
        else:
            host_text = _normalize_percent_encoding(host_text)
    except UnicodeError as exc:
        raise ValueError("expected a web URL") from exc
    host = canonical_host(host_text)
    if echo:
        host = host.removeprefix("www.")
    default_port = {"http": 80, "https": 443}.get(parsed.scheme)
    if not host or default_port is None or parsed.username is not None:
        raise ValueError("expected a web URL")
    if echo:
        try:
            host = normalize("NFC", host)
            if not host.isascii():
                host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ValueError("expected a web URL") from exc
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("expected a web URL") from exc
    scheme = "https"
    if port is not None and port != default_port:
        host = f"{host}:{port}"
        scheme = parsed.scheme
    if echo:
        query = _unquote_preserving_invalid(parsed.query)
        params = []
        for param in query.split("&"):
            key = unquote_plus(param.partition("=")[0]).lower()
            if not key.startswith("utm_") and key not in {"utm", "fbclid", "gclid", "ref"}:
                params.append(param)
        query = "&".join(params)
    else:
        # A grant binds the exact address observed, including query order,
        # spelling and encoding. Tracking-parameter stripping is denial-only.
        query = parsed.query
    if echo:
        path = _unquote_preserving_invalid(parsed.path)
        path = _lower_preserving_escapes(normalize("NFC", path))
    else:
        path = _normalize_percent_encoding(parsed.path)
    path = _remove_dot_segments(path)
    if echo:
        path = path.rstrip("/")
    elif not path:
        path = "/"
    return parsed._replace(scheme=scheme, netloc=host, path=path,
                           query=query, fragment="").geturl()


def resource_key(url: str) -> str:
    """Return the strict identity used to GRANT discovery evidence."""
    return _canonical_url(url, echo=False)


def echo_key(url: str) -> str:
    """Return the conservative equivalence used to DENY self-links."""
    return _canonical_url(url, echo=True)


def resource_key_ref(url: str) -> str:
    digest = hashlib.sha256(resource_key(url).encode()).hexdigest()
    return f"{_KEY_DIGEST_SCHEME}{digest}"


def echo_key_ref(url: str) -> str:
    digest = hashlib.sha256(echo_key(url).encode()).hexdigest()
    return f"{_KEY_DIGEST_SCHEME}{digest}"


def canonical_url(url: str) -> str:
    """Backward-compatible alias for the strict resource relation."""
    return resource_key(url)


def canonical_url_ref(url: str) -> str:
    """Backward-compatible alias for the strict resource digest."""
    return resource_key_ref(url)


def receipt_urls(urls, *, for_exclusion: bool = False) -> list[str]:
    """Bind a read to its public URLs without saving the result payload."""
    key_ref = echo_key_ref if for_exclusion else resource_key_ref
    refs = set()
    for url in urls:
        try:
            refs.add(key_ref(url))
        except ValueError:
            continue
    return sorted(refs)


def _target_url_refs(urls) -> set[str]:
    """Canonicalise every requested target, refusing rather than dropping one."""
    refs = set()
    for url in urls:
        if url is None or url == "":
            continue
        if not isinstance(url, str):
            raise ValueError("expected a web URL")
        refs.add(echo_key_ref(url))
    return refs


def _journaled_read(store, receipt: str) -> tuple[dict[str, str], set[str], str | None]:
    route = None
    try:
        with open(store.root / JOURNAL_NAME, "rb", opener=_journal_opener) as journal:
            fcntl.flock(journal, fcntl.LOCK_SH)
            for line in journal:
                if not line.endswith(b"\n"):
                    break
                row = json.loads(line)
                if row.get("receipt") != receipt:
                    continue
                if row.get("outcome") == "pending":
                    route = row.get("route")
                if row.get("outcome") != "completed":
                    continue
                route = row.get("route", route)
                if row.get("ineligible_reason"):
                    return {}, set(), str(row["ineligible_reason"])
                refs = row.get("url_refs", {})
                excluded = set(row.get("excluded_url_refs", row.get("fetch_target_refs", [])))
                if isinstance(refs, dict):
                    if route in ("web_search", "web_extract") and "excluded_url_refs" not in row:
                        # Earlier hook receipts lack the information to rule out echoes.
                        return {}, excluded | refs.keys(), None
                    return refs, excluded, None
                if route in ("native_web_search", "provided_bridge"):
                    return dict.fromkeys(refs, SEARCH_RESULT), set(), None
                return {}, excluded | set(refs), None
    except FileNotFoundError:
        pass
    return {}, set(), None


def journaled_read(store, receipt: str, *, with_reason: bool = False):
    """Return recorded discovery provenance and URL exclusion digests."""
    refs, excluded, reason = _journaled_read(store, receipt)
    if with_reason:
        return refs, excluded, reason
    return refs, excluded


def recent_searches(store, *, limit: int = 5) -> list[dict[str, str]]:
    """Project the newest pre-dispatch search receipts without result data."""
    recent = deque(maxlen=limit)
    try:
        with open(store.root / JOURNAL_NAME, "rb", opener=_journal_opener) as journal:
            fcntl.flock(journal, fcntl.LOCK_SH)
            for line in journal:
                if not line.endswith(b"\n"):
                    break
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get("outcome") != "pending":
                        continue
                    receipt = row["receipt"]
                    if not isinstance(receipt, str) or not receipt:
                        continue
                    at = datetime.fromisoformat(row["at"]).isoformat()
                    query = prepare_query(row["query"], purpose="status")
                except (KeyError, TypeError, ValueError):
                    continue
                recent.append({"receipt": receipt, "at": at, "query": query})
    except FileNotFoundError:
        pass
    return list(reversed(recent))


def record_public_read(store, *, route: str, urls, provenance: str, fetch_targets=()) -> str | None:
    try:
        targets = _target_url_refs(fetch_targets)
    except ValueError:
        receipt = uuid4().hex
        row = {
            "receipt": receipt, "outcome": "completed", "route": route,
            "url_refs": {}, "excluded_url_refs": [],
            "ineligible_reason": "uncanonicalisable_target",
            "at": store.clock.now().isoformat(),
        }
        _append_journal(store.root / JOURNAL_NAME, row)
        return receipt
    refs = {}
    for url in urls:
        try:
            ref = resource_key_ref(url)
            echo = echo_key_ref(url)
        except ValueError:
            continue
        if echo not in targets:
            refs[ref] = provenance
    if not refs and not targets:
        return None
    receipt = uuid4().hex
    row = {
        "receipt": receipt, "outcome": "completed", "route": route, "url_refs": refs,
        "excluded_url_refs": sorted(targets), "at": store.clock.now().isoformat(),
    }
    _append_journal(store.root / JOURNAL_NAME, row)
    return receipt


def _repair_journal_tail(journal, end: int) -> int:
    if end == 0:
        return 0
    journal.seek(end - 1)
    if journal.read(1) == b"\n":
        return end

    cursor = end
    while cursor:
        start = max(0, cursor - 4096)
        journal.seek(start)
        newline = journal.read(cursor - start).rfind(b"\n")
        if newline >= 0:
            return journal.truncate(start + newline + 1)
        cursor = start
    return journal.truncate(0)


def _append_journal(path, record: dict, *, once: bool = False) -> bool:
    with open(path, "a+b", opener=_journal_opener) as journal:
        fcntl.flock(journal, fcntl.LOCK_EX)
        previous_size = journal.seek(0, os.SEEK_END)
        size = _repair_journal_tail(journal, previous_size)
        if size == 0:
            # The first writer under this lock makes the directory entry durable.
            # Sync before writing so a failed sync leaves the next writer a retry.
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        if once:
            journal.seek(0)
            # Claim the run under the same lock as the append. A pending row
            # still spends the run if the process stops after dispatch.
            marker = f'"receipt": "{record["receipt"]}"'.encode()
            if any(marker in line for line in journal):
                if size != previous_size:
                    os.fsync(journal.fileno())
                return False
        journal.write((json.dumps(record) + "\n").encode())
        journal.flush()
        os.fsync(journal.fileno())
    return True


def _vetted_results(hits, limit: int) -> list[dict[str, str]]:
    results = []
    for hit in hits:
        try:
            url = vet_discovered_url(hit.url)
        except DiscoveryRejected:
            continue
        results.append({"title": hit.title, "url": url, "published": hit.published,
                        "snippet": hit.description[:240]})
        if len(results) == limit:
            break
    return results


def run_search(query, *, store, route=None, limit=5, purpose="discovery") -> dict:
    """Run one public search. An explicit route supplies a compatible bridge."""
    return _run_search(query, store=store, route=route, limit=limit, purpose=purpose)


def _run_search(query, *, store, route=None, limit, purpose,
                private_context: list[str] | None = None, run_id: str | None = None) -> dict:
    query = prepare_query(query, purpose=purpose, private_context=private_context)
    purpose = _public_text(purpose, private_context=private_context, min_words=1)
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise SearchInputError("invalid_limit")

    path = store.root / JOURNAL_NAME
    receipt = hashlib.sha256(run_id.encode()).hexdigest() if run_id else uuid4().hex
    pending = {
        "at": store.clock.now().isoformat(),
        "receipt": receipt,
        "purpose": purpose,
        "query": query,
        "route": "native_web_search" if route is None else "provided_bridge",
        "outcome": "pending",
    }
    if not _append_journal(path, pending, once=run_id is not None):
        return {"receipt": receipt, "outcome": "skipped", "results": [],
                "error_class": "run_limit_reached"}

    results = []
    error_class = None
    try:
        if route is None:
            # Use the collectors' route factory and policy, without binding
            # this one-off search to their watch cache or rate-limit state.
            route = build_native_bridge(load_policy(store.root.parent / "policy.json"))
        found = route.search(query)
        if found.status in (STATUS_OK, STATUS_EMPTY):
            outcome = "completed"
            results = _vetted_results(found.hits, limit)
        elif found.status == STATUS_UNSUPPORTED:
            outcome, error_class = "skipped", STATUS_UNSUPPORTED
        else:
            outcome = "failed"
            error_class = found.status if found.status in (STATUS_INVALID, STATUS_RATE_LIMITED) else "failed"
    except Exception:
        outcome, error_class = "failed", "search_error"

    final = {"receipt": receipt, "outcome": outcome, "results": len(results),
             "error_class": error_class}
    refs = dict.fromkeys(receipt_urls(result["url"] for result in results), SEARCH_RESULT)
    _append_journal(path, {**final, "url_refs": refs} if refs else final)
    return {**final, "results": results}
