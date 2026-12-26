"""`index_folder` on a clone of a repository `index_repo` indexed records the folder.

Both name the index `owner/repo` by default. The run on the clone updated the
GitHub index and left out where the clone is, so the check that compares the
index with the disk had nothing to compare: an uncommitted use of a function
was not seen and `check_delete_safe` answered `safe_to_delete` at 1.0. Cloning
and running `index_folder` is what the documentation tells a user to do.
"""

from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from jcodemunch_mcp import refresh_on_read as ror
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage.sqlite_store import _cache_clear
from jcodemunch_mcp.tools._corpus_adequacy import UNPROVEN_CEILING
from jcodemunch_mcp.tools.check_edit_safe import check_edit_safe
from jcodemunch_mcp.tools.index_file import index_file
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.invalidate_cache import invalidate_cache
from jcodemunch_mcp.tools.register_edit import register_edit
from tests.test_live_tree_check_asks_about_every_file import _commit, _git, _write
from tests.test_lost_stored_text_is_never_no_use import SAFE, _github
from tests.test_safety_checks_see_live_code import _tool_answer

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

UTIL = "def helper():\n    return 42\n"
CALLER = "from util import helper\n\ncompute = 7\n\n\ndef go():\n    return helper()\n"
FILES = {"pkg/util.py": UTIL, "pkg/a.py": "a = 1\n", "z.py": "z = 1\n"}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ror.reset_cooldowns()
    monkeypatch.setattr(ror, "LIVE_TREE_BUDGET_SECONDS", 60.0)
    yield
    ror.reset_cooldowns()


@pytest.fixture
def clone(tmp_path, monkeypatch):
    """A clone of `o/r`, whose GitHub index is in the store already."""
    store = str(tmp_path / "store")
    _github(monkeypatch, store, {})(FILES)
    src = tmp_path / "r"
    _write(src, FILES)
    _commit(src)
    _git(src, "remote", "add", "origin", "https://github.com/o/r.git")
    return src, store


def _index(path, store, **options):
    got = index_folder(str(path), use_ai_summaries=False, storage_path=store, **options)
    _cache_clear()
    return got


def _held(store):
    _cache_clear()
    return IndexStore(base_path=store).load_index("o", "r")


def _no_tool_certifies(store):
    for tool, safe in SAFE.items():
        assert not safe(_tool_answer(tool, "o/r", store)), tool
    assert _tool_answer("check_delete_safe", "o/r", store) == "external_uses_blocking"


def _replies(store):
    """What each of the six tools answers about `helper`, whole."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
    from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code
    from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    return {
        "check_delete_safe": check_delete_safe("o/r", "helper", storage_path=store),
        "check_rename_safe": check_rename_safe("o/r", "helper", "fresh_name", storage_path=store),
        "check_edit_safe": check_edit_safe("o/r", "helper", storage_path=store),
        "find_dead_code": find_dead_code("o/r", storage_path=store),
        "get_dead_code_v2": get_dead_code_v2("o/r", min_confidence=0.0, storage_path=store),
        "plan_refactoring": plan_refactoring("o/r", "helper", "rename", new_name="fresh_name", storage_path=store),
    }


def _refuses(src, store):
    """No tool certifies, each says why, and the call is the one that clears it."""
    _cache_clear()
    live = ror.live_tree_check("o/r", store)
    assert live["current"] is False and live["reason"] == "github_text", live
    assert live["call"] == "index_folder"
    assert live["args"] == {"path": str(src.resolve()), "incremental": True}
    assert "index_folder" in live["hint"] and live["stale_files"] == len(_held(store).file_blob_shas)
    got = _replies(store)
    for tool, reply in got.items():
        if tool != "check_edit_safe" or reply["verdict"] == "safe_to_edit":  # else it names a use it did find
            assert "github_text" in json.dumps(reply), (tool, reply)
    assert got["check_delete_safe"]["verdict"] != "safe_to_delete"
    assert got["check_delete_safe"]["corpus_adequacy"]["live_tree"]["reason"] == "github_text"
    assert got["check_rename_safe"]["safe"] is None
    assert got["check_edit_safe"]["confidence"] <= UNPROVEN_CEILING
    assert got["find_dead_code"]["dead_symbols"] == []
    assert all(row["confidence"] <= UNPROVEN_CEILING for row in got["get_dead_code_v2"]["dead_symbols"])
    return live


def _cleared(src, store):
    """One default run on the recorded folder, as the hint names it."""
    live = _refuses(src, store)
    got = index_folder(use_ai_summaries=False, storage_path=store, **live["args"])
    assert got["success"], got
    _cache_clear()
    assert ror.live_tree_check("o/r", store)["current"] is True
    assert not _held(store).file_blob_shas


def _sees_the_disk(src, store):
    assert _held(store).source_root == str(src.resolve())
    if _held(store).file_blob_shas:
        _cleared(src, store)
    _write(src, {"pkg/a.py": CALLER})
    _no_tool_certifies(store)


@pytest.mark.parametrize("before", ["github", "github_older_parser", "nothing", "invalidated"])
@pytest.mark.parametrize("options", [{}, {"incremental": False}], ids=["defaults", "full"])
def test_the_clone_takes_the_place_of_the_github_index(clone, before, options, tmp_path):
    src, store = clone
    if before == "github_older_parser":
        _older_parser(tmp_path)
    elif before != "github":
        assert invalidate_cache("o/r", storage_path=store)["success"]
    _cache_clear()
    got = _index(src, store, **options)
    assert got["success"] and got["repo"] == "o/r", got
    assert any("this clone" in w for w in got.get("warnings", [])) is before.startswith("github")
    if before == "github":
        assert got["rebuild_reason"] == "no_folder_recorded"
    assert _held(store).source_roots == [""]
    # Once: the next run finds an index with a folder.
    again = _index(src, store)
    assert "rebuild_reason" not in again and again["message"] == "No changes detected"
    _sees_the_disk(src, store)


@pytest.mark.parametrize("github", [True, False], ids=["github_index_first", "alone"])
def test_a_subfolder_of_the_clone_does_not_cost_the_index_its_other_files(clone, github):
    """`z.py` uses the function and is not in `pkg`: it left the index, and the
    delete was safe with nothing edited. Without an index before it, `pkg` is
    all the user asked for, and the answer is about `pkg`."""
    src, store = clone
    _write(src, {"z.py": CALLER.replace("util", "pkg.util")})
    if not github:
        invalidate_cache("o/r", storage_path=store)
    got = _index(src / "pkg", store)
    assert got["success"], got
    held = _held(store)
    assert held.source_root == str(src.resolve())
    if not github:
        assert held.source_roots == ["pkg"] and set(held.source_files) == {"pkg/util.py", "pkg/a.py"}
        return
    assert held.source_roots == ["", "pkg"] and set(held.source_files) == set(FILES)
    # `z.py` is GitHub's still. The whole walk rebuilds the index, once.
    assert set(held.file_blob_shas) == {"z.py"}
    _cleared(src, store)
    assert _held(store).source_roots == [""]
    _no_tool_certifies(store)


@pytest.mark.parametrize("route", ["watched", "listed", "listed_folder"])
def test_a_partial_run_records_the_folder_and_keeps_the_rest(clone, route):
    src, store = clone
    _write(src, {"z.py": "z = 2\n"})
    if route == "watched":
        from watchfiles import Change

        got = _index(src, store, changed_paths=[(Change.modified, str(src / "z.py"))])
    else:
        got = _index(src, store, paths=[str(src / ("z.py" if route == "listed" else "pkg"))])
    assert got["success"], got
    assert set(_held(store).source_files) == set(FILES)
    _sees_the_disk(src, store)
    _index(src, store)
    assert _held(store).source_roots == [""]
    _no_tool_certifies(store)


@pytest.mark.parametrize("tool", ["index_file", "register_edit"])
def test_one_file_of_the_clone_is_refused_and_nothing_certifies_over_it(clone, tool):
    src, store = clone
    _write(src, {"pkg/a.py": CALLER})
    one = str(src / "pkg/a.py")
    if tool == "index_file":
        got = index_file(one, use_ai_summaries=False, storage_path=store)
        assert got["success"] is False and "Run index_folder" in got["error"]
    else:
        register_edit("o/r", [one], reindex=True, storage_path=store)
    assert _held(store).source_root == str(src.resolve())
    _refuses(src, store)
    # The file is in the recorded folder now, and one file does not clear the rest.
    assert index_file(one, use_ai_summaries=False, storage_path=store)["success"]
    _cleared(src, store)
    assert index_file(one, use_ai_summaries=False, storage_path=store)["success"]
    _no_tool_certifies(store)


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_rebuild_that_stops_leaves_nothing_certified(clone, monkeypatch):
    src, store = clone
    _write(src, {"pkg/a.py": CALLER})

    def stop(*_args, **_kwargs):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(IndexStore, "save_index", stop)
        assert _index(src, store)["success"] is False
    assert _held(store).source_root == str(src.resolve())
    _cleared(src, store)
    _no_tool_certifies(store)


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_folder_that_can_not_be_recorded_stops_the_run(clone, monkeypatch):
    """Nothing else is written over an index that would stay without a folder."""
    src, store = clone
    before = _held(store).file_hashes

    def locked(*_args, **_kwargs):
        raise RuntimeError("locked")

    monkeypatch.setattr(IndexStore, "record_folder", locked)
    _write(src, {"z.py": "z = 2\n"})
    got = _index(src, store, paths=[str(src / "z.py")])
    assert got["success"] is False and "locked" in got["error"]
    assert _held(store).file_hashes == before


def test_a_file_limit_does_not_certify(clone, monkeypatch):
    from jcodemunch_mcp.tools import index_folder as module

    src, store = clone
    monkeypatch.setattr(module, "get_max_folder_files", lambda *_a, **_kw: 2)
    assert _index(src, store)["success"]
    assert _held(store).source_root == str(src.resolve())
    _write(src, {"pkg/a.py": CALLER})
    live = _refuses(src, store)
    assert "max_folder_files" in live["hint"]
    # The run the hint names clears it once the limit is raised.
    monkeypatch.setattr(module, "get_max_folder_files", lambda *_a, **_kw: 100)
    _cleared(src, store)
    _no_tool_certifies(store)


def test_a_folder_is_never_moved(clone):
    src, store = clone
    s = IndexStore(base_path=store)
    assert s.record_folder("o", "r", str(src), str(src)) is True
    assert s.record_folder("o", "r", "elsewhere", "elsewhere") is False
    assert _held(store).source_root == str(src)
    assert s.record_folder("no", "such", str(src), str(src)) is False


def _without_its_folder(tmp_path):
    """As 1.108.562 left it: `index_folder` on the clone recorded no folder."""
    for db in (tmp_path / "store").rglob("*.db"):
        with sqlite3.connect(db) as con:
            con.execute("UPDATE meta SET value = '' WHERE key IN ('source_root', 'git_root', 'source_roots')")
        con.close()
    _cache_clear()


@pytest.mark.parametrize("left", ["times", "coverage", "both"])
def test_a_clones_index_without_a_folder_is_refused(clone, tmp_path, left):
    """An earlier version ran `index_folder` on the clone and left the folder
    out, so the index passed for GitHub's own and nothing was compared. A clone
    that matched GitHub left a coverage record and no time."""
    src, store = clone
    assert _index(src, store)["success"]
    _without_its_folder(tmp_path)
    for db in (tmp_path / "store").rglob("*.db"):
        with sqlite3.connect(db) as con:
            if left == "coverage":
                con.execute("UPDATE files SET mtime_ns = NULL")
            if left == "times":
                con.execute("UPDATE meta SET value = '{}' WHERE key = 'coverage'")
        con.close()
    _write(src, {"pkg/a.py": CALLER})
    _cache_clear()
    live = ror.live_tree_check("o/r", store)
    assert live["current"] is False and live["reason"] == "github_text", live
    assert "Run index_folder on the clone" in live["hint"] and "call" not in live
    for tool, safe in SAFE.items():
        if tool != "check_edit_safe":
            assert not safe(_tool_answer(tool, "o/r", store)), tool
    assert check_edit_safe("o/r", "helper", storage_path=store)["confidence"] <= UNPROVEN_CEILING
    assert _index(src, store)["success"]
    assert _held(store).source_root == str(src.resolve())
    _no_tool_certifies(store)


@pytest.mark.parametrize("edited", [False, True], ids=["clean", "edited"])
def test_a_starter_pack_gets_a_hint_its_user_can_follow(clone, tmp_path, edited):
    """A pack is a clone's index, shipped with its folder blank and no stored
    text. The hint sends its user to a clone, and one default run there takes
    the pack over and sees a use that only the clone has."""
    src, store = clone
    assert _index(src, store)["success"]
    _without_its_folder(tmp_path)
    text = IndexStore(base_path=store)._sqlite._content_dir("o", "r")
    assert text.is_dir()
    shutil.rmtree(text)
    _cache_clear()
    assert _held(store).file_mtimes and _held(store).coverage
    live = ror.live_tree_check("o/r", store)
    assert live["current"] is False and live["reason"] == "withheld" and "call" not in live, live
    assert "a starter pack), clone the repository and run index_folder on the clone" in live["hint"]
    assert "index_repo" not in live["hint"]
    for tool, safe in SAFE.items():
        if tool != "check_edit_safe":
            assert not safe(_tool_answer(tool, "o/r", store)), tool
    assert check_edit_safe("o/r", "helper", storage_path=store)["confidence"] <= UNPROVEN_CEILING
    mine = tmp_path / "mine"
    _git(tmp_path, "clone", "-q", str(src), str(mine))
    _git(mine, "remote", "set-url", "origin", "https://github.com/o/r.git")
    if edited:
        _write(mine, {"pkg/a.py": CALLER})
    assert _index(mine, store)["success"]
    assert _held(store).source_root == str(mine.resolve())
    live = ror.live_tree_check("o/r", store)
    assert live["current"] is True, live
    if not edited:
        assert _tool_answer("check_delete_safe", "o/r", store) == "safe_to_delete"
        _write(mine, {"pkg/a.py": CALLER})
    _no_tool_certifies(store)


@pytest.mark.parametrize("unchecked", ["text_missing", "clone_not_recorded"])
def test_no_hint_sends_a_user_without_a_folder_to_index_repo(unchecked):
    hint = ror._HINTS[unchecked]
    assert "on the clone" in hint and "index_repo" not in hint


def test_githubs_own_index_answers_as_before(clone, tmp_path, monkeypatch):
    """However `index_repo` ran, it stores no time, and its coverage record says whose it is."""
    _src, store = clone
    more = {**FILES, "z.py": "z = 2\n", "new.py": "n = 1\n"}
    for files, options in ((FILES, {}), (more, {}), (FILES, {"incremental": False}), (more, {})):
        _github(monkeypatch, store, {})(files, **options)
        held = _held(store)
        assert not held.file_mtimes and held.coverage["github"] is True and not held.source_root
        assert ror.live_tree_check("o/r", store) == {"current": True, "basis": "no_source_root"}
        assert _tool_answer("check_delete_safe", "o/r", store) == "safe_to_delete"


def test_the_index_is_githubs_again_after_a_full_index_repo(clone, tmp_path, monkeypatch):
    """A full run writes every row from GitHub, so nothing of the clone is left."""
    src, store = clone
    assert _index(src, store)["success"]
    _without_its_folder(tmp_path)
    assert ror.live_tree_check("o/r", store)["current"] is False
    _github(monkeypatch, store, {})(FILES, incremental=False)
    assert ror.live_tree_check("o/r", store) == {"current": True, "basis": "no_source_root"}


def test_a_clone_with_other_line_endings_needs_one_run_after_each_index_repo(clone, monkeypatch):
    """Every file differs from GitHub's text then (a Windows checkout)."""
    src, store = clone
    for name, text in FILES.items():
        (src / name).write_bytes(text.replace("\n", "\r\n").encode())
    for _ in range(2):
        assert _index(src, store)["success"]
        assert ror.live_tree_check("o/r", store) == {"current": True}
        _github(monkeypatch, store, {})(FILES)
        assert set(_held(store).file_blob_shas) == set(FILES)
        _cleared(src, store)


def _older_parser(tmp_path):
    for db in (tmp_path / "store").rglob("*.db"):
        with sqlite3.connect(db) as con:
            con.execute("UPDATE meta SET value = '1' WHERE key = 'parser_generation'")
        con.close()
    _cache_clear()


@pytest.fixture(params=["plain", "full", "older_parser"])
def index_repo(request, clone, monkeypatch, tmp_path):
    """`index_repo` after `index_folder` on the clone, each way it can run."""
    src, store = clone

    def run(files=FILES):
        if request.param == "older_parser":
            _older_parser(tmp_path)
        _github(monkeypatch, store, {})(files, **({"incremental": False} if request.param == "full" else {}))

    return run


@pytest.mark.parametrize("use", ["added_before", "added_after"])
def test_index_repo_keeps_the_folder(clone, index_repo, use):
    src, store = clone
    assert _index(src, store)["success"]
    if use == "added_before":
        _write(src, {"pkg/a.py": CALLER})
    index_repo()
    held = _held(store)
    assert held.source_root == str(src.resolve()) and held.git_root == str(src.resolve())
    _sees_the_disk(src, store)
    assert _index(src, store)["success"]
    _no_tool_certifies(store)


def test_index_repo_over_a_subfolders_index_looks_at_the_whole_clone(clone, index_repo):
    """It brings the whole repository in, so `pkg` is no longer all there is to
    compare: a use added to `z.py` was not seen."""
    src, store = clone
    invalidate_cache("o/r", storage_path=store)
    assert _index(src / "pkg", store)["success"]
    _write(src, {"z.py": CALLER.replace("util", "pkg.util")})
    index_repo()
    assert set(_held(store).source_files) == set(FILES)
    _cleared(src, store)
    _no_tool_certifies(store)


def test_index_repo_drops_a_folder_that_is_gone(clone, index_repo):
    src, store = clone
    assert _index(src, store)["success"]
    src.rename(src.with_name("moved"))
    assert ror.live_tree_check("o/r", store)["reason"] == "source_root_missing"
    index_repo()
    assert not _held(store).source_root and not _held(store).git_root
    assert ror.live_tree_check("o/r", store) == {"current": True, "basis": "no_source_root"}
    assert _tool_answer("check_delete_safe", "o/r", store) == "safe_to_delete"


@pytest.mark.parametrize("many", [0, ror.REFRESH_MAX_FILES + 10], ids=["few", "many"])
def test_after_index_repo_the_tools_refuse_and_one_default_run_clears_it(clone, index_repo, many):
    src, store = clone
    assert _index(src, store)["success"]
    more = {f"pkg/n{i}.py": f"a{i} = 1\n" for i in range(many)}
    index_repo({**FILES, "z.py": "z = 2\n", **more})
    _write(src, {name: text + "b = 2\n" for name, text in more.items()})
    _write(src, {"pkg/a.py": CALLER})
    _cleared(src, store)
    _no_tool_certifies(store)
    # And it stays clear.
    assert _index(src, store)["message"] == "No changes detected"


@pytest.mark.parametrize("partly", ["subfolder", "listed", "watched", "index_file"])
def test_a_partial_run_leaves_the_refusal_for_the_other_files(clone, index_repo, partly):
    from watchfiles import Change

    src, store = clone
    assert _index(src, store)["success"]
    index_repo({name: text + "more = 1\n" for name, text in FILES.items()})
    _write(src, {"pkg/a.py": CALLER})
    one = str(src / "pkg/a.py")
    if partly == "subfolder":
        assert _index(src / "pkg", store)["success"]
    elif partly == "listed":
        assert _index(src, store, paths=[one])["success"]
    elif partly == "watched":
        assert _index(src, store, changed_paths=[(Change.modified, one)])["success"]
    else:
        assert index_file(one, use_ai_summaries=False, storage_path=store)["success"]
    assert set(_held(store).source_files) == set(FILES)
    assert "z.py" in _held(store).file_blob_shas
    _cleared(src, store)
    _no_tool_certifies(store)


def test_an_index_repo_run_that_changed_nothing_leaves_the_index_clear(clone, monkeypatch):
    src, store = clone
    for name, text in FILES.items():
        (src / name).write_bytes(text.encode())
    assert _index(src, store)["success"]
    _github(monkeypatch, store, {})(FILES)
    assert not _held(store).file_blob_shas
    assert ror.live_tree_check("o/r", store) == {"current": True}


def test_an_index_only_index_folder_made_never_sees_this(clone, monkeypatch):
    src, store = clone
    invalidate_cache("o/r", storage_path=store)
    assert _index(src, store)["success"]
    read, real = [], ror._disk_hash
    monkeypatch.setattr(ror, "_disk_hash", lambda path: read.append(path) or real(path))
    for _ in range(2):
        _cache_clear()
        assert ror.live_tree_check("o/r", store) == {"current": True}
    assert not read and not _held(store).file_blob_shas
    _sees_the_disk(src, store)


@pytest.mark.parametrize("when", ["compared", "before_save", "saved"])
@pytest.mark.parametrize("first", ["folder_index", "github_index"])
@pytest.mark.parametrize("edited", [True, False], ids=["with_an_edit", "nothing_new"])
@pytest.mark.usefixtures("the_disk_confirms")
def test_index_repo_saving_during_an_index_folder_run(clone, monkeypatch, when, first, edited):
    """`index_folder` found `a.py` unchanged, `index_repo` put GitHub's text of
    the same size there, and `index_folder` gave that row the folder's time."""
    src, store = clone
    _exact(src, CALLER)
    if first == "folder_index":
        assert _index(src, store)["success"]
    if edited:
        _write(src, {"z.py": "z = 3\n"})
    ran = []

    def github():
        if not ran:
            ran.append(True)
            _github(monkeypatch, store, {})({**FILES, "pkg/a.py": OTHER})

    def around(name, before):
        real = getattr(IndexStore, name)

        def call(self, *args, **kwargs):
            if before:
                github()
            got = real(self, *args, **kwargs)
            if not before:
                github()
            return got

        monkeypatch.setattr(IndexStore, name, call)

    if when == "compared":
        around("detect_changes_with_mtimes", False)
    else:
        around("save_index", when == "before_save")
        around("incremental_save", when == "before_save")
    _index(src, store)
    if not ran:
        github()  # that run saved nothing
    if _held(store).file_blob_shas:
        _cleared(src, store)
    _no_tool_certifies(store)
    _index(src, store)
    _no_tool_certifies(store)


@pytest.mark.parametrize("route", ["index_folder", "paths", "event", "index_file"])
@pytest.mark.usefixtures("the_disk_confirms")
def test_a_new_file_index_repo_adds_during_the_run_is_not_mixed(clone, monkeypatch, route):
    """Both add `n.py`: the save wrote the folder's function beside GitHub's."""
    src, store = clone
    assert _index(src, store)["success"]
    _write(src, {"n.py": "def mine():\n    return 1\n"})
    real, ran = IndexStore.incremental_save, []

    def save(self, **kwargs):
        if not ran:
            ran.append(True)
            _github(monkeypatch, store, {})({**FILES, "n.py": "def theirs():\n    return 1\n"})
        return real(self, **kwargs)

    monkeypatch.setattr(IndexStore, "incremental_save", save)
    new = str(src / "n.py")
    if route == "index_file":
        assert index_file(new, use_ai_summaries=False, storage_path=store)["success"]
    else:
        more = {"index_folder": {}, "paths": {"paths": [new]}, "event": {"changed_paths": [("added", new, "")]}}[route]
        assert _index(src, store, **more)["success"]
    assert ran and "n.py" in _held(store).file_blob_shas
    _cleared(src, store)
    assert [s["name"] for s in _held(store).symbols if s["file"] == "n.py"] == ["mine"]


USE = CALLER.replace("from util", "from pkg.util")


@pytest.mark.parametrize("unread", [{"z.py"}, {"z.py", "pkg/a.py"}], ids=["one", "every_changed"])
def test_a_file_index_repo_could_not_read_keeps_its_mark(clone, monkeypatch, unread):
    """Its row lost the symbols and imports and kept a hash that matched the disk."""
    import asyncio
    import importlib

    src, store = clone
    assert _index(src, store)["success"]
    # Both differ from the folder, so both rows are GitHub's now. A file the
    # folder holds as GitHub does stays the folder's and gets no mark.
    second = {**FILES, "z.py": USE, "pkg/a.py": "a = 2\n"}
    _github(monkeypatch, store, {})(second)
    assert {"z.py", "pkg/a.py"} <= set(_held(store).file_blob_shas)
    _write(src, {"z.py": USE})
    upstream = {}
    run = _github(monkeypatch, store, upstream)
    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    real = module.fetch_file_content

    async def fetch(owner, repo, path, token=None):
        if path in unread:
            raise RuntimeError("not read")
        return await real(owner, repo, path, token)

    monkeypatch.setattr(module, "fetch_file_content", fetch)
    third = {**second, "z.py": USE + "# 3\n", "pkg/a.py": "a = 3\n"}
    upstream.update(third)
    asyncio.run(module.index_repo("o/r", use_ai_summaries=False, storage_path=store))
    assert unread <= set(_held(store).file_blob_shas)
    # The next run over another tree asks for them again.
    asked = []

    async def ask(owner, repo, path, token=None):
        asked.append(path)
        return await fetch(owner, repo, path, token)

    monkeypatch.setattr(module, "fetch_file_content", ask)
    upstream["new.py"] = "n = 1\n"
    asyncio.run(module.index_repo("o/r", use_ai_summaries=False, storage_path=store))
    assert unread <= set(asked)
    _cleared(src, store)
    assert "helper" in str(_held(store).imports["z.py"])
    _no_tool_certifies(store)


@pytest.mark.parametrize("on_disk", ["edited", "deleted"])
def test_a_folders_own_file_index_repo_could_not_read_is_cleared(clone, monkeypatch, on_disk):
    """`index_repo` leaves the row as the folder's. 1.108.563 gave it a mark and
    no hash; the named run never dropped a deleted one of those, and kept the
    old function beside the new. Such rows are still in users' indexes."""
    import importlib

    src, store = clone
    upstream = {**FILES, "pkg/a.py": "def old():\n    return 1\n"}
    for name, text in upstream.items():
        (src / name).write_bytes(text.encode())  # as GitHub has it, on Windows too
    assert _index(src, store)["success"]
    _github(monkeypatch, store, {})({**upstream, "z.py": "z = 5\n"})
    if on_disk == "edited":
        _write(src, {"pkg/a.py": "def new():\n    return 1\n"})
    else:
        (src / "pkg/a.py").unlink()
    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    run = _github(monkeypatch, store, upstream)
    real = module.fetch_file_content

    async def fetch(owner, repo, path, token=None):
        if path == "pkg/a.py":
            raise RuntimeError("not read")
        return await real(owner, repo, path, token)

    monkeypatch.setattr(module, "fetch_file_content", fetch)
    run({**upstream, "z.py": "z = 6\n"})
    with IndexStore(base_path=store)._sqlite._connect(next((src.parent / "store").glob("o-r*.db"))) as con:
        row = con.execute("SELECT hash, blob_sha FROM files WHERE path = 'pkg/a.py'").fetchone()
        assert row[0] and not row[1]
        con.execute("UPDATE files SET hash = '', blob_sha = 'unknown' WHERE path = 'pkg/a.py'")
    con.close()
    _cache_clear()
    _cleared(src, store)
    held = [s["name"] for s in _held(store).symbols if s["file"] == "pkg/a.py"]
    assert held == (["new"] if on_disk == "edited" else [])


@pytest.mark.parametrize("options", [{}, {"incremental": False}], ids=["plain", "full"])
def test_a_folder_the_named_run_drops_is_named_too(clone, monkeypatch, options):
    """The root's walk skips `build`, so its run drops `build/app`, use and all."""
    src, store = clone
    _write(src, {"build/app/x.py": USE})
    for folder in (src, src / "build" / "app"):
        assert _index(folder, store)["success"]
    said = _reply(monkeypatch, store, {**FILES, "z.py": "z = 9\n"}, **options)
    assert f"and then index_folder on {src / 'build' / 'app'}," in " ".join(said["warnings"])
    live = _refuses(src, store)
    assert [step["args"]["path"] for step in live["then"]] == [str((src / "build" / "app").resolve())]
    for step in (live, *live["then"]):
        assert step["call"] == "index_folder"
        assert index_folder(use_ai_summaries=False, storage_path=store, **step["args"])["success"]
    _cache_clear()
    assert ror.live_tree_check("o/r", store)["current"] is True
    assert "build/app/x.py" in _held(store).source_files
    _no_tool_certifies(store)


@pytest.mark.usefixtures("the_disk_confirms")
def test_the_count_of_index_repo_saves_outlives_an_index_folder_run(clone, index_repo):
    """Two `index_folder` runs can overlap with one `index_repo`: the first to
    save must not take away what tells the second."""
    src, store = clone
    s = IndexStore(base_path=store)
    first = s.github_writes("o", "r")
    assert _index(src, store, incremental=False)["success"]
    assert first and s.github_writes("o", "r") == first
    index_repo({**FILES, "z.py": "z = 5\n"})
    assert s.github_writes("o", "r") not in (None, first)


def test_a_function_github_renamed_is_gone_after_the_run(clone, index_repo):
    """The new name was added beside the old one, and nothing removed it."""
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    src, store = clone
    _exact(src, "def old_name():\n    return 1\n")
    assert _index(src, store)["success"]
    now = "def new_name():\n    return 1\n"
    index_repo({**FILES, "pkg/a.py": now})
    _exact(src, now)
    _cleared(src, store)
    assert [s["name"] for s in _held(store).symbols if s["file"] == "pkg/a.py"] == ["new_name"]
    assert "old_name" not in json.dumps(find_dead_code("o/r", storage_path=store))


# A use on disk only, in a file whose GitHub text has the same size.
OTHER = CALLER.replace("helper", "nohelp").replace("util", "none")


def _exact(src, text):
    """Without the platform's newlines, so the sizes are the same."""
    (src / "pkg/a.py").write_bytes(text.encode())


@pytest.mark.parametrize("times", ["none", "the_folders"], ids=["this_version", "an_earlier_version"])
def test_a_same_size_difference_from_github_is_seen(clone, index_repo, tmp_path, times):
    """An earlier version kept the time of the clone's file beside GitHub's
    text, so nothing was hashed and `index_folder` said "No changes detected"."""
    src, store = clone
    _exact(src, CALLER)
    assert _index(src, store)["success"]
    kept = _held(store).file_mtimes
    assert len(OTHER) == len(CALLER)
    index_repo({**FILES, "pkg/a.py": OTHER})
    assert "pkg/a.py" not in _held(store).file_mtimes
    if times == "the_folders":
        for db in (tmp_path / "store").rglob("*.db"):
            with sqlite3.connect(db) as con:
                con.executemany("UPDATE files SET mtime_ns = ? WHERE path = ?", [(t, f) for f, t in kept.items()])
            con.close()
    _cleared(src, store)
    _no_tool_certifies(store)


@pytest.mark.parametrize("github_index_first", [True, False])
@pytest.mark.usefixtures("the_disk_confirms")
def test_a_folder_recorded_during_the_download_is_kept(clone, monkeypatch, github_index_first):
    import asyncio
    import importlib

    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    src, store = clone
    if not github_index_first:
        invalidate_cache("o/r", storage_path=store)
    _github(monkeypatch, store, {})  # GitHub's other answers
    ran = []

    async def content(owner, repo, path, token=None):
        if not ran:
            ran.append(True)
            assert _index(src, store)["success"]
        return FILES[path]

    async def tree(owner, repo, token=None):
        return [{"path": f, "type": "blob", "size": len(c), "sha": f} for f, c in FILES.items()], "tree2"

    monkeypatch.setattr(module, "fetch_file_content", content)
    monkeypatch.setattr(module, "fetch_repo_tree", tree)
    got = asyncio.run(module.index_repo("o/r", use_ai_summaries=False, storage_path=store, incremental=False))
    assert got["success"] and ran
    assert any("stays recorded" in w for w in got["warnings"])
    assert _held(store).git_root == str(src.resolve())
    _sees_the_disk(src, store)


def _reply(monkeypatch, store, files, **options):
    import asyncio
    import importlib

    _github(monkeypatch, store, files)
    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    return asyncio.run(module.index_repo("o/r", use_ai_summaries=False, storage_path=store, **options))


def _strip_blobs(tmp_path, *, blobs):
    """An index without the tree's SHA, and without the files' where asked."""
    for db in (tmp_path / "store").rglob("*.db"):
        with sqlite3.connect(db) as con:
            con.execute("UPDATE meta SET value = '' WHERE key = 'git_head'")
            if blobs:
                con.execute("UPDATE files SET blob_sha = ''")
        con.close()
    _cache_clear()


@pytest.mark.parametrize("exit_", ["full", "changed", "same_tree", "same_blobs", "same_text"])
def test_every_reply_says_a_folder_is_recorded_and_only_then(clone, tmp_path, monkeypatch, exit_):
    src, store = clone
    says = lambda got: [w for w in got.get("warnings", []) if "stays recorded" in w]  # noqa: E731
    call = f"run index_folder(path='{src.resolve()}')"
    files = dict(FILES)
    for recorded in (False, True):
        if recorded:
            assert _index(src, store)["success"]
        _reply(monkeypatch, store, files, incremental=False)
        _cache_clear()
        if exit_ == "changed":
            files["z.py"] += "y = 2\n"
        elif exit_.startswith("same_") and exit_ != "same_tree":
            _strip_blobs(tmp_path, blobs=exit_ == "same_text")
        got = _reply(monkeypatch, store, files, **({"incremental": False} if exit_ == "full" else {}))
        assert got["success"], got
        # With no folder and no blob SHA there is nothing to keep: a full run.
        same = exit_.startswith("same_") and (recorded or exit_ != "same_text")
        assert ("No changes" in got.get("message", "")) is same, got
        assert len(says(got)) == recorded, got
        # The full run above wrote GitHub's files, so the call is named.
        assert all((call in w) is bool(_held(store).file_blob_shas) for w in says(got)), got


@pytest.mark.parametrize("options", [{}, {"incremental": False}], ids=["plain", "full"])
def test_the_reply_says_a_folder_that_is_gone_was_dropped(clone, monkeypatch, options):
    src, store = clone
    assert _index(src, store)["success"]
    src.rename(src.with_name("moved"))
    got = _reply(monkeypatch, store, dict(FILES), **options)
    assert [w for w in got["warnings"] if "is gone" in w and "no longer recorded" in w], got
    assert "is gone" not in str(_reply(monkeypatch, store, dict(FILES), **options))


def test_a_clone_that_may_not_be_indexed_is_not_recorded(clone, monkeypatch, tmp_path):
    from jcodemunch_mcp.tools import index_folder as module

    src, store = clone
    real = module._config.get
    monkeypatch.setattr(
        module._config,
        "get",
        lambda key, *a, **kw: [str(tmp_path / "elsewhere")] if key == "trusted_folders" else real(key, *a, **kw),
    )
    assert "not under trusted_folders" in _index(src, store)["error"]
    got = index_file(str(src / "pkg/a.py"), use_ai_summaries=False, storage_path=store)
    assert got["success"] is False and "not under trusted_folders" in got["error"], got
    assert not _held(store).source_root


@pytest.mark.parametrize("edited", [True, False])
def test_a_watcher_event_says_the_index_is_the_clones_now(clone, edited):
    from watchfiles import Change

    src, store = clone
    (src / "z.py").write_bytes(b"z = 2\n" if edited else FILES["z.py"].encode())
    got = _index(src, store, changed_paths=[(Change.modified, str(src / "z.py"))])
    assert got["success"] and any("this clone" in w for w in got.get("warnings", [])), got
