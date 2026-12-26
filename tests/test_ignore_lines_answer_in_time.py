"""An ignore line comes with the project, and no line may hold up the server.

`pathspec` gives each line to `re`, and `*a*a*a*a*a*a*a*a*zz` on one long name
never ended: a project with that line in its `.gitignore` could not be indexed,
and the server answered nothing else. `ignore_lines` follows such a line another
way. It must give the same answer as `pathspec` for every line and path.
"""

from __future__ import annotations

import random
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pathspec
import pytest

from jcodemunch_mcp import ignore_lines

HOSTILE = "*a*a*a*a*a*a*a*a*zz"
LONG = "a" * 90

_INDEX = """
import sys
from jcodemunch_mcp.tools.index_folder import index_folder
got = index_folder(sys.argv[1], use_ai_summaries=False, storage_path=sys.argv[2], extra_ignore_patterns=sys.argv[3:])
print(got["success"], got["file_count"])
"""


@pytest.mark.parametrize("in_file", [True, False])
def test_a_project_with_such_a_line_is_indexed(tmp_path, in_file):
    root = tmp_path / "p"
    root.mkdir()
    (root / f"{LONG}.py").write_text("def kept():\n    return 1\n", encoding="utf-8")
    # The fixed text of the line stands in this name, so the line has to be followed.
    (root / f"zz{LONG}.py").write_text("def also_kept():\n    return 1\n", encoding="utf-8")
    (root / f"{LONG}zz").mkdir()
    (root / f"{LONG}zz" / "left_out.py").write_text("def left_out():\n    return 1\n", encoding="utf-8")
    if in_file:
        (root / ".gitignore").write_text(HOSTILE + "\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-c", _INDEX, str(root), str(tmp_path / "s"), *([] if in_file else [HOSTILE])],
        capture_output=True, text=True, timeout=60,
    )
    assert done.stdout.split() == ["True", "2"], done.stderr[-2000:]


def _repo_files(gitignore=None, extra=None):
    from jcodemunch_mcp.tools.index_repo import discover_source_files

    entries = [
        {"type": "blob", "path": p, "size": 9, "sha": "0"}
        for p in (f"{LONG}.py", f"zz{LONG}.py", f"{LONG}zz/left_out.py")
    ]
    return discover_source_files(entries, gitignore, extra_ignore_patterns=extra)[0]


@pytest.mark.parametrize("lines", [{"gitignore": HOSTILE}, {"extra": [HOSTILE]}])
def test_a_github_project_with_such_a_line_is_read(lines):
    assert sorted(_repo_files(**lines)) == sorted([f"{LONG}.py", f"zz{LONG}.py"])


_PIECES = ["*", "**", "?", "a", "b", "ab", ".", "/", "/**/", "**/", "[ab]", "[!a]", "[a-c]", "\\*", "!", "#", " ", "é", "-", "x"]
_PATH = ["a", "b", "ab", "x", ".", "/", "é", "-", " ", "*", "\n", "c", "aab", "!", "#"]


@pytest.mark.parametrize("everything_followed", [True, False])
def test_every_answer_is_the_one_pathspec_gives(monkeypatch, everything_followed):
    if everything_followed:
        monkeypatch.setattr(ignore_lines, "_ORDINARY", -1)
        monkeypatch.setattr(ignore_lines, "_RE_STEPS", 0)
    rnd = random.Random(20261225)
    yes = 0
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)  # "possible nested set", from odd brackets
        for _ in range(2500):
            lines = ["".join(rnd.choices(_PIECES, k=rnd.randint(1, 9))) for _ in range(rnd.randint(1, 3))]
            try:
                plain = pathspec.PathSpec.from_lines("gitignore", lines)
            except Exception as error:
                with pytest.raises(type(error)):
                    ignore_lines.from_lines(lines)
                continue
            ours = ignore_lines.from_lines(lines)
            assert [p.include for p in ours.patterns] == [p.include for p in plain.patterns]
            for _ in range(6):
                path = "".join(rnd.choices(_PATH, k=rnd.randint(1, 10)))
                assert ours.match_file(path) == plain.match_file(path), (lines, path)
                yes += plain.match_file(path)
    assert yes > 500


@pytest.mark.parametrize(
    "line", ["*.py[cod]", "/build/", "node_modules/", "**/target/", "*.tar.gz", "docs/*/x*.md", "!keep.txt", "a/**/b", "*"]
)
def test_an_ordinary_line_stays_with_pathspec(line):
    (pattern,) = ignore_lines.from_lines([line]).patterns
    assert isinstance(pattern.regex, re.Pattern)


def test_the_time_grows_with_the_path_and_not_faster(monkeypatch):
    """Counted, not timed: how many places one path makes the longest lines visit."""
    visited = 0
    after = ignore_lines._after

    def counted(tokens, text, places):
        nonlocal visited
        visited += len(places)
        return after(tokens, text, places)

    monkeypatch.setattr(ignore_lines, "_after", counted)
    spec = ignore_lines.from_lines([HOSTILE])
    seen = []
    for size in (100, 200, 400):
        visited = 0
        assert spec.match_file("zz" + "a" * size) is False
        seen.append(visited)
    assert 0 < seen[2] < 5 * seen[0], seen


def test_nothing_else_builds_a_spec():
    package = Path(ignore_lines.__file__).parent
    built = [
        path.relative_to(package).as_posix()
        for path in sorted(package.rglob("*.py"))
        if re.search(r"\b(?:Git\w*|Path)Spec\s*(?:\.\s*from_lines\s*)?\(", path.read_text(encoding="utf-8"))
    ]
    assert built == ["ignore_lines.py"]
