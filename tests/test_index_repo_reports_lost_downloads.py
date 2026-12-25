"""A file `index_repo` could not download is counted, named and never "unused".

Every failed download came back as an empty text and was dropped. GitHub
answers 60 requests an hour without a token and `index_repo` sends one per
file, so a first index of a larger repository could stop part-way: it said
``success: true`` with no warning, recorded the revision as indexed, and a
delete of a function a lost file used read `safe_to_delete` at 1.0. The next
run said "No changes detected".

GitHub is imitated at the HTTP layer, so the real requests, retries and
status handling run.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import sqlite3
import subprocess
import threading
from urllib.parse import unquote

import httpx
import pytest

from jcodemunch_mcp import refresh_on_read as ror
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage.sqlite_store import _cache_clear
from jcodemunch_mcp.tools._corpus_adequacy import UNPROVEN_CEILING
from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
from jcodemunch_mcp.tools.check_edit_safe import check_edit_safe
from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring
from jcodemunch_mcp.tools.search_text import search_text
from tests.test_safety_checks_see_live_code import SIX, _tool_answer

UTIL = "def helper():\n    return 42\n"
USE = "from util import helper\n\n\ndef go():\n    return helper()\n"
WHOLE = {"current": True, "basis": "no_source_root"}


def _certifies(tool: str, store: str) -> bool:
    """Does ``tool`` vouch for `helper` as unused, or for the edit or rename?"""
    if tool == "check_edit_safe":
        got = check_edit_safe("o/r", "helper", storage_path=store)
        return got["verdict"] == "safe_to_edit" and got["confidence"] > UNPROVEN_CEILING
    if tool == "get_dead_code_v2":
        got = get_dead_code_v2("o/r", min_confidence=0.0, storage_path=store)
        return not any(key in got for key in ("live_tree", "partial_index"))
    if tool == "plan_refactoring":
        got = plan_refactoring("o/r", "helper", "rename", new_name="compute", storage_path=store)
        return got["collision_check"]["safe"] is True
    return _tool_answer(tool, "o/r", store) in ("safe_to_delete", True)


class GitHub:
    """``files`` is the repository; ``fail`` maps a path to a status code,
    ``"drop"`` or a list of either, used up one request at a time."""

    def __init__(self, store: str):
        self.store, self.files, self.fail = store, {}, {}
        self.asked: list = []
        self.answers_left = 10**9
        self.limit = 429
        self.limit_headers: dict = {}
        self.cut_short = False

    def _sha(self, text: str) -> str:
        return hashlib.sha1(text.encode()).hexdigest()

    def answer(self, request: httpx.Request) -> httpx.Response:
        raw = request.url.raw_path.decode().split("?")[0]
        if "/git/trees/" in raw:
            tree = [{"path": p, "type": "blob", "size": len(c), "sha": self._sha(c)} for p, c in self.files.items()]
            sha = self._sha(repr(sorted(self.files.items())))
            return httpx.Response(200, json={"sha": sha, "tree": tree, "truncated": self.cut_short})
        path = unquote(raw.split("/contents/", 1)[1])
        if path == ".gitignore":
            return httpx.Response(404)
        self.asked.append(path)
        why = self.fail.get(path)
        if isinstance(why, list):
            why = why.pop(0) if why else None
        if why is None and self.answers_left <= 0:
            return httpx.Response(self.limit, headers=self.limit_headers, text="no")
        if why == "drop":
            raise httpx.ConnectError("dropped", request=request)
        if why:
            return httpx.Response(why, text="no")
        self.answers_left -= 1
        return httpx.Response(200, text=self.files[path])

    def index(self, files=None, **options) -> dict:
        if files is not None:
            self.files = dict(files)
        self.asked = []
        module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
        out = asyncio.run(module.index_repo("o/r", use_ai_summaries=False, storage_path=self.store, **options))
        _cache_clear()
        return out

    def held(self):
        return IndexStore(base_path=self.store).load_index("o", "r")

    def live(self) -> dict:
        return ror.live_tree_check("o/r", self.store)

    def ask(self, tool="check_delete_safe"):
        return _tool_answer(tool, "o/r", self.store)


@pytest.fixture
def github(tmp_path, monkeypatch):
    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(module, "_RETRY_DELAY_SECONDS", 0, raising=False)
    got = GitHub(str(tmp_path / "store"))
    real = httpx.AsyncClient
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda rq: got.answer(rq)), **kw),
    )
    return got


FILES = {"util.py": UTIL, "main.py": USE, "z.py": "z = 1\n"}


def _refuses(github, *missing):
    live = github.live()
    assert live["current"] is False and live["reason"] == "withheld"
    assert live["files"] == [{"file": f, "reason": "not_downloaded"} for f in sorted(missing)]
    assert live["files_total"] == len(missing)
    assert "index_repo" in live["hint"] and "GITHUB_TOKEN" in live["hint"]


@pytest.mark.parametrize("tool", SIX)
def test_no_safety_tool_answers_safe_over_a_lost_file(github, tool):
    # Whole, and with no use in it, each of them does vouch.
    unused = {**FILES, "main.py": "y = 2\n"}
    github.index(unused)
    assert _certifies(tool, github.store)
    IndexStore(base_path=github.store).delete_index("o", "r")
    github.fail["main.py"] = 404
    github.index(FILES)
    assert "main.py" not in github.held().source_files
    assert not _certifies(tool, github.store)
    _refuses(github, "main.py")
    # With the file answered for, one plain run brings the whole answer back.
    github.fail.clear()
    assert github.index()["success"]
    assert github.asked == ["main.py"]
    assert github.live() == WHOLE


@pytest.mark.parametrize(
    "status,headers",
    [(429, {}), (403, {"x-ratelimit-remaining": "0"}), (403, {"retry-after": "60"})],
)
def test_a_rate_limit_part_way_is_reported_and_ends_the_downloads(github, status, headers):
    files = {
        **{f"m{i:03}.py": f"v{i} = 1\n" for i in range(60)},
        "util.py": UTIL,
        "z_use.py": USE,
    }
    github.answers_left, github.limit, github.limit_headers = 30, status, headers
    got = github.index(files)
    assert got["success"] and got["file_count"] == 30
    assert got["not_downloaded_count"] == 32 and "z_use.py" in got["not_downloaded_files"]
    (warning,) = [w for w in got["warnings"] if "could not be downloaded" in w]
    assert warning.startswith("32 of 62 files") and "rate limit" in warning and "GITHUB_TOKEN" in warning
    # Ten requests can be under way when the first refusal arrives, no more.
    assert len(github.asked) <= 40
    assert github.held().git_head == ""
    assert github.live()["files_total"] == 32
    lost = set(files) - set(github.held().source_files)
    github.answers_left = 10**9
    again = github.index()
    assert again["success"] and "not_downloaded_count" not in again
    assert set(github.asked) == lost
    assert github.live() == WHOLE
    assert github.ask() != "safe_to_delete"
    assert github.index()["message"].startswith("No changes detected (tree SHA")


def test_an_update_whose_downloads_fail_keeps_the_old_rows_and_says_so(github):
    before = {**FILES, "main.py": "y = 2\n", "other.py": "o = 1\n"}
    assert github.index(before)["success"]
    head = github.held().git_head
    assert github.ask() == "safe_to_delete"
    # Every changed file lost.
    github.fail["main.py"] = "drop"
    got = github.index({**before, "main.py": USE})
    assert got["success"] is False and got["not_downloaded_files"] == ["main.py"]
    assert "existing index was kept" in got["error"]
    assert github.held().git_head == head
    _refuses(github, "main.py")
    assert github.ask() != "safe_to_delete"
    # One of two lost, and one file deleted upstream.
    after = {"util.py": UTIL, "main.py": USE, "z.py": "def zed():\n    return 1\n"}
    got = github.index(after)
    assert got["success"] and (got["changed"], got["deleted"]) == (1, 1)
    held = github.held()
    assert held.git_head == head and sorted(held.source_files) == [
        "main.py",
        "util.py",
        "z.py",
    ]
    assert any(s["name"] == "zed" for s in held.symbols)
    _refuses(github, "main.py")
    # Upstream goes back to the first revision: the recorded one, yet `z.py` moved on.
    github.fail.clear()
    assert github.index(before)["success"]
    assert sorted(github.asked) == ["other.py", "z.py"]
    assert github.live() == WHOLE
    github.index({**before, "main.py": USE})
    assert github.live() == WHOLE and github.ask() != "safe_to_delete"


def test_a_revision_that_comes_back_is_compared_not_assumed(github):
    """The stored revision was the older one while a row had moved on, so
    GitHub returning to it read as "no changes" over the newer text."""
    first = {"util.py": UTIL, "main.py": USE}
    github.index(first)
    github.fail["new.py"] = 404
    github.index({"util.py": UTIL, "main.py": "y = 2\n", "new.py": "n = 1\n"})
    # What the warning says to do about a file GitHub refuses.
    github.index(extra_ignore_patterns=["new.py"])
    assert github.live() == WHOLE and github.ask() == "safe_to_delete"
    assert github.held().git_head == github._sha(repr(sorted(github.files.items())))
    assert github.index(first)["success"]
    assert github.asked == ["main.py"]
    assert github.live() == WHOLE and github.ask() != "safe_to_delete"


@pytest.mark.parametrize("remedy", ["limit", "ignore", "cap"])
def test_the_remedy_for_a_size_or_count_limit_works_on_an_unchanged_tree(github, monkeypatch, remedy):
    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    big = {**FILES, "zz_big.py": "b = 1\n" * 2000}
    if remedy == "cap":
        real = module.get_max_index_files
        monkeypatch.setattr(module, "get_max_index_files", lambda *_a, **_k: 3)
        github.index(big)
        monkeypatch.setattr(module, "get_max_index_files", real)
        options = {}
    else:
        github.index(big, max_size=5000)
        options = (
            {"max_size": 50000} if remedy == "limit" else {"max_size": 5000, "extra_ignore_patterns": ["zz_big.py"]}
        )
    assert github.held().coverage["complete"] is False
    assert github.index(**options)["success"]
    assert github.held().coverage["complete"] is True
    assert ("zz_big.py" in github.held().source_files) is (remedy != "ignore")


@pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
@pytest.mark.parametrize("stop", ["before", "after"])
def test_a_run_stopped_around_its_save_vouches_for_nothing(github, monkeypatch, full, stop):
    from jcodemunch_mcp.storage import IndexStore as Store

    quiet = {**FILES, "main.py": "y = 2\n"}
    github.index(quiet)
    name = "save_index" if full else "incremental_save"
    real = getattr(Store, name)

    def stopped(self, *args, **kwargs):
        if stop == "after":
            real(self, *args, **kwargs)
        raise KeyboardInterrupt

    # The use arrives in a file now over the limit, which only the record shows.
    grown = {**quiet, "main.py": USE + "# x\n" * 2000, "z.py": "z = 5\n"}
    with monkeypatch.context() as m:
        m.setattr(Store, name, stopped)
        with pytest.raises(KeyboardInterrupt):
            github.index(grown, max_size=5000, incremental=not full)
    _cache_clear()
    if full and stop == "before":  # a full save replaces rows and record in one step
        assert github.live() == WHOLE and "z = 1" in _text(github, "z.py")
    else:
        live = github.live()
        assert live["current"] is False and live["unchecked"] == "downloads" and "Run index_repo once" in live["hint"]
        assert github.ask() != "safe_to_delete"
    assert github.index(max_size=5000)["success"]
    assert github.ask() != "safe_to_delete"
    assert github.index()["success"] and github.live() == WHOLE
    assert github.ask() != "safe_to_delete"


def test_a_record_that_cannot_be_cleared_stops_the_save(github, monkeypatch):
    github.index(FILES)
    store = type(IndexStore(base_path=github.store)._sqlite)
    monkeypatch.setattr(store, "set_coverage", lambda *_a, **_k: None)
    got = github.index({**FILES, "z.py": "z = 9\n"})
    assert got["success"] is False and "could not be cleared" in got["error"]
    assert "z = 1" in _text(github, "z.py")


def _text(github, path: str) -> str:
    return IndexStore(base_path=github.store).get_file_content("o", "r", path) or ""


def _older_parser(github):
    db = next((IndexStore(base_path=github.store)._sqlite.base_path).glob("*.db"))
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE meta SET value = '1' WHERE key = 'parser_generation'")
        con.execute("DELETE FROM meta WHERE key = 'coverage'")
    con.close()
    _cache_clear()


def test_an_upgrade_that_loses_files_still_takes_the_changes(github):
    """The full re-parse asks for every file. Without a token it can fail on
    every run, and nothing that changed on GitHub arrived with it."""
    github.index({**FILES, "main.py": "y = 2\n"})
    _older_parser(github)
    github.fail["z.py"] = 404
    got = github.index()  # nothing changed: the index is whole, the re-parse still due
    assert got["success"] and got["message"] == "No changes detected"
    assert "still due" in got["warnings"][-1] and "z.py" in github.asked
    assert github.live() == WHOLE
    got = github.index(FILES)
    assert got["success"] and got["changed"] == 1 and "not_downloaded_count" not in got
    assert github.asked[0] == "main.py"  # what changed comes first
    assert github.live() == WHOLE and github.ask() != "safe_to_delete"
    # A changed file is lost as well.
    github.fail["main.py"] = 429
    got = github.index({**FILES, "main.py": USE + "# new\n"})
    assert got["success"] is False and got["not_downloaded_files"] == ["main.py"]
    _refuses(github, "main.py")
    github.fail.clear()
    got = github.index()
    assert got["success"] and got["rebuild_reason"] == "parser_generation_upgrade"
    assert github.live() == WHOLE
    assert github.index()["message"].startswith("No changes detected (tree SHA")


def test_only_deletions_applied_is_not_a_success(github):
    github.index(FILES)
    github.fail["main.py"] = 404
    got = github.index({"util.py": UTIL, "main.py": USE + "# new\n"})
    assert got["success"] is False and got["deleted"] == 1 and got["not_downloaded_files"] == ["main.py"]
    assert "z.py" not in github.held().source_files
    _refuses(github, "main.py")


def test_a_failed_full_run_leaves_a_deletion_for_the_next_one(github):
    github.index(FILES)
    github.fail["util.py"] = 404
    assert github.index({k: v for k, v in FILES.items() if k != "z.py"}, incremental=False)["success"] is False
    assert "z.py" in github.held().source_files
    assert github.index()["deleted"] == 1
    assert "z.py" not in github.held().source_files


@pytest.mark.parametrize("wait,slept", [("600", []), ("Fri, 25 Dec 2026 12:00:00 GMT", []), ("2", [2, 2])])
def test_a_long_wait_for_the_file_list_is_not_sat_out(github, monkeypatch, wait, slept):
    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    naps = []

    async def nap(seconds):
        naps.append(seconds)

    monkeypatch.setattr(module.asyncio, "sleep", nap)
    real = github.answer
    github.answer = lambda rq: (
        httpx.Response(429, headers={"retry-after": wait}) if "/git/trees/" in str(rq.url) else real(rq)
    )
    got = github.index(FILES)
    assert got["success"] is False and "rate limit" in got["error"] and "GITHUB_TOKEN" in got["error"]
    assert naps == slept


def test_a_row_without_a_blob_sha_goes_when_github_deletes_the_file(github):
    """An update that lost the file left its row so, and nothing removed it."""
    github.index(FILES)
    db = next((IndexStore(base_path=github.store)._sqlite.base_path).glob("*.db"))
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE files SET blob_sha = '' WHERE path = 'main.py'")
        con.execute("DELETE FROM meta WHERE key = 'coverage'")
    con.close()
    _cache_clear()
    assert github.index({k: v for k, v in FILES.items() if k != "main.py"})["deleted"] == 1
    assert "main.py" not in github.held().source_files and github.live() == WHOLE


def test_an_index_with_nothing_to_compare_is_built_again(github):
    github.index(FILES)
    db = next((IndexStore(base_path=github.store)._sqlite.base_path).glob("*.db"))
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE files SET blob_sha = ''")
        con.execute("DELETE FROM meta WHERE key = 'coverage'")
    con.close()
    _cache_clear()
    got = github.index()
    assert got["success"] and got["rebuild_reason"] == "no_blob_shas"
    assert len(github.held().file_blob_shas) == 3 and github.live() == WHOLE


def _clone(github, tmp_path, files):
    """A clone of o/r indexed with `index_folder`, which names it `o/r` too."""
    clone = tmp_path / "clone"
    clone.mkdir()
    for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/o/r.git"]):
        subprocess.run(["git", *args], cwd=clone, check=True)
    for name, text in files.items():
        (clone / name).write_bytes(text.encode())
    return clone


def _index_clone(github, folder, **options):
    got = index_folder(
        str(folder), use_ai_summaries=False, storage_path=github.store, identity_mode="git", **options
    )
    assert got["success"] and got["repo"] == "o/r", got
    _cache_clear()
    return got


def _older_parser(github):
    con = sqlite3.connect(next((IndexStore(base_path=github.store)._sqlite.base_path).glob("*.db")))
    with con:
        con.execute("UPDATE meta SET value = '1' WHERE key = 'parser_generation'")
    con.close()
    _cache_clear()


@pytest.mark.parametrize("options", [{}, {"incremental": False}], ids=["plain", "full"])
@pytest.mark.parametrize("old_stamp", [False, True], ids=["today", "older-parser"])
def test_a_folder_indexed_under_the_same_name_keeps_its_folder(github, tmp_path, options, old_stamp):
    """Replaced by GitHub's copy, the index had no folder left to compare and an
    uncommitted use of `helper` was not seen: `safe_to_delete` at 1.0."""
    files = {"util.py": UTIL, "a.py": "a = 1\n"}
    clone = _clone(github, tmp_path, files)
    _index_clone(github, clone)
    if old_stamp:
        _older_parser(github)
    (clone / "a.py").write_bytes(USE.encode())

    assert github.index(files, **options)["success"]

    assert github.held().source_root
    assert github.ask() != "safe_to_delete"
    _index_clone(github, clone)
    assert github.ask() == "external_uses_blocking"


@pytest.mark.parametrize("upstream", ["same", "changed", "full"])
def test_a_folders_own_record_is_not_replaced(github, tmp_path, upstream, monkeypatch):
    """`index_folder` recorded a file it could not parse. GitHub's record knows
    nothing of it, and in its place it vouched for the whole index."""
    from jcodemunch_mcp.tools.index_folder import PARSE_FAILED_FILES_KEY

    clone = _clone(github, tmp_path, FILES)
    _index_clone(github, clone)
    sqlite = IndexStore(base_path=github.store)._sqlite
    record = {**sqlite.get_coverage("o", "r"), PARSE_FAILED_FILES_KEY: ["main.py"], "complete": False}
    sqlite.set_coverage("o", "r", record)
    _cache_clear()
    files = {**FILES, "z.py": "z = 2\n"} if upstream == "changed" else FILES
    assert github.index(files, **({"incremental": False} if upstream == "full" else {}))["success"]
    held = github.held()
    if upstream != "full":
        assert held.coverage == record
    assert not held.coverage.get("github") and held.source_root
    assert github.ask() != "safe_to_delete"


@pytest.mark.parametrize("tool", SIX)
@pytest.mark.parametrize("marked", [False, True], ids=["folders-text", "githubs-text"])
def test_a_download_lost_over_a_folders_index_drops_nothing(github, tmp_path, tool, marked):
    """The lost file keeps the row it had, and no tool vouches before
    `index_folder` has read what GitHub's copy replaced."""
    clone = _clone(github, tmp_path, FILES)
    _index_clone(github, clone)
    if marked:
        assert github.index(FILES, incremental=False)["success"]
    github.fail["main.py"] = 404
    got = github.index({**FILES, "main.py": USE + "# more\n", "z.py": "z = 2\n"})
    assert got["not_downloaded_files"] == ["main.py"] and "could not be downloaded" in str(got["warnings"])
    assert set(github.held().source_files) == set(FILES)
    assert not _certifies(tool, github.store)
    _index_clone(github, clone)
    assert github.live() == {"current": True} and github.ask() == "external_uses_blocking"


def test_a_folder_that_matches_github_stays_the_folders_when_a_file_is_lost(github, tmp_path):
    clone = _clone(github, tmp_path, FILES)
    _index_clone(github, clone)
    github.fail["main.py"] = "drop"
    got = github.index(FILES)
    assert got["message"] == "No changes detected" and got["not_downloaded_files"] == ["main.py"], got
    assert got["changed"] == got["deleted"] == 0 and not github.held().file_blob_shas
    assert github.live() == {"current": True}


def test_a_lost_file_does_not_outlive_the_clones_run(github, tmp_path):
    """GitHub's record is of no folder: once `index_folder` has read the clone,
    the file it names is there."""
    github.fail["main.py"] = 404
    github.index(FILES)
    _refuses(github, "main.py")
    _index_clone(github, _clone(github, tmp_path, FILES))
    assert not github.held().coverage.get("github")
    assert github.live() == {"current": True} and github.ask() == "external_uses_blocking"


def test_an_index_of_a_subfolder_is_not_widened_when_the_full_run_waits(github, tmp_path):
    """The re-parse a new version needs falls back to a partial run when a file
    is lost. Over an index of `sub` alone that made it one of all of GitHub's
    files under the folder's name."""
    clone = _clone(github, tmp_path, {"util.py": UTIL})
    (clone / "sub").mkdir()
    (clone / "sub" / "m.py").write_bytes(b"m = 1\n")
    _index_clone(github, clone / "sub")
    held = github.held()
    con = sqlite3.connect(next((IndexStore(base_path=github.store)._sqlite.base_path).glob("*.db")))
    with con:
        con.execute("UPDATE files SET blob_sha = 'x'")
    con.close()
    _older_parser(github)
    github.fail["main.py"] = 404
    got = github.index({"util.py": UTIL, "main.py": USE, "sub/m.py": "m = 1\n"})
    assert got["success"] is False and "was kept" in got["error"], got
    assert github.held().source_files == held.source_files == ["sub/m.py"]


def _left_by_a_clone(github, tmp_path, files, *, times):
    """What 1.108.562 left: `index_repo`, then `index_folder` on a clone, no folder recorded."""
    github.index(files)
    clone = _clone(github, tmp_path, files)
    _index_clone(github, clone)
    con = sqlite3.connect(next((IndexStore(base_path=github.store)._sqlite.base_path).glob("*.db")))
    with con:
        con.execute("UPDATE meta SET value = '' WHERE key IN ('source_root', 'git_root', 'source_roots')")
        if times == "one":  # `index_file` on one edited file, and no whole run
            con.execute("UPDATE meta SET value = '{}' WHERE key = 'coverage'")
            con.execute("UPDATE files SET mtime_ns = NULL WHERE path != 'a.py'")
        if times != "all":
            keep = "a.py" if times == "one" else ""
            con.execute("UPDATE files SET mtime_ns = NULL WHERE path != ?", (keep,))
            blobs = [(github._sha(text), path) for path, text in files.items() if path != keep]
            con.executemany("UPDATE files SET blob_sha = ? WHERE path = ?", blobs)
    con.close()
    _cache_clear()
    return clone


@pytest.mark.parametrize("old_stamp", [False, True], ids=["today", "older-parser"])
@pytest.mark.parametrize("upstream", ["same", "changed", "lost"])
@pytest.mark.parametrize("times", ["none", "all", "one"], ids=["record-only", "file-times", "one-file-time"])
def test_a_plain_run_does_not_erase_that_a_clone_was_there(github, tmp_path, times, upstream, old_stamp):
    """A default `index_repo` replaced the only sign of the clone with its own
    record. The clone's uncommitted use of `helper` was then not looked for:
    `safe_to_delete` at 1.0, where 1.108.563 refused."""
    files = {"util.py": UTIL, "a.py": "a = 1\n"}
    clone = _left_by_a_clone(github, tmp_path, files, times=times)
    if old_stamp:
        _older_parser(github)
    (clone / "a.py").write_bytes(USE.encode())
    if upstream == "lost":
        github.fail["util.py"] = 404
    now = files if upstream == "same" else {**files, "a.py": "a = 22\n", "b.py": "b = 1\n"}
    for _ in range(3):
        got = github.index(now)
        if got["success"]:
            assert any("Run index_folder on the clone" in w for w in got["warnings"]), got
        assert github.live()["unchecked"] == "clone_not_recorded"
        assert not any(_certifies(tool, github.store) for tool in SIX)
    _index_clone(github, clone)
    assert github.live() == {"current": True} and github.ask() == "external_uses_blocking"


@pytest.mark.parametrize("old_stamp", [False, True], ids=["today", "older-parser"])
def test_a_plain_run_stopped_after_its_save_keeps_the_sign_of_a_clone(github, tmp_path, monkeypatch, old_stamp):
    """The sign goes with the rows, not after them."""
    files = {"util.py": UTIL, "a.py": "a = 1\n"}
    _left_by_a_clone(github, tmp_path, files, times="one")
    if old_stamp:
        _older_parser(github)
    store = type(IndexStore(base_path=github.store)._sqlite)
    name = "save_index" if old_stamp else "incremental_save"
    real = getattr(store, name)

    def save(self, *args, **kwargs):
        real(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(store, name, save)
    with pytest.raises(KeyboardInterrupt):
        github.index({**files, "a.py": "a = 22\n"})
    monkeypatch.undo()
    _cache_clear()
    assert github.live()["unchecked"] == "clone_not_recorded"


@pytest.mark.parametrize("times", ["none", "all"], ids=["record-only", "file-times"])
def test_a_full_run_makes_the_index_githubs_alone_and_says_so(github, tmp_path, times):
    _left_by_a_clone(github, tmp_path, FILES, times=times)
    github.fail["main.py"] = 404
    assert github.index(incremental=False)["success"] is False
    assert github.live()["unchecked"] == "clone_not_recorded"
    github.fail.clear()
    got = github.index(incremental=False)
    assert any("GitHub's text alone" in w for w in got["warnings"]), got
    assert github.live() == WHOLE


@pytest.mark.parametrize("full", [False, True], ids=["plain", "full"])
def test_two_runs_at_once_do_not_vouch_for_a_mix_of_revisions(github, monkeypatch, full):
    """An older run saved while this one downloaded. Each saves what it found
    changed, so the index held both revisions under a complete record."""
    old = {**FILES, "main.py": "main = 0\n"}
    github.index({**FILES, "main.py": USE})
    store = type(IndexStore(base_path=github.store)._sqlite)
    name = "save_index" if full else "incremental_save"
    real, other = getattr(store, name), []

    def save(self, *args, **kwargs):
        if not other:
            other.append(1)
            other[0] = threading.Thread(target=lambda: github.index(old))
            other[0].start()
            other[0].join()
            github.files = dict(new)
        return real(self, *args, **kwargs)

    new = {**FILES, "main.py": USE, "z.py": "z = 2\n"}
    monkeypatch.setattr(store, name, save)
    got = github.index(new, incremental=not full)
    assert got["success"] and other
    if full:  # every row is this run's
        assert github.live() == WHOLE and "warnings" not in got
    else:
        assert "Run index_repo again" in str(got["warnings"]) and github.live()["current"] is False
        assert not any(_certifies(tool, github.store) for tool in SIX)
    assert github.index(new)["success"] and github.live() == WHOLE
    assert github.ask() == "external_uses_blocking" and "z = 2" in _text(github, "z.py")


@pytest.mark.parametrize("missing", [False, True], ids=["complete", "a-file-lost"])
def test_a_folder_recorded_just_before_the_record_keeps_its_own(github, tmp_path, monkeypatch, missing):
    """`index_folder` can finish between any check and the write, so the write asks."""
    github.index(FILES)
    clone = _clone(github, tmp_path, FILES)
    store = type(IndexStore(base_path=github.store)._sqlite)
    real, ran = store.set_file_cap_status, []

    def status(self, *args, **kwargs):
        if not ran:
            ran.append(1)
            _index_clone(github, clone)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(store, "set_file_cap_status", status)
    if missing:
        github.fail["main.py"] = 404
    github.index({**FILES, "main.py": USE + "# more\n", "z.py": "z = 2\n"})
    held = github.held()
    assert ran and held.source_root and held.coverage and not held.coverage.get("github")


def test_failures_spread_among_answers_are_bounded_too(github):
    files = {f"b{i:03}.py": f"b = {i}\n" for i in range(600)}
    github.fail.update({f"b{i:03}.py": "drop" for i in range(0, 600, 2)})
    got = github.index(files)
    assert got["success"] and len(github.asked) < 200
    assert got["not_downloaded_count"] == 600 - got["file_count"]


def test_a_lost_file_deleted_upstream_is_no_longer_missing(github):
    github.fail["main.py"] = 404
    github.index(FILES)
    rest = {k: v for k, v in FILES.items() if k != "main.py"}
    assert github.index(rest)["success"]
    assert github.live() == WHOLE
    assert github.ask() == "safe_to_delete"


@pytest.mark.parametrize("why", [429, "drop", 404])
def test_nothing_downloaded_is_not_a_success(github, why):
    github.fail.update(dict.fromkeys(FILES, why))
    got = github.index(FILES)
    assert got["success"] is False and got["not_downloaded_count"] == 3
    assert "3 of 3 files could not be downloaded" in got["error"]
    assert github.held() is None


def test_a_whole_index_is_not_replaced_by_part_of_one(github):
    github.index(FILES)
    github.fail["main.py"] = 404
    got = github.index(incremental=False)
    assert got["success"] is False and "existing index was kept" in got["error"]
    # It still is all of the revision it was built from, and nothing changed.
    assert sorted(github.held().source_files) == sorted(FILES)
    assert github.live() == WHOLE
    got = github.index({**FILES, "new.py": USE}, incremental=False)
    assert got["success"] is False
    _refuses(github, "new.py")


def test_an_index_from_before_the_record_is_asked_about_once(github):
    github.fail["main.py"] = 404
    github.index(FILES)
    tree = hashlib.sha1(repr(sorted(FILES.items())).encode()).hexdigest()
    db = next((IndexStore(base_path=github.store)._sqlite.base_path).glob("*.db"))
    con = sqlite3.connect(db)
    with con:  # as 1.108.563 left it: the revision recorded, the loss not
        con.execute("DELETE FROM meta WHERE key IN ('coverage', 'file_cap_status')")
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('git_head', ?)", (tree,))
    con.close()
    _cache_clear()
    live = github.live()
    assert (live["current"], live["reason"], live["unchecked"]) == (
        False,
        "undetermined",
        "downloads",
    )
    # The tool's own answer names the call that clears it.
    said = check_delete_safe("o/r", "helper", storage_path=github.store)
    assert said["verdict"] != "safe_to_delete"
    assert "Run index_repo once" in said["corpus_adequacy"]["live_tree"]["hint"]
    # That run loses the file again: it says so, and what to do instead of asking on.
    github.fail["main.py"] = 429
    got = github.index()
    assert got["success"] is False and "Set GITHUB_TOKEN" in got["error"]
    _refuses(github, "main.py")
    github.fail.clear()
    assert github.index()["success"]
    assert github.asked == ["main.py"]
    assert github.live() == WHOLE and github.ask() != "safe_to_delete"


def test_an_unchanged_index_from_before_the_record_costs_no_download(github):
    github.index(FILES)
    IndexStore(base_path=github.store)._sqlite.set_coverage("o", "r", {})
    _cache_clear()
    assert github.live()["unchecked"] == "downloads"
    assert github.index()["message"] == "No changes detected"
    assert github.asked == [] and github.live() == WHOLE


def test_a_failure_that_passes_is_tried_once_more(github):
    github.fail.update({"main.py": ["drop"], "z.py": [502]})
    got = github.index(FILES)
    assert got["success"] and "not_downloaded_count" not in got and github.live() == WHOLE
    assert sorted(github.asked) == ["main.py", "main.py", "util.py", "z.py", "z.py"]


def test_a_refused_file_is_not_tried_again_and_stops_nothing(github):
    files = {**{f"b{i:02}.py": "b = 1\n" for i in range(40)}, **FILES}
    github.fail.update({f"b{i:02}.py": 404 for i in range(40)})
    got = github.index(files)
    assert got["file_count"] == 3 and got["not_downloaded_count"] == 40
    assert len(github.asked) == 43


def test_a_connection_that_is_down_ends_the_downloads(github):
    files = {f"b{i:03}.py": "b = 1\n" for i in range(300)}
    github.fail.update(dict.fromkeys(files, "drop"))
    got = github.index(files)
    assert got["success"] is False and got["not_downloaded_count"] == 300
    assert len(got["not_downloaded_files"]) == 50
    assert len(github.asked) <= 2 * 30


def test_the_record_names_a_bounded_number_of_files(github):
    files = {**{f"b{i:03}.py": f"b = {i}\n" for i in range(250)}, "a.py": UTIL}
    github.answers_left = 1
    github.index(files)
    cov = github.held().coverage
    assert cov["withheld"] == {"not_downloaded": 250} and cov["complete"] is False
    assert len(cov["not_downloaded_files"]) == 200
    live = github.live()
    assert live["files_total"] == 250 and len(live["files"]) == ror.WITHHELD_LISTED


def test_an_empty_file_is_downloaded_not_lost(github):
    got = github.index({**FILES, "pkg/__init__.py": ""})
    assert got["file_count"] == 4 and github.live() == WHOLE
    # A file emptied upstream loses its use, and an unrelated change asks for it no more.
    github.index({**FILES, "pkg/__init__.py": "", "main.py": ""})
    assert github.asked == ["main.py"] and github.ask() == "safe_to_delete"
    github.index({**FILES, "pkg/__init__.py": "", "main.py": "", "z.py": "z = 2\n"})
    assert github.asked == ["z.py"]


def test_a_path_with_url_characters_is_asked_for_by_its_own_name(github):
    odd = {
        "a#b.py": USE,
        "e%20f.py": "e = 1\n",
        "g h.py": "g = 1\n",
        "caf\u00e9.py": "k = 1\n",
    }
    got = github.index({"util.py": UTIL, **odd})
    assert got["file_count"] == 5 and set(github.asked) == {"util.py", *odd}
    assert github.ask() != "safe_to_delete"


def test_a_name_windows_cannot_store_is_reported_and_fails_nothing(github):
    odd = ["a?b.py", "c:d.py", "e /f.py", "tab\t.py"]
    got = github.index({**FILES, **dict.fromkeys(odd, USE)})
    assert got["success"]
    if os.name != "nt":
        assert got["file_count"] == 7 and github.live() == WHOLE
        return
    assert got["file_count"] == 3 and got["not_downloaded_files"] == odd
    assert "extra_ignore_patterns" in got["warnings"][-1]
    _refuses(github, *odd)


def test_a_file_list_cut_short_deletes_nothing_and_certifies_nothing(github):
    github.index(FILES)
    github.cut_short = True
    got = github.index({"util.py": UTIL, "z.py": "z = 3\n"})
    assert got["success"] and got["deleted"] == 0
    assert any("file list short" in w for w in got["warnings"])
    assert "main.py" in github.held().source_files
    live = github.live()
    assert live["reason"] == "withheld" and "index_folder" in live["hint"]
    assert github.held().coverage["complete"] is False


def test_the_file_cap_and_the_size_limit_are_on_the_record(github, monkeypatch):
    module = importlib.import_module("jcodemunch_mcp.tools.index_repo")
    monkeypatch.setattr(module, "get_max_index_files", lambda *_args, **_kw: 2)
    big = {**FILES, "big.py": "b = 1\n" * 2000, "skip/big.py": "b = 1\n" * 2000}
    github.index(big, max_size=5000, extra_ignore_patterns=["skip/"])
    held = github.held()
    # The ignored one is left out on purpose, and withheld by no limit.
    assert held.coverage["withheld"] == {"too_large": 1, "file_limit": 1}
    assert held.coverage["complete"] is False
    assert held.file_cap_status["cap_key"] == "max_index_files" and held.file_cap_status["files_skipped_cap"] == 1
    for tool in SIX:
        assert not _certifies(tool, github.store), tool


def test_a_search_over_a_lost_file_proves_no_absence(github):
    github.fail["main.py"] = 404
    github.index(FILES)
    coverage = search_text("o/r", "go()", storage_path=github.store)["_meta"]["verdict"]["coverage"]
    assert coverage["complete"] is False and coverage["withheld"] == {"not_downloaded": 1}
    github.fail.clear()
    github.index()
    coverage = search_text("o/r", "nowhere_at_all", storage_path=github.store)["_meta"]["verdict"]["coverage"]
    assert coverage["complete"] is True


@pytest.mark.parametrize("tool", SIX)
@pytest.mark.parametrize("record", [True, False], ids=["recorded", "older-version"])
def test_an_index_without_its_text_is_safe_after_the_refresh_hint(github, record, tool):
    """`get_repo_outline` tells the user of an old GitHub index, a starter pack
    too, to run `index_repo`. A pack has no text; the rows match GitHub, so a
    plain run downloads nothing, and it must not vouch for them."""
    github.index({**FILES, "main.py": "y = 2\n"})
    store = IndexStore(base_path=github.store)
    for copy in store._content_dir("o", "r").rglob("*.py"):
        copy.unlink()
    if not record:
        store._sqlite.set_coverage("o", "r", {})
    _cache_clear()
    assert github.index()["success"] and not github.asked
    assert github.live()["files_total"] == 3 and not _certifies(tool, github.store)
    assert github.index(incremental=False)["success"]
    assert github.live() == WHOLE and _certifies(tool, github.store)


def test_the_hint_for_an_index_with_no_record_names_a_clone_too(github):
    """Indexes 1.108.562 left with no sign of the clone (L-497) stop here."""
    github.index(FILES)
    IndexStore(base_path=github.store)._sqlite.set_coverage("o", "r", {})
    _cache_clear()
    live = github.live()
    assert (live["current"], live["unchecked"]) == (False, "downloads")
    assert "Run index_repo once" in live["hint"] and "index_folder on the clone" in live["hint"]
