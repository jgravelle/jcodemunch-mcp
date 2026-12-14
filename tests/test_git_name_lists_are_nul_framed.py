"""LEDGER L-393: every reader of a git name list reads it NUL-framed (`-z`).

Without `-z`, git C-quotes a path holding a non-ASCII byte (`"\\316\\273.py"`
for `λ.py`) and a newline-framed reader that strips each line also drops a
path's own leading or trailing blanks. Either way the path read back is not
the path the index stores, so the file is silently missing from the answer:

* the git-blame context provider keyed `λ.py` as `"\\316\\273.py"`, so the
  file got no `last_author`;
* `get_delivery_metrics` stripped ` sp.py` to `sp.py`, so two different files
  read as one and a commit to the second marked the first as reworked.

#1664 and #1717 fixed the same defect in three other readers. The scan at the
bottom fails on any `--name-only`/`--name-status` git call under `src/` that
does not also pass `-z`, so the next reader inherits the rule.
"""

from __future__ import annotations

import ast
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jcodemunch_mcp.parser.context.git_blame import GitBlameProvider
from jcodemunch_mcp.tools import _git_log_paths as glp
from jcodemunch_mcp.tools.get_delivery_metrics import get_delivery_metrics
from jcodemunch_mcp.tools.index_folder import index_folder

SRC = Path(__file__).resolve().parents[1] / "src"
NON_ASCII = "λ.py"  # λ.py: git C-quotes it as "\316\273.py" without -z


def _git(args, cwd, when=None):
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}
    if when is not None:
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"] + args,
        cwd=str(cwd), capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


def _repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], root)
    # The default on every platform git ships for; pinned so a developer's
    # `core.quotePath=false` cannot make the unfixed reader pass.
    _git(["config", "core.quotePath", "true"], root)
    return root


def _commit(root: Path, name: str, text: str, when: datetime) -> None:
    (root / name).write_text(text, encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", f"edit {name.strip()}"], root, when=when)


# --- the readers, end to end ---------------------------------------------------


def test_git_blame_keys_a_non_ascii_path_as_the_index_stores_it(tmp_path):
    root = _repo(tmp_path / "r")
    _commit(root, NON_ASCII, "def f():\n    return 1\n", datetime.now(timezone.utc) - timedelta(days=3))
    prov = GitBlameProvider()
    prov.load(root)
    ctx = prov.get_file_context(NON_ASCII)
    assert ctx is not None and ctx.properties["last_author"] == "t", prov.get_metadata()


def test_delivery_metrics_keep_a_blank_padded_path_distinct(tmp_path):
    root = _repo(tmp_path / "r")
    now = datetime.now(timezone.utc)
    _commit(root, "sp.py", "def a():\n    return 1\n", now - timedelta(days=10))
    # A different file whose name starts with a blank. Stripped, it is `sp.py`,
    # and the second commit reads as reworking the first.
    _commit(root, " sp.py", "def b():\n    return 2\n", now - timedelta(days=8))
    store = tmp_path / "store"
    res = index_folder(str(root), use_ai_summaries=False, storage_path=str(store), identity_mode="local")
    assert res["success"] is True, res
    out = get_delivery_metrics(res["repo"], storage_path=str(store))
    assert "error" not in out, out
    assert out["files_touched"] == 2, out
    assert out["commits_reworked"] == 0, out
    assert out["commits_durable"] == 2, out


# --- the decoder ---------------------------------------------------------------
#
# Bytes are built here rather than from a repository: a name with a newline or a
# trailing blank cannot be created on Windows, and the decoder must read both.


def test_the_decoder_reads_metadata_and_every_path_byte_for_byte():
    data = (
        b"\0" + "aaa\x1ft|2026-12-01".encode() + b"\0\n" + "λ.py".encode() + b"\0t.py \0a\nb.py\0"
        + b"\0"
        + b"\0" + b"bbb\x1fu|2026-11-30\0\n" + b" sp.py\0"
    )
    got = list(glp.parse_commits_with_meta(data))
    assert got == [
        ("aaa\x1ft|2026-12-01", ("λ.py", "t.py ", "a\nb.py")),
        ("bbb\x1fu|2026-11-30", (" sp.py",)),
    ]


def test_the_decoder_keeps_a_commit_with_no_paths():
    data = b"\0aaa\0" + b"\0" + b"\0bbb\0\nx.py\0"
    assert list(glp.parse_commits_with_meta(data)) == [("aaa", ()), ("bbb", ("x.py",))]


def test_the_decoder_reads_metadata_with_newlines_in_it():
    data = b"\0aaa\x1fsubject\x1fbody one\nbody two\n\x1f\0\nx.py\0"
    assert list(glp.parse_commits_with_meta(data)) == [("aaa\x1fsubject\x1fbody one\nbody two\n\x1f", ("x.py",))]


def test_the_decoder_reads_what_git_writes(tmp_path):
    root = _repo(tmp_path / "r")
    now = datetime.now(timezone.utc)
    _commit(root, "a.py", "x = 1\n", now - timedelta(days=2))
    _commit(root, NON_ASCII, "y = 2\n", now - timedelta(days=1))
    raw = subprocess.run(
        ["git", "log", "--no-show-signature", "--name-only", "-z", "--format=format:%x00%an%x00", "--", "."],
        cwd=str(root), capture_output=True, stdin=subprocess.DEVNULL, check=True,
    ).stdout
    assert list(glp.parse_commits_with_meta(raw)) == [("t", (NON_ASCII,)), ("t", ("a.py",))]


# --- the ratchet ---------------------------------------------------------------

_NAME_LIST_FLAGS = {"--name-only", "--name-status"}


def _string_groups(tree: ast.AST):
    """Each list, tuple or call's own string constants, with its line."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            elts = node.elts
        elif isinstance(node, ast.Call):
            elts = node.args
        else:
            continue
        strs = [e.value for e in elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if strs:
            yield node.lineno, strs


def _offenders(root: Path) -> list[str]:
    bad = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for line, strs in _string_groups(tree):
            if _NAME_LIST_FLAGS & set(strs) and "-z" not in strs:
                bad.append(f"{path.relative_to(root).as_posix()}:{line}")
    return sorted(set(bad))


def test_every_git_name_list_under_src_is_nul_framed():
    assert _offenders(SRC) == []


def test_the_scan_sees_a_reintroduced_reader(tmp_path):
    (tmp_path / "m.py").write_text(
        "import subprocess\n"
        'subprocess.run(["git", "log", "--relative", "--name-only", "--", "."])\n'
        'run_git(cwd, "diff", "--name-status", "HEAD")\n'
        'subprocess.run(["git", "diff", "--name-only", "-z", "a", "b"])\n',
        encoding="utf-8",
    )
    assert _offenders(tmp_path) == ["m.py:2", "m.py:3"]
