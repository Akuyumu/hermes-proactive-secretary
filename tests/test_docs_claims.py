"""Keep the documented provenance, interest and upgrade boundaries explicit."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DOCS = ("README.md", "docs/public-coverage.md", "skills/proactive-secretary/SKILL.md")


def _read(path):
    return " ".join((ROOT / path).read_text(encoding="utf-8").split())


@pytest.mark.parametrize("path", SOURCE_DOCS)
def test_docs_do_not_claim_absolute_adoption_prohibition(path):
    text = _read(path)
    assert not re.search(r"privately shared links? (?:cannot|can never|may not|must never) be adopted", text, re.I)
    assert "provenance checks cannot certify a link from the private share alone" in text
    assert "The owner can still name the link as a source." in text
    assert re.search(r"receipt issued by the plugin within the (?:owning )?profile's trust boundary", text)


@pytest.mark.parametrize("path", SOURCE_DOCS)
def test_docs_do_not_claim_questions_are_always_ignored_without_qualifier(path):
    text = _read(path)
    assert not re.search(
        r"\bquestions? (?:are always ignored|(?:never|can never|cannot|does not|do not) (?:demote|promote|change))\b",
        text, re.I,
    )
    assert re.search(r"a question that only asks about (?:an|the) interest leaves? a pin unchanged", text, re.I)
    assert re.search(r"An explicit (?:keep or dismissal )?request can be phrased as a question", text)
    assert "The tool refuses ambiguous targets" in text


def test_installation_docs_mention_the_setup_rerun():
    upgrading = _read("docs/INSTALLATION.md").split("## 7. Upgrading", 1)[1].split("## 8. ", 1)[0]
    assert "already owns a portal job, rerun the ordinary `hermes secretary setup`" in upgrading
    assert "refresh that job's prompt" in upgrading
    assert ("`hermes secretary doctor`, `hermes secretary status` and `hermes secretary job status` "
            "do not reconcile the prompt") in upgrading
