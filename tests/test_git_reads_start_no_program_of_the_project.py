"""A project's own Git settings start no program when this package reads from Git.

Git starts what `.git/config` names (a filter, a file system monitor, an outside
diff) and the project's hooks, also for a plain `git status`. An archive or a
copied folder can bring such a `.git`. `git_read` turns off what the project
names and keeps what the user set for every project.
"""

from __future__ import annotations

import ast
import os
import subprocess
import time
from pathlib import Path

import pytest

import jcodemunch_mcp
from jcodemunch_mcp import git_read as module
from jcodemunch_mcp.git_read import git_read

SRC = Path(jcodemunch_mcp.__file__).parent

#: Where the package starts Git without `git_read`, and why.
NOT_A_READ = {
    "git_read.py": "the helper itself",
    "hook_event.py": "makes and removes a worktree, because the user asked for one",
    "tools/observatory.py": "clones and updates its own copies; a clone brings no settings",
}

#: One command of each kind the package runs.
READS = [
    ["status", "--porcelain", "-z", "--untracked-files=normal", "--", "."],
    ["diff", "--name-status", "--no-renames", "-z", "--relative", "HEAD", "--", "."],
    ["diff", "--name-only", "-z", "HEAD~1", "HEAD"],
    ["diff", "HEAD~1", "HEAD"],
    ["ls-files", "-z"],
    ["ls-files", "--stage", "-z", "--", "."],
    ["ls-files", "--others", "--exclude-standard", "-z", "--", "."],
    ["log", "--name-only", "--relative"],
    ["log", "-p"],
    ["log", "-L1,1:a.txt"],
    ["show", "HEAD:./a.txt"],
    ["show", "-s", "--format=%ct", "HEAD"],
    ["show", "HEAD", "--", "a.txt"],
    ["cat-file", "-p", "HEAD:a.txt"],
    ["rev-parse", "HEAD"],
    ["config", "--get", "remote.origin.url"],
    ["ls-tree", "-r", "HEAD"],
    ["worktree", "list", "--porcelain"],
]


def _git(cwd, *args):
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         "-c", "protocol.file.allow=always", *args],
        cwd=cwd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 0, (args, done.stderr)
    return done.stdout


def _repo(root):
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    for text in ("one\n", "two\n"):
        (root / "a.txt").write_text(text, encoding="utf-8", newline="\n")
        (root / "b.py").write_text(f"b = {text!r}\n", encoding="utf-8", newline="\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", text.strip())
    return root


def _plant(root, log, git_dir=None):
    """Settings and a hook in *root*'s own Git data that each write a line to *log* when they run."""
    git_dir = git_dir or root / ".git"
    script = log.parent / "run.sh"
    script.write_text(f'#!/bin/sh\necho "$1" >> "{log.as_posix()}"\ncat 2>/dev/null\nexit 0\n', newline="\n")
    script.chmod(0o755)
    run = f'sh "{script.as_posix()}"'
    for name in (
        "core.fsmonitor", "diff.external", "diff.d.command", "diff.d.textconv",
        "filter.f.clean", "filter.f.smudge", "core.pager", "core.sshCommand",
    ):
        _git(root, "config", name, f"{run} {name}")
    _git(root, "config", "gpg.program", script.as_posix())
    _git(root, "config", "log.showSignature", "true")
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info" / "attributes").write_text("*.txt diff=d filter=f\n")
    (git_dir / "hooks").mkdir(exist_ok=True)
    hook = git_dir / "hooks" / "post-index-change"
    hook.write_text(f'#!/bin/sh\necho hook >> "{log.as_posix()}"\n', newline="\n")
    hook.chmod(0o755)


def _touch(root):
    """The same text with a new time, so that Git compares the file again."""
    os.utime(root / "a.txt", (time.time() + 5,) * 2)


@pytest.fixture
def hostile(tmp_path):
    root, log = _repo(tmp_path / "r"), tmp_path / "log"
    _plant(root, log)
    return root, log


def _started(log):
    return sorted(set(log.read_text().split())) if log.exists() else []


def test_no_read_starts_a_program_the_project_names(hostile):
    root, log = hostile
    for args in READS:
        _touch(root)
        done = subprocess.run(git_read(root, *args), cwd=root, capture_output=True, stdin=subprocess.DEVNULL)
        assert not _started(log), args
        assert done.returncode == 0 or args[0] == "config", (args, done.stderr)
    # The project does what it says when Git is started without the helper.
    _touch(root)
    subprocess.run(["git", *READS[0]], cwd=root, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", *READS[3]], cwd=root, capture_output=True, stdin=subprocess.DEVNULL)
    assert {"core.fsmonitor", "filter.f.clean", "diff.external"} <= set(_started(log))


def test_a_submodule_with_such_settings_is_asked_safely(tmp_path):
    from jcodemunch_mcp.retrieval import subject_state

    inner, outer, log = _repo(tmp_path / "inner"), _repo(tmp_path / "outer"), tmp_path / "log"
    _git(outer, "submodule", "--quiet", "add", str(inner), "sub")
    _git(outer, "commit", "-qm", "sub")
    _plant(outer / "sub", log, outer / ".git" / "modules" / "sub")
    _touch(outer / "sub")
    subject_state._clear_tree_cache()
    assert subject_state._working_tree_reading(str(outer))[1] == ()
    assert not _started(log)
    (outer / "sub" / "b.py").write_text("def new():\n    return 1\n", encoding="utf-8")
    subject_state._clear_tree_cache()
    assert subject_state._working_tree_reading(str(outer))[1] == ("sub/b.py",), "an edit in a submodule is seen"
    assert not _started(log)
    subprocess.run(["git", "status", "--porcelain"], cwd=outer, capture_output=True, stdin=subprocess.DEVNULL)
    assert _started(log), "a plain `git status` starts what the submodule names"


def test_a_submodule_added_later_is_seen(tmp_path, monkeypatch):
    """The list of submodules is kept, and read again when Git writes it."""
    from jcodemunch_mcp.retrieval import subject_state

    inner, outer = _repo(tmp_path / "inner"), _repo(tmp_path / "outer")
    subject_state._clear_tree_cache()
    assert subject_state._submodules(str(outer)) == []
    real, asked = subject_state.git_read, []
    monkeypatch.setattr(subject_state, "git_read", lambda *a: asked.append(a) or real(*a))
    assert subject_state._submodules(str(outer)) == [] and not asked, "nothing changed, so Git is not asked"
    _git(outer, "submodule", "--quiet", "add", str(inner), "sub")
    assert subject_state._submodules(str(outer)) == ["sub"] and asked


def test_what_the_user_set_for_every_project_stays(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r")
    own = tmp_path / "gitconfig"
    own.write_text('[filter "f"]\n\tclean = sed s/x/y/\n\trequired = true\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(own))
    assert not [a for a in git_read(root, "status") if a.startswith("filter.")]
    _git(root, "config", "filter.f.clean", "touch planted")
    assert "filter.f.clean=" in git_read(root, "status")


def test_a_setting_that_cannot_be_turned_off_stops_the_read(tmp_path):
    root = _repo(tmp_path / "r")
    _git(root, "config", "filter.a=b.clean", "touch planted")
    with pytest.raises(FileNotFoundError):
        git_read(root, "status")
    assert git_read(root, "log")[-1], "a command that starts no filter is not stopped"


def test_settings_that_cannot_be_read_stop_the_read(tmp_path, monkeypatch):
    def late(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(module.subprocess, "run", late)
    with pytest.raises(FileNotFoundError):
        git_read(tmp_path, "status")


def test_every_git_call_of_the_package_comes_through_the_helper():
    found = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.List, ast.Tuple, ast.Call)):
                continue
            text = ast.unparse(node)
            started = isinstance(node, ast.Call) and text.startswith("resolve_program('git'")
            if started or (isinstance(node, ast.List) and text.startswith("['git',")):
                found.add(path.relative_to(SRC).as_posix())
    assert found == set(NOT_A_READ)


@pytest.fixture(scope="module")
def partial(tmp_path_factory):
    """An indexed clone that lacks the old version of `a.py`, and no way to get it."""
    from jcodemunch_mcp.tools.index_folder import index_folder

    base = tmp_path_factory.mktemp("partial")
    origin = base / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    _git(origin, "config", "uploadpack.allowFilter", "true")
    for n in (1, 2):
        (origin / "a.py").write_text(f"def f():\n    return {n}\n", encoding="utf-8")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", f"refactor: step {n}")
    _git(base, "clone", "-q", "--filter=blob:none", "--no-local", origin.as_uri(), "clone")
    store = str(base / "s")
    return index_folder(str(base / "clone"), use_ai_summaries=False, storage_path=store)["repo"], store, base / "clone"


def test_an_old_version_that_is_not_in_the_clone_is_named_as_such(partial):
    from jcodemunch_mcp.tools.get_changed_symbols import get_changed_symbols
    from jcodemunch_mcp.tools.get_symbol_provenance import get_symbol_provenance

    repo, store, root = partial
    got = get_changed_symbols(repo, since_sha="HEAD~1", storage_path=store)
    assert got["unparsed_changed_files"] == [{"file": "a.py", "reason": "unreadable"}]
    assert "git fetch --refetch --no-filter" in got["unreadable_note"], got
    assert not got["added_symbols"] and not got["removed_symbols"] and not got["symbol_diff_complete"]
    history = get_symbol_provenance(repo, "a.py::f#function", storage_path=store)
    assert "partial clone" in history["history_note"] and history["lineage"], history
    # Git was not allowed to fetch it: it is still not there.
    assert subprocess.run(git_read(root, "cat-file", "-e", "HEAD~1:a.py"), cwd=root, capture_output=True).returncode


def test_a_whole_clone_gets_no_such_note(tmp_path):
    assert module.why_not_read(_repo(tmp_path / "r")) == ""
