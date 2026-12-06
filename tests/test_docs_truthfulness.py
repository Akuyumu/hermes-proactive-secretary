"""Keep the published tool inventory and bounded guarantees aligned with the plugin."""
from __future__ import annotations

import ast
import importlib
import re

from test_tool_spec_contract import ROOT, _declared_tools, _load_package


def _markdown_paths():
    return [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md")),
            *sorted((ROOT / "skills").rglob("*.md"))]


def _claim_texts():
    for path in [*_markdown_paths(), ROOT / "plugin.yaml"]:
        yield path, path.read_text(encoding="utf-8")
    for path in [ROOT / "cron.py", *sorted((ROOT / "secretary").glob("*.py"))]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield path, node.value


def _assert_no_claims(patterns):
    banned = re.compile("|".join(patterns), re.IGNORECASE)
    for path, text in _claim_texts():
        claim = banned.search(" ".join(text.split()))
        assert claim is None, f"{path.relative_to(ROOT)} claims: {claim[0]}"


def test_documented_tool_list_matches_declared_tools():
    inventory = re.compile(r"^\| Tool \| Purpose \|\n\|[-| ]+\|\n((?:\|[^\n]+\n?)+)", re.M)
    declared = sorted(_declared_tools())
    for path in _markdown_paths():
        tables = inventory.findall(path.read_text(encoding="utf-8"))
        if path == ROOT / "README.md":
            assert len(tables) == 1
        for table in tables:
            documented = sorted(line.split("|")[1].strip().strip("`") for line in table.splitlines())
            assert documented == declared, path.relative_to(ROOT)


def test_no_doc_claims_a_privacy_guarantee():
    _assert_no_claims((
        r"\bprivate (?:discovery )?(?:search(?:es)?|quer(?:y|ies))\b",
        r"\b(?:queries|searches) (?:are|stay|remain) (?:always |completely )?(?:private|confidential)\b",
        r"\b(?:query|search) (?:is|stays|remains) (?:always |completely )?(?:private|confidential)\b",
        r"\b(?:queries|searches) never leave (?:the |your )?profile\b",
        r"\b(?:private facts|private context) (?:are )?never (?:become|turned into) [^.!?]{0,40}queries\b",
        r"\b(?:all|every) (?:native |portal )?(?:tool calls?|actions?|searches|activity) (?:is|are) (?:logged|journaled)\b",
        r"\b(?:the )?portal (?:logs|journals) (?:every|all)\b",
    ))


def test_no_doc_claims_connector_reads_are_recurring_sources():
    _assert_no_claims((
        r"\bconnector (?:reads|resources|results) (?:are|become|serve as|can become) (?:a )?recurring (?:sources?|adapters?)\b",
        r"\badopt (?:a |any )?(?:native )?connector (?:read|resource|result)s?\b",
        r"\bconnector (?:reads|resources|results) can be (?:adopted|leased|renewed)\b",
        r"\b(?:re-read|reread) (?:native )?connector (?:reads|resources|results)\b",
    ))


def test_cron_prompt_contains_no_unsupported_instruction():
    package = _load_package("hermes_secretary_docs_truthfulness")
    portal = importlib.import_module(f"{package.__name__}.secretary.secretary_portal")
    prompt = portal.PROMPT.casefold()
    assert "recent emissions" not in prompt
    assert "same-destination emissions" not in prompt
    assert "secretary_interest" not in prompt
    assert "`secretary_followup` using action `due`" in prompt
    assert "the secretary's discovery searches are journaled before dispatch" in prompt
