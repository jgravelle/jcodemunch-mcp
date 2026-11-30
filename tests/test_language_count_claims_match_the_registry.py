"""Every published language count is the count the registry ships.

The README said "79+", the package summary "70+", TROUBLESHOOTING "77" and two
listings "79+" while `LANGUAGE_REGISTRY` held 81: each figure was typed when it
was true and nothing moved it when a language was added. An exact count must
equal `len(LANGUAGE_REGISTRY)`; a floor ("80+") must not exceed it and must
sit within ten of it, so "70+" for 81 reads as stale too. Each claim
must be found where it is listed, so a rewording cannot drop a stale number out
of the check. The `search_ast` tool description is not listed: changing it moves
the published tool schema, so it changes with the next release that already
does (LEDGER L-374).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jcodemunch_mcp.parser.languages import LANGUAGE_REGISTRY

ROOT = Path(__file__).resolve().parents[1]

# (file, pattern whose one group is the number with an optional "+", times it appears)
CLAIMS = [
    ("README.md", r"\*\*Languages:\*\* (\d+\+?) via tree-sitter", 1),
    ("pyproject.toml", r"Runs on your machine, (\d+\+?) languages\.", 1),
    ("src/jcodemunch_mcp/__init__.py", r"Runs on your machine, (\d+\+?) languages\.", 1),
    ("CAPABILITIES.md", r"all (\d+\+?) languages", 2),
    ("plugin/jcodemunch/README.md", r"across (\d+\+?) languages", 1),
    ("docs/comparisons/jcodemunch-vs-serena.md", r"for (\d+\+?) languages in all", 1),
    ("TROUBLESHOOTING.md", r"allow-list across (\d+\+?) languages", 1),
]


def _stale(claim: str, shipped: int) -> bool:
    if claim.endswith("+"):
        floor = int(claim[:-1])
        return floor > shipped or floor <= shipped - 10
    return int(claim) != shipped


def _claims(text: str, pattern: str) -> list[str]:
    return re.findall(pattern, text)


@pytest.mark.parametrize("path,pattern,count", CLAIMS, ids=[c[0] for c in CLAIMS])
def test_a_language_count_is_the_shipped_count(path, pattern, count):
    shipped = len(LANGUAGE_REGISTRY)
    found = _claims((ROOT / path).read_text(encoding="utf-8"), pattern)
    assert len(found) == count, f"{path}: expected {count} language-count claim(s), found {found}"
    stale = [c for c in found if _stale(c, shipped)]
    assert not stale, f"{path} says {stale}; LANGUAGE_REGISTRY ships {shipped}"


def test_the_check_sees_a_stale_count():
    # The defect this guards: a number true when typed and never moved.
    shipped = len(LANGUAGE_REGISTRY)
    assert _stale(str(shipped - 2), shipped)  # an exact count behind the registry
    assert _stale(f"{shipped + 1}+", shipped)  # a floor above what ships
    assert not _stale(f"{shipped - 1}+", shipped)  # a floor just below is true
    assert _stale(f"{shipped - 11}+", shipped)  # a floor a decade behind undersells
    assert not _stale(str(shipped), shipped)
    assert _claims("**Languages:** 79+ via tree-sitter", CLAIMS[0][1]) == ["79+"]
