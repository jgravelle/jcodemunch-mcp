"""`index_folder` on a clone of a repository `index_repo` indexed records the folder.

Both name the index `owner/repo` by default. The run on the clone updated the
GitHub index and left out where the clone is, so the check that compares the
index with the disk had nothing to compare: an uncommitted use of a function
was not seen and `check_delete_safe` answered `safe_to_delete` at 1.0. Cloning
and running `index_folder` is what the documentation tells a user to do.
"""

from __future__ import annotations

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


def _sees_the_disk(src, store):
    assert _held(store).source_root == str(src.resolve())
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
    _no_tool_certifies(store)
    # The whole walk still rebuilds it, once.
    _index(src, store)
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
    _no_tool_certifies(store)
    assert _index(src, store)["success"]
    assert index_file(one, use_ai_summaries=False, storage_path=store)["success"]
    _no_tool_certifies(store)


def test_a_rebuild_that_stops_leaves_nothing_certified(clone, monkeypatch):
    src, store = clone
    _write(src, {"pkg/a.py": CALLER})

    def stop(*_args, **_kwargs):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(IndexStore, "save_index", stop)
        assert _index(src, store)["success"] is False
    assert _held(store).source_root == str(src.resolve())
    _no_tool_certifies(store)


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
    for tool, safe in SAFE.items():
        assert not safe(_tool_answer(tool, "o/r", store)), tool


def test_a_folder_is_never_moved(clone):
    src, store = clone
    s = IndexStore(base_path=store)
    assert s.record_folder("o", "r", str(src), str(src)) is True
    assert s.record_folder("o", "r", "elsewhere", "elsewhere") is False
    assert _held(store).source_root == str(src)
    assert s.record_folder("no", "such", str(src), str(src)) is False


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


def test_a_clone_far_from_github_is_refused_and_the_hint_clears_it(clone, index_repo):
    src, store = clone
    assert _index(src, store)["success"]
    many = {f"pkg/n{i}.py": f"a{i} = 1\n" for i in range(ror.REFRESH_MAX_FILES + 10)}
    index_repo({**FILES, **many})
    _write(src, {name: text + "b = 2\n" for name, text in many.items()})
    _write(src, {"pkg/a.py": CALLER})
    live = ror.live_tree_check("o/r", store)
    assert live["current"] is False and live["reason"] == "too_many_files", live
    for tool, safe in SAFE.items():
        if tool != "check_edit_safe":
            assert not safe(_tool_answer(tool, "o/r", store)), tool
    # It keeps the verdict's name, under the ceiling of an answer nothing proved.
    assert check_edit_safe("o/r", "helper", storage_path=store)["confidence"] <= UNPROVEN_CEILING
    assert live["call"] == "index_folder"
    assert index_folder(use_ai_summaries=False, storage_path=store, **live["args"])["success"]
    _cache_clear()
    assert ror.live_tree_check("o/r", store)["current"] is True
    _no_tool_certifies(store)


# A use on disk only, in a file whose GitHub text has the same size.
OTHER = CALLER.replace("helper", "nohelp")


def _exact(src, text):
    """Without the platform's newlines, so the sizes are the same."""
    (src / "pkg/a.py").write_bytes(text.encode())


@pytest.mark.parametrize("then", ["ask", "index_folder", "index_folder_twice", "index_file"])
def test_a_same_size_difference_from_github_is_seen(clone, index_repo, then):
    """The new row kept the time of the clone's file, so with the size equal
    nothing was hashed, and `index_folder` answered "No changes detected"."""
    src, store = clone
    _exact(src, CALLER)
    assert _index(src, store)["success"]
    assert len(OTHER) == len(CALLER)
    index_repo({**FILES, "pkg/a.py": OTHER})
    if then == "index_file":
        assert index_file(str(src / "pkg/a.py"), use_ai_summaries=False, storage_path=store)["success"]
    elif then != "ask":
        for _ in range(1 + (then == "index_folder_twice")):
            assert _index(src, store)["success"]
    _cache_clear()
    _no_tool_certifies(store)


@pytest.mark.parametrize("then", ["ask", "index_folder"])
def test_an_index_an_earlier_version_left_that_way_is_read_again(clone, tmp_path, monkeypatch, then):
    src, store = clone
    _exact(src, CALLER)
    assert _index(src, store)["success"]
    kept = _held(store).file_mtimes["pkg/a.py"]
    _github(monkeypatch, store, {})({**FILES, "pkg/a.py": OTHER})
    for db in (tmp_path / "store").rglob("*.db"):
        with sqlite3.connect(db) as con:
            con.execute("DELETE FROM meta WHERE key = 'github_rows_have_own_times'")
            con.execute("UPDATE files SET mtime_ns = ? WHERE path = 'pkg/a.py'", (kept,))
        con.close()
    _cache_clear()
    if then == "index_folder":
        assert _index(src, store)["success"]
    _no_tool_certifies(store)


def test_the_times_are_cleared_once(clone, index_repo):
    """Or every check would hash every file `index_repo` wrote."""
    src, store = clone
    assert _index(src, store)["success"]
    index_repo({**FILES, "pkg/a.py": "a = 2\n"})
    s = IndexStore(base_path=store)
    assert s.borrowed_times("o", "r")
    _index(src, store)
    assert not s.borrowed_times("o", "r")
    assert set(_held(store).file_mtimes) == set(FILES)


@pytest.mark.parametrize("github_index_first", [True, False])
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
        assert ("No changes" in got.get("message", "")) is exit_.startswith("same_"), got
        assert len(says(got)) == recorded, got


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
