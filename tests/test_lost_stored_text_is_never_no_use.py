"""An indexed file whose stored text is gone is never read as "no use".

The index keeps a copy of each file's text, and the uses a safety tool finds
are read from it. A file with a row and no copy names nothing, so a delete of
the function it calls read `safe_to_delete` at 1.0. One way to lose a copy
needs only a folder renamed by letter case (`app` to `APP`) on a disk that
ignores case: one file has two rows and ONE copy, and dropping the old row
deleted it. So the save keeps a copy that is still used, and the check that
runs before the six tools reads any file again whose copy is gone, whatever
lost it.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from jcodemunch_mcp import refresh_on_read as ror
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage.sqlite_store import SQLiteIndexStore, _cache_clear
from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
from jcodemunch_mcp.tools.index_file import index_file
from jcodemunch_mcp.tools.index_folder import index_folder
from tests import macos_paths
from tests.letter_case import recase, second_name
from tests.test_live_tree_check_asks_about_every_file import _commit, _write
from tests.test_safety_checks_see_live_code import SIX, _tool_answer

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

UTIL = "def helper():\n    return 42\n"
CALLER = "from util import helper\n\ncompute = 7\n\n\ndef go():\n    return helper()\n"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ror.reset_cooldowns()
    monkeypatch.setattr(ror, "LIVE_TREE_BUDGET_SECONDS", 60.0)
    yield
    ror.reset_cooldowns()


def _project(base: Path, files: dict, *folders: str):
    src = base / "proj"
    _write(src, files)
    _commit(src)
    store = str(base / "store")
    for folder in folders or ("",):
        repo = index_folder(
            str(src / folder), use_ai_summaries=False, storage_path=store, identity_mode="git"
        )["repo"]
    return src, repo, store


def _copy(repo: str, store: str, rel: str) -> Path:
    owner, name = repo.split("/", 1)
    return IndexStore(base_path=store)._sqlite._content_dir(owner, name) / rel


def _one_copy_for_two_names(monkeypatch, repo: str, store: str, folder: str) -> None:
    """The stored text on a disk that ignores letter case, on every system."""
    content = _copy(repo, store, "")
    for real in (content, content / folder):
        second_name(monkeypatch, real, real.with_name(real.name.swapcase()))
    assert SQLiteIndexStore._shares_copies(content)


def _missing(repo: str, store: str) -> list:
    s, (owner, name) = IndexStore(base_path=store), repo.split("/", 1)
    return s.missing_cached_copies(owner, name, sorted(s.load_index(owner, name).source_files))


FILES = {"util.py": UTIL, "main.py": CALLER, "z.py": "z = 1\n"}


@pytest.mark.parametrize("tool", SIX)
def test_a_lost_copy_is_read_again_before_the_answer(tmp_path, tool):
    src, repo, store = _project(tmp_path, FILES)
    whole = _tool_answer(tool, repo, store)
    _copy(repo, store, "main.py").unlink()
    _cache_clear()
    assert _tool_answer(tool, repo, store) == whole
    assert _copy(repo, store, "main.py").read_text(encoding="utf-8") == CALLER


#: What each tool must not say over a file it could not read.
SAFE = {
    "check_delete_safe": lambda a: a == "safe_to_delete",
    "check_rename_safe": lambda a: a is True,
    "check_edit_safe": lambda a: a == "safe_to_edit",
    "find_dead_code": lambda a: a is True,
}


@pytest.mark.parametrize("why", ["refresh_off", "stays_lost", "no_source_root", "many"])
def test_a_copy_that_cannot_be_put_back_is_a_refusal(tmp_path, monkeypatch, why):
    from jcodemunch_mcp import config

    files = {**FILES, **{f"n{i}.py": f"a{i} = 1\n" for i in range(60 if why == "many" else 0)}}
    src, repo, store = _project(tmp_path, files)
    for rel in files if why == "many" else ["main.py"]:
        _copy(repo, store, rel).unlink()
    if why == "refresh_off":
        real = config.get
        monkeypatch.setattr(config, "get", lambda k, *a, **kw: False if k == "refresh_on_read" else real(k, *a, **kw))
    if why == "stays_lost":
        monkeypatch.setattr(ror, "_reindex", lambda *a, **kw: {"success": True})
    if why == "no_source_root":
        for db in (tmp_path / "store").rglob("*.db"):
            with sqlite3.connect(db) as con:
                con.execute("UPDATE meta SET value = '' WHERE key = 'source_root'")
            con.close()
    _cache_clear()
    live = ror.live_tree_check(repo, store)
    assert live["current"] is False, live
    if why in ("stays_lost", "no_source_root"):
        assert live["reason"] == "withheld"
        assert live["files"] == [{"file": "main.py", "reason": "text_missing"}] and live["files_total"] == 1
        assert "incremental: false" in live["hint"]
    for tool, safe in SAFE.items():
        assert not safe(_tool_answer(tool, repo, store)), tool
    if why == "many":
        # The call it names is an ordinary index_folder, and it must clear this.
        index_folder(live["args"]["path"], use_ai_summaries=False, storage_path=store, identity_mode="git")
        assert _missing(repo, store) == []
        assert ror.live_tree_check(repo, store) == {"current": True}


def test_a_copy_lost_while_a_file_is_dropped_is_a_refusal(tmp_path, monkeypatch):
    """The re-index of one change must not cost another file its text unseen."""
    src, repo, store = _project(tmp_path, FILES)
    (src / "z.py").unlink()
    real = ror._reindex

    def reindex(*a, **kw):
        out = real(*a, **kw)
        _copy(repo, store, "main.py").unlink()
        return out

    monkeypatch.setattr(ror, "_reindex", reindex)
    live = ror.live_tree_check(repo, store)
    assert live["files"] == [{"file": "main.py", "reason": "text_missing"}], live


def test_a_row_the_re_index_left_blank_is_a_refusal(tmp_path, monkeypatch):
    """The re-index of `z.py` voided the row of a file nobody asked about."""
    src, repo, store = _project(tmp_path, FILES)
    _write(src, {"z.py": "z = 2\n"})
    real = ror._reindex

    def reindex(*a, **kw):
        out = real(*a, **kw)
        for db in (tmp_path / "store").rglob("*.db"):
            with sqlite3.connect(db) as con:
                con.execute("UPDATE files SET hash = '', mtime_ns = NULL WHERE path = 'main.py'")
            con.close()
        _cache_clear()
        return out

    monkeypatch.setattr(ror, "_reindex", reindex)
    live = ror.live_tree_check(repo, store)
    assert live["files"] == [{"file": "main.py", "reason": "text_missing"}], live
    monkeypatch.undo()
    assert ror.live_tree_check(repo, store) == {"current": True, "refreshed": 1}


@pytest.mark.parametrize("rules", ["paths_as_here", "paths_as_on_macos"])
@pytest.mark.usefixtures("the_disk_confirms")
def test_dropping_an_old_spelling_keeps_the_copy_the_new_one_uses(tmp_path, monkeypatch, rules):
    if rules == "paths_as_on_macos":
        macos_paths.use(monkeypatch)
    src, repo, store = _project(tmp_path, {"pkg/util.py": UTIL, "build/app/two.py": CALLER}, "pkg", "build/app")
    _one_copy_for_two_names(monkeypatch, repo, store, "build/app")
    owner, name = repo.split("/", 1)
    recase(monkeypatch, src / "build" / "app", src / "build" / "APP")
    s = IndexStore(base_path=store)
    index = s.load_index(owner, name)
    # Two rows for one file, as a re-index under the new letters leaves them.
    rel, new = "build/app/two.py", "build/APP/two.py"
    common = dict(new_symbols=[], languages=None, git_head=index.git_head)
    text = (src / new).read_bytes().decode()  # as the indexer passes it, line endings and all
    s.incremental_save(
        owner, name, changed_files=[], new_files=[new], deleted_files=[], raw_files={new: text},
        file_hashes={new: index.file_hashes[rel]}, file_mtimes={new: index.file_mtimes[rel]},
        imports={new: index.imports[rel]}, file_languages={new: "python"}, **common,
    )
    s.incremental_save(owner, name, changed_files=[], new_files=[], deleted_files=[rel], raw_files={}, **common)
    assert _copy(repo, store, new).read_text(encoding="utf-8") == CALLER
    assert _tool_answer("check_delete_safe", repo, store) != "safe_to_delete"


USES, NO_USE = CALLER, "y = 2\n"


def _watcher(src, rel, store):
    from watchfiles import Change

    index_folder(str(src), use_ai_summaries=False, storage_path=store, changed_paths=[(Change.added, str(src / rel))])


ROUTES = {
    "index_file": lambda src, rel, store: index_file(str(src / rel), use_ai_summaries=False, storage_path=store),
    "watcher": _watcher,
    "paths_file": lambda src, rel, store: index_folder(
        str(src), use_ai_summaries=False, storage_path=store, identity_mode="git", paths=[str(src / rel)]),
    "paths_folder": lambda src, rel, store: index_folder(
        str(src), use_ai_summaries=False, storage_path=store, identity_mode="git", paths=[str((src / rel).parent)]),
    "subfolder": lambda src, rel, store: index_folder(
        str((src / rel).parent), use_ai_summaries=False, storage_path=store, identity_mode="git"),
    "whole": lambda src, rel, store: index_folder(
        str(src), use_ai_summaries=False, storage_path=store, identity_mode="git"),
}


@pytest.mark.parametrize("then", ["ask", "index_first"])
@pytest.mark.parametrize("rules", ["paths_as_here", "paths_as_on_macos"])
@pytest.mark.parametrize("route", ROUTES)
def test_a_copy_that_holds_the_other_spellings_text_is_read_again(tmp_path, monkeypatch, route, rules, then):
    """A branch has the folder as `APP` and the file without the use; one file
    of it is indexed, then the first branch is checked out again. The old row's
    hash matched the disk, over a copy that held the other branch's text."""
    if rules == "paths_as_on_macos":
        macos_paths.use(monkeypatch)
    src, repo, store = _project(tmp_path, {"pkg/util.py": UTIL, "lib/app/k.py": USES, "lib/z.py": "z = 1\n"})
    _one_copy_for_two_names(monkeypatch, repo, store, "lib/app")
    whole = {tool: _tool_answer(tool, repo, store) for tool in SIX}
    recase(monkeypatch, src / "lib" / "app", src / "lib" / "APP")
    _write(src, {"lib/APP/k.py": NO_USE})
    ROUTES[route](src, "lib/APP/k.py", store)
    held = IndexStore(base_path=store).load_index(*repo.split("/", 1))
    # The save itself voids the row whose text it replaced (or drops it).
    assert not held.file_hashes.get("lib/app/k.py")
    recase(monkeypatch, src / "lib" / "APP", src / "lib" / "app")
    _write(src, {"lib/app/k.py": USES})
    if then == "index_first":
        ROUTES["whole"](src, "", store)
    for again in (1, 2):
        for tool in SIX:
            answer = _tool_answer(tool, repo, store)
            assert answer == whole[tool], (tool, again, ror.live_tree_check(repo, store))
    assert _copy(repo, store, "lib/app/k.py").read_text(encoding="utf-8") == USES


@pytest.mark.parametrize("order", [("A.js", "a.js"), ("a.js", "A.js")], ids=["use_lost", "use_kept"])
@pytest.mark.parametrize("save", ["full", "incremental"])
@pytest.mark.usefixtures("the_disk_confirms")
def test_two_github_files_that_differ_by_letters_are_not_both_answered_for(tmp_path, order, save):
    """Such a repository, saved as `index_repo` saves it: one stored text for two files."""
    from jcodemunch_mcp.parser import parse_file

    use, plain = "onlyjs();\n", "var q = 1;\n"
    texts = {"g.js": "function onlyjs() { return 1 }\n", order[0]: use, order[1]: plain}
    symbols = [s for rel, text in texts.items() for s in parse_file(text, rel, "javascript")]
    s = IndexStore(base_path=str(tmp_path / "store"))

    def full(files):
        s.save_index(
            owner="o", name="r", source_files=sorted(files), raw_files=files, languages={"javascript": len(files)},
            symbols=[x for x in symbols if x.file in files], git_head="a" * 40, imports={f: [] for f in files},
            file_languages=dict.fromkeys(files, "javascript"),
        )

    if save == "full":
        full(texts)
    else:
        full({k: v for k, v in texts.items() if k != order[1]})
        import hashlib

        s.incremental_save(
            "o", "r", changed_files=[], new_files=[order[1]], deleted_files=[], raw_files={order[1]: plain},
            new_symbols=[x for x in symbols if x.file == order[1]], file_languages={order[1]: "javascript"},
            file_hashes={order[1]: hashlib.sha256(plain.encode()).hexdigest()},
        )
    _cache_clear()
    shared = SQLiteIndexStore._shares_copies(s._sqlite._content_dir("o", "r"))
    live = ror.live_tree_check("o/r", str(tmp_path / "store"))
    verdict = check_delete_safe("o/r", "onlyjs", storage_path=str(tmp_path / "store"))["verdict"]
    assert live["current"] is not shared
    assert verdict != "safe_to_delete"
    if shared:
        assert live["files"] == [{"file": order[0], "reason": "text_missing"}]


def _github(monkeypatch, store: str, upstream: dict):
    """The real `index_repo` over ``upstream``, a repository no network is asked for."""
    import asyncio
    import hashlib
    import importlib

    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")

    def sha(text):
        return hashlib.sha1(text.encode()).hexdigest()

    async def tree(owner, repo, token=None):
        entries = [{"path": f, "type": "blob", "size": len(c), "sha": sha(c)} for f, c in upstream.items()]
        return entries, sha(repr(sorted(upstream.items())))

    async def content(owner, repo, path, token=None):
        return upstream[path]

    async def ignore(*_args, **_kwargs):
        return None

    monkeypatch.setattr(module, "fetch_repo_tree", tree)
    monkeypatch.setattr(module, "fetch_file_content", content)
    monkeypatch.setattr(module, "fetch_gitignore", ignore)

    def run(files, **options):
        upstream.clear()
        upstream.update(files)
        got = asyncio.run(module.index_repo("o/r", use_ai_summaries=False, storage_path=store, **options))
        assert got["success"], got
        _cache_clear()

    return run


@pytest.mark.parametrize("use,other", [("s/A.js", "s/a.js"), ("s/a.js", "s/A.js")], ids=["upper", "lower"])
@pytest.mark.parametrize("twin", ["added_later", "there_from_the_start"])
def test_a_github_file_whose_twin_is_deleted_upstream_is_not_read_as_no_use(tmp_path, monkeypatch, use, other, twin):
    """The file left has no second spelling to show that its copy holds the
    text of the deleted one, and its unchanged blob is never fetched again."""
    store = str(tmp_path / "store")
    run = _github(monkeypatch, store, {})
    alone = {"g.js": "function onlyjs() { return 1 }\n", use: "onlyjs();\n"}
    both = {**alone, other: "var q = 1;\n"}

    def answer():
        return ror.live_tree_check("o/r", store), check_delete_safe("o/r", "onlyjs", storage_path=store)["verdict"]

    if twin == "added_later":
        run(alone)
        assert answer() == ({"current": True, "basis": "no_source_root"}, "internal_uses_blocking")
    run(both)
    shared = SQLiteIndexStore._shares_copies(_copy("o/r", store, ""))
    # A first index writes the two in no fixed order: the use may be what is there.
    lost = shared and _copy("o/r", store, use).read_text(encoding="utf-8") != both[use]
    assert lost or not shared or twin == "there_from_the_start"
    for files in (alone, {**alone, "z.js": "var z = 1;\n"}):
        run(files)
        live, verdict = answer()
        assert verdict != "safe_to_delete"
        assert live["current"] is not lost
        if lost:
            assert live["files"] == [{"file": use, "reason": "text_missing"}]
            assert "clone the repository and run index_folder on the clone" in live["hint"]
    # A full run writes every file's text again.
    run(files, incremental=False)
    assert answer() == ({"current": True, "basis": "no_source_root"}, "internal_uses_blocking")


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_github_file_renamed_by_letters_keeps_its_answer(tmp_path, monkeypatch):
    """Dropped and written in one save: its copy holds its own text, and stays."""
    store = str(tmp_path / "store")
    run = _github(monkeypatch, store, {})
    made = {"g.js": "function onlyjs() { return 1 }\n"}
    run({**made, "s/a.js": "var q = 1;\n"})
    run({**made, "s/A.js": "onlyjs();\n"})
    assert ror.live_tree_check("o/r", store) == {"current": True, "basis": "no_source_root"}
    assert check_delete_safe("o/r", "onlyjs", storage_path=store)["verdict"] == "internal_uses_blocking"
    # The twin whose text the copy holds outlives the other one with it.
    run({**made, "s/A.js": "onlyjs();\n", "s/a.js": "onlyjs(); // two\n"})
    run({**made, "s/a.js": "onlyjs(); // two\n"})
    assert ror.live_tree_check("o/r", store) == {"current": True, "basis": "no_source_root"}
    assert check_delete_safe("o/r", "onlyjs", storage_path=store)["verdict"] == "internal_uses_blocking"


def test_a_folder_name_without_letters_does_not_say_the_disk_ignores_case(tmp_path, monkeypatch):
    """`123-456` is one name on every disk, so the folder above it is asked."""
    (tmp_path / "store" / "123-456").mkdir(parents=True)
    (tmp_path / "store" / "abc-1").mkdir()
    ignores = (tmp_path / "STORE").exists()
    for name in ("123-456", "abc-1", "not/there/9", ""):
        assert SQLiteIndexStore._shares_copies(tmp_path / "store" / name) is ignores
    # A disk that tells letters apart: two names are one file only when equal.
    monkeypatch.setattr(os.path, "samefile", lambda one, two: str(one) == str(two))
    assert SQLiteIndexStore._shares_copies(tmp_path / "store" / "123-456") is False


def test_the_last_text_written_is_found_without_asking_every_pair(tmp_path, monkeypatch):
    """A large folder renamed by letters: each file is one group of two."""
    from jcodemunch_mcp.storage.sqlite_store import _file_hash

    class Once(dict):
        walks = 0

        def __iter__(self):
            Once.walks += 1
            return super().__iter__()

    s = IndexStore(base_path=str(tmp_path / "store"))._sqlite
    monkeypatch.setattr(SQLiteIndexStore, "_shares_copies", staticmethod(lambda _dir: True))
    old, new = _file_hash("old"), _file_hash("new")
    rows = {f"{top}/{i}.py": old if top == "app" else new for i in range(50) for top in ("app", "APP")}
    raw = Once({f"APP/{i}.py": "new" for i in range(50)})
    assert s._not_their_own(tmp_path, rows, raw) == [f"app/{i}.py" for i in range(50)]
    assert Once.walks == 1


def test_only_the_row_whose_text_is_there_keeps_its_hash(tmp_path, monkeypatch):
    from jcodemunch_mcp.storage.sqlite_store import _file_hash

    s = IndexStore(base_path=str(tmp_path / "store"))._sqlite
    content = tmp_path / "content"
    _write(content, {"a/x.py": "one", "b.py": "b"})
    one, two, b = _file_hash("one"), _file_hash("two"), _file_hash("b")
    monkeypatch.setattr(SQLiteIndexStore, "_shares_copies", staticmethod(lambda _dir: True))
    rows = {"a/x.py": one, "A/x.py": two, "b.py": b}
    # Nothing written: what the copy holds decides. Written: the last one does.
    assert s._not_their_own(content, rows, {}) == ["A/x.py"]
    assert s._not_their_own(content, rows, {"A/x.py": "two"}) == ["a/x.py"]
    assert s._not_their_own(content, rows, {"A/x.py": "two", "a/x.py": "one"}) == ["A/x.py"]
    assert s._not_their_own(content, {**rows, "A/x.py": one}, {}) == []
    # An index from before this rule: the row of the text that is there is dropped.
    assert s._not_their_own(content, {"A/x.py": two, "b.py": b}, {}, ["a/x.py"]) == ["A/x.py"]
    assert s._not_their_own(content, {"A/x.py": two, "b.py": b}, {}) == []
    monkeypatch.setattr(SQLiteIndexStore, "_shares_copies", staticmethod(lambda _dir: False))
    assert s._not_their_own(content, rows, {"A/x.py": "two"}) == []
    monkeypatch.undo()
    assert s._shares_copies(content) is (tmp_path / "CONTENT").exists()


def test_an_empty_file_is_not_missing_text(tmp_path):
    _src, repo, store = _project(tmp_path, {"util.py": UTIL, "b/x.py": ""})
    assert "b/x.py" in IndexStore(base_path=store).load_index(*repo.split("/", 1)).source_files
    assert ror.live_tree_check(repo, store) == {"current": True}
    assert _tool_answer("check_delete_safe", repo, store) == "safe_to_delete"


def test_a_whole_github_index_still_answers_safe(tmp_path, monkeypatch):
    """Made by `index_repo`: a folder's index with its folder blanked is a clone's, and refused."""
    repo, store = "o/r", str(tmp_path / "store")
    _github(monkeypatch, store, {})({"util.py": UTIL, "a/x.py": "x = 1\n", "b/x.py": "", "a/A.py": "q = 1\n"})
    assert ror.live_tree_check(repo, store) == {"current": True, "basis": "no_source_root"}
    assert _tool_answer("check_delete_safe", repo, store) == "safe_to_delete"


def test_a_deleted_files_copy_goes_unless_the_same_copy_is_still_used(tmp_path, monkeypatch):
    src, repo, store = _project(tmp_path, FILES)
    (src / "z.py").unlink()
    assert ror.live_tree_check(repo, store)["current"] is True
    assert not _copy(repo, store, "z.py").exists()
    s = IndexStore(base_path=store)._sqlite
    content = tmp_path / "content"
    _write(content, {"a/x.py": "1\n", "b/x.py": "1\n"})
    # Where a disk tells `a` and `A` apart, another file's copy keeps nothing.
    assert not s._still_used(content / "a/x.py", content, ["b/x.py", "gone/x.py"])
    assert s._still_used(content / "a/x.py", content, ["b/x.py", "a/x.py"])
    with sqlite3.connect(":memory:") as con:
        con.execute("CREATE TABLE files (path TEXT, hash TEXT)")
        rows = [("A/x.py", "1"), ("a/y.py", "1"), ("s\u00fcd.py", ""), ("Q.py", "")]
        con.executemany("INSERT INTO files VALUES (?, ?)", rows)
        # `Q.py` is neither read nor written now: the copy may be `q.py`'s text.
        found = s._other_spellings(con, ["a/x.py", "SU\u0308D.py", "q.py"], {"s\u00fcd.py": ""})
        assert s._other_spellings(con, []) == {}
    con.close()
    assert found == {"a/x.py": ["A/x.py"], "SU\u0308D.py": ["s\u00fcd.py"], "q.py": []}


@pytest.mark.parametrize("walk", [False, True], ids=["one_by_one", "from_one_walk"])
def test_a_copy_under_another_spelling_is_not_missing(tmp_path, monkeypatch, walk):
    if walk:
        monkeypatch.setattr(SQLiteIndexStore, "_ONE_BY_ONE", 0)
    src, repo, store = _project(tmp_path, {"pkg/util.py": UTIL})
    owner, name = repo.split("/", 1)
    s = IndexStore(base_path=store)
    assert s._sqlite._stored_names(s._sqlite._content_dir(owner, name)) >= {"pkg/util.py"}
    assert "util.py" not in s._sqlite._stored_names(s._sqlite._content_dir(owner, name))
    assert s.missing_cached_copies(owner, name, ["pkg/util.py", "pkg/gone.py", "no/a.py", "top.py"]) == [
        "pkg/gone.py", "no/a.py", "top.py",
    ]
    _copy(repo, store, "pkg/folder.py").mkdir()
    assert s.missing_cached_copies(owner, name, ["pkg/folder.py"]) == ["pkg/folder.py"]
    if os.path.exists(_copy(repo, store, "PKG/util.py")):
        assert s.missing_cached_copies(owner, name, ["PKG/util.py", "pkg/UTIL.py"]) == []
