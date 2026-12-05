"""The README keeps its install, configuration, quick start and tools headings inside its first 10,000 characters.

A skills directory that ranks this project scores "agent readiness" from the
first 10,000 characters of the README only. It counts `#`, `##` and `###`
headings that begin with install, configuration, usage or quick start, and
tools, and it wants two code blocks in that window. On 2026-12-05 only
`## Install` was inside it. The README was reordered so all four headings are,
with about 690 characters of room left, so a header that grows by more than
that pushes `## Tools` out again with nothing else failing.

The anchors are pinned too: jcodemunch.com links to `#quickstart`, and the
`## Quick start` heading alone would render as `#quick-start`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

README = Path(__file__).resolve().parent.parent / "README.md"
WINDOW = 10_000
HEADINGS = ("## Install", "### Configuration", "## Quick start", "## Tools")


def _text() -> str:
    return README.read_text(encoding="utf-8").replace("\r\n", "\n")


def _offset(text: str, heading: str) -> int | None:
    m = re.search(r"(?m)^" + re.escape(heading) + r"[ \t]*$", text)
    return m.start() if m else None


@pytest.mark.parametrize("heading", HEADINGS)
def test_the_heading_starts_inside_the_window(heading):
    offset = _offset(_text(), heading)
    assert offset is not None, f"README has no {heading!r} heading"
    assert offset < WINDOW, f"{heading!r} starts at character {offset}, past {WINDOW}"


def test_the_window_holds_two_code_blocks():
    assert _text()[:WINDOW].count("```") >= 4


@pytest.mark.parametrize("anchor", ["quickstart", "what-you-can-do"])
def test_the_linked_anchor_is_kept(anchor):
    assert f'<a id="{anchor}"></a>' in _text()


def test_the_check_sees_a_heading_pushed_past_the_window():
    """Non-vacuity: the same README with 1,000 characters added above Install fails."""
    text = _text()
    pushed = text.replace("\n## Install\n", "\n" + "x" * 1_000 + "\n\n## Install\n", 1)
    assert pushed != text
    assert _offset(pushed, "## Tools") >= WINDOW
