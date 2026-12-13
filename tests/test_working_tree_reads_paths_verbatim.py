"""The absence-claim guard reads dirty paths as git writes them (LEDGER L-65).

``git status --porcelain`` C-quotes a non-ASCII name unless ``-z`` is given
(``core.quotePath`` defaults on): ``café.py`` comes back as
``"caf\\303\\251.py"``. ``_parse_porcelain`` unquoted that with
``unicode_escape``, which decodes each octal escape as one Latin-1 character,
so the path became ``cafÃ©.py``. No index holds that name, so a dirty
``café.py`` the index had already re-read counted as unreflected and every
zero-result scan in its scope was refused ("Absence is NOT proven; re-index"),
and re-indexing could not clear it.

The repo pins ``core.quotePath=true`` and drops config passed in the
environment, as ``test_index_file_head_advance`` does, so a host that sets it
false cannot make these pass against the unfixed reader.
"""

from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from jcodemunch_mcp.retrieval import subject_state as subj


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True,
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT") or (
            name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
        ):
            monkeypatch.delenv(name)
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "config", "user.email", "repro@example.invalid")
    _git(work, "config", "user.name", "repro")
    _git(work, "config", "core.quotePath", "true")
    (work / "café.py").write_text("x = 1\n", encoding="utf-8")
    (work / "old name.py").write_text("y = 1\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "A")
    subj._clear_tree_cache()
    yield work
    subj._clear_tree_cache()


def test_the_repo_quotes_a_non_ascii_name_without_z(repo):
    # Non-vacuity: the shape the fix exists for is present in this repo.
    (repo / "café.py").write_text("x = 2\n", encoding="utf-8")
    assert _git(repo, "status", "--porcelain") == b' M "caf\\303\\251.py"\n'


def test_a_dirty_non_ascii_path_is_read_as_it_is(repo):
    (repo / "café.py").write_text("x = 2\n", encoding="utf-8")

    assert subj._working_tree_reading(str(repo))[1] == ("café.py",)


# Windows file names cannot contain '>', so the '->' name is not collected
# there (a skip would count against the Windows skip budget, ci.skips_windows).
_RENAME_TARGETS = ["new name.py"] + (
    [] if sys.platform == "win32" else ["new -> name.py"]
)


@pytest.mark.parametrize("new_name", _RENAME_TARGETS)
def test_a_rename_reads_the_new_path_only(repo, new_name):
    _git(repo, "mv", "old name.py", new_name)

    assert subj._working_tree_reading(str(repo))[1] == (new_name,)


def test_a_dirty_file_the_index_already_reread_does_not_block(repo):
    (repo / "café.py").write_text("x = 2\n", encoding="utf-8")
    index = SimpleNamespace(
        source_root=str(repo),
        file_mtimes={"café.py": (repo / "café.py").stat().st_mtime_ns},
    )

    state = subj.working_tree_state(index)

    assert state["state"] == "dirty_in_scope", state
    assert state["files_not_in_index"] == 0, state
    assert state["blocks"] is False
