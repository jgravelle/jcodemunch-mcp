"""(L-375) DoD row 3 grades the branch's own `[Unreleased]` lines, not a length difference.

`scripts/dod_changelog.py` passed when `[Unreleased]` on the head had more
lines than on the base. A branch cut before main gained a longer entry read
as shrinking and failed with its own entry present (#1628's branch against
d146a710). A branch with no entry passed whenever main's `[Unreleased]` was
shorter than the branch's, and a branch cut before a release carried the
released entries as if they were its own. The row now asks whether the
head's `[Unreleased]` holds a line the base's CHANGELOG does not.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "_dod_changelog_l375", REPO / "scripts" / "dod_changelog.py"
)
dod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dod)

SRC = ["src/jcodemunch_mcp/x.py"]


def cl(unreleased: list[str], released: dict[str, list[str]] | None = None) -> str:
    out = ["# Changelog", "", "## [Unreleased]", ""]
    for ln in unreleased:
        out += [ln, ""]
    for ver, lines in (released or {}).items():
        out += [f"## [{ver}] - 2026-11-30 - t", ""]
        for ln in lines:
            out += [ln, ""]
    return "\n".join(out) + "\n"


MAIN_ENTRY = [
    "### Main's newer entry",
    "line one of main's entry",
    "line two of main's entry",
    "line three of main's entry",
]
OWN_ENTRY = ["### The branch's own entry", "one line"]


def test_a_branch_behind_a_longer_main_entry_passes_with_its_own_entry():
    # #1628's shape: main gained a 4-line entry after the branch was cut.
    ok, lines = dod.verdict(SRC, set(), cl(MAIN_ENTRY), cl(OWN_ENTRY))
    assert ok, lines


def test_a_branch_with_no_entry_fails_even_when_main_is_shorter():
    base = cl(["### Main's short entry"])
    head = cl(["### Main's short entry", "### An older line", "another older line"][:1])
    ok, _ = dod.verdict(SRC, set(), base, head)
    assert not ok
    # A head that only carries lines the base already has is no entry either,
    # however long its `[Unreleased]` is against the base's.
    base2 = cl([], {"1.0.1": OWN_ENTRY + MAIN_ENTRY})
    head2 = cl(OWN_ENTRY + MAIN_ENTRY)
    ok2, lines2 = dod.verdict(SRC, set(), base2, head2)
    assert not ok2, lines2


def test_a_branch_cut_before_a_release_does_not_count_the_released_entry():
    # Main released `[Unreleased]` into 1.0.1; the branch still has it unreleased.
    base = cl([], {"1.0.1": MAIN_ENTRY})
    ok, _ = dod.verdict(SRC, set(), base, cl(MAIN_ENTRY))
    assert not ok
    ok2, lines = dod.verdict(SRC, set(), base, cl(MAIN_ENTRY + OWN_ENTRY))
    assert ok2, lines


@pytest.mark.parametrize(
    "changed,labels,ok",
    [
        (["tests/test_x.py"], set(), True),
        (SRC, {"no-changelog"}, True),
    ],
)
def test_the_exemptions_are_unchanged(changed, labels, ok):
    assert dod.verdict(changed, labels, cl([]), cl([]))[0] is ok


def test_a_new_version_block_still_passes():
    ok, lines = dod.verdict(SRC, set(), cl([]), cl([], {"2.0.0": ["### Release"]}))
    assert ok, lines
