"""SECURITY.md carries a vulnerability-reporting policy (DESIGN section 5, criterion 8).

The audit (docs/cicd/AUDIT.md section 5) found 360 lines of controls and no
way to report a hole in them. Offline file read, so it sits in the fast tier.
"""

from __future__ import annotations

import re
from pathlib import Path

TEXT = (Path(__file__).resolve().parents[1] / "SECURITY.md").read_text(encoding="utf-8")
HEADING = "## Reporting a vulnerability"
ADVISORIES = "## Past advisories (all fixed)"


def _section(heading: str = HEADING) -> str:
    start = TEXT.find(heading)
    assert start >= 0, f"SECURITY.md has no `{heading}` section"
    rest = TEXT[start + len(heading):]
    nxt = re.search(r"^## ", rest, re.M)
    return rest[: nxt.start()] if nxt else rest


def test_private_advisory_url_is_named():
    assert "github.com/jgravelle/jcodemunch-mcp/security/advisories/new" in _section()


def test_both_response_windows_are_stated_in_days():
    days = [int(d) for d in re.findall(r"\*\*(\d+) days\*\*", _section())]
    assert len(days) >= 2, f"expected an acknowledgement window and a verdict window, found {days}"
    assert days[0] <= days[1]


def test_public_issues_are_discouraged_for_reports():
    assert "Do not open a public issue" in _section()


def _version(text: str) -> tuple[int, ...]:
    assert re.fullmatch(r"\d+\.\d+\.\d+", text), f"not a plain version: {text!r}"
    return tuple(int(part) for part in text.split("."))


def _advisory_rows() -> list[list[str]]:
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in _section(ADVISORIES).splitlines()
        if line.lstrip().startswith("|")
    ]
    assert len(rows) > 2, "the advisory table has no rows"
    assert rows[0][3] == "Fixed in", f"the fourth column is {rows[0][3]!r}"
    body = rows[2:]
    for row in body:
        assert len(row) == len(rows[0]), f"wrong number of cells: {row}"
    return body


def test_the_upgrade_line_names_the_highest_fixed_version():
    """The line said 1.108.394 while fixes up to 1.108.569 were published, so a
    reader who followed it could keep eight known faults."""
    highest = max(_version(row[3]) for row in _advisory_rows())
    named = re.findall(r"(\d+\.\d+\.\d+) or later has every fix listed", _section(ADVISORIES))
    assert len(named) == 1, f"expected one upgrade line under the table, found {named}"
    assert _version(named[0]) == highest
    intro = re.findall(r"on\s+(\d+\.\d+\.\d+)\s+or\s+later\s+you\s+have\s+all", _section(ADVISORIES))
    assert [_version(v) for v in intro] == [highest], "the introduction names another version"


def test_the_counts_in_the_introduction_are_the_tables():
    words = "zero one two three four five six seven eight nine ten eleven twelve".split()
    words += "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
    match = re.search(r"(\w+)\s+of\s+the\s+(\w+)\s+came\s+from\s+our\s+own\s+review", _section(ADVISORIES))
    assert match, "the introduction no longer says how many we found ourselves"
    rows = _advisory_rows()
    own = [row for row in rows if row[6] == "found in our own review"]
    assert [match[1].lower(), match[2].lower()] == [words[len(own)], words[len(rows)]]


def test_each_advisory_has_one_row_newest_fix_first():
    rows = _advisory_rows()
    ids = []
    for row in rows:
        match = re.fullmatch(r"\[(GHSA(?:-[0-9a-z]{4}){3})\]\((\S+)\)", row[0])
        assert match, f"no advisory link in {row[0]!r}"
        assert match[2].endswith("/jgravelle/jcodemunch-mcp/security/advisories/" + match[1])
        ids.append(match[1])
    assert len(ids) == len(set(ids)), "an advisory is listed twice"
    fixed = [_version(row[3]) for row in rows]
    assert fixed == sorted(fixed, reverse=True), "rows are not newest fix first"
