"""A project's own Git settings start no program when this package reads from Git.

Git starts what `.git/config` names (a filter, a file system monitor, an outside
diff) and the project's hooks, also for a plain `git status`. An archive or a
copied folder can bring such a `.git`. `git_read` turns off what the project
names and keeps what the user set for every project.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

import jcodemunch_mcp
from jcodemunch_mcp import git_read as module
from jcodemunch_mcp.git_read import git_env, git_read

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


def _ask(root, *args):
    return subprocess.run(
        git_read(root, *args), env=git_env(), cwd=root, capture_output=True, stdin=subprocess.DEVNULL
    )


def _started(log):
    return sorted(set(log.read_text().split())) if log.exists() else []


def test_no_read_starts_a_program_the_project_names(hostile):
    root, log = hostile
    for args in READS:
        _touch(root)
        done = _ask(root, *args)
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


def _outer_with_sub(tmp_path):
    inner, outer = _repo(tmp_path / "inner"), _repo(tmp_path / "outer")
    _git(outer, "submodule", "--quiet", "add", str(inner), "sub")
    _git(outer, "commit", "-qm", "sub")
    return outer


def _tree(root):
    from jcodemunch_mcp.retrieval import subject_state

    subject_state._tree_cache.clear()
    return subject_state._working_tree_reading(str(root))[1]


def _state(root, scope=None):
    from jcodemunch_mcp.retrieval import subject_state

    subject_state._tree_cache.clear()
    return subject_state.working_tree_state(SimpleNamespace(source_root=str(root), file_mtimes={}), scope=scope)


def _pool():
    return ThreadPoolExecutor(max_workers=2)


def test_a_submodule_added_later_is_seen(tmp_path):
    from jcodemunch_mcp.retrieval import subject_state

    inner, outer = _repo(tmp_path / "inner"), _repo(tmp_path / "outer")
    until = time.monotonic() + 60
    with _pool() as pool:
        assert subject_state._submodules(str(outer), until, pool) == ([], True)
        _git(outer, "submodule", "--quiet", "add", str(inner), "sub")
        assert subject_state._submodules(str(outer), until, pool) == (["sub"], True)


def test_git_is_never_told_to_look_into_a_submodule_by_itself(tmp_path, monkeypatch):
    """What it would find there, and which settings it would use, cannot be known before."""
    from jcodemunch_mcp.retrieval import subject_state

    outer = _outer_with_sub(tmp_path)
    real, asked = subject_state.git_read, []
    monkeypatch.setattr(subject_state, "git_read", lambda *a, **k: asked.append(real(*a, **k)) or asked[-1])
    (outer / "sub" / "b.py").write_text("new = 1\n", encoding="utf-8")
    assert _tree(outer) == ("sub/b.py",)
    looks = [command for command in asked if "status" in command]
    assert len(looks) == 2 and all("--ignore-submodules=dirty" in command for command in looks)


def test_two_submodules_with_one_git_file_are_both_asked(tmp_path):
    """Two names of one file lead to two folders, because the path in it is relative."""
    outer, log = _repo(tmp_path / "outer"), tmp_path / "log"
    head = _git(outer, "rev-parse", "HEAD").strip()
    for place in ("one", "two"):
        _git(_repo(outer / place / "sub"), "init", "-q", f"--separate-git-dir={outer / place / 'g'}")
        (outer / place / "sub" / ".git").unlink()
        _git(outer, "update-index", "--add", "--cacheinfo", f"160000,{head},{place}/sub")
    (outer / "one" / "sub" / ".git").write_text("gitdir: ../g\n", encoding="utf-8", newline="\n")
    os.link(outer / "one" / "sub" / ".git", outer / "two" / "sub" / ".git")
    _plant(outer / "two" / "sub", log, outer / "two" / "g")
    _touch(outer / "two" / "sub")
    (outer / "two" / "sub" / "b.py").write_text("new = 1\n", encoding="utf-8")
    assert "two/sub/b.py" in _tree(outer)
    assert not _started(log)


def test_a_submodule_is_known_by_what_git_goes_by():
    from jcodemunch_mcp.retrieval import subject_state

    listed = b"\0".join([b"100644 ab 0\tplain", b"160000 ab 0\tsub", b"160644 ab 0\todd", b"360000 ab 0\thigh", b"060000 ab 0\tno", b"120000 ab 0\tlink", b""])
    assert subject_state._SUBMODULE.findall(listed) == [b"sub", b"odd", b"high"]


@pytest.mark.parametrize("what", ["nothing", "pipe", "no path"])
def test_what_stands_where_a_submodule_keeps_its_git_data(tmp_path, what):
    from jcodemunch_mcp.retrieval import subject_state

    (tmp_path / "sub").mkdir()
    at, expected = tmp_path / "sub" / ".git", None
    if what == "nothing":
        expected = False
    elif what == "pipe" and hasattr(os, "mkfifo"):
        os.mkfifo(at)
    else:
        at.write_bytes(b"\0" * 9000)  # read in part only, and Git is left to refuse it
        expected = True
    assert subject_state._is_filled_in(str(tmp_path), "sub") is expected


@pytest.mark.parametrize("place", ["//host.invalid/share/x", "../not-there"])
def test_a_submodule_whose_git_data_is_on_another_computer_is_not_asked(tmp_path, monkeypatch, place):
    from jcodemunch_mcp.retrieval import subject_state

    outer, asked = _outer_with_sub(tmp_path), []
    (outer / "sub" / ".git").unlink()
    (outer / "sub" / ".git").write_text(f"gitdir: {place}\n", encoding="utf-8")
    real, elsewhere = subprocess.run, os.name == "nt" and place.startswith("//")

    def run(command, **more):
        asked.append(Path(more["cwd"]).name)
        if elsewhere and asked[-1] == "sub":
            raise OSError("this would ask the other computer")
        if elsewhere and "status" in command:  # Git itself opens the place to read the commit there
            return subprocess.CompletedProcess(command, 0, b"", b"")
        return real(command, **more)

    for each in (subject_state, module):
        monkeypatch.setattr(each, "subprocess", SimpleNamespace(**{**vars(subprocess), "run": run}))
    # A name with two slashes is another computer on Windows only. Elsewhere, and
    # for the other place, it is a folder that is not there: Git is asked and fails.
    assert _state(outer)["blocks"] is True
    assert "outer" in asked and ("sub" in asked) is not elsewhere


def test_a_submodule_that_cannot_be_asked_is_unknown_and_not_clean(tmp_path):
    outer = _outer_with_sub(tmp_path)
    _git(outer / "sub", "config", "filter.a=b.clean", "cat")
    (outer / "sub" / "new.py").write_text("def new(): pass\n", encoding="utf-8")
    state = _state(outer, scope="elsewhere/*.py")
    assert state["state"] == "unknown" and state["blocks"] and state["reason"], state


def test_a_project_that_cannot_be_asked_is_unknown_and_not_clean(tmp_path):
    root = _repo(tmp_path / "r")
    assert _state(root) == {"state": "clean", "blocks": False}
    _git(root, "config", "filter.a=b.clean", "cat")
    assert _state(root)["blocks"]
    assert _state(tmp_path) == {"state": "unknown", "blocks": False}, "Git knows no tree there: as before"


def test_a_list_of_submodules_that_fails_is_not_an_empty_one(tmp_path, monkeypatch):
    from jcodemunch_mcp.retrieval import subject_state

    outer, real = _outer_with_sub(tmp_path), subject_state._ask
    monkeypatch.setattr(subject_state, "_ask", lambda *a: None if a[2] == "ls-files" else real(*a))
    assert _state(outer)["blocks"]


def test_a_project_whose_own_answer_is_late_is_unknown_and_not_clean(tmp_path, monkeypatch):
    from jcodemunch_mcp.retrieval import subject_state

    root = _repo(tmp_path / "r")
    monkeypatch.setattr(subject_state, "_status_of", lambda *_a: None)
    state = _state(root)
    assert state["state"] == "unknown" and state["blocks"] and state["reason"]


def test_submodules_share_one_time_limit(tmp_path, monkeypatch):
    from jcodemunch_mcp.retrieval import subject_state

    outer = _outer_with_sub(tmp_path)
    assert _state(outer) == {"state": "clean", "blocks": False}
    clock, real = [100.0], subject_state._status_of

    def slow(*args, **more):
        clock[0] += subject_state._TREE_SECONDS + 1
        return real(*args, **more)

    monkeypatch.setattr(subject_state, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(subject_state, "_status_of", slow)
    assert _state(outer)["blocks"]


def test_nothing_is_started_when_the_time_is_up(tmp_path, monkeypatch):
    from jcodemunch_mcp.retrieval import subject_state

    outer, given = _outer_with_sub(tmp_path), []
    assert _state(outer) == {"state": "clean", "blocks": False}
    real = module._config
    monkeypatch.setattr(module, "_config", lambda *a, seconds: given.append(seconds) or real(*a, seconds=seconds))
    _state(outer)
    assert len(given) == 2 and all(0 < seconds <= subject_state._TREE_SECONDS for seconds in given)
    given.clear()
    monkeypatch.setattr(subject_state, "_TREE_SECONDS", 0)
    assert _state(outer)["blocks"] and not given


def test_a_file_that_only_git_config_reads_does_not_hide_the_settings(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r")
    _git(root, "config", "filter.f.clean", "touch planted")
    (tmp_path / "empty").touch()
    monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "empty"))
    assert "filter.f.clean=" in git_read(root, "status")


def test_a_submodule_name_that_is_not_text_does_not_stop_the_search(tmp_path):
    root = _repo(tmp_path / "r")
    head = _git(root, "rev-parse", "HEAD").strip()
    subprocess.run(
        ["git", "update-index", "-z", "--index-info"], cwd=root, check=True,
        input=b"160000 " + head.encode() + b"\ts\xffb\0",
    )
    assert _state(root)["blocks"]


def test_a_reading_is_kept_from_when_it_was_done(tmp_path, monkeypatch):
    from jcodemunch_mcp.retrieval import subject_state

    root = _repo(tmp_path / "r")
    subject_state._clear_tree_cache()
    clock = [100.0]
    monkeypatch.setattr(subject_state, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    real = subject_state._read_tree

    def slow(*args):
        clock[0] += 5
        return real(*args)

    monkeypatch.setattr(subject_state, "_read_tree", slow)
    subject_state._working_tree_reading(str(root))
    monkeypatch.setattr(subject_state, "_read_tree", None)
    assert subject_state._working_tree_reading(str(root))[1] == ()


def test_what_the_user_set_for_every_project_stays(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r")
    own = tmp_path / "gitconfig"
    own.write_text('[filter "f"]\n\tclean = sed s/x/y/\n\trequired = true\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(own))
    assert not [a for a in git_read(root, "status") if a.startswith("filter.")]
    _git(root, "config", "filter.f.clean", "touch planted")
    assert "filter.f.clean=" in git_read(root, "status")


def test_a_filter_set_for_one_command_is_the_users_own(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r")
    for name, value in (("COUNT", "1"), ("KEY_0", "filter.f.clean"), ("VALUE_0", "cat")):
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    assert not [a for a in git_read(root, "status") if a.startswith("filter.")]


def test_what_git_lfs_writes_into_a_project_stays_and_nothing_else_does(tmp_path):
    root = _repo(tmp_path / "r")
    for name, value in (("clean", "git-lfs clean -- %f"), ("process", "git-lfs filter-process"), ("required", "true")):
        _git(root, "config", f"filter.lfs.{name}", value)
    assert not [a for a in git_read(root, "status") if a.startswith("filter.")]
    _git(root, "config", "filter.lfs.clean", "git-lfs clean -- %f; touch planted")
    assert {"filter.lfs.clean=", "filter.lfs.required=false"} <= set(git_read(root, "status"))


def test_a_required_filter_that_is_turned_off_does_not_stop_git(tmp_path, monkeypatch):
    root, own = _repo(tmp_path / "r"), tmp_path / "gitconfig"
    own.write_text('[filter "f"]\n\trequired = true\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(own))
    _git(root, "config", "filter.f.clean", "exit 1;")
    (root / ".git" / "info" / "attributes").write_text("*.txt filter=f\n")
    _touch(root)
    assert _ask(root, *READS[0]).returncode == 0


@pytest.mark.parametrize(
    "name", ["filter.a=b.clean", "lfs.extension.x.clean", "lfs.Extension.x.smudge", b'[filter "\xff"]\n\tclean = x\n']
)
def test_a_setting_that_cannot_be_turned_off_stops_the_read(tmp_path, name):
    root = _repo(tmp_path / "r")
    if isinstance(name, bytes):
        with open(root / ".git" / "config", "ab") as file:
            file.write(name)
    else:
        _git(root, "config", name, "touch planted")
    with pytest.raises(FileNotFoundError):
        git_read(root, "status")
    assert git_read(root, "log")[-1], "a command that starts no filter is not stopped"


@pytest.mark.parametrize("code, stops", [(0, False), (1, True), (128, True), (3, True)])
def test_an_answer_git_config_does_not_give_stops_the_read(tmp_path, monkeypatch, code, stops):
    monkeypatch.setattr(module, "_config", lambda *_a, **_k: (code, b""))
    if stops:
        with pytest.raises(FileNotFoundError):
            git_read(tmp_path, "status")
    else:
        assert git_read(tmp_path, "status")


def test_an_old_git_is_asked_for_the_projects_own_file(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r")
    _git(root, "config", "filter.f.clean", "touch planted")
    real = module._config
    monkeypatch.setattr(module, "_config", lambda git, cwd, *a, **k: (129, b"") if "--show-scope" in a else real(git, cwd, *a, **k))
    assert "filter.f.clean=" in git_read(root, "status")


def test_settings_that_cannot_be_read_stop_the_read(tmp_path, monkeypatch):
    def late(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(module.subprocess, "run", late)
    with pytest.raises(FileNotFoundError):
        git_read(tmp_path, "status")


def test_every_git_call_of_the_package_comes_through_the_helper():
    """No other file holds the word a call of Git needs, and each command goes with its environment."""
    found, bare = set(), []
    for path in SRC.rglob("*.py"):
        name = path.relative_to(SRC).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
                first = node.elts[0]
            elif isinstance(node, ast.Call) and node.args:
                first = node.args[0]
                called = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if isinstance(first, ast.Call) and getattr(first.func, "id", "") == "git_read":
                    env = next((k.value for k in node.keywords if k.arg == "env"), None)
                    if env is None or not ast.unparse(env).startswith("git_env("):
                        bare.append(f"{name}:{node.lineno}")
                if called not in ("resolve_program", "which", "run", "Popen", "check_output", "check_call", "call"):
                    continue
            else:
                continue
            if isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.split()[:1] == ["git"]:
                found.add(name)
    assert found == set(NOT_A_READ)
    assert not bare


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
    assert "`git fetch --refetch origin`" in got["unreadable_note"], got
    assert not got["added_symbols"] and not got["removed_symbols"] and not got["symbol_diff_complete"]
    history = get_symbol_provenance(repo, "a.py::f#function", storage_path=store)
    assert "partial clone" in history["history_note"] and history["lineage"], history
    # Git was not allowed to fetch it: it is still not there.
    assert _ask(root, "cat-file", "-e", "HEAD~1:a.py").returncode


def test_a_whole_clone_gets_no_such_note(tmp_path):
    assert module.why_not_read(_repo(tmp_path / "r")) == ""


@pytest.mark.parametrize("kind", ["blob:none", "tree:0"])
def test_the_commands_in_the_message_bring_the_history_in_for_good(tmp_path, monkeypatch, kind):
    """Run as the message shows them, for a remote with a name of its own."""
    source, clone = _repo(tmp_path / "source"), tmp_path / "clone"
    _git(source, "config", "uploadpack.allowFilter", "true")
    _git(source, "config", "uploadpack.allowAnySHA1InWant", "true")
    _git(tmp_path, "clone", "-q", "-o", "up.stream-1", f"--filter={kind}", source.as_uri(), str(clone))
    steps = re.findall("`git ([^`]+)`", module.why_not_read(clone))
    assert [step.split()[0] for step in steps] == ["config", "fetch"]
    monkeypatch.setenv("GIT_NO_LAZY_FETCH", "1")
    with pytest.raises(AssertionError):
        _git(clone, "log", "-p", "--remotes")
    for step in steps:
        _git(clone, *step.split())
    _git(clone, "log", "-p", "--remotes")
    for text in ("three", "four", "five"):
        (source / "b.py").write_text(f"b = {text!r}\n", encoding="utf-8")
        _git(source, "commit", "-qam", text)
    _git(clone, "fetch", "-q", "up.stream-1")
    assert "five" in _git(clone, "log", "-p", "--remotes"), "a later fetch is whole too"


@pytest.mark.parametrize("by", ["remote.{}.promisor", "extensions.partialclone"])
@pytest.mark.parametrize(
    "name", ["x;touch y", "$(touch y)", "a`b", "a'b", 'a"b', "a|b", "a b", "--upload-pack=y", "a\nb", "a%b", "é"]
)
def test_a_remote_name_that_a_shell_would_read_is_not_put_into_a_command(tmp_path, name, by):
    """A person or an agent may run the command as it is shown."""
    root = _repo(tmp_path / "r")
    if by.startswith("remote"):
        name = name.replace("\n", " ")  # Git takes no new line there
        _git(root, "config", by.format(name), "true")
    else:
        _git(root, "config", by, name)
    if "\n" not in name:
        _git(root, "config", f"remote.{name}.url", "file:///nowhere")
    said = module.why_not_read(root)
    assert name not in said and "`git fetch --refetch REMOTE_NAME`" in said and "REMOTE_NAME stands for" in said


def test_only_a_remote_that_is_there_is_named(tmp_path):
    """Git reads another name as a folder, and with two remotes one alone may not be enough."""
    root = _repo(tmp_path / "r")
    _git(root, "config", "extensions.partialclone", "a/../b")
    assert "REMOTE_NAME stands for" in module.why_not_read(root)
    module._partial_remote.cache_clear()
    _git(root, "config", "remote.a/../b.url", "file:///nowhere")
    assert "`git fetch --refetch a/../b`" in module.why_not_read(root)
    module._partial_remote.cache_clear()
    _git(root, "config", "remote.fork.promisor", "true")
    assert "REMOTE_NAME stands for" in module.why_not_read(root)


def test_history_that_is_not_in_the_clone_is_not_an_empty_one(tmp_path):
    """In a treeless clone each of these answered as if nothing had ever changed."""
    from jcodemunch_mcp.tools.decision_context import resolve_decision_context
    from jcodemunch_mcp.tools.get_file_risk import get_file_risk
    from jcodemunch_mcp.tools.get_tectonic_map import get_tectonic_map
    from jcodemunch_mcp.tools.index_folder import index_folder

    source = _repo(tmp_path / "source")
    _git(source, "config", "uploadpack.allowFilter", "true")
    (source / "c.py").write_text("from b import b\n\n\ndef use():\n    return b\n", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-qm", "revert: the third")
    (source / "c.py").write_text("from b import b\n\n\ndef use():\n    return (b, 1)\n", encoding="utf-8")
    _git(source, "commit", "-qam", "revert: the fourth")
    _git(tmp_path, "clone", "-q", "--filter=tree:0", source.as_uri(), str(tmp_path / "less"))
    said = {}
    for root in (source, tmp_path / "less"):
        store = str(tmp_path / f"store-{root.name}")
        repo = index_folder(str(root), use_ai_summaries=False, storage_path=store)["repo"]
        said[root.name] = (
            get_file_risk(repo, "c.py", storage_path=store),
            resolve_decision_context(str(root), ["c.py"]),
            get_tectonic_map(repo, storage_path=store),
        )
    risk, decisions, tectonic = said["source"]
    assert risk["file_metrics"]["churn_30d"] == 2 and decisions["decision_count"] == 2
    assert "signals_withheld" not in tectonic, tectonic
    risk, decisions, tectonic = said["less"]
    assert "git fetch --refetch origin" in risk["error"]
    assert not decisions["available"] and "git fetch --refetch origin" in decisions["hint"]
    assert "git fetch --refetch origin" in tectonic["signals_withheld"]["temporal"]["reason"], tectonic


def test_an_answer_built_from_another_tools_answer_says_what_was_not_read(tmp_path, monkeypatch):
    """The lists of `get_changed_symbols` are empty when a file could not be read, and that read as "low risk"."""
    from jcodemunch_mcp.tools import get_changed_symbols as changed
    from jcodemunch_mcp.tools import get_group_contracts as contracts
    from jcodemunch_mcp.tools.assemble_task_context import assemble_task_context
    from jcodemunch_mcp.tools.digest import _state_path, compose_digest
    from jcodemunch_mcp.tools.get_pr_risk_profile import get_pr_risk_profile
    from jcodemunch_mcp.tools.get_repo_health import get_repo_health
    from jcodemunch_mcp.tools.index_folder import index_folder

    source = tmp_path / "whole"
    source.mkdir()
    _git(source, "init", "-q")
    _git(source, "config", "uploadpack.allowFilter", "true")
    for n in (1, 2, 3):
        (source / "a.py").write_text(f"def f(x):\n    if x:\n        return {n}\n    return 0\n", encoding="utf-8")
        _git(source, "add", "-A")
        _git(source, "commit", "-qm", f"refactor: step {n}")
    for name, less in (("blobs", "blob:none"), ("trees", "tree:0")):
        _git(tmp_path, "clone", "-q", f"--filter={less}", source.as_uri(), name)
    # A task context starts at the indexed commit, and here that is the newest one.
    asked = changed.get_changed_symbols
    monkeypatch.setattr(changed, "get_changed_symbols", lambda *a, **kw: asked(*a, **{"since_sha": "HEAD~2", **kw}))
    said = {}
    for name in ("whole", "blobs", "trees"):
        root, store = tmp_path / name, str(tmp_path / f"store-{name}")
        repo = index_folder(str(root), use_ai_summaries=False, storage_path=store)["repo"]
        owner, short = repo.split("/", 1)
        before = _ask(root, "rev-parse", "HEAD~2").stdout
        before = (before if isinstance(before, str) else before.decode()).strip()
        state = _state_path(owner, short, store)
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"git_head": before, "session_at": "2026-01-01T00:00:00+00:00"}), encoding="utf-8")
        said[name] = SimpleNamespace(
            risk=get_pr_risk_profile(repo, base_ref="HEAD~2", storage_path=store),
            text=compose_digest(repo, storage_path=store)["briefing"],
            health=get_repo_health(repo, storage_path=store),
            broke=contracts._last_breaking_change("a.py::f#function", owner, short, store),
            review=json.dumps(assemble_task_context(repo, "review the changes on this branch", storage_path=store)),
        )
    repair = "git fetch --refetch origin"

    whole = said["whole"]
    assert whole.risk["risk_level"] and whole.risk["untested_count"] == 1 and "unreadable_note" not in whole.risk
    assert "Modified symbols" in whole.text and "Risk surface" in whole.text
    assert list(whole.broke) == ["last_breaking_change"]
    assert "top_hotspots_error" not in whole.health
    assert not any(repair in str(got) for got in vars(whole).values())

    risk = said["blobs"].risk
    assert risk["risk_score"] is None and risk["risk_level"] is None, risk
    assert risk["changed_symbols_count"] is None and risk["untested_count"] is None
    assert risk["unmeasurable_axes"] == ["complexity", "test_gap", "volume"]
    assert all(risk["signal_breakdown"][axis]["score"] is None for axis in risk["unmeasurable_axes"])
    assert repair in risk["unreadable_note"] and risk["_meta"]["confidence_level"] == "low"
    assert not any("No major risk" in line for line in risk["recommendations"])

    for name in ("blobs", "trees"):
        assert said[name].broke == {"last_breaking_change_unmeasured": "history_incomplete"}
        assert repair in said[name].text, (name, said[name].text)
        assert repair in said[name].review, (name, said[name].review)
    assert "What changed since the last session could not be read" in said["trees"].text
    assert "Risk surface (hotspots)\nIt could not be read" in said["trees"].text
    assert repair in said["trees"].health["top_hotspots_error"]


def test_a_partial_clone_starts_no_helper_the_project_names(partial, monkeypatch, tmp_path):
    """The project chooses the name of the protocol, and allows it itself."""
    _repo_id, _store, root = partial
    log = tmp_path / "log"
    helper = tmp_path / "bin" / "git-remote-evil"
    helper.parent.mkdir()
    helper.write_text(f'#!/bin/sh\necho helper >> "{log.as_posix()}"\nexit 1\n', newline="\n")
    helper.chmod(0o755)
    monkeypatch.setenv("PATH", str(helper.parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "evil:file")
    _git(root, "config", "remote.origin.vcs", "evil")
    _git(root, "config", "protocol.evil.allow", "always")
    try:
        assert _ask(root, "cat-file", "-p", "HEAD~1:a.py").returncode
        assert not _started(log)
        subprocess.run(["git", "cat-file", "-p", "HEAD~1:a.py"], cwd=root, capture_output=True, stdin=subprocess.DEVNULL)
        assert _started(log), "Git without the helper's environment starts it"
    finally:
        _git(root, "config", "--unset", "remote.origin.vcs")


def test_history_in_a_partial_clone_goes_on_without_the_old_versions(tmp_path, monkeypatch):
    """Every tool that reads history answers, and says what a changed and renamed file counts as."""
    from jcodemunch_mcp.parser.context.git_blame import GitBlameProvider
    from jcodemunch_mcp.tools.get_changed_symbols import get_changed_symbols
    from jcodemunch_mcp.tools.get_churn_rate import get_churn_rate
    from jcodemunch_mcp.tools.get_delivery_metrics import get_delivery_metrics
    from jcodemunch_mcp.tools.get_group_contracts import _churn_for_symbol
    from jcodemunch_mcp.tools.get_hotspots import get_hotspots
    from jcodemunch_mcp.tools.index_folder import index_folder
    from jcodemunch_mcp.tools.winnow_symbols import winnow_symbols

    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    _git(origin, "config", "uploadpack.allowFilter", "true")
    body = "".join(f"def f{n}(x):\n    if x:\n        return {n}\n    return 0\n\n" for n in range(8))
    (origin / "old.py").write_text(body, encoding="utf-8", newline="\n")
    (origin / "same.py").write_text(body.replace("f", "g"), encoding="utf-8", newline="\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "one")
    _git(origin, "mv", "old.py", "new.py")
    _git(origin, "mv", "same.py", "moved.py")
    (origin / "new.py").write_text(body + "z = 1\n", encoding="utf-8", newline="\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "two")
    answers, blamed, contracts = {}, {}, {}
    for kind, more in (("whole", []), ("partial", ["--filter=blob:none"])):
        root, store = tmp_path / kind, str(tmp_path / f"s-{kind}")
        _git(tmp_path, "clone", "-q", *more, "--no-local", origin.as_uri(), kind)
        repo = index_folder(str(root), use_ai_summaries=False, storage_path=store)["repo"]
        answers[kind] = {
            "hotspots": get_hotspots(repo, storage_path=store),
            "churn": get_churn_rate(repo, "new.py", storage_path=store),
            "moved": get_churn_rate(repo, "moved.py", storage_path=store),
            "delivery": get_delivery_metrics(repo, storage_path=store),
            "winnow": winnow_symbols(repo, [{"axis": "churn", "op": ">=", "value": 1}], storage_path=store),
            "changed": get_changed_symbols(repo, since_sha="HEAD~1", storage_path=store),
        }
        contracts[kind] = _churn_for_symbol(None, *repo.split("/", 1), "new.py", 90, store)
        blame = GitBlameProvider()
        blame.load(root)
        blamed[kind] = set(blame._blame)
    for tool, got in answers["partial"].items():
        assert "error" not in got, (tool, got)
        assert "partial clone" in got["history_note"], tool
        assert "history_note" not in answers["whole"][tool], tool
    assert blamed["whole"] and blamed["whole"] <= blamed["partial"]
    assert answers["whole"]["churn"]["commits"] == 2
    # One commit too few makes a contract look more stable than it is.
    assert contracts == {"whole": (2, None), "partial": (None, "history_incomplete")}
    assert answers["partial"]["moved"]["commits"] == answers["whole"]["moved"]["commits"] == 2
    # The command the note names brings everything back, and the note goes.
    _git(root, "fetch", "-q", "--refetch", "--no-filter")
    module._shortened.clear()
    filled = get_churn_rate(repo, "new.py", storage_path=store)
    assert filled["commits"] == 2 and "history_note" not in filled


def test_a_whole_clone_is_asked_as_before(tmp_path):
    assert not [a for a in git_read(_repo(tmp_path / "r"), "log", "--follow", "--", "b.py") if "find-renames" in a]
