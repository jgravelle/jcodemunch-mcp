"""The live-tree check asks about every file the indexer would take.

A delete, rename, edit or dead-code answer first compares the index with the
files on disk (`refresh_on_read.live_tree_check`). In a git repository it took
git's word for which files are new, and git leaves files out: a committed file
when the index has no usable commit to compare with, everything inside a
nested repository or submodule, and whatever a personal exclude list hides. An
indexed folder that was moved away read as a remote snapshot. Each of those
answered "safe" over a caller nobody had looked at.

Section 1d holds the other direction: trees that must stay current.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests import macos_paths
from tests.letter_case import recase, second_name
from jcodemunch_mcp import refresh_on_read as ror
from jcodemunch_mcp.storage.sqlite_store import _cache_clear
from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
from jcodemunch_mcp.tools.check_edit_safe import check_edit_safe
from jcodemunch_mcp.tools.check_references import check_references
from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
from jcodemunch_mcp.tools.find_dead_code import find_dead_code
from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

UTIL = "def helper():\n    return 42\n"
CALLER = "from util import helper\n\ncompute = 7\nprint(helper())\n"


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "protocol.file.allow=always", *args],
        cwd=cwd, check=True, capture_output=True,
    )


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ror.reset_cooldowns()
    monkeypatch.setattr(ror, "REFRESH_BUDGET_SECONDS", 60.0)
    monkeypatch.setattr(ror, "LIVE_TREE_BUDGET_SECONDS", 60.0)
    yield
    ror.reset_cooldowns()


def _write(root: Path, files: dict) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")


def _commit(root: Path, message="more") -> None:
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)


def _project(tmp_path, files, *, git=True, path=""):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, files)
    if git:
        _commit(src, "one")
    store = str(tmp_path / "store")
    res = index_folder(str(src / path), use_ai_summaries=False, storage_path=store)
    assert res["success"] is True, res
    return src, res["repo"], store


def _set_head(tmp_path, value: str) -> None:
    n = 0
    for db in (tmp_path / "store").rglob("*.db"):
        con = sqlite3.connect(db)
        n += con.execute("UPDATE meta SET value = ? WHERE key = 'git_head'", (value,)).rowcount
        con.commit()
        con.close()
    assert n, "no git_head row to overwrite"
    _cache_clear()


def _index_was_built_earlier(tmp_path) -> None:
    """Move the index's times back 5 s, so a file written now is newer than them.

    Also on a disk that keeps whole seconds, where the two could be equal.
    Waiting a second gives the same order and costs one each time.
    """
    n = 0
    for db in (tmp_path / "store").rglob("*.db"):
        con = sqlite3.connect(db)
        (was,) = con.execute("SELECT value FROM meta WHERE key = 'indexed_at'").fetchone()
        earlier = (datetime.fromisoformat(was) - timedelta(seconds=5)).isoformat()
        n += con.execute("UPDATE meta SET value = ? WHERE key = 'indexed_at'", (earlier,)).rowcount
        (coverage,) = con.execute("SELECT value FROM meta WHERE key = 'coverage'").fetchone()
        coverage = json.loads(coverage)
        coverage["walked_at"] = {k: ns - 5 * 10**9 for k, ns in coverage["walked_at"].items()}
        con.execute("UPDATE meta SET value = ? WHERE key = 'coverage'", (json.dumps(coverage),))
        con.commit()
        con.close()
    assert n, "no indexed_at row to move back"
    _cache_clear()


def _rename_sees_the_caller(repo, store):
    r = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert r["safe"] is None and r["unresolvable"]["reason"] == "name_in_use", r
    assert r["unresolvable"]["file"].endswith("main.py"), r


def _delete_names_the_use(repo, store, rel):
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"].endswith("uses_blocking"), r
    assert rel in str(r["blockers"]), r


# --- 1a. no usable stored commit -------------------------------------------


def test_a_file_committed_after_a_plain_folder_was_indexed_is_seen(tmp_path):
    src, repo, store = _project(tmp_path, {"util.py": UTIL}, git=False)
    _write(src, {"main.py": CALLER})
    _commit(src)
    _rename_sees_the_caller(repo, store)


def test_a_committed_file_is_seen_when_the_indexed_commit_is_gone(tmp_path):
    src, repo, store = _project(tmp_path, {"util.py": UTIL})
    _write(src, {"main.py": CALLER})
    _commit(src)
    _set_head(tmp_path, "d" * 40)
    _rename_sees_the_caller(repo, store)


def test_an_unchanged_tree_whose_indexed_commit_is_gone_stays_current(tmp_path):
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "notes.unknownext": "x\n"})
    _set_head(tmp_path, "d" * 40)
    assert ror.live_tree_check(repo, store) == {"current": True}


def test_many_images_do_not_keep_an_unchanged_tree_from_being_current(tmp_path, monkeypatch):
    """They are tracked and never indexed: asking about each would hit the limit for good."""
    monkeypatch.setattr(ror, "_MAX_REFUSALS_CHECKED", 5)
    files = {"util.py": UTIL, **{f"img/{i}.png": "x\n" for i in range(8)}}
    src, repo, store = _project(tmp_path, files)
    _set_head(tmp_path, "d" * 40)
    assert ror.live_tree_check(repo, store) == {"current": True}
    # An ordinary read still stops at the limit, and must not reach it here.
    assert ror.refresh_before_read(repo, store) is None


def test_the_read_refresh_sees_a_committed_edit_when_the_indexed_commit_is_gone(tmp_path):
    src, repo, store = _project(tmp_path, {"util.py": UTIL})
    _write(src, {"util.py": UTIL + "\n# more\n"})
    _commit(src)
    _set_head(tmp_path, "d" * 40)
    assert ror.refresh_before_read(repo, store) == {"refreshed": 1}


# --- 1b. repositories inside the repository ---------------------------------


@pytest.mark.parametrize("sub", ["sub", "sub/deep"], ids=["one_level", "two_levels"])
def test_a_new_caller_in_a_nested_repository_is_seen(tmp_path, sub):
    src, repo, store = _project(tmp_path, {"util.py": UTIL})
    if sub != "sub":
        _write(src, {"sub/readme.py": "x = 1\n"})
        _commit(src / "sub")
    _write(src, {f"{sub}/main.py": CALLER})
    _commit(src / sub)
    _delete_names_the_use(repo, store, f"{sub}/main.py")


def test_a_new_caller_committed_in_a_submodule_is_seen(tmp_path):
    lib = tmp_path / "lib"
    _write(lib, {"lib.py": "x = 1\n"})
    _commit(lib)
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL})
    _commit(src)
    _git(src, "submodule", "add", "-q", str(lib), "sub")
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    assert ror.live_tree_check(repo, store) == {"current": True}
    _write(src, {"sub/main.py": CALLER})
    _commit(src / "sub")
    _delete_names_the_use(repo, store, "sub/main.py")


def test_a_linked_worktree_and_an_empty_submodule_are_not_missing_files(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    _write(lib, {"lib.py": "x = 1\n"})
    _commit(lib)
    origin = tmp_path / "origin"
    _write(origin, {"util.py": UTIL})
    _commit(origin)
    _git(origin, "submodule", "add", "-q", str(lib), "sub")
    _commit(origin)
    src = tmp_path / "proj"
    _git(tmp_path, "clone", "-q", str(origin), str(src))
    assert not list((src / "sub").iterdir())
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    _git(src, "worktree", "add", "-q", "wt")
    _write(src, {f"wt/m{i}.py": CALLER for i in range(8)})
    monkeypatch.setattr(ror, "_MAX_REFUSALS_CHECKED", 5)
    assert ror.live_tree_check(repo, store) == {"current": True}
    # An ordinary read still stops at the limit, and must not reach it here.
    assert ror.refresh_before_read(repo, store) is None


# --- 1c. ignore rules the indexer does not read ------------------------------


@pytest.mark.parametrize("where", ["info_exclude", "global_excludes", "gitignore"])
def test_only_gitignore_hides_a_new_caller(tmp_path, where):
    src, repo, store = _project(
        tmp_path, {"util.py": UTIL, ".gitignore": "main.py\n" if where == "gitignore" else "out.txt\n"}
    )
    if where == "info_exclude":
        (src / ".git" / "info").mkdir(exist_ok=True)
        (src / ".git" / "info" / "exclude").write_text("main.py\n", encoding="utf-8")
    elif where == "global_excludes":
        mine = tmp_path / "personal"
        mine.write_text("main.py\n", encoding="utf-8")
        _git(src, "config", "core.excludesFile", str(mine))
    _write(src, {"main.py": CALLER})
    if where == "gitignore":
        assert ror.live_tree_check(repo, store) == {"current": True}
    else:
        _delete_names_the_use(repo, store, "main.py")


# --- 1d. what must not break -------------------------------------------------


def test_a_repository_with_no_commits_can_be_current(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL})
    _git(src, "init", "-q")
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    assert ror.live_tree_check(repo, store) == {"current": True}
    _write(src, {"main.py": CALLER})
    _git(src, "add", "main.py")
    _delete_names_the_use(repo, store, "main.py")


def _held(repo, store):
    from jcodemunch_mcp.storage import IndexStore

    return sorted(IndexStore(base_path=store).load_index(*repo.split("/", 1)).source_files)


@pytest.mark.parametrize("gone", [False, True], ids=["commit_known", "commit_gone"])
def test_a_file_outside_the_indexed_subfolder_is_not_missing(tmp_path, gone):
    src, repo, store = _project(
        tmp_path, {"app/util.py": UTIL, "tools/other.py": "x = 1\n"}, path="app"
    )
    before = _held(repo, store)
    assert not any("other.py" in f for f in before), before
    _write(src, {"tools/new.py": "y = 1\n"})
    if gone:
        _set_head(tmp_path, "d" * 40)
    assert ror.live_tree_check(repo, store) == {"current": True}
    assert _held(repo, store) == before


def test_a_refresh_that_stops_at_its_limit_does_not_record_the_commit(tmp_path, monkeypatch):
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "a.py": "x = 1\n"})
    monkeypatch.setattr(ror, "_MAX_REFUSALS_CHECKED", 5)
    _write(src, {f"b{i}.unknownext": "x\n" for i in range(8)})
    _write(src, {"a.py": "x = 2222\n", "main.py": CALLER})
    _commit(src)
    first = ror.refresh_before_read(repo, store)
    assert first and first.get("unchecked") == "not_indexed_paths", first
    ror.reset_cooldowns()
    monkeypatch.setattr(ror, "_MAX_REFUSALS_CHECKED", 200)
    # Had the first read recorded the commit, git would name nothing here.
    ror.refresh_before_read(repo, store)
    assert "main.py" in _files(repo, store)


@pytest.mark.parametrize("change", ["touched", "nothing"])
def test_record_head_false_keeps_the_stored_commit_when_no_content_changed(tmp_path, change):
    src, repo, store = _project(tmp_path, {"util.py": UTIL})
    before = _head(repo, store)
    _write(src, {"notes.txt": "x\n"})
    _commit(src)
    if change == "touched":
        os.utime(src / "util.py", (2_000_000_000, 2_000_000_000))
        changes = [("modified", str(src / "util.py"))]
    else:
        changes = [("deleted", str(src / "never.py"))]
    for keep in (False, True):
        res = index_folder(
            str(src), use_ai_summaries=False, storage_path=store, changed_paths=changes, record_head=keep
        )
        assert res["success"] is True, res
        assert (_head(repo, store) != before) is keep


def _head(repo, store):
    from jcodemunch_mcp.storage import IndexStore

    return IndexStore(base_path=store).load_index(*repo.split("/", 1)).git_head


# --- 1e. a listed file that cannot be asked about ----------------------------


@pytest.mark.parametrize("strict", [False, True], ids=["read_refresh", "live_check"])
def test_an_indexed_file_that_cannot_be_asked_about_is_changed(tmp_path, monkeypatch, strict):
    from jcodemunch_mcp.storage import IndexStore

    src, repo, store = _project(tmp_path, {"util.py": UTIL})
    _write(src, {"util.py": UTIL + "\n"})
    index = IndexStore(base_path=store).load_index(*repo.split("/", 1))
    real = Path.stat

    def stat(self, **kw):
        if self.name == "util.py":
            raise PermissionError(13, "denied", str(self))
        return real(self, **kw)

    real_os = ror.os.stat

    def os_stat(path, *a, **kw):
        if Path(path).name == "util.py":
            raise PermissionError(13, "denied", str(path))
        return real_os(path, *a, **kw)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(ror.os, "stat", os_stat)
    until = ror.time.monotonic() + 60
    asked = (
        ror._disk_changes(str(src), index, until) if strict
        else ror._changes(str(src), index.git_head, index, until)
    )
    changes, _complete = asked
    assert [(k, Path(p).name) for k, p in changes] == [("modified", "util.py")]


# --- 2. two definitions of one name on one line -------------------------------


@pytest.mark.parametrize(
    "rel,text",
    [("Foo.java", "class Foo { Foo() {} }\n"), ("foo.c", "typedef struct Foo { int a; } Foo;\n")],
    ids=["java_constructor", "c_typedef"],
)
def test_a_second_definition_on_the_line_is_not_a_use(tmp_path, rel, text):
    src, repo, store = _project(tmp_path, {rel: text}, git=False)
    r = check_references(repo, identifier="Foo", storage_path=store)
    assert r["is_referenced"] is False, r


@pytest.mark.parametrize("gap", [" ", "\n"], ids=["same_line", "next_line"])
def test_a_call_inside_the_other_definition_is_a_use(tmp_path, gap):
    text = "class App { static void go() {}" + gap + "static void go(int x) { go(); } }\n"
    src, repo, store = _project(tmp_path, {"App.java": text}, git=False)
    from jcodemunch_mcp.storage import IndexStore

    index = IndexStore(base_path=store).load_index(*repo.split("/", 1))
    first = min((s for s in index.symbols if s["name"] == "go"), key=lambda s: s["byte_offset"])
    r = check_delete_safe(repo, first["id"], storage_path=store)
    assert r["verdict"] == "internal_uses_blocking", r


def test_a_second_definition_on_the_line_does_not_block_the_first(tmp_path):
    text = "class App { static void go() {} static void go(int x) { } }\n"
    src, repo, store = _project(tmp_path, {"App.java": text}, git=False)
    from jcodemunch_mcp.storage import IndexStore

    index = IndexStore(base_path=store).load_index(*repo.split("/", 1))
    first = min((s for s in index.symbols if s["name"] == "go"), key=lambda s: s["byte_offset"])
    r = check_delete_safe(repo, first["id"], storage_path=store)
    assert not r["verdict"].endswith("uses_blocking"), r


# --- 4. the off switch ---------------------------------------------------------

ANSWERS = {
    "delete": lambda repo, store: check_delete_safe(repo, "helper", storage_path=store),
    "rename": lambda repo, store: check_rename_safe(repo, "helper", "fresh", storage_path=store),
    "edit": lambda repo, store: check_edit_safe(repo, "helper", storage_path=store),
    "plan": lambda repo, store: plan_refactoring(repo, "helper", "rename", new_name="fresh", storage_path=store),
    "dead": lambda repo, store: find_dead_code(repo, storage_path=store),
    "dead_v2": lambda repo, store: get_dead_code_v2(repo, storage_path=store),
}


def _strip(value):
    """An answer without its clock."""
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k != "_meta" and "timing" not in k}
    return [_strip(v) for v in value] if isinstance(value, list) else value


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
@pytest.mark.parametrize("tool", ANSWERS)
def test_with_refresh_off_the_check_still_runs_and_writes_nothing(tmp_path, monkeypatch, tool, git):
    from jcodemunch_mcp import config

    src, repo, store = _project(tmp_path, {"util.py": UTIL}, git=git)
    usual = _strip(ANSWERS[tool](repo, store))
    real = config.get
    monkeypatch.setattr(
        config, "get", lambda key, *a, **k: False if key == "refresh_on_read" else real(key, *a, **k)
    )
    monkeypatch.setattr(ror, "_reindex", lambda *a, **k: pytest.fail("re-indexed with refresh off"))
    ror.reset_cooldowns()
    assert _strip(ANSWERS[tool](repo, store)) == usual
    held = _held(repo, store)
    _write(src, {"main.py": CALLER})
    ror.reset_cooldowns()
    r = ANSWERS[tool](repo, store)
    assert "refresh_off" in str(r), r
    assert _held(repo, store) == held
    if tool == "delete":
        assert r["verdict"] == "corpus_inadequate", r
    elif tool == "rename":
        assert r["safe"] is None, r
    elif tool == "plan":
        assert r["collision_check"]["safe"] is None, r
    elif tool == "edit":
        assert r["confidence"] <= 0.6 and r["signal_warning"], r
    else:
        assert r["signal_warning"], r
        assert all(row["confidence"] <= 0.6 for row in r["dead_symbols"]), r


# --- 5. a source folder that is gone ----------------------------------------------


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_a_source_folder_that_is_gone_is_not_current(tmp_path, git):
    src, repo, store = _project(tmp_path, {"util.py": UTIL}, git=git)
    shutil.copytree(src, tmp_path / "moved")
    shutil.rmtree(src, onerror=lambda f, p, e: (Path(p).chmod(0o700), f(p)))
    live = ror.live_tree_check(repo, store)
    assert (live["current"], live["reason"]) == (False, "source_root_missing"), live
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "corpus_inadequate" and "source_root_missing" in str(r), r


# --- 1f. files git has nothing to say about, and files left out on purpose --


def _live(repo, store):
    return ror.live_tree_check(repo, store)


def _files(repo, store):
    from jcodemunch_mcp.storage import IndexStore

    return set(IndexStore(base_path=store).load_index(*repo.split("/", 1)).source_files)


def _amend_coverage(tmp_path, change) -> None:
    """Rewrite the stored coverage, as an index built by an older version holds it."""
    import json

    for db in (tmp_path / "store").rglob("*.db"):
        con = sqlite3.connect(db)
        row = con.execute("SELECT value FROM meta WHERE key = 'coverage'").fetchone()
        cov = json.loads(row[0])
        change(cov)
        con.execute("UPDATE meta SET value = ? WHERE key = 'coverage'", (json.dumps(cov),))
        con.commit()
        con.close()
    _cache_clear()


def _missing_then_restored(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "main.py": CALLER})
    _commit(src)
    (src / "main.py").unlink()
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    _git(src, "checkout", "--", "main.py")
    return src, repo, store


def test_a_tracked_file_that_was_off_the_disk_and_is_back_is_seen(tmp_path):
    src, repo, store = _missing_then_restored(tmp_path)
    _delete_names_the_use(repo, store, "main.py")


@pytest.mark.parametrize("mode, seen", [("local", True), ("git", False)])
def test_a_gitignore_above_the_indexed_subfolder(tmp_path, mode, seen):
    """The check agrees with the walk: only an index of the subfolder alone ignores that file."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"sub/util.py": UTIL, "sub/node_modules/x.py": CALLER, ".gitignore": "main.py\n"})
    _commit(src)
    store = str(tmp_path / "store")

    def index():
        return index_folder(str(src / "sub"), use_ai_summaries=False, storage_path=store, identity_mode=mode)

    repo = index()["repo"]
    _write(src, {"sub/main.py": CALLER})
    assert _live(repo, store)["current"] is True
    found = _files(repo, store)
    assert any(f.endswith("main.py") for f in found) is seen
    index()
    assert _files(repo, store) == found


@pytest.mark.parametrize("left", ["gone", "dangling"])
def test_a_new_caller_in_a_submodule_whose_repository_is_gone_is_seen(tmp_path, left):
    lib = tmp_path / "lib"
    lib.mkdir()
    _write(lib, {"a.py": "A = 1\n"})
    _commit(lib)
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL})
    _commit(src)
    _git(src, "submodule", "add", "-q", str(lib), "vend")
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    link = src / "vend" / ".git"
    link.rename(tmp_path / "link")
    if left == "dangling":
        link.write_text("gitdir: ../nowhere\n", encoding="utf-8")
    _write(src, {"vend/main.py": CALLER})
    _delete_names_the_use(repo, store, "vend/main.py")


@pytest.mark.parametrize("git", [True, False])
@pytest.mark.parametrize("option", [{"extra_ignore_patterns": ["main.py"]}, {"max_size": 60}])
def test_a_file_the_call_left_out_is_neither_added_nor_blocks(tmp_path, git, option):
    src, repo, store = _built_with(tmp_path, git, option)
    assert _live(repo, store) == {"current": True}
    assert _files(repo, store) == {"util.py"}
    # The refresh keeps the record: a new file does not bring the old one in.
    _write(src, {"new.py": "y = 2\n"})
    assert _live(repo, store)["current"] is True
    assert _live(repo, store) == {"current": True}
    assert _files(repo, store) == {"util.py", "new.py"}
    # The next call without the option takes the file, and the record follows.
    index_folder(str(src), use_ai_summaries=False, storage_path=store)
    assert "main.py" in _files(repo, store)


def _built_with(tmp_path, git, option):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "main.py": CALLER + "#" * 80 + "\n"})
    if git:
        _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store, **option)["repo"]
    assert _files(repo, store) == {"util.py"}
    return src, repo, store


def test_a_file_indexed_under_a_raised_limit_is_still_taken_when_it_changes(tmp_path, monkeypatch):
    from jcodemunch_mcp import config

    monkeypatch.setitem(config._GLOBAL_CONFIG, "max_file_size", 60)
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "big.py": "x = 1\n" + "#" * 80 + "\n"})
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store, max_size=5000)["repo"]
    _write(src, {"big.py": CALLER + "#" * 80 + "\n"})
    assert _live(repo, store)["current"] is True
    _delete_names_the_use(repo, store, "big.py")


@pytest.mark.parametrize("git", [True, False])
def test_an_index_that_recorded_no_options_asks_for_one_reindex(tmp_path, git):
    """It cannot say whether the caller left the file out: no guess, and one call clears it."""
    src, repo, store = _built_with(tmp_path, git, {"extra_ignore_patterns": ["main.py"]})
    _amend_coverage(tmp_path, lambda cov: cov.pop("walk_options"))
    live = _live(repo, store)
    assert live["files"] == [{"file": "main.py", "reason": "not_indexed"}], live
    assert live["call"] == "index_folder"
    assert _files(repo, store) == {"util.py"}
    index_folder(str(src), use_ai_summaries=False, storage_path=store, extra_ignore_patterns=["main.py"])
    assert _live(repo, store) == {"current": True}
    assert _files(repo, store) == {"util.py"}


def test_an_older_index_that_left_nothing_out_needs_no_reindex(tmp_path):
    src, repo, store = _missing_then_restored(tmp_path)
    _amend_coverage(tmp_path, lambda cov: cov.pop("walk_options"))
    _delete_names_the_use(repo, store, "main.py")


def test_an_index_of_listed_files_does_not_speak_for_the_rest(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "main.py": CALLER})
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store, paths=["util.py"])["repo"]
    live = _live(repo, store)
    assert live["files"] == [{"file": "main.py", "reason": "not_indexed"}], live
    assert _files(repo, store) == {"util.py"}
    index_folder(str(src), use_ai_summaries=False, storage_path=store)
    assert _live(repo, store) == {"current": True}


def test_each_subfolder_keeps_the_options_of_its_own_walk(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"a/util.py": UTIL, "a/skip.py": "x = 1\n", "b/util2.py": "y = 1\n", "b/skip.py": CALLER})
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(
        str(src / "a"), use_ai_summaries=False, storage_path=store, identity_mode="git",
        extra_ignore_patterns=["skip.py"],
    )["repo"]
    (src / "b/skip.py").unlink()
    index_folder(str(src / "b"), use_ai_summaries=False, storage_path=store, identity_mode="git")
    _git(src, "checkout", "--", "b/skip.py")
    assert _live(repo, store)["current"] is True
    assert _files(repo, store) == {"a/util.py", "b/util2.py", "b/skip.py"}


@pytest.mark.parametrize("git", [True, False])
@pytest.mark.parametrize("where", ["ignored", "tracked"])
def test_many_files_the_walk_refuses_do_not_block_for_good(tmp_path, monkeypatch, git, where):
    monkeypatch.setattr(ror, "_MAX_REFUSALS_CHECKED", 5)
    many = {f"out/{i}.js": "x\n" for i in range(9)}
    many.update({f"g{i}.gen.py": "x = 1\n" for i in range(9)})
    rules = "out/\n*.gen.py\n"
    if where == "ignored":
        many[".gitignore"] = rules
    else:
        many[".jcodemunch.jsonc"] = '{"extra_ignore_patterns": ["out/", "*.gen.py"]}'
    src, repo, store = _project(tmp_path, {"util.py": UTIL, **many}, git=git)
    assert _files(repo, store) == {"util.py"} or where == "tracked"
    assert not any("gen" in f or f.startswith("out/") for f in _files(repo, store))
    assert _live(repo, store) == {"current": True}


def test_the_walk_of_a_plain_folder_does_not_enter_an_ignored_directory(tmp_path, monkeypatch):
    src, repo, store = _project(
        tmp_path,
        {
            "util.py": UTIL, "out/deep/a.js": "x\n", ".gitignore": "out/\n",
            "pkg/one.py": "x = 1\n", "pkg/.gitignore": "made/\n", "pkg/made/deep/a.py": "x = 1\n",
        },
        git=False,
    )
    real, entered = ror.os.walk, []

    def walk(top, *a, **kw):
        for row in real(top, *a, **kw):
            entered.append(Path(row[0]).name)
            yield row

    monkeypatch.setattr(ror.os, "walk", walk)
    assert _live(repo, store) == {"current": True}
    assert "proj" in entered and "pkg" in entered, entered
    assert "out" not in entered and "made" not in entered, entered


def test_every_reason_reindexing_alone_cannot_clear_says_what_does():
    for reason in ("source_root_missing",):
        assert ror._not_current(reason, "x")["hint"]
    assert "gitignore" in ror._not_current("undetermined", unchecked="not_indexed_paths")["hint"]
    for why in ("too_large", "unreadable", "parse_failed"):
        assert ror._withheld([("a.py", why)], None, ".")["hint"]
    assert "hint" not in ror._withheld([("a.py", "not_indexed")], None, ".")


def _asked(monkeypatch) -> list:
    """Every path the per-file walk rule is asked about."""
    from jcodemunch_mcp.tools import index_file

    real, asked = index_file._walk_refusal, []

    def spy(path, root, walk_root, rel, **kw):
        asked.append(rel)
        return real(path, root, walk_root, rel, **kw)

    monkeypatch.setattr(index_file, "_walk_refusal", spy)
    return asked


@pytest.mark.parametrize("rule_in", [".gitignore", ".jcodemunch.jsonc"])
def test_an_ignored_file_is_left_out_without_a_file_read(tmp_path, monkeypatch, rule_in):
    rules = "*.gen.py\n" if rule_in == ".gitignore" else '{"extra_ignore_patterns": ["*.gen.py"]}'
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "a.gen.py": "x = 1\n", rule_in: rules}, git=False)
    asked = _asked(monkeypatch)
    assert _live(repo, store) == {"current": True}
    assert "a.gen.py" not in asked


def test_many_files_refused_by_content_do_not_block_for_good(tmp_path, monkeypatch):
    monkeypatch.setattr(ror, "_MAX_REFUSALS_CHECKED", 5)
    src, repo, store = _project(tmp_path, {"util.py": UTIL})
    for i in range(9):
        (src / f"b{i}.py").write_bytes(b"\0\1\2" * 50)
    _commit(src)
    index_folder(str(src), use_ai_summaries=False, storage_path=store)
    assert _files(repo, store) == {"util.py"}
    assert _live(repo, store) == {"current": True}


def test_a_negated_pattern_of_the_call_still_admits_a_changed_file(tmp_path, monkeypatch):
    from jcodemunch_mcp import config

    monkeypatch.setitem(config._GLOBAL_CONFIG, "extra_ignore_patterns", ["*.gen.py"])
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "keep.gen.py": "x = 1\n"})
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(
        str(src), use_ai_summaries=False, storage_path=store, extra_ignore_patterns=["!keep.gen.py"]
    )["repo"]
    assert "keep.gen.py" in _files(repo, store)
    _write(src, {"keep.gen.py": CALLER})
    assert _live(repo, store)["current"] is True
    _delete_names_the_use(repo, store, "keep.gen.py")


def test_a_whole_walk_replaces_what_the_subfolder_walks_recorded(tmp_path):
    from jcodemunch_mcp.storage import IndexStore

    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"a/util.py": UTIL, "a/skip.py": "x = 1\n", "b.py": "y = 1\n"})
    _commit(src)
    store = str(tmp_path / "store")

    def options(path, **kw):
        repo = index_folder(
            str(path), use_ai_summaries=False, storage_path=store, identity_mode="git", **kw
        )["repo"]
        return IndexStore(base_path=store).load_index(*repo.split("/", 1)).coverage["walk_options"]

    assert options(src / "a", extra_ignore_patterns=["skip.py"]) == {"a": {"extra_ignore_patterns": ["skip.py"]}}
    assert options(src) == {"": {}}


def test_a_followed_symlink_that_is_back_is_seen(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "real/main.txt": CALLER})
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store, follow_symlinks=True)["repo"]
    try:
        (src / "main.py").symlink_to(src / "real/main.txt")
    except OSError:
        pytest.skip("symlinks need a privilege here")
    assert _live(repo, store)["current"] is True
    assert "main.py" in _files(repo, store)


# --- 1g. only the disk, or the walk's own rule, drops a file -----------------


@pytest.mark.parametrize("read_first", [False, True])
@pytest.mark.parametrize(
    "undo", [("reset", "-q", "HEAD~1"), ("rm", "-q", "--cached", "main.py")], ids=["reset", "rm_cached"]
)
def test_a_file_git_calls_deleted_and_the_disk_still_holds_keeps_its_uses(tmp_path, undo, read_first):
    src, _repo, _store = _project(tmp_path, {"util.py": UTIL})
    _write(src, {"main.py": CALLER})
    _commit(src)
    store = str(tmp_path / "store2")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    _git(src, *undo)
    if read_first:
        ror.refresh_before_read(repo, store)
        assert "main.py" in _files(repo, store), "an ordinary read dropped a file that is on disk"
    for _ in range(3):  # the first and later answers differed
        _delete_names_the_use(repo, store, "main.py")


@pytest.mark.parametrize("git", [True, False])
def test_a_file_and_a_folder_that_trade_names(tmp_path, git):
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "a.py": "x = 1\n", "b/c.py": "y = 1\n"}, git=git)
    (src / "a.py").unlink()
    _write(src, {"a.py/d.py": CALLER})
    shutil.rmtree(src / "b")
    _write(src, {"b": "text\n"})
    _delete_names_the_use(repo, store, "a.py/d.py")
    assert _files(repo, store) == {"util.py", "a.py/d.py"}


def test_a_case_only_rename_keeps_one_spelling(tmp_path):
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "main.py": CALLER})
    _git(src, "mv", "main.py", "Main.py")
    for _ in range(3):
        _delete_names_the_use(repo, store, "Main.py")
    assert _files(repo, store) == {"util.py", "Main.py"}


@pytest.mark.parametrize("git", [True, False])
def test_a_file_a_gitignore_names_now_leaves_the_index(tmp_path, git):
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "main.py": CALLER}, git=git)
    _write(src, {".gitignore": "main.py\n"})
    assert _live(repo, store)["current"] is True
    assert _files(repo, store) == {"util.py"}


def test_a_nested_gitignore_speaks_for_its_own_folder(tmp_path):
    src, repo, store = _project(
        tmp_path, {"util.py": UTIL, "a/gone.py": "x = 1\n", "b/gone.py": "x = 1\n"}, git=False
    )
    _write(src, {"b/.gitignore": "gone.py\n"})
    assert _live(repo, store)["current"] is True
    assert _files(repo, store) == {"util.py", "a/gone.py"}


def test_a_deleted_indexed_subfolder_leaves_the_index(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"a/util.py": UTIL, "b/c.py": CALLER})
    _commit(src)
    store = str(tmp_path / "store")
    for folder in ("a", "b"):
        repo = index_folder(str(src / folder), use_ai_summaries=False, storage_path=store)["repo"]
    shutil.rmtree(src / "b")
    assert _live(repo, store) == {"current": True, "refreshed": 1}
    assert _files(repo, store) == {"a/util.py"}


def test_only_the_last_of_several_folders_records_the_commit(tmp_path, monkeypatch):
    """HEAD recorded by the first would hide the second's files if it failed."""
    from jcodemunch_mcp.tools import index_folder as module

    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"a/util.py": UTIL, "b/c.py": "x = 1\n"})
    _commit(src)
    store = str(tmp_path / "store")
    for folder in ("a", "b"):
        repo = index_folder(str(src / folder), use_ai_summaries=False, storage_path=store)["repo"]
    _write(src, {"a/new.py": "x = 1\n", "b/new.py": "x = 1\n"})
    real, asked = module.index_folder, []

    def spy(path, **kw):
        asked.append((Path(path).name, kw["record_head"]))
        return real(path, **kw)

    monkeypatch.setattr(module, "index_folder", spy)
    assert _live(repo, store) == {"current": True, "refreshed": 2}
    assert asked == [("a", False), ("b", True)]


def test_a_listed_file_a_gitignore_names_stays(tmp_path):
    """`index_dependency` indexes a package whose own `.gitignore` lists its code."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"dist/util.py": UTIL, ".gitignore": "dist/\n"})
    store = str(tmp_path / "store")
    repo = index_folder(
        str(src), use_ai_summaries=False, storage_path=store, paths=["dist/util.py"], paths_honor_gitignore=False
    )["repo"]
    assert _live(repo, store) == {"current": True}
    assert _files(repo, store) == {"dist/util.py"}


# --- 1h. an index cut off by its file cap ------------------------------------


@pytest.fixture(params=[("git", False), ("git", True), ("plain", False), ("plain", True)], ids=lambda p: f"{p[0]}-{'renamed' if p[1] else 'as_indexed'}")
def capped(request, tmp_path):
    kind, renamed = request.param
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "zmain.py": CALLER, "zz.py": "x = 1\n"})
    if kind == "git":
        _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store, max_folder_files=1)["repo"]
    assert _files(repo, store) == {"util.py"}
    if renamed:  # it keeps its old times, so no time tells it from a file the cap left out
        (src / "zmain.py").rename(src / "zother.py")
    return src, repo, store


def test_no_tool_certifies_over_a_capped_index(capped):
    src, repo, store = capped
    rename = check_rename_safe(repo, "helper", "brand_new", storage_path=store)
    assert rename["safe"] is None and rename["unresolvable"]["reason"] == "partial_index", rename
    plan = plan_refactoring(repo, "helper", "rename", new_name="brand_new", storage_path=store)
    assert plan["collision_check"]["safe"] is None and plan["edits"], plan
    assert plan["collision_check"]["unresolvable"]["reason"] == "partial_index", plan
    edit = check_edit_safe(repo, "helper", storage_path=store)
    assert edit["verdict"] == "safe_to_edit" and edit["confidence"] == 0.6, edit
    delete = check_delete_safe(repo, "helper", storage_path=store)
    assert delete["verdict"] == "corpus_inadequate", delete
    dead = find_dead_code(repo, storage_path=store)
    assert dead["dead_symbols"] == [], dead
    for text in (
        rename["unresolvable"]["note"], plan["warnings"][-1]["note"], edit["signal_warning"],
        edit["recommended_action"], str(delete), dead["signal_warning"],
    ):
        assert "Raise max_folder_files" in text, text
    assert _files(repo, store) == {"util.py"}, "the check must not grow a capped index"


def test_a_conflict_found_in_a_capped_index_still_answers_false(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL + "\n\ndef taken():\n    return 1\n", "zz.py": "x = 1\n"})
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store, max_folder_files=1)["repo"]
    assert check_rename_safe(repo, "helper", "taken", storage_path=store)["safe"] is False
    plan = plan_refactoring(repo, "helper", "rename", new_name="taken", storage_path=store)
    assert plan["collision_check"]["safe"] is False


def test_the_dead_code_rows_of_a_capped_index_only_gain_a_note(capped, monkeypatch):
    from jcodemunch_mcp.tools import get_dead_code_v2 as v2

    src, repo, store = capped
    got = get_dead_code_v2(repo, storage_path=store)
    assert "max_folder_files" in got.pop("partial_index")
    monkeypatch.setattr(v2, "partial_index", lambda index: None)
    plain = get_dead_code_v2(repo, storage_path=store)
    for r in (got, plain):
        r.pop("_meta", None)
    assert got == plain and "signal_warning" not in got


def test_a_command_line_cap_is_named_by_its_own_setting(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "zz.py": "x = 1\n"})
    store = str(tmp_path / "store")
    repo = index_folder(
        str(src), use_ai_summaries=False, storage_path=store, max_folder_files=1, cap_key="cli_max_folder_files"
    )["repo"]
    note = check_rename_safe(repo, "helper", "brand_new", storage_path=store)["unresolvable"]["note"]
    assert "cli_max_folder_files" in note, note


def test_a_raised_cap_certifies_again(capped):
    src, repo, store = capped
    index_folder(str(src), use_ai_summaries=False, storage_path=store, max_folder_files=50)
    assert check_rename_safe(repo, "helper", "brand_new", storage_path=store)["safe"] is True


# --- 1i. the refresh before an ordinary read ----------------------------------


def test_the_check_has_its_own_longer_budget_and_a_read_keeps_two_seconds(tmp_path, monkeypatch):
    monkeypatch.undo()
    assert (ror.REFRESH_BUDGET_SECONDS, ror.LIVE_TREE_BUDGET_SECONDS) == (2.0, 5.0)
    src, repo, store = _project(tmp_path, {"util.py": UTIL}, git=False)
    seen = []

    def spy(source_root, index, deadline, **k):
        seen.append(deadline - time.monotonic())
        return [], True

    monkeypatch.setattr(ror, "_disk_changes", spy)
    ror.live_tree_check(repo, store)
    assert 3.0 < seen[0] <= 5.0, seen


def test_a_project_kept_inside_the_index_store_is_still_walked(tmp_path):
    """The store's own files are left out of the walk; a project beside them is not."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "pkg/one.py": "x = 1\n"})
    store = str(tmp_path)
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    _write(src, {"pkg/new.py": CALLER})
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] == "external_uses_blocking"


def test_a_project_that_is_its_own_index_store_is_still_walked(tmp_path):
    _write(tmp_path, {"util.py": UTIL, "pkg/one.py": "x = 1\n"})
    repo = index_folder(str(tmp_path), use_ai_summaries=False, storage_path=str(tmp_path))["repo"]
    _write(tmp_path, {"pkg/new.py": CALLER})
    assert check_delete_safe(repo, "helper", storage_path=str(tmp_path))["verdict"] != "safe_to_delete"


@pytest.mark.parametrize("more", [False, True], ids=["alone", "beside_another"])
@pytest.mark.parametrize(
    "folder, new, config",
    [
        ("web", "web/build/new.py", '{"exclude_skip_directories": ["build"]}'),
        ("build/app", "build/app/sub/new.py", None),
    ],
    ids=["its_own_config", "below_a_skipped_name"],
)
def test_an_indexed_subfolder_is_walked_as_it_was_indexed(tmp_path, folder, new, config, more):
    """Its config is read from that folder, and the walk starts there, not at the root."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {f"{folder}/util.py": UTIL, "lib/z.py": "z = 1\n", "lib/build/no.py": "z = 1\n"})
    _write(src, {str(Path(new).with_name("one.py")): "x = 1\n"})
    if config:
        _write(src, {f"{folder}/.jcodemunch.jsonc": config})
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src / folder), use_ai_summaries=False, storage_path=store)["repo"]
    if more:
        assert index_folder(str(src / "lib"), use_ai_summaries=False, storage_path=store)["repo"] == repo
    before = _files(repo, store)
    _write(src, {new: CALLER, "lib/build/new.py": CALLER, "other/new.py": CALLER})
    assert _live(repo, store) == {"current": True, "refreshed": 1}
    assert _files(repo, store) == before | {new}
    _write(src, {new: CALLER + "again = helper()\n"})
    assert _live(repo, store) == {"current": True, "refreshed": 1}
    monkey = ror.REFRESH_MAX_FILES
    try:
        ror.REFRESH_MAX_FILES = 0
        _write(src, {new: CALLER})
        named = _live(repo, store)["args"]["path"]
    finally:
        ror.REFRESH_MAX_FILES = monkey
    assert Path(named) == src / folder, "the folder that holds the file, not the whole project"


@pytest.mark.parametrize("ask", ["live", "read", "read_committed"])
@pytest.mark.parametrize("folders", [["b"], ["a", "b"]], ids=["alone", "beside_another"])
def test_a_case_rename_of_an_indexed_subfolder_keeps_its_files(tmp_path, monkeypatch, folders, ask):
    """Its files were dropped as renamed and the new spelling was outside the index."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {f"{folders[0]}/util.py": UTIL, "b/c.py": CALLER})
    _commit(src)
    store = str(tmp_path / "store")
    for folder in folders:
        repo = index_folder(str(src / folder), use_ai_summaries=False, storage_path=store, identity_mode="git")["repo"]
    before = _files(repo, store)
    recase(monkeypatch, src / "b", src / "B")
    if ask == "read_committed":  # git names every file under the new spelling
        _git(src, "rm", "-rq", "--cached", ".")
        _commit(src)
        named = subprocess.run(["git", "ls-files"], cwd=src, capture_output=True, text=True).stdout
        assert "B/c.py" in named, named
    if ask.startswith("read"):
        ror.refresh_before_read(repo, store)
    else:
        assert _live(repo, store)["current"] is True
    # Linux's git tells the two names apart, so a read is told of the new one there too.
    if ask == "read_committed" or (ask == "read" and (src / "b").is_symlink()):
        assert _files(repo, store) >= before  # the new spelling is added too (L-483)
        return
    assert _files(repo, store) == before
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] != "safe_to_delete"
    _write(src, {".gitignore": "c.py\n"})
    assert _live(repo, store)["current"] is True
    assert _files(repo, store) == before - {"b/c.py"}, "its walk is found under the spelling it was recorded by"


def _index_all(src, store, *folders):
    for folder in folders:
        repo = index_folder(str(src / folder), use_ai_summaries=False, storage_path=store, identity_mode="git")["repo"]
    return repo


@pytest.fixture(params=["paths_as_here", "paths_as_on_macos"])
def paths(request, monkeypatch):
    if request.param == "paths_as_on_macos":
        macos_paths.use(monkeypatch)


@pytest.mark.usefixtures("paths")
@pytest.mark.parametrize("folders", [["src"], ["src", "lib"]], ids=["alone", "beside_another"])
@pytest.mark.parametrize("rule, uses, before, after", [
    ("src/one.py", "src/one.py", set(), {"src/one.py"}),
    ("src/in/", "src/in/one.py", set(), {"src/in/one.py"}),
    ("SRC/one.py", "src/one.py", {"src/one.py"}, set()),
], ids=["file_rule_ends", "folder_rule_ends", "rule_begins"])
def test_an_ignore_rule_is_matched_against_the_name_on_disk(tmp_path, monkeypatch, folders, rule, uses, before, after):
    """`src/one.py` stayed ignored after `src` became `SRC`, though the rule no
    longer names it: "safe to delete" over a use the indexer would have read."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {".gitignore": rule + "\n", "src/util.py": UTIL, uses: CALLER, "lib/z.py": "z = 1\n"})
    _commit(src)
    store = str(tmp_path / "store")
    repo = _index_all(src, store, *folders)
    rest = {"src/util.py"} | ({"lib/z.py"} if len(folders) > 1 else set())
    assert _files(repo, store) == rest | before
    recase(monkeypatch, src / "src", src / "SRC")
    live = _live(repo, store)
    if not live["current"]:
        # macOS resolves no letter case, so the re-index refuses the old
        # spelling: a refusal, which the call it names must clear.
        assert os.path.realpath(src / "src").endswith("src")
        assert Path(live["args"]["path"]) == src / "SRC"
        index_folder(live["args"]["path"], use_ai_summaries=False, storage_path=store, identity_mode="git")
        live = _live(repo, store)
    assert live["current"] is True
    verdict = check_delete_safe(repo, "helper", storage_path=store)["verdict"]
    assert {f.replace("SRC/", "src/") for f in _files(repo, store)} == rest | after
    assert (verdict == "safe_to_delete") is (not after), verdict


@pytest.mark.parametrize("git", [True, False], ids=["git", "plain"])
@pytest.mark.parametrize("first", ["read", "index_folder"])
def test_a_moved_over_file_is_seen_by_whatever_looks_first(tmp_path, first, git):
    """The gone file is the evidence, and the route that dropped it took it away."""
    a, b = (t.ljust(60) + "\n" for t in ("from util import helper; print(helper())", "y = 1; z = 2"))
    src = tmp_path / "proj"
    src.mkdir()
    for rel, text in {"util.py": UTIL, "a.py": a, "b.py": b}.items():
        (src / rel).write_text(text, encoding="utf-8", newline="\n")
        os.utime(src / rel, ns=(1_700_000_000_000_000_000,) * 2)
    if git:
        _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    os.replace(src / "a.py", src / "b.py")
    if first == "read":
        ror.refresh_before_read(repo, store)
    else:
        index_folder(str(src), use_ai_summaries=False, storage_path=store)
    if git or first == "index_folder":  # no ordinary read refreshes a folder without git
        assert _files(repo, store) == {"util.py", "b.py"}
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] == "external_uses_blocking"


def test_the_named_calls_bring_back_a_folder_the_first_one_drops(tmp_path):
    """The root's walk skips `build`, so its run dropped the only caller, and
    the delete the answer had refused read safe once its advice was followed."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "build/app/one.py": CALLER})
    _commit(src)
    store = str(tmp_path / "store")
    repo = _index_all(src, store, "", "build/app")
    _write(src, _many("lib"))
    live = _live(repo, store)
    calls = [live, *live["then"]]
    assert [c["args"]["path"] for c in calls] == [str(src), str(src / "build/app")]
    assert "`then`" in live["hint"]
    for call in calls:
        assert index_folder(call["args"]["path"], use_ai_summaries=False, storage_path=store)["success"]
    assert _live(repo, store) == {"current": True}
    assert "build/app/one.py" in _files(repo, store)
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] == "external_uses_blocking"


def test_a_named_call_brings_back_a_folder_inside_the_one_it_names(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"pkg/util.py": UTIL, "pkg/build/x/one.py": CALLER, "lib/z.py": "z = 1\n"})
    _commit(src)
    store = str(tmp_path / "store")
    repo = _index_all(src, store, "pkg", "pkg/build/x", "lib")
    _write(src, _many("pkg"))
    live = _live(repo, store)
    assert live["args"]["path"] == str(src / "pkg")
    assert [c["args"]["path"] for c in live["then"]] == [str(src / "pkg/build/x")]


@pytest.mark.parametrize("lang", ["java", "python"])
@pytest.mark.parametrize("plan", [False, True], ids=["check", "plan"])
def test_a_name_in_a_file_that_failed_to_parse_is_not_called_free(tmp_path, monkeypatch, lang, plan):
    """The index holds no symbols for it, so no symbol there could conflict."""
    from jcodemunch_mcp.tools import _indexing_pipeline

    files = {
        "java": {
            "a/Util.java": "package a;\npublic class Util { public static int helper() { return 1; } }\n",
            "b/C.java": "package b;\nimport a.Util;\npublic class C { int taken() { return Util.helper(); } } // BOOM\n",
        },
        "python": {"util.py": UTIL, "c.py": "import util\ndef taken():\n    return util.helper()  # BOOM\n"},
    }[lang]
    real = _indexing_pipeline.parse_file

    def parse(content, *args, **kwargs):
        if "BOOM" in content:
            raise RuntimeError("cannot parse")
        return real(content, *args, **kwargs)

    for where in (_indexing_pipeline, sys.modules[index_folder.__module__]):
        monkeypatch.setattr(where, "parse_file", parse)
    src, repo, store = _project(tmp_path, files)

    def ask(new_name):
        if plan:
            return plan_refactoring(repo, "helper", "rename", new_name=new_name, storage_path=store)["collision_check"]["safe"]
        return check_rename_safe(repo, "helper", new_name, storage_path=store)["safe"]

    assert ask("taken") is None
    assert ask("quite_new") is True


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("ask", ["live", "read", "index_folder"])
def test_an_index_whose_text_was_not_stored_is_not_current(tmp_path, monkeypatch, ask):
    """The rows were saved first, so after a text write that failed (on Windows,
    another reader had the copy open) nothing read the file again: `current`
    over the old text, and `index_folder`, which the answer named, saw no change."""
    from jcodemunch_mcp.storage.sqlite_store import SQLiteIndexStore

    src, repo, store = _project(tmp_path, {"g.js": "function onlyjs(){return 1}\n", "k.js": "var a=1;\n"})
    _write(src, {"k.js": "onlyjs();\n"})
    with monkeypatch.context() as m:
        def refuse(self, path, content):
            raise PermissionError(13, "in use", str(path))
        m.setattr(SQLiteIndexStore, "_write_cached_text", refuse)
        if ask == "read":
            ror.refresh_before_read(repo, store)
        elif ask == "index_folder":
            assert not index_folder(str(src), use_ai_summaries=False, storage_path=store)["success"]
        else:
            assert _live(repo, store)["reason"] == "failed"
    assert _live(repo, store) == {"current": True, "refreshed": 1}
    assert check_delete_safe(repo, "onlyjs", storage_path=store)["verdict"] == "internal_uses_blocking"


@pytest.mark.parametrize("then", ["live", "index_folder"])
@pytest.mark.parametrize("change", ["edit", "delete", "branch"])
@pytest.mark.usefixtures("the_disk_confirms")
def test_a_save_that_stops_half_way_and_is_reverted_is_read_again(tmp_path, monkeypatch, change, then):
    """Neither order of rows and text survives this alone. Rows first: the new
    hash over the old text. Text first: back on the old content, its hash
    matched the index again and the text stored was the other one."""
    from jcodemunch_mcp.storage.sqlite_store import SQLiteIndexStore

    src, repo, store = _project(
        tmp_path, {"g.js": "function onlyjs(){return 1}\n", "a.js": "onlyjs();\n", "z.js": "var z=1;\n"}
    )
    if change == "branch":
        _git(src, "checkout", "-q", "-b", "feat")
    if change == "delete":
        (src / "a.js").unlink()
    else:
        _write(src, {"a.js": "var a=1;\n"})
    _write(src, {"z.js": "var z=2;\n"})
    if change == "branch":
        _commit(src)
    real = SQLiteIndexStore._write_cached_text

    def stops(self, path, content):
        if path.name == "z.js":
            raise PermissionError(13, "in use", str(path))
        real(self, path, content)

    with monkeypatch.context() as m:
        m.setattr(SQLiteIndexStore, "_write_cached_text", stops)
        assert _live(repo, store)["reason"] == "failed"
    _git(src, "checkout", "-q", *(["-"] if change == "branch" else ["--", "."]))
    if then == "index_folder":
        assert index_folder(str(src), use_ai_summaries=False, storage_path=store)["success"]
    assert _live(repo, store)["current"] is True
    assert check_delete_safe(repo, "onlyjs", storage_path=store)["verdict"] == "internal_uses_blocking"


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_save_that_finished_is_not_read_again(tmp_path):
    """Asked of the database: the copy in memory never lost the hashes."""
    from jcodemunch_mcp.storage import IndexStore

    src, repo, store = _project(tmp_path, {"util.py": UTIL, "main.py": "x = 1\n"})

    def hashes(branch=""):
        _cache_clear()
        index = IndexStore(base_path=store).load_index(*repo.split("/", 1), branch=branch)
        return {rel: bool(index.file_hashes.get(rel) and index.file_mtimes.get(rel)) for rel in index.source_files}

    assert hashes() == {"util.py": True, "main.py": True}, "after a full save"
    _write(src, {"main.py": CALLER})
    assert _live(repo, store) == {"current": True, "refreshed": 1}
    assert hashes() == {"util.py": True, "main.py": True}, "after an incremental save"
    _cache_clear()
    assert _live(repo, store) == {"current": True}
    _commit(src)
    _git(src, "checkout", "-q", "-b", "feat")
    _write(src, {"main.py": CALLER + "again = helper()\n"})
    index_folder(str(src), use_ai_summaries=False, storage_path=store)
    assert hashes("feat") == {"util.py": True, "main.py": True}, "after a branch save"


@pytest.mark.parametrize("route", ["incremental", "full"])
@pytest.mark.usefixtures("the_disk_confirms")
def test_an_index_loaded_during_a_save_is_loaded_again_after_it(tmp_path, monkeypatch, route):
    """Another process that loads between the blank rows and the real ones held
    the blank ones for good: past 50 files its check answered `too_many_files`
    and the `index_folder` it named found nothing to do."""
    from jcodemunch_mcp.storage import sqlite_store as ss

    src, repo, store = _project(tmp_path, {"g.js": "function onlyjs(){return 1}\n", "a.js": "var a=1;\n"})
    owner, name = repo.split("/", 1)
    _write(src, {"a.js": "onlyjs();\n"})
    real, seen, theirs = ss.SQLiteIndexStore._write_content, [], {}

    def during(self, content_dir, raw_files):
        real(self, content_dir, raw_files)
        ours = dict(ss._index_cache)
        _cache_clear()
        blank = ss.SQLiteIndexStore(base_path=store).load_index(owner, name)
        seen.append(blank.file_hashes.get("a.js"))
        theirs.update(ss._index_cache)
        _cache_clear()
        ss._index_cache.update(ours)

    index = ss.SQLiteIndexStore(base_path=store).load_index(owner, name)
    with monkeypatch.context() as m:
        m.setattr(ss.SQLiteIndexStore, "_write_content", during)
        if route == "incremental":
            index_folder(str(src), use_ai_summaries=False, storage_path=store)
        else:
            ss.SQLiteIndexStore(base_path=store).save_index(
                owner=owner, name=name, source_files=list(index.source_files), symbols=[], raw_files={"a.js": "onlyjs();\n"},
                file_hashes={"a.js": "h"}, source_root=str(src),
            )
    assert seen == [""] or seen == [None], seen
    _cache_clear()
    ss._index_cache.update(theirs)
    assert ss.SQLiteIndexStore(base_path=store).load_index(owner, name).file_hashes.get("a.js")


@pytest.mark.parametrize("route", ["incremental", "full"])
@pytest.mark.usefixtures("the_disk_confirms")
def test_a_save_leaves_its_own_copy_good(tmp_path, route):
    """The blank rows' mark must not outlive the save: the process that saved
    would read the whole index again after the next touch of the file."""
    from jcodemunch_mcp.storage import sqlite_store as ss

    _src, repo, store = _project(tmp_path, {"a.js": "var a=1;\n"})
    owner, name = repo.split("/", 1)
    files, saver = {"a.js": "var a=2;\n"}, ss.SQLiteIndexStore(base_path=store)
    if route == "incremental":
        saved = saver.incremental_save(
            owner=owner, name=name, changed_files=["a.js"], new_files=[], deleted_files=[], new_symbols=[], raw_files=files,
            file_hashes={"a.js": "h"},
        )
    else:
        saved = saver.save_index(owner=owner, name=name, source_files=["a.js"], symbols=[], raw_files=files, file_hashes={"a.js": "h"})
    db = next(Path(store).glob("*.db"))
    os.utime(db, ns=(10**18, 10**18))
    assert saver.load_index(owner, name) is saved


@pytest.fixture
def no_text_kept(monkeypatch):
    """`cache_mode: metadata_only`: an incremental save stores no file text, so
    a search of it read nothing, or an old copy."""
    from jcodemunch_mcp import config

    real = config.get
    monkeypatch.setattr(config, "get", lambda key, *a, **k: "metadata_only" if key == "cache_mode" else real(key, *a, **k))


def test_a_delete_is_not_safe_when_no_text_is_kept_to_search(tmp_path, no_text_kept):
    src, repo, store = _project(tmp_path, {"g.js": "function onlyjs(){return 1}\n", "k.js": "var a=1;\n"})
    _write(src, {"k.js": "onlyjs();\n"})
    out = check_delete_safe(repo, "onlyjs", storage_path=store)
    assert out["verdict"] == "corpus_inadequate"
    assert out["corpus_adequacy"]["blockers"] == ["no_stored_text"]
    assert "cache_mode" in out["signal_warning"]


def test_an_edit_is_not_safe_when_no_text_is_kept_to_search(tmp_path, no_text_kept):
    """The use in `k.js` was unseen: `safe_to_edit` at 0.9 where the text gives `untested`."""
    src, repo, store = _project(tmp_path, {"g.js": "function onlyjs(){return 1}\n", "k.js": "var a=1;\n"})
    _write(src, {"k.js": "onlyjs();\n"})
    out = check_edit_safe(repo, "onlyjs", storage_path=store)
    assert out["confidence"] <= 0.6
    assert "cache_mode" in out["signal_warning"]
    assert "cache_mode" in out["recommended_action"] and "None" not in out["recommended_action"]


@pytest.mark.parametrize("new, safe, reason", [
    ("compute", None, "no_stored_text"), ("brand_new", None, "no_stored_text"), ("taken", False, None),
])
def test_a_rename_is_not_safe_when_no_text_is_kept_to_search(tmp_path, no_text_kept, new, safe, reason):
    """`compute = 7` is no symbol, so only the text shows it; a collision between symbols still answers."""
    src, repo, store = _project(tmp_path, {"util.py": "def helper():\n    return 1\n\n\ndef taken():\n    return 2\n"})
    _write(src, {"main.py": "from util import helper\ncompute = 7\nprint(helper())\n"})
    out = check_rename_safe(repo, "helper", new, storage_path=store)
    assert out["safe"] is safe
    assert (out.get("unresolvable") or {}).get("reason") == reason
    plan = plan_refactoring(repo, "helper", "rename", new_name=new, storage_path=store)["collision_check"]
    assert plan["safe"] is safe
    assert (plan.get("unresolvable") or {}).get("reason") == reason


def test_a_java_rename_still_answers_without_text(tmp_path, no_text_kept):
    """Java is answered from symbols alone, so nothing it claims rests on the text."""
    _src, repo, store = _project(tmp_path, {"A.java": "class A { void m(){} }\n"})
    assert check_rename_safe(repo, "m", "n", storage_path=store)["safe"] is True


def test_no_file_or_symbol_is_proven_dead_when_no_text_is_kept(tmp_path, no_text_kept):
    """A new main guard is only in the text: the script was dead at 1.0."""
    src, repo, store = _project(tmp_path, {"mytool.py": "def go():\n    return 1\n", "main.py": "print(1)\n"})
    _write(src, {"mytool.py": "def go():\n    return 1\n\n\nif __name__ == '__main__':\n    go()\n"})
    files = find_dead_code(repo, min_confidence=0.0, storage_path=store)
    assert max(row["confidence"] for row in files["dead_files"]) <= 0.6
    assert "cache_mode" in files["signal_warning"]
    symbols = get_dead_code_v2(repo, min_confidence=0.0, storage_path=store)
    assert all(row["confidence"] <= 0.6 for row in symbols["dead_symbols"])
    assert "cache_mode" in symbols["signal_warning"]


@pytest.mark.parametrize("before, after", [("d.js/in.js", "d.js"), ("d.js", "d.js/in.js")], ids=["folder_to_file", "file_to_folder"])
def test_a_folder_that_became_a_file_is_stored(tmp_path, before, after):
    """The stored copy of the old kind was in the way, so the text was never written."""
    src, repo, store = _project(tmp_path, {"g.js": "function onlyjs(){return 1}\n", before: "var a=1;\n"})
    gone = src / before.split("/")[0]
    shutil.rmtree(gone) if gone.is_dir() else gone.unlink()
    _write(src, {after: "onlyjs();\n"})
    assert _live(repo, store)["current"] is True
    assert check_delete_safe(repo, "onlyjs", storage_path=store)["verdict"] == "internal_uses_blocking"


def _many(folder, n=60):
    return {f"{folder}/n{i}.py": f"a{i} = 1\n" for i in range(n)}


def test_a_new_file_in_a_recased_folder_is_never_dropped_for_its_letters(tmp_path, monkeypatch):
    """`SRC/new.py` read as outside `src` on macOS and was dropped without a
    word: `current`, and "safe" over the call in it."""
    macos_paths.use(monkeypatch)
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"src/util.py": UTIL, "lib/z.py": "z = 1\n"})
    _commit(src)
    store = str(tmp_path / "store")
    repo = _index_all(src, store, "src", "lib")
    recase(monkeypatch, src / "src", src / "SRC")
    _write(src, {"SRC/new.py": CALLER})
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] != "safe_to_delete"
    assert not _live(repo, store)["current"] or "src/new.py" in _files(repo, store)


@pytest.mark.parametrize("typed", ["PROJ", "proj"])
def test_a_change_named_in_the_disks_letters_is_indexed(tmp_path, monkeypatch, typed):
    """A change can name a file as the disk spells it, whatever was typed for
    the folder; on macOS it was dropped without a word."""
    macos_paths.use(monkeypatch)
    src = tmp_path / "proj"
    _write(src, {"a.py": "a = 1\n"})
    second_name(monkeypatch, src, tmp_path / typed)
    store = str(tmp_path / "store")
    repo = index_folder(str(tmp_path / typed), use_ai_summaries=False, storage_path=store)["repo"]
    _write(src, {"new.py": "n = 1\n"})
    index_folder(
        str(tmp_path / typed), use_ai_summaries=False, storage_path=store,
        changed_paths=[("added", str(src / "new.py"))],
    )
    assert _files(repo, store) == {"a.py", "new.py"}


def test_a_path_is_outside_only_when_no_parent_is_the_folder(tmp_path, monkeypatch):
    from jcodemunch_mcp.path_prefix import below_on_disk
    from jcodemunch_mcp.security import is_symlink_escape
    from jcodemunch_mcp.tools.index_folder import _build_index_filters, _should_index_file

    macos_paths.use(monkeypatch)
    _write(tmp_path, {"src/in/one.py": "x = 1\n", "srcs/two.py": "y = 1\n", "three.py": "z = 1\n"})
    root = str(tmp_path / "src")
    for outside in ("srcs/two.py", "three.py", "gone/four.py"):
        assert below_on_disk(str(tmp_path / outside), root) is None
        assert _should_index_file(tmp_path / outside, _build_index_filters(Path(root)), [])[1] == "path_traversal"
    second_name(monkeypatch, tmp_path / "src", tmp_path / "SRC")
    assert below_on_disk(str(tmp_path / "SRC" / "in" / "one.py"), root) == "in/one.py"
    assert below_on_disk(str(tmp_path / "SRC" / "gone" / "deleted.py"), root) == "gone/deleted.py"
    ok, reason, rel, _ = _should_index_file(tmp_path / "SRC" / "in" / "one.py", _build_index_filters(Path(root)), [])
    assert (ok, reason, rel) == (True, "", "in/one.py")
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    assert is_symlink_escape(Path(root), tmp_path / "SRC" / "in" / "one.py") is False
    assert is_symlink_escape(Path(root), tmp_path / "srcs" / "two.py") is True


def test_a_disk_without_file_ids_lets_nothing_in(tmp_path, monkeypatch):
    """`samestat` compares device and file id only; where every id is 0, any
    parent on the same device would be the folder."""
    from types import SimpleNamespace

    from jcodemunch_mcp import path_prefix
    from jcodemunch_mcp.security import is_symlink_escape

    _write(tmp_path, {"src/one.py": "x = 1\n", "srcs/two.py": "y = 1\n"})
    root, inside, outside = (str(tmp_path / p) for p in ("src", "src/one.py", "srcs/two.py"))
    assert path_prefix.below_on_disk(inside, root) == "one.py"
    # A link in the project that leads out of it stays one that escapes.
    link = tmp_path / "src" / "link.py"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda self: True)
        patch.setattr(Path, "resolve", lambda self, strict=False: Path(outside) if self == link else self)
        patch.setattr(path_prefix.os, "stat", lambda p, **kw: SimpleNamespace(st_ino=0, st_dev=1))
        escapes = is_symlink_escape(Path(root), link)
    assert escapes is True
    with monkeypatch.context() as patch:
        patch.setattr(path_prefix.os.path, "samestat", lambda a, b: True)
        assert path_prefix.below_on_disk(outside, root) is None
    with monkeypatch.context() as patch:
        patch.setattr(path_prefix.os, "stat", lambda p: SimpleNamespace(st_ino=0, st_dev=1))
        answers = [path_prefix.below_on_disk(p, root) for p in (outside, inside)]
        patch.setattr(path_prefix.os, "stat", lambda p: SimpleNamespace(st_ino=1, st_dev=1))
        # macOS also takes an accented name in either Unicode form.
        accented = path_prefix.below_on_disk(os.path.join(root, "su\u0308d", "one.py"), os.path.join(root, "S\u00dcD"))
    assert answers == [None, None]
    assert accented == "one.py"


@pytest.mark.usefixtures("paths")
@pytest.mark.parametrize("case, named", [
    ("many_new", "src"), ("many_new_and_one_gone", "src"), ("one_gone_of_many", ""), ("only_one_gone", ""),
    ("many_new_recased", "SRC"),
])
def test_the_call_the_answer_names_clears_it(tmp_path, monkeypatch, case, named):
    """With several indexed folders it named the whole project, and for a
    deleted one it could name a folder that is not there."""
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"src/util.py": UTIL, "lib/z.py": "z = 1\n", "other/o.py": "o = 1\n"})
    if "gone_of" in case or "only" in case:
        _write(src, _many("lib"))
    _commit(src)
    store = str(tmp_path / "store")
    repo = _index_all(src, store, *(["lib"] if "only" in case else ["lib", "src"]))
    if "new" in case:
        _write(src, _many("src"))
    if "gone" in case:
        shutil.rmtree(src / "lib")
    if "recased" in case:
        recase(monkeypatch, src / "src", src / "SRC")
    live = _live(repo, store)
    assert live["reason"] == "too_many_files"
    assert live["args"]["path"] == str(src / named) and Path(live["args"]["path"]).is_dir()
    assert ("is gone" in live.get("hint", "")) is (named == "")
    index_folder(live["args"]["path"], use_ai_summaries=False, storage_path=store, identity_mode="git")
    assert _live(repo, store)["current"] is True, "the named call must clear it"
    assert not any(f.startswith("lib/") for f in _files(repo, store)) or "gone" not in case
    assert _live(repo, store) == {"current": True}


@pytest.mark.parametrize("folder", ["", "sub"])
def test_the_project_config_is_read_in_a_process_that_never_loaded_it(tmp_path, folder, monkeypatch):
    """`config.get(repo=...)` reads an overlay; only loading the project fills it."""
    from jcodemunch_mcp import config

    src = tmp_path / "proj"
    src.mkdir()
    top = src / folder
    _write(src, {"z.py": "z = 1\n"})
    _write(top, {
        "util.py": UTIL, "vendor/v.py": "x = 1\n",
        ".jcodemunch.jsonc": '{"exclude_skip_directories": ["vendor"]}',
    })
    _commit(src)
    store = str(tmp_path / "store")
    repo = index_folder(str(top), use_ai_summaries=False, storage_path=store)["repo"]
    monkeypatch.setattr(config, "_PROJECT_CONFIGS", {})
    monkeypatch.setattr(config, "_PROJECT_CONFIG_HASHES", {})
    _write(top, {"vendor/new.py": CALLER})
    assert _live(repo, store) == {"current": True, "refreshed": 1}
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] != "safe_to_delete"


def test_a_folder_that_cannot_be_listed_is_not_passed_over(tmp_path, monkeypatch):
    src, repo, store = _project(tmp_path, {"util.py": UTIL}, git=False)
    _write(src, {"new/main.py": CALLER})
    real = os.scandir

    def scandir(path="."):
        if Path(path).name == "new":
            raise PermissionError(13, "denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    live = _live(repo, store)
    assert (live["current"], live["reason"]) == (False, "withheld"), live
    assert live["files"] == [{"file": "new/", "reason": "unreadable"}], live
    index_folder(str(src), use_ai_summaries=False, storage_path=store)
    assert _live(repo, store) == {"current": True}, "index_folder recorded it, as the answer asked"
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] == "corpus_inadequate"


@pytest.mark.parametrize("again", ["new", "same_size_edit", "older_time"])
def test_indexing_clears_a_new_file_that_is_too_large(tmp_path, again):
    """A run that changes no source left the index's time where it was, so the
    file it had just recorded still read as newer, for good."""
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "main.py": "x = 1\n"}, git=False)
    big = src / "data.json"
    for n in range(2 if again == "same_size_edit" else 1):
        _index_was_built_earlier(tmp_path)
        big.write_text('{"a": "' + str(n) * 600_000 + '"}', encoding="utf-8")
        if again == "older_time":  # copied in with the time it had
            os.utime(big, (1_600_000_000, 1_600_000_000))
        assert _live(repo, store)["reason"] == "withheld"
        assert check_rename_safe(repo, "helper", "helper_two", storage_path=store)["safe"] is None
        assert index_folder(str(src), use_ai_summaries=False, storage_path=store)["message"] == "No changes detected"
        assert _live(repo, store) == {"current": True}
        assert check_rename_safe(repo, "helper", "helper_two", storage_path=store)["safe"] is True


def test_a_report_on_the_index_neither_reads_the_tree_nor_writes_the_index(tmp_path, monkeypatch):
    """The health score, the digest and the task-end hook certify no change."""
    from jcodemunch_mcp.cli.hooks import taskcomplete
    from jcodemunch_mcp.tools.digest import _compose_dead_code
    from jcodemunch_mcp.tools.get_repo_health import get_repo_health

    src, repo, store = _project(tmp_path, {"util.py": UTIL, "main.py": "x = 1\n"}, git=False)
    _write(src, {"new.py": CALLER})
    asked = []
    monkeypatch.setattr(ror, "_live_tree_check", lambda *a: asked.append(a) or {"current": True})
    assert "error" not in get_repo_health(repo, storage_path=store)
    assert _compose_dead_code(*repo.split("/", 1), 5, store)
    assert asked == [] and _files(repo, store) == {"util.py", "main.py"}
    source = Path(taskcomplete.__file__).read_text(encoding="utf-8")
    assert source.count("with without_live_tree_check():\n") == source.count("= find_dead_code(") == 1
    find_dead_code(repo, storage_path=store)
    assert len(asked) == 1, "the check itself still runs when the tool is asked"


def test_an_index_store_inside_the_project_is_not_walked(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "pkg/one.py": "x = 1\n"})
    store = src / "pkg/store"
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))["repo"]
    _write(store, {"mirror/new.py": CALLER})
    assert ror.live_tree_check(repo, str(store)) == {"current": True}


@pytest.mark.parametrize("walks_in", [False, True])
def test_a_junction_out_of_the_tree_neither_blocks_nor_adds(tmp_path, monkeypatch, walks_in):
    """Python before 3.12 walks into a Windows junction; the indexer refuses what is there.
    Elsewhere a symbolic link stands in, and a walk that follows it."""
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "pkg/one.py": "x = 1\n"}, git=False)
    _write(tmp_path / "elsewhere", {"deep/new.py": CALLER})
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(tmp_path / "elsewhere"), str(src / "link"))
    else:
        (src / "link").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    if walks_in and sys.platform == "win32":
        monkeypatch.setattr(os.path, "isjunction", lambda path: False, raising=False)
    elif walks_in:
        walk = os.walk
        monkeypatch.setattr(os, "walk", lambda top, **kw: walk(top, **{**kw, "followlinks": True}))
    if walks_in:
        assert any("deep" in dirs for _, dirs, _ in os.walk(src)), "the walk did not enter the junction"
    assert ror.live_tree_check(repo, store) == {"current": True}


@pytest.mark.parametrize("then", ["gone", "written again", "another took its place"])
def test_a_file_moved_over_one_of_the_same_size_and_time_is_read(tmp_path, then):
    """Files written in one clock tick, as a checkout writes them, share a time.

    Moving one over another leaves the size and time the index recorded for the
    replaced file, so nothing about that file says it changed. The file the
    content came from does: it is gone, or no longer what was indexed.
    """
    call = "from util import helper\nhelper()\n"
    plain = "".join("#" * (len(x) - 1) + "\n" for x in call.splitlines(True))
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, {"util.py": UTIL, "a.py": plain, "b.py": call, "c.py": plain})
    for name in ("a.py", "b.py", "c.py"):
        os.utime(src / name, ns=(1_700_000_000_123_456_700,) * 2)
    assert len({(src / name).stat().st_size for name in ("a.py", "b.py", "c.py")}) == 1
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    os.replace(src / "b.py", src / "a.py")
    if then == "written again":
        _write(src, {"b.py": "x = 1\n"})
    elif then == "another took its place":
        os.replace(src / "c.py", src / "b.py")
    out = check_delete_safe(repo, "helper", storage_path=store)
    assert out["verdict"] == "external_uses_blocking", out
    from jcodemunch_mcp.storage import IndexStore

    index = IndexStore(base_path=store).load_index(*repo.split("/", 1))
    assert index.file_hashes["a.py"] == ror._disk_hash(src / "a.py")


def test_a_read_after_a_case_only_rename_keeps_one_spelling(tmp_path):
    src, repo, store = _project(tmp_path, {"util.py": UTIL, "main.py": CALLER})
    _git(src, "mv", "main.py", "Main.py")
    ror.refresh_before_read(repo, store)
    assert _files(repo, store) == {"util.py", "Main.py"}


def test_a_read_takes_a_new_file_into_an_index_that_recorded_no_options(tmp_path):
    src, repo, store = _built_with(tmp_path, True, {"extra_ignore_patterns": ["main.py"]})
    _amend_coverage(tmp_path, lambda cov: cov.pop("walk_options"))
    _write(src, {"new.py": "y = 2\n"})
    ror.refresh_before_read(repo, store)
    assert _files(repo, store) == {"util.py", "new.py"}


def test_both_spellings_stay_where_both_are_files(tmp_path, monkeypatch):
    """On a disk that tells letter case apart, `a.py` and `A.py` are two files."""
    monkeypatch.setattr(ror.os, "listdir", lambda here: ["a.py", "A.py"])
    found: dict = {}
    ror._drop_recased(tmp_path, {"a.py"}, ["A.py"], found)
    assert found == {}
