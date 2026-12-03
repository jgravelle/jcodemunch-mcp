"""get_tectonic_map's temporal (git co-churn) signal produces edges (#667).

⚠⚠ The signal carries 30% of the documented weight and had contributed ZERO
edges on every repository since the tool shipped: it ran
`git log --format=COMMIT_SEP`, git resolves a bare `--format=` value as a
pretty-format NAME, answered `fatal: invalid --pretty format`, and the
non-zero branch returned `{}` without a word. Every existing assertion was
satisfied by `{}` (`"structural" in signals_used`; encoder tests round-tripped
a hand-written `"temporal"` a producer never emitted), so these assert the
NON-EMPTY direction against a real repository.

What each test pins, and why (for docs/harness/ARCHAEOLOGY.md):

- two files committed together yield a temporal edge for that pair, from a
  real `git log` (the #667 defect);
- an index rooted BELOW the git top level still matches: `git log --name-only`
  prints top-level paths, the index holds root-relative ones, and without
  `--relative` every name misses and the signal is `{}` again by a second
  route;
- get_tectonic_map reports `"temporal"` in `signals_used` end to end;
- a git failure is LOGGED at WARNING with git's stderr (a silent `{}` is
  indistinguishable from a repository with no co-changes);
- a shallow clone that truncates the window WITHHOLDS the signal and says so
  in the answer (`signals_withheld`), because each signal is normalised
  against its own maximum and a truncated history would rescale it, not
  weaken it (Practice 6's shallow-clone family; the reason is not put in
  `_meta`, which a default install strips);
- no git invocation under src/ passes a bare `--format=`/`--pretty=` literal
  that git would read as a format NAME (the property, not the one call site),
  with f-strings RESOLVED rather than exempted and the split-argv spelling
  read, and an in-suite arm showing each spelling of #667 is caught;
- the reason a signal was withheld survives the compact (MUNCH) encoding.
"""

from __future__ import annotations

import logging
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from jcodemunch_mcp.tools import _git_history as gh
from jcodemunch_mcp.tools import get_tectonic_map as gtm
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.storage import IndexStore

REPO = Path(__file__).resolve().parents[1]


def _git(args, cwd, when=None):
    env = None
    if when is not None:
        import os
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"] + args,
        cwd=str(cwd), capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env,
    )


def _co_churn_repo(root: Path, sub: str = "", commits: int = 3, span_days: int = 10) -> Path:
    """A git repo whose `a.py` and `b.py` (under `sub`) change together in every
    commit, and `c.py` changes alone. Returns the directory holding the files."""
    root.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], root)
    pkg = root / sub if sub else root
    pkg.mkdir(parents=True, exist_ok=True)
    # c.py is committed ALONE, always, so the only co-changing pair is (a, b)
    (pkg / "c.py").write_text("def leaf():\n    return 1\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "init c"], root, when=datetime.now(timezone.utc) - timedelta(days=span_days + 2))
    (pkg / "b.py").write_text("from c import leaf\n\ndef mid():\n    return leaf()\n", encoding="utf-8")
    (pkg / "a.py").write_text("from b import mid\n\ndef top():\n    return mid()\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "init a b"], root, when=datetime.now(timezone.utc) - timedelta(days=span_days + 1))
    for i in range(commits):
        when = datetime.now(timezone.utc) - timedelta(days=span_days - span_days * i / max(commits, 1))
        with open(pkg / "a.py", "a", encoding="utf-8") as f:
            f.write(f"# a{i}\n")
        with open(pkg / "b.py", "a", encoding="utf-8") as f:
            f.write(f"# b{i}\n")
        _git(["add", "-A"], root)
        _git(["commit", "-q", "-m", f"together {i}"], root, when=when)
    with open(pkg / "c.py", "a", encoding="utf-8") as f:
        f.write("# alone\n")
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "alone"], root, when=datetime.now(timezone.utc) - timedelta(days=1))
    return pkg


def test_files_committed_together_are_temporally_coupled(tmp_path):
    pkg = _co_churn_repo(tmp_path / "r")
    edges = gtm._temporal_edges(str(pkg), frozenset({"a.py", "b.py", "c.py"}), days=90)
    assert edges, "the temporal signal returned {} for a repo with co-changes (#667)"
    assert edges.get(("a.py", "b.py")) == 1.0, edges
    assert ("a.py", "c.py") not in edges and ("b.py", "c.py") not in edges


def test_an_index_rooted_below_the_git_top_level_still_matches(tmp_path):
    """`identity_mode="local"` on a folder below the git top level roots the
    index THERE, with folder-relative paths, while `--name-only` prints
    top-level paths. (The default identity roots at the top level and agrees.)"""
    pkg = _co_churn_repo(tmp_path / "mono", sub="services/api")
    store = tmp_path / "store"
    store.mkdir()
    res = index_folder(str(pkg), use_ai_summaries=False, storage_path=str(store), identity_mode="local")
    assert res["success"] is True
    out = gtm.get_tectonic_map(res["repo"], storage_path=str(store))
    assert "error" not in out, out
    assert "temporal" in out["signals_used"], out["signals_used"]
    edges = gtm._temporal_edges(str(pkg), frozenset({"a.py", "b.py", "c.py"}), days=90)
    assert edges.get(("a.py", "b.py")) == 1.0, edges


def test_get_tectonic_map_reports_the_temporal_signal(tmp_path):
    pkg = _co_churn_repo(tmp_path / "r")
    store = tmp_path / "store"
    store.mkdir()
    res = index_folder(str(pkg), use_ai_summaries=False, storage_path=str(store))
    assert res["success"] is True
    out = gtm.get_tectonic_map(res["repo"], storage_path=str(store))
    assert "error" not in out, out
    assert "temporal" in out["signals_used"], out["signals_used"]
    assert "signals_withheld" not in out


@pytest.mark.parametrize("eligible_files", [20, 21])
def test_temporal_filtering_counts_only_indexed_commit_paths(tmp_path, eligible_files):
    root = tmp_path / "repo"
    root.mkdir()
    result = _git(["init", "-q", "-b", "main"], root)
    assert result.returncode == 0, result.stderr
    for i in range(eligible_files):
        body = "from part_01 import companion\n" if i == 0 else f"def item_{i}():\n    return {i}\n"
        if i == 1:
            body = "def companion():\n    return 1\n"
        (root / f"part_{i:02}.py").write_text(body, encoding="utf-8")
    # A normal committed asset is excluded by the indexer's extension filter.
    (root / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    result = _git(["add", "-A"], root)
    assert result.returncode == 0, result.stderr
    result = _git(["commit", "-q", "-m", "source files and asset"], root)
    assert result.returncode == 0, result.stderr
    store = tmp_path / "store"
    store.mkdir()
    indexed = index_folder(str(root), use_ai_summaries=False, storage_path=str(store))
    assert indexed["success"] is True
    owner, name = indexed["repo"].split("/", 1)
    index = IndexStore(base_path=str(store)).load_index(owner, name)
    assert index is not None
    assert len(index.source_files) == eligible_files
    assert "logo.png" not in index.source_files
    out = gtm.get_tectonic_map(indexed["repo"], storage_path=str(store))
    assert "error" not in out, out
    facts = out["evidence_filtering"]["temporal"]
    assert facts == {
        "max_group_files": 20,
        "largest_group_files": eligible_files,
        "groups_excluded_by_size": 0 if eligible_files == 20 else 1,
    }
    assert all(type(value) is int for value in facts.values())


def test_a_git_failure_is_logged_with_its_stderr(tmp_path, monkeypatch, caplog):
    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: invalid --pretty format: X\n")

    monkeypatch.setattr(gtm.subprocess, "run", fake_run)
    group_filtering = {}
    with caplog.at_level(logging.WARNING, logger=gtm.logger.name):
        assert gtm._temporal_edges(
            str(tmp_path), frozenset({"a.py"}), days=90, group_filtering=group_filtering,
        ) == {}
    assert group_filtering == {}
    assert any(
        r.levelno >= logging.WARNING and "invalid --pretty format" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_a_shallow_clone_that_truncates_the_window_withholds_the_signal(tmp_path):
    src = _co_churn_repo(tmp_path / "src", commits=4, span_days=300)
    dst = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth=2", f"file://{src.as_posix()}", str(dst)],
                   capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if _git(["rev-parse", "--is-shallow-repository"], dst).stdout.strip() != "true":
        pytest.skip("git did not produce a shallow clone here")
    assert gh.history_coverage(str(dst), 90)["complete"] is False
    store = tmp_path / "store"
    store.mkdir()
    res = index_folder(str(dst), use_ai_summaries=False, storage_path=str(store))
    assert res["success"] is True
    out = gtm.get_tectonic_map(res["repo"], storage_path=str(store), days=90)
    assert "error" not in out, out
    assert "temporal" not in out["signals_used"]
    assert out["signals_withheld"]["temporal"]["reason"] == "shallow_truncates_window", out.get("signals_withheld")
    assert "behavioral" in out["evidence_filtering"]
    assert "temporal" not in out["evidence_filtering"]


_KNOWN_PRETTY_NAMES = {"oneline", "short", "medium", "full", "fuller", "reference", "email", "raw", "mboxrd"}


def _format_offenders(text: str) -> list[str]:
    """Every `--format=`/`--pretty=` value git would read as a format NAME.

    ⚠ An f-string is resolved, never exempted: `f"--format={SEP}"` with
    `SEP = "COMMIT_SEP"` IS #667, so `{NAME}` is replaced by the module-level
    string constant it names (unresolvable names count as offenders). The
    split-argv spelling `"--format", "COMMIT_SEP"` is read too.
    """
    consts = dict(re.findall(r"""^([A-Za-z_]\w*)\s*=\s*["']([^"'\n]*)["']""", text, re.M))

    def resolve(value):
        out = value
        for name in re.findall(r"\{([A-Za-z_]\w*)\}", value):
            if name not in consts:
                return None
            out = out.replace("{" + name + "}", consts[name])
        return out

    found = []
    joined = [m.group(1) for m in re.finditer(r"""["']--(?:format|pretty)=([^"']*)["']""", text)]
    split = [m.group(1) for m in re.finditer(r"""["']--(?:format|pretty)["']\s*,\s*f?["']([^"']*)["']""", text)]
    for value in joined + split:
        resolved = resolve(value)
        if resolved is None:
            found.append(value)
            continue
        if resolved == "" or "%" in resolved or resolved.startswith(("format:", "tformat:")):
            continue
        if resolved in _KNOWN_PRETTY_NAMES:
            continue
        found.append(value)
    return found


def test_the_format_ratchet_sees_every_spelling_of_667():
    """Non-vacuity, in the suite: each spelling of the defect is an offender,
    and each legal form is not."""
    assert _format_offenders('argv = ["git", "log", "--format=COMMIT_SEP"]')
    assert _format_offenders('SEP = "COMMIT_SEP"\nargv = ["git", "log", f"--format={SEP}"]')
    assert _format_offenders('argv = ["git", "log", "--format", "COMMIT_SEP"]')
    assert _format_offenders('argv = ["git", "log", "--pretty=MARK"]')
    assert _format_offenders('argv = ["git", "log", f"--format={UNKNOWN}"]')
    assert not _format_offenders('argv = ["git", "log", "--format=format:COMMIT_SEP"]')
    assert not _format_offenders('RS = "\\x1e"\nargv = ["git", "log", f"--format={RS}%H"]')
    assert not _format_offenders('argv = ["git", "show", "--format=", "x"]')
    assert not _format_offenders('argv = ["git", "log", "--format=oneline"]')


def test_no_git_call_passes_a_bare_format_literal():
    """git reads `--format=<x>`/`--pretty=<x>` as a format NAME unless <x> holds a
    `%` placeholder or a `format:`/`tformat:` prefix; any other literal fails."""
    offenders = []
    for path in sorted((REPO / "src").rglob("*.py")):
        for value in _format_offenders(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(REPO)}: --format={value}")
    assert offenders == [], offenders


def test_the_compact_encoding_keeps_signals_withheld():
    """The reason a signal was withheld must survive MUNCH compaction; an
    undeclared key would be dropped there and the answer would read as a
    two-signal repository with nothing wrong."""
    from jcodemunch_mcp.encoding.schemas import get_tectonic_map as enc

    withheld = {"temporal": {"complete": False, "shallow": True, "reason": "shallow_truncates_window", "window_days": 90}}
    response = {
        "repo": "o/r", "plate_count": 0, "file_count": 2, "plates": [], "isolated_files": ["a.py", "b.py"],
        "signals_used": ["structural"], "signals_withheld": withheld, "drifter_summary": [],
        "_meta": {"timing_ms": 1.0, "methodology": "tectonic_louvain"},
    }
    payload, _ = enc.encode("get_tectonic_map", response)
    assert enc.decode(payload)["signals_withheld"] == withheld
