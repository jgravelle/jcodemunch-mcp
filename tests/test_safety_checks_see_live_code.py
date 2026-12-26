"""Delete, rename and dead-code checks answer from the code on disk.

An outside review found three ways these checks called live code safe on
1.108.562:

1. **A stale index.** Commit, index, then add a call without committing:
   ``check_delete_safe`` said ``safe_to_delete`` at 1.0 with freshness
   ``fresh``, because the repo-level freshness probe compares only HEAD, and
   ``refresh_on_read`` neither listed the safety tools nor ran inside its 30 s
   cooldown. ``check_rename_safe`` said ``safe`` onto a name added the same way.
2. **A caller on the target's own line.** A one-line Java class whose ``main``
   calls ``helper``: every line of the target's span was dropped from the
   reference search, the call with it.
3. **An invalid new name.** ``helper`` -> ``class`` in Python said ``safe``.

Every change here moves toward caution. The controls at the bottom of each
section pin the useful safe answers that must survive on an unchanged tree.
"""

from __future__ import annotations

import os
import subprocess
import time

import pytest

from jcodemunch_mcp import refresh_on_read as ror
from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
from jcodemunch_mcp.tools.find_dead_code import find_dead_code
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

BLOCKING = {"internal_uses_blocking", "external_uses_blocking"}
NOT_CERTIFIED = {"corpus_inadequate"} | BLOCKING


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture(autouse=True)
def _fresh_cooldowns(monkeypatch):
    ror.reset_cooldowns()
    # The real budget is what a user waits; a slow runner must not turn a
    # repair these tests expect into `in_progress`. Budget tests set their own.
    monkeypatch.setattr(ror, "REFRESH_BUDGET_SECONDS", 60.0)
    monkeypatch.setattr(ror, "LIVE_TREE_BUDGET_SECONDS", 60.0)
    yield
    ror.reset_cooldowns()


def _written_a_while_ago(root):
    """Set the files a few seconds back, so that an edit made at once has a later
    mtime than the index records. Waiting for that took a second in every test."""
    then = time.time() - 5
    for path in root.iterdir():
        if path.is_file():
            os.utime(path, (then, then))


def _project(tmp_path, files, *, git, wait=False):
    src = tmp_path / "proj"
    src.mkdir()
    for rel, text in files.items():
        (src / rel).write_text(text, encoding="utf-8")
    if not wait:
        _written_a_while_ago(src)
    if git:
        _git(src, "init", "-q")
        _git(src, "add", ".")
        _git(src, "commit", "-qm", "one")
    store = tmp_path / "store"
    res = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert res["success"] is True
    if wait:
        time.sleep(1.1)  # an edit after this has a later mtime than the index recorded
    return src, res["repo"], str(store)


HELPER = {"util.py": "def helper():\n    return 42\n"}
CALLED = "def helper():\n    return 42\n\nprint(helper())\n"


def _blockers(result):
    return {b.get("kind") for b in result.get("blockers", [])}


def _live_blocker(result):
    for b in result.get("blockers", []):
        if b.get("kind") == "corpus_inadequate" and "live_tree_not_current" in b.get("blockers", []):
            return True
    return False


# --- 1. the answer reads the tree, not the index --------------------------


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_a_call_added_after_indexing_blocks_the_delete(tmp_path, git):
    # The real clock, here and for a new file below.
    src, repo, store = _project(tmp_path, HELPER, git=git, wait=True)
    (src / "util.py").write_text(CALLED, encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] in BLOCKING, r


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_a_new_unindexed_file_that_calls_it_blocks_the_delete(tmp_path, git):
    src, repo, store = _project(tmp_path, HELPER, git=git, wait=True)
    (src / "consumer.py").write_text("from util import helper\nprint(helper())\n", encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] in BLOCKING, r


def test_an_edit_made_just_after_another_read_is_still_seen(tmp_path):
    src, repo, store = _project(tmp_path, HELPER, git=True)
    # A read tool's check starts the 30 s cooldown on an unchanged tree.
    assert ror.refresh_before_read(repo, store) is None
    (src / "util.py").write_text(CALLED, encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] in BLOCKING, r


def _refuse(monkeypatch, how):
    if how == "too_many_files":
        monkeypatch.setattr(ror, "REFRESH_MAX_FILES", 0)
    elif how == "locked":
        monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    elif how == "failed":
        def boom(*a, **k):
            raise RuntimeError("synthetic re-index failure")
        monkeypatch.setattr(ror, "_reindex", boom)
    elif how == "budget":
        def expired(*a, **k):
            raise ror._BudgetExpired("diff")
        monkeypatch.setattr(ror, "_disk_changes", expired)
    elif how == "in_progress":
        def slow(*a, **k):
            time.sleep(4.0)
            return {"success": True}
        monkeypatch.setattr(ror, "_reindex", slow)
        monkeypatch.setattr(ror, "LIVE_TREE_BUDGET_SECONDS", 2.0)
    elif how == "undetermined":
        orig = ror._disk_changes

        def partial(*a, **k):
            changes, _complete = orig(*a, **k)
            return changes, False
        monkeypatch.setattr(ror, "_disk_changes", partial)


@pytest.mark.parametrize(
    "how,reason",
    [
        ("too_many_files", "too_many_files"),
        ("locked", "locked"),
        ("failed", "failed"),
        ("budget", "undetermined"),
        ("in_progress", "in_progress"),
        ("undetermined", "undetermined"),
    ],
)
def test_a_refresh_that_cannot_finish_is_never_safe(tmp_path, monkeypatch, how, reason):
    src, repo, store = _project(tmp_path, HELPER, git=True)
    # The edit adds no caller, so only the refusal can keep the answer from safe.
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    _refuse(monkeypatch, how)
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "corpus_inadequate", r
    assert _live_blocker(r), r
    assert r["confidence"] <= 0.6
    live = r["corpus_adequacy"]["live_tree"]
    assert live["current"] is False and live["reason"] == reason, live
    assert reason in r["signal_warning"], r["signal_warning"]
    if how == "budget":
        assert live["unchecked"] == "budget", live
        assert "narrower folder" in live["hint"] and ".gitignore" in live["hint"], live


def test_the_check_does_not_depend_on_git(tmp_path, monkeypatch):
    """Git's word for what changed was wrong in one way after another, so it is not asked."""
    src, repo, store = _project(tmp_path, HELPER, git=True)

    def git(*a, **k):
        raise AssertionError("the live-tree check ran git")

    monkeypatch.setattr(ror, "_git", git)
    (src / "main.py").write_text("from util import helper\nprint(helper())\n", encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "external_uses_blocking", r


def test_a_rename_onto_a_function_added_since_indexing_is_not_safe(tmp_path):
    src, repo, store = _project(
        tmp_path,
        {
            "util.py": "def helper():\n    return 42\n",
            "consumer.py": "from util import helper\nprint(helper())\n",
        },
        git=True,
    )
    (src / "consumer.py").write_text(
        "from util import helper\n\ndef compute():\n    return 7\n\nprint(helper(), compute())\n",
        encoding="utf-8",
    )
    r = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert r["safe"] is False, r
    assert [c["file"] for c in r["conflicts"]] == ["consumer.py"], r


REVIEW_RENAME = {
    "util.py": "def helper():\n    return 42\n",
    "consumer.py": "from util import helper\nprint(helper())\n",
}
REVIEW_EDIT = "from util import helper\ncompute = 7\nprint(helper(), compute)\n"


@pytest.mark.parametrize("when", ["fresh_index", "uncommitted_edit"])
def test_a_rename_onto_a_module_variable_is_not_safe(tmp_path, when):
    """The review's fixture as it was: `compute = 7` is no indexed symbol."""
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    files = dict(REVIEW_RENAME)
    if when == "fresh_index":
        files["consumer.py"] = REVIEW_EDIT
    src, repo, store = _project(tmp_path, files, git=True)
    if when == "uncommitted_edit":
        (src / "consumer.py").write_text(REVIEW_EDIT, encoding="utf-8")
    r = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert r["safe"] is None, r
    u = r["unresolvable"]
    assert (u["reason"], u["file"], u["line"]) == ("name_in_use", "consumer.py", 2), r
    plan = plan_refactoring(repo, "helper", "rename", new_name="compute", storage_path=store)
    assert plan["collision_check"]["safe"] is None, plan
    assert plan["collision_check"]["unresolvable"]["reason"] == "name_in_use", plan


@pytest.mark.parametrize(
    "consumer",
    [
        'from util import helper\nprint(helper(), "compute")\n',
        "from util import helper\nimport os\nprint(helper(), os.compute)\n",
    ],
    ids=["in_a_string", "an_attribute"],
)
def test_a_new_name_only_in_a_string_or_as_an_attribute_stays_safe(tmp_path, consumer):
    src, repo, store = _project(tmp_path, {**REVIEW_RENAME, "consumer.py": consumer}, git=True)
    r = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert r["safe"] is True, r


@pytest.mark.parametrize(
    "rel,text,sym",
    [
        ("store.py", "class Store:\n    def __init__(self):\n        self.compute = 7\n\n    def load(self):\n        return 1\n", "load"),
        ("store.js", "class Store {\n  constructor() { this.compute = 7; }\n  load() { return 1; }\n}\n", "load"),
    ],
    ids=["python_self", "javascript_this"],
)
def test_renaming_a_method_onto_an_attribute_in_its_class_is_not_safe(tmp_path, rel, text, sym):
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    src, repo, store = _project(tmp_path, {rel: text}, git=False)
    r = check_rename_safe(repo, sym, "compute", storage_path=store)
    assert r["safe"] is None and r["unresolvable"]["reason"] == "name_in_use", r
    assert r["unresolvable"]["file"] == rel, r
    plan = plan_refactoring(repo, sym, "rename", new_name="compute", storage_path=store)
    assert plan["collision_check"]["safe"] is None, plan


@pytest.mark.parametrize(
    "consumer,safe",
    [
        ("from util import helper\n\ndef report():\n    result = 1\n    return result\n\nprint(helper())\n", True),
        ("from util import helper\n\ndef report():\n    result = helper()\n    return result\n", None),
    ],
    ids=["a_local_where_the_old_name_is_not", "a_local_beside_the_old_name"],
)
def test_a_local_counts_only_where_the_old_name_is_used(tmp_path, consumer, safe):
    src, repo, store = _project(tmp_path, {**REVIEW_RENAME, "consumer.py": consumer}, git=True)
    r = check_rename_safe(repo, "helper", "result", storage_path=store)
    assert r["safe"] is safe, r


def test_a_symbol_with_no_span_counts_as_a_hit(tmp_path):
    import sqlite3

    from jcodemunch_mcp.storage.sqlite_store import _cache_clear

    consumer = "from util import helper\n\ndef report():\n    result = 1\n    return result\n\nprint(helper())\n"
    src, repo, store = _project(tmp_path, {**REVIEW_RENAME, "consumer.py": consumer}, git=True)
    assert check_rename_safe(repo, "helper", "result", storage_path=store)["safe"] is True
    for db in (tmp_path / "store").rglob("*.db"):
        con = sqlite3.connect(db)
        con.execute("UPDATE symbols SET line = NULL, end_line = NULL WHERE name = 'report'")
        con.commit()
        con.close()
    _cache_clear()
    r = check_rename_safe(repo, "helper", "result", storage_path=store)
    assert r["safe"] is None and r["unresolvable"]["reason"] == "name_in_use", r


def test_the_live_tree_outranks_name_in_use(tmp_path, monkeypatch):
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    src, repo, store = _project(tmp_path, {**REVIEW_RENAME, "consumer.py": REVIEW_EDIT}, git=True)
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    r = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert r["unresolvable"]["reason"] == "live_tree_not_current", r
    plan = plan_refactoring(repo, "helper", "rename", new_name="compute", storage_path=store)
    assert plan["collision_check"]["unresolvable"]["reason"] == "live_tree_not_current", plan


def test_java_keeps_the_collision_only_answer(tmp_path):
    """A Java method and a variable of the same name do not collide."""
    src, repo, store = _project(
        tmp_path,
        {"App.java": "class App {\n  void helper() { int result = 1; other.count = 2; }\n  void run() { int count = 2; helper(); }\n}\n"},
        git=False,
    )
    for new in ("result", "count"):
        r = check_rename_safe(repo, "helper", new, storage_path=store)
        assert r["safe"] is True, (new, r)


def test_a_new_name_in_a_file_that_does_not_import_it_stays_safe(tmp_path):
    src, repo, store = _project(
        tmp_path, {**REVIEW_RENAME, "other.py": "compute = 7\nprint(compute)\n"}, git=True
    )
    assert check_rename_safe(repo, "helper", "compute", storage_path=store)["safe"] is True


def test_a_rename_check_that_cannot_see_the_tree_says_so(tmp_path, monkeypatch):
    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    r = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert r["safe"] is None, r
    assert "locked" in str(r.get("unresolvable")), r


def test_dead_code_does_not_report_a_file_imported_since_indexing(tmp_path):
    # `main.py` is an entry point; it starts using util.py after the index.
    src, repo, store = _project(
        tmp_path, {**HELPER, "main.py": "print(1)\n"}, git=True
    )
    before = find_dead_code(repo, storage_path=store)
    assert "util.py::helper#function" in {s["symbol_id"] for s in before["dead_symbols"]}
    (src / "main.py").write_text("from util import helper\nprint(helper())\n", encoding="utf-8")
    r = find_dead_code(repo, storage_path=store)
    assert "util.py::helper#function" not in {s["symbol_id"] for s in r["dead_symbols"]}, r


def test_dead_code_caps_confidence_when_the_tree_cannot_be_checked(tmp_path, monkeypatch):
    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    r = find_dead_code(repo, min_confidence=0.0, storage_path=store)
    assert all(s.get("confidence", 0) <= 0.6 for s in r.get("dead_symbols", [])), r
    assert "live_tree_not_current" in str(r.get("corpus_adequacy")), r


def test_dead_code_v2_caps_rows_when_the_tree_cannot_be_checked(tmp_path, monkeypatch):
    from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2

    files = {
        "util.py": "def helper():\n    return 42\n\ndef used():\n    return 1\n",
        "other.py": "def _orphan():\n    return 2\n",
        "main.py": "from util import used\nprint(used())\n",
    }
    src, repo, store = _project(tmp_path, files, git=True)
    before = get_dead_code_v2(repo, storage_path=store)
    assert any(r["confidence"] > 0.6 for r in before["dead_symbols"]), before
    (src / "util.py").write_text(files["util.py"] + "\n# edited\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    r = get_dead_code_v2(repo, storage_path=store)
    assert r["dead_symbols"] and all(x["confidence"] <= 0.6 for x in r["dead_symbols"]), r
    assert r["live_tree"]["reason"] == "locked" and "locked" in r["signal_warning"], r
    strict = get_dead_code_v2(repo, min_confidence=0.65, storage_path=store)
    assert strict["dead_symbols"] == [], strict


def test_dead_code_v2_sees_a_call_added_since_indexing(tmp_path):
    from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2

    src, repo, store = _project(tmp_path, {**HELPER, "main.py": "print(1)\n"}, git=True)

    def accused(result):
        return {x["name"] for x in result["dead_symbols"] if x["confidence"] > 0}

    assert "helper" in accused(get_dead_code_v2(repo, min_confidence=0.0, storage_path=store))
    (src / "main.py").write_text("from util import helper\nprint(helper())\n", encoding="utf-8")
    r = get_dead_code_v2(repo, min_confidence=0.0, storage_path=store)
    assert "helper" not in accused(r), r


def test_edit_check_does_not_call_an_unchecked_tree_safe(tmp_path, monkeypatch):
    from jcodemunch_mcp.tools.check_edit_safe import check_edit_safe

    src, repo, store = _project(tmp_path, HELPER, git=True)
    assert check_edit_safe(repo, "helper", storage_path=store)["confidence"] > 0.6
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    r = check_edit_safe(repo, "helper", storage_path=store)
    assert r["confidence"] <= 0.6, r
    assert "corpus_inadequate" in _blockers(r), r


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_an_unchanged_tree_keeps_its_safe_answers(tmp_path, git):
    src, repo, store = _project(tmp_path, HELPER, git=git)
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "safe_to_delete", r
    assert r["confidence"] >= 0.85
    rn = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert rn["safe"] is True, rn


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_a_store_inside_the_tree_is_not_read_as_new_files(tmp_path, git):
    # The store keeps a copy of every file; with it inside the tree, the check
    # found the copies as "added" and indexed them, and a self-call in a copy
    # then read as a caller.
    from jcodemunch_mcp.storage import IndexStore

    root = tmp_path / "proj"
    root.mkdir()
    (root / "C.java").write_text(
        "public class C {\n    public int file() { return file(); }\n}\n", encoding="utf-8"
    )
    if git:
        _git(root, "init", "-q")
        _git(root, "add", ".")
        _git(root, "commit", "-qm", "one")
    store = str(root / "idx")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=store)["repo"]
    r = check_delete_safe(repo, "file", storage_path=store)
    assert r["verdict"] == "safe_to_delete", r
    owner, name = repo.split("/", 1)
    assert IndexStore(base_path=store).load_index(owner, name).source_files == ["C.java"]


def test_an_edit_that_adds_no_caller_stays_safe_after_the_refresh(tmp_path):
    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "safe_to_delete", r


def _live(result):
    return (result.get("corpus_adequacy") or {}).get("live_tree") or {}


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_an_edit_whose_mtime_is_older_is_still_seen(tmp_path, git):
    """Different, not newer: a restore, an unzip or a copy can keep an older mtime."""
    import os

    src, repo, store = _project(tmp_path, HELPER, git=git)
    p = src / "util.py"
    st = p.stat()
    p.write_text(CALLED, encoding="utf-8")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns - 10_000_000_000))
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] in BLOCKING, r


def test_git_an_edit_that_keeps_the_exact_mtime_is_seen_by_its_content(tmp_path):
    import os

    src, repo, store = _project(tmp_path, HELPER, git=True)
    p = src / "util.py"
    st = p.stat()
    p.write_text(CALLED, encoding="utf-8")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] in BLOCKING, r


def test_no_git_a_size_change_with_the_old_mtime_is_seen(tmp_path):
    import os

    src, repo, store = _project(tmp_path, HELPER, git=False)
    p = src / "util.py"
    st = p.stat()
    p.write_text(CALLED, encoding="utf-8")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] in BLOCKING, r


@pytest.fixture
def small_files(monkeypatch):
    from jcodemunch_mcp import config as _config

    monkeypatch.setitem(_config._GLOBAL_CONFIG, "max_file_size", 200)


PAD = "# pad\n" * 60  # 360 bytes, past a 200-byte cap


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_a_new_caller_too_large_to_index_is_never_certified(tmp_path, small_files, git):
    src, repo, store = _project(tmp_path, HELPER, git=git)
    (src / "big.py").write_text("from util import helper\nprint(helper())\n" + PAD, encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "corpus_inadequate", r
    assert _live(r)["reason"] == "withheld", r
    assert _live(r)["files"] == [{"file": "big.py", "reason": "too_large"}], r


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
def test_a_file_recorded_too_large_and_unchanged_does_not_block(tmp_path, small_files, git):
    """The limit on the rule above: the coverage record already speaks for it,
    so a repo with a permanent large file is not stuck. An edit to it blocks."""
    big = "x = 1\n" + PAD
    src, repo, store = _project(tmp_path, {**HELPER, "big.py": big}, git=git)
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert "live_tree" not in r["corpus_adequacy"], r
    (src / "big.py").write_text(big + "from util import helper\nprint(helper())\n", encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] != "safe_to_delete", r
    assert _live(r)["reason"] == "withheld", r


def test_an_indexed_file_grown_past_the_cap_is_not_current(tmp_path, small_files):
    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "util.py").write_text(HELPER["util.py"] + PAD, encoding="utf-8")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] != "safe_to_delete", r
    assert _live(r)["reason"] == "withheld", r
    assert _live(r)["files"][0]["file"] == "util.py", r


def test_a_re_index_that_does_not_take_the_file_is_not_current(tmp_path, monkeypatch):
    """`success` from the re-index is not proof: the index must hold the file as it is."""
    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_reindex", lambda *a, **k: {"success": True})
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "corpus_inadequate", r
    assert _live(r)["files"] == [{"file": "util.py", "reason": "not_indexed"}], r


def test_cross_repo_uses_are_not_claimed_to_be_live(tmp_path):
    """check_delete_safe also reads other indexed repos; only this repo's tree is checked."""
    src, repo, store = _project(tmp_path, HELPER, git=True)
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] == "safe_to_delete", r
    assert "live_tree" not in r["corpus_adequacy"], r


def test_a_rename_plan_lists_a_file_that_started_using_the_name_since_indexing(tmp_path):
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "consumer.py").write_text("from util import helper\nprint(helper())\n", encoding="utf-8")
    r = plan_refactoring(repo, "helper", "rename", new_name="compute", storage_path=store)
    assert "consumer.py" in {e["file"] for e in r["edits"]}, r


def test_a_rename_plan_over_an_unchecked_tree_is_not_safe(tmp_path, monkeypatch):
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    src, repo, store = _project(tmp_path, HELPER, git=True)
    assert plan_refactoring(repo, "helper", "rename", new_name="compute", storage_path=store)[
        "collision_check"]["safe"] is True
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    r = plan_refactoring(repo, "helper", "rename", new_name="compute", storage_path=store)
    assert r["collision_check"]["safe"] is None, r
    assert any(w.get("reason") == "live_tree_not_current" for w in r["warnings"]), r


def test_a_rename_plan_refuses_a_reserved_word(tmp_path):
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    src, repo, store = _project(tmp_path, HELPER, git=False)
    r = plan_refactoring(repo, "helper", "rename", new_name="class", storage_path=store)
    assert "error" in r and "edits" not in r, r


def test_the_served_call_answers_as_the_tool_does(tmp_path, monkeypatch):
    """The review's reproduction, through the dispatcher."""
    import asyncio
    import json

    from jcodemunch_mcp import server

    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "util.py").write_text(CALLED, encoding="utf-8")
    monkeypatch.setenv("CODE_INDEX_PATH", store)

    async def no_watch(*a, **k):
        return None

    monkeypatch.setattr(server, "_auto_watch_if_needed", no_watch)
    out = asyncio.run(server.call_tool("check_delete_safe", {"repo": repo, "symbol": "helper"}))
    content = out.content if hasattr(out, "content") else out
    text = "\n".join(getattr(c, "text", "") for c in content)
    assert "safe_to_delete" not in text, text
    assert "internal_uses_blocking" in text, text


def test_git_a_file_restored_to_head_after_indexing_is_seen(tmp_path):
    """Git sees no change once a checkout restores a file the index read edited:
    the index holds the edit and the tree holds HEAD."""
    src, repo, store = _project(tmp_path, {"util.py": CALLED}, git=True)
    (src / "util.py").write_text(HELPER["util.py"], encoding="utf-8")
    assert index_folder(str(src), use_ai_summaries=False, storage_path=store)["success"]
    assert check_delete_safe(repo, "helper", storage_path=store)["verdict"] == "safe_to_delete"
    time.sleep(1.1)
    _git(src, "checkout", "--", "util.py")
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] in BLOCKING, r


def test_no_git_a_file_that_is_not_utf8_does_not_read_as_changed_every_call(tmp_path, monkeypatch):
    """Its stored size is of the decoded text, never the bytes on disk."""
    src = tmp_path / "proj"
    src.mkdir()
    (src / "util.py").write_bytes(b"# caf\xe9\ndef helper():\n    return 42\n")
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    calls = []
    real = ror._reindex
    monkeypatch.setattr(ror, "_reindex", lambda *a, **k: calls.append(a) or real(*a, **k))
    assert ror.live_tree_check(repo, store) == {"current": True}
    assert ror.live_tree_check(repo, store) == {"current": True}
    assert calls == [], calls


def test_the_edit_check_says_so_when_the_tree_is_not_current(tmp_path, monkeypatch):
    from jcodemunch_mcp.tools.check_edit_safe import check_edit_safe

    src, repo, store = _project(tmp_path, HELPER, git=True)
    (src / "util.py").write_text("def helper():\n    return 43\n", encoding="utf-8")
    monkeypatch.setattr(ror, "_index_write_locked", lambda *a: True)
    r = check_edit_safe(repo, "helper", storage_path=store)
    assert "no external callers" not in r["recommended_action"], r
    assert "locked" in (r.get("signal_warning") or ""), r


def _tool_answer(tool, repo, store):
    """What each named tool says about `helper` in util.py, as one comparable value."""
    from jcodemunch_mcp.tools.check_edit_safe import check_edit_safe
    from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    if tool == "check_delete_safe":
        return check_delete_safe(repo, "helper", storage_path=store)["verdict"]
    if tool == "check_rename_safe":
        return check_rename_safe(repo, "helper", "compute", storage_path=store)["safe"]
    if tool == "check_edit_safe":
        return check_edit_safe(repo, "helper", storage_path=store)["verdict"]
    if tool == "find_dead_code":
        r = find_dead_code(repo, storage_path=store)
        return "util.py::helper#function" in {x["symbol_id"] for x in r["dead_symbols"]}
    if tool == "get_dead_code_v2":
        r = get_dead_code_v2(repo, min_confidence=0.0, storage_path=store)
        return "helper" in {x["name"] for x in r["dead_symbols"] if x["confidence"] > 0}
    r = plan_refactoring(repo, "helper", "rename", new_name="compute", storage_path=store)
    return sorted(e["file"] for e in r["edits"])


SIX = ["check_delete_safe", "check_rename_safe", "check_edit_safe", "find_dead_code",
       "get_dead_code_v2", "plan_refactoring"]


@pytest.mark.parametrize("git", [True, False], ids=["git", "no_git"])
@pytest.mark.parametrize("tool", SIX)
def test_each_named_tool_answers_from_the_tree(tmp_path, tool, git):
    """The six tools the published text names, git or not: a file added after
    indexing that imports and calls `helper` (and defines `compute`) changes
    each one's answer exactly as a re-index would."""
    files = {**HELPER, "main.py": "print(1)\n"}
    added = "from util import helper\n\ndef compute():\n    return helper()\n\nprint(compute())\n"
    src, repo, store = _project(tmp_path, files, git=git)
    before = _tool_answer(tool, repo, store)
    (src / "main.py").write_text(added, encoding="utf-8")
    live = _tool_answer(tool, repo, store)
    (tmp_path / "ref").mkdir()
    ref_src, ref_repo, ref_store = _project(tmp_path / "ref", {**files, "main.py": added}, git=git)
    assert live == _tool_answer(tool, ref_repo, ref_store), (tool, before, live)
    assert live != before, (tool, before)


# --- 2. a caller on the target's own line --------------------------------


@pytest.mark.parametrize(
    "rel,text,name",
    [
        (
            "App.java",
            "class App { public static void main(String[] args) { helper(); } static void helper() {} }\n",
            "helper",
        ),
        (
            "app.js",
            "function helper() { return 1; } function main() { return helper(); } main();\n",
            "helper",
        ),
        (
            "app.ts",
            "function helper(): number { return 1; } export function main() { return helper(); }\n",
            "helper",
        ),
    ],
    ids=["java", "javascript", "typescript"],
)
def test_a_caller_on_the_targets_own_line_blocks_the_delete(tmp_path, rel, text, name):
    src, repo, store = _project(tmp_path, {rel: text}, git=False)
    r = check_delete_safe(repo, name, storage_path=store)
    assert r["verdict"] != "safe_to_delete", r


ONE_LINE = {
    "java": ("App.java", "class App { public static void main(String[] args) { helper(); } static void helper() {} }\n", "helper"),
    "csharp": ("App.cs", "class App { static void Main() { Helper(); } static void Helper() {} }\n", "Helper"),
    "javascript": ("app.js", "function helper() { return 1; } helper();\n", "helper"),
    "kotlin": ("App.kt", "fun main() { helper() }; fun helper() {}\n", "helper"),
}


@pytest.mark.parametrize("lang", sorted(ONE_LINE))
def test_check_references_counts_a_call_on_a_definitions_line(tmp_path, lang):
    from jcodemunch_mcp.tools.check_references import check_references

    rel, text, name = ONE_LINE[lang]
    src, repo, store = _project(tmp_path, {rel: text}, git=False)
    assert check_references(repo, identifier=name, storage_path=store)["is_referenced"] is True
    assert check_delete_safe(repo, name, storage_path=store)["verdict"] != "safe_to_delete"


def test_check_references_still_hides_a_lone_one_line_definition(tmp_path):
    from jcodemunch_mcp.tools.check_references import check_references

    src, repo, store = _project(
        tmp_path, {"App.java": "class App { public static void main(String[] args) { } static void helper() {} }\n"},
        git=False,
    )
    assert check_references(repo, identifier="helper", storage_path=store)["is_referenced"] is False


def test_a_target_with_no_byte_range_is_not_certified_on_a_shared_line(tmp_path):
    import sqlite3

    from jcodemunch_mcp.storage.sqlite_store import _cache_clear

    rel, text, name = ONE_LINE["java"]
    src, repo, store = _project(tmp_path, {rel: text}, git=False)
    dbs = list((tmp_path / "store").rglob("*.db"))
    assert dbs
    for db in dbs:
        con = sqlite3.connect(db)
        con.execute("UPDATE symbols SET byte_offset = NULL, byte_length = NULL WHERE name = ?", (name,))
        con.commit()
        con.close()
    _cache_clear()
    from jcodemunch_mcp.storage import IndexStore

    owner, nm = repo.split("/", 1)
    sym = next(s for s in IndexStore(base_path=store).load_index(owner, nm).symbols if s["name"] == name)
    assert not sym.get("byte_length"), sym  # the fixture removed what it set out to remove
    assert check_delete_safe(repo, name, storage_path=store)["verdict"] != "safe_to_delete"


def test_a_one_line_class_with_an_unused_helper_stays_safe(tmp_path):
    src, repo, store = _project(
        tmp_path,
        {
            "App.java": "class App { public static void main(String[] args) { System.out.println(1); } static void helper() {} }\n",
        },
        git=False,
    )
    r = check_delete_safe(repo, "helper", storage_path=store)
    assert r["verdict"] not in BLOCKING, r


# --- 3. an invalid new name ----------------------------------------------


@pytest.mark.parametrize("new_name", ["class", "def", "None", "1abc", "foo-bar", "a b", ""])
def test_python_refuses_a_reserved_word_or_invalid_identifier(tmp_path, new_name):
    src, repo, store = _project(tmp_path, HELPER, git=False)
    r = check_rename_safe(repo, "helper", new_name, storage_path=store)
    assert r.get("safe") is not True, r
    assert "error" in r, r


@pytest.mark.parametrize(
    "rel,text,new_name",
    [
        ("App.java", "class App { static void helper() {} }\n", "class"),
        ("app.js", "function helper() { return 1; }\n", "function"),
        ("app.go", "package main\n\nfunc helper() int { return 1 }\n", "func"),
    ],
    ids=["java", "javascript", "go"],
)
def test_other_languages_refuse_their_reserved_words(tmp_path, rel, text, new_name):
    src, repo, store = _project(tmp_path, {rel: text}, git=False)
    r = check_rename_safe(repo, "helper", new_name, storage_path=store)
    assert "error" in r, r


@pytest.mark.parametrize(
    "rel,text,words",
    [
        ("app.ts", "export function helper(): number { return 1; }\n", ["class", "enum"]),
        ("app.rs", "fn helper() -> i32 { 1 }\n", ["fn", "impl", "match"]),
        ("App.cs", "class App { static int helper() { return 1; } }\n", ["namespace", "int"]),
    ],
    ids=["typescript", "rust", "csharp"],
)
def test_more_languages_refuse_their_reserved_words(tmp_path, rel, text, words):
    src, repo, store = _project(tmp_path, {rel: text}, git=False)
    for word in words:
        r = check_rename_safe(repo, "helper", word, storage_path=store)
        assert "error" in r and word in r["error"], (word, r)
    assert "error" in check_rename_safe(repo, "helper", "x.y", storage_path=store)


@pytest.mark.parametrize("name", ["match", "type", "print", "self"])
def test_python_soft_keywords_and_builtins_are_valid_names(tmp_path, name):
    src, repo, store = _project(tmp_path, HELPER, git=False)
    r = check_rename_safe(repo, "helper", name, storage_path=store)
    assert "error" not in r and r["name_validity"] == "valid", r


def test_a_valid_name_is_checked_and_still_safe(tmp_path):
    src, repo, store = _project(tmp_path, HELPER, git=False)
    r = check_rename_safe(repo, "helper", "compute", storage_path=store)
    assert r["safe"] is True, r
    assert r["name_validity"] == "valid", r
    # A soft keyword is a valid Python identifier.
    r = check_rename_safe(repo, "helper", "match", storage_path=store)
    assert r["safe"] is True, r


def test_a_language_with_no_rules_claims_only_no_collision(tmp_path):
    src, repo, store = _project(
        tmp_path, {"helper.lua": "local function helper()\n  return 1\nend\n"}, git=False
    )
    r = check_rename_safe(repo, "helper", "end", storage_path=store)
    assert r.get("name_validity") == "not_checked", r
