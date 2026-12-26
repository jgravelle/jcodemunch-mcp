"""Our rows never go into an index a newer version made (a higher ``index_version``).

A load has always refused such an index, but a process that loaded before the
newer version rebuilt it goes on from memory. A watcher that was already
running wrote its own rows into the rebuilt index, which kept saying it was the
newer version's, so nobody parsed those files again. The watcher's own first
pass and its retries did worse: they replaced the index without being asked.

A full index that somebody asks for does replace it, and then nothing of the
newer version may be left: not a row, not a value in a column we do not know.
A watcher that is still running goes on after that.
"""

import ast
import asyncio
import importlib
import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from jcodemunch_mcp.reindex_state import WatcherChange, get_reindex_status
from jcodemunch_mcp.runtime.diagnostics_ingest import ingest_diagnostics_file
from jcodemunch_mcp.runtime.ingest import ingest_otel_file
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage.embedding_store import EmbeddingStore
from jcodemunch_mcp.storage.generation import NEWER_FORMAT, NewerIndexFormat
from jcodemunch_mcp.storage.index_store import INDEX_VERSION
from jcodemunch_mcp.tools import refresh
from jcodemunch_mcp.tools.index_file import index_file
from jcodemunch_mcp.tools.index_folder import index_folder

SRC = Path(__file__).resolve().parent.parent / "src" / "jcodemunch_mcp"


@pytest.fixture
def made(tmp_path):
    """A small indexed project whose rows say who wrote them."""
    root = tmp_path / "proj"
    root.mkdir()
    for n in "ab":
        (root / f"{n}.py").write_text(f"def {n}_one():\n    return 1\n", encoding="utf-8")
    storage = str(tmp_path / "store")
    out = index_folder(str(root), use_ai_summaries=False, storage_path=storage)
    assert out["success"], out
    store = IndexStore(base_path=storage)
    owner, name = out["repo"].split("/", 1)
    return SimpleNamespace(
        root=root, storage=storage, repo=out["repo"], store=store, owner=owner, name=name,
        db=store._sqlite._db_path(owner, name), index=store.load_index(owner, name),
    )


def _sql(db, *statements):
    conn = sqlite3.connect(str(db))
    try:
        for s in statements:
            conn.execute(s)
        conn.commit()
    finally:
        conn.close()


def _set_format(made, version):
    _sql(made.db, f"UPDATE meta SET value = '{version}' WHERE key = 'index_version'")


def _newer_version_rebuilds(made):
    _sql(
        made.db, "UPDATE symbols SET summary = 'NEWER'",
        "ALTER TABLE files ADD COLUMN newer_mark TEXT", "UPDATE files SET newer_mark = 'NEWER'",
        "ALTER TABLE branch_deltas ADD COLUMN newer_mark TEXT",
        "INSERT INTO branch_deltas (branch, file, action, newer_mark) VALUES ('topic', 'a.py', 'NEWER', 'NEWER')",
        "INSERT INTO branch_meta (branch, git_head) VALUES ('topic', 'NEWER')",
        "INSERT INTO meta VALUES ('newer_pass_done', 'NEWER')",
        "CREATE TABLE \"newer \"\"own\" (v TEXT)", "INSERT INTO \"newer \"\"own\" VALUES ('NEWER')",
        "INSERT INTO runtime_calls (symbol_id, source) VALUES ('NEWER', 'otel')",
    )
    _set_format(made, INDEX_VERSION + 1)


def _contents(made):
    """Every row of every table, and every stored copy of a file."""
    conn = sqlite3.connect(str(made.db))
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        rows = {t: sorted(map(repr, conn.execute('SELECT * FROM "' + t.replace('"', '""') + '"'))) for t in tables}
    finally:
        conn.close()
    copies = made.store._content_dir(made.owner, made.name)
    return {t: r for t, r in rows.items() if r}, {
        p.relative_to(copies).as_posix(): p.read_bytes() for p in copies.rglob("*") if p.is_file()}


def _writers(made, tmp_path):
    s, o, n = made.store, made.owner, made.name
    emb = EmbeddingStore(made.db)
    trace = tmp_path / "trace.json"
    where = [("code.filepath", {"stringValue": "a.py"}), ("code.lineno", {"intValue": "1"}),
             ("code.function", {"stringValue": "a_one"})]
    span = {"name": "x", "startTimeUnixNano": "1", "endTimeUnixNano": "2",
            "attributes": [{"key": k, "value": v} for k, v in where]}
    trace.write_text(json.dumps({"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [
        {"scope": {"name": "t"}, "spans": [span]}]}]}), encoding="utf-8")
    checks = tmp_path / "tsc.txt"
    checks.write_text("a.py(1,1): error TS1005: Wrong\n", encoding="utf-8")
    sym = made.index.symbols[0]
    files = {"a.py": "def a_two(): pass\n"}
    delta = dict(changed_files=["a.py"], new_files=[], deleted_files=["b.py"], new_symbols=[], raw_files=files)
    return {
        "save_branch_delta": lambda: s.save_branch_delta(o, n, "topic", **delta),
        "delete_branch_delta": lambda: s._sqlite.delete_branch_delta(o, n, "topic"),
        "record_folder": lambda: s.record_folder(o, n, "elsewhere", "elsewhere"),
        "update_symbol_summaries": lambda: s.update_symbol_summaries(
            o, n, {sym["id"]: ("mine", sym.get("content_hash", ""))}),
        "set_coverage": lambda: s._sqlite.set_coverage(o, n, {"mine": 1}),
        "set_file_cap_status": lambda: s._sqlite.set_file_cap_status(o, n, {"mine": 1}),
        "stamp_parser_generation": lambda: s._sqlite.stamp_parser_generation(o, n, 10_000),
        "_settle": lambda: s._sqlite._settle(made.db, ([("mine", 1, "a.py")], None, None)),
        "embeddings.set_many": lambda: emb.set_many({sym["id"]: [1.0, 2.0]}),
        "embeddings.set_dimension": lambda: emb.set_dimension(2, "mine"),
        "embeddings.set_task_type": lambda: emb.set_task_type("mine"),
        "embeddings.delete_many": lambda: emb.delete_many(["kept"]),
        "embeddings.clear": lambda: emb.clear(),
        "embeddings.drop_orphan_stamp": lambda: emb.drop_orphan_stamp(),
        "trace": lambda: ingest_otel_file(db_path=str(made.db), file_path=str(trace)),
        "diagnostics": lambda: ingest_diagnostics_file(db_path=str(made.db), file_path=str(checks), fmt="tsc"),
        # Last: these two remove the symbols the others write about.
        "incremental_save": lambda: s.incremental_save(o, n, **delta),
        "save_index": lambda: s.save_index(o, n, ["a.py"], [], files),
    }


#: These answer "not written" instead of raising: best-effort records, and the
#: last step of a save that is already committed.
QUIET = {"set_coverage", "set_file_cap_status", "stamp_parser_generation", "_settle"}


def test_no_writer_changes_an_index_a_newer_version_made(made, tmp_path):
    EmbeddingStore(made.db).set_many({"kept": [1.0, 2.0]})
    _newer_version_rebuilds(made)
    before = _contents(made)
    for label, write in _writers(made, tmp_path).items():
        if label in QUIET:
            assert not write(), label
        else:
            with pytest.raises(NewerIndexFormat):
                write()
                pytest.fail(f"{label} did not refuse")
        assert _contents(made) == before, label


def test_the_same_writers_do_write_our_own_format(made, tmp_path):
    """Else the test above would pass on writers that never write.

    Not compared: a call whose only effect here is to delete nothing.
    """
    nothing_to_do = {"record_folder", "embeddings.drop_orphan_stamp"}
    for label, write in _writers(made, tmp_path).items():
        if label == "embeddings.delete_many":
            EmbeddingStore(made.db).set_many({"kept": [1.0, 2.0]})
        before = _contents(made)
        write()
        assert label in nothing_to_do or _contents(made) != before, label


def test_a_partial_or_unasked_run_refuses_says_what_to_do_and_touches_nothing(made):
    _newer_version_rebuilds(made)
    before = _contents(made)
    (made.root / "a.py").write_text("def a_two():\n    return 2\n", encoding="utf-8")
    kw = dict(use_ai_summaries=False, storage_path=made.storage)
    for out in (
        index_folder(str(made.root), replace_newer=False, **kw),
        index_folder(str(made.root), replace_newer=False, incremental=False, **kw),
        index_folder(str(made.root), paths=["a.py"], **kw),
        index_folder(str(made.root), paths=["a.py"], incremental=False, **kw),
        index_folder(str(made.root), changed_paths=[WatcherChange("modified", str(made.root / "a.py"), "")], **kw),
        index_file(str(made.root / "a.py"), **kw),
        refresh.run(str(made.root), storage_path=made.storage),
    ):
        assert out["success"] is False and out["skipped"] == NEWER_FORMAT, out
        assert "newer version" in out["error"] and "index_folder" in out["error"], out
    assert _contents(made) == before


def test_a_rebuild_during_a_run_is_refused_at_the_save(made, monkeypatch):
    """The early check passed; only the check inside the save can see it."""


    monkeypatch.setattr(IndexStore, "newer_format_error", lambda *a: None)
    _newer_version_rebuilds(made)
    rows = _contents(made)[0]
    (made.root / "a.py").write_text("def a_two():\n    return 2\n", encoding="utf-8")
    out = index_folder(str(made.root), use_ai_summaries=False, storage_path=made.storage, replace_newer=False)
    assert out["success"] is False and out["skipped"] == NEWER_FORMAT, out
    assert _contents(made)[0] == rows


def test_a_leftover_json_index_does_not_replace_it(made):
    json_path = Path(made.storage) / (made.db.stem + ".json")
    json_path.write_text(json.dumps({
        "repo": made.repo, "owner": made.owner, "name": made.name, "index_version": 3,
        "indexed_at": "2025-01-01T00:00:00", "source_files": ["old.py"], "symbols": [],
        "languages": {}, "file_hashes": {"old.py": "x"},
    }), encoding="utf-8")
    _newer_version_rebuilds(made)
    before = _contents(made)
    made.store.load_index(made.owner, made.name)
    made.store.list_repos()
    assert _contents(made) == before


@pytest.mark.parametrize("version", [INDEX_VERSION, INDEX_VERSION - 1])
def test_our_format_and_older_ones_are_written_as_before(made, version):
    _set_format(made, version)
    (made.root / "a.py").write_text("def a_two():\n    return 2\n", encoding="utf-8")
    out = index_folder(str(made.root), use_ai_summaries=False, storage_path=made.storage)
    assert out["success"] and "skipped" not in out, out
    names = {s["name"] for s in made.store.load_index(made.owner, made.name).symbols}
    assert names == {"a_two", "b_one"}


def _layout(db):
    conn = sqlite3.connect(str(db))
    try:
        return {r[0]: [c[1] for c in conn.execute('PRAGMA table_info("' + r[0].replace('"', '""') + '")')]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


@pytest.mark.parametrize("incremental", [True, False])
def test_a_full_index_somebody_asked_for_replaces_all_of_it(made, tmp_path, incremental):
    EmbeddingStore(made.db).set_many({"NEWER": [1.0, 2.0]})
    EmbeddingStore(made.db).set_dimension(2, "NEWER")
    _newer_version_rebuilds(made)
    out = index_folder(
        str(made.root), use_ai_summaries=False, storage_path=made.storage, incremental=incremental)
    assert out["success"] and out["symbol_count"] == 2, out
    assert sum("newer version" in w for w in out["warnings"]) == 1, out["warnings"]
    rows = _contents(made)[0]
    assert "NEWER" not in repr(rows), rows
    assert f"('index_version', '{INDEX_VERSION}')" in rows["meta"]
    # The columns stay and are empty: the newer version reads that as "an
    # older version rebuilt this index".
    layout = _layout(made.db)
    assert layout["files"][-1] == layout["branch_deltas"][-1] == "newer_mark"
    assert len(rows["files"]) == 2 and all(r.endswith("None)") for r in rows["files"]), rows["files"]

    # The same tables, row for row, as a first index in a new folder.
    fresh_store = str(tmp_path / "fresh")
    fresh = index_folder(str(made.root), use_ai_summaries=False, storage_path=fresh_store)
    other = SimpleNamespace(db=IndexStore(base_path=fresh_store)._sqlite._db_path(*fresh["repo"].split("/", 1)))
    other.store, (other.owner, other.name) = IndexStore(base_path=fresh_store), fresh["repo"].split("/", 1)
    expected = _contents(other)[0]
    assert set(rows) == set(expected)
    assert rows["symbols"] == expected["symbols"]
    keys = [{r.split("'")[1] for r in side["meta"]} for side in (rows, expected)]
    assert keys[0] == keys[1]


#: Search tables a newer version might keep, and what fills them.
SEARCH_TABLES = {
    "plain": ["CREATE VIRTUAL TABLE \"s f\" USING fts5(name)", "INSERT INTO \"s f\" VALUES ('NEWER')"],
    "filled by a trigger": [
        "CREATE VIRTUAL TABLE sf USING fts5(name)",
        "CREATE TRIGGER sft AFTER INSERT ON symbols BEGIN INSERT INTO sf VALUES (new.name); END"],
    "over our rows": [
        "CREATE VIRTUAL TABLE sf USING fts5(name, content='symbols', content_rowid='rowid')",
        "INSERT INTO sf(sf) VALUES ('rebuild')",
        "CREATE TRIGGER sfd AFTER DELETE ON symbols BEGIN "
        "INSERT INTO sf(sf, rowid, name) VALUES ('delete', old.rowid, old.name); END"],
    "without content": ["CREATE VIRTUAL TABLE sf USING fts5(name, content='')",
                        "INSERT INTO sf(rowid, name) VALUES (1, 'NEWER')"],
}


@pytest.mark.parametrize("shape", SEARCH_TABLES)
def test_a_search_table_of_the_newer_version_does_not_break_the_rebuild(made, shape):
    """Deleting rows from the tables behind one corrupts it, and its triggers
    run on our writes: the rebuild failed, or every later one did."""
    try:
        _sql(made.db, *SEARCH_TABLES[shape])
    except sqlite3.OperationalError as exc:
        assert "fts5" in str(exc), exc
        return  # this build has no full-text search, so it cannot hold one
    _newer_version_rebuilds(made)
    kw = dict(use_ai_summaries=False, storage_path=made.storage, incremental=False)
    for n in (1, 2):
        out = index_folder(str(made.root), **kw)
        assert out["success"] and out["symbol_count"] == 2, (n, out)
    conn = sqlite3.connect(str(made.db))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 's%f%' AND name NOT LIKE '%sym%' "
                                "AND name NOT LIKE '%files%' AND name NOT LIKE '%scip%'").fetchall()
    finally:
        conn.close()


def test_a_package_index_is_a_whole_one_and_replaces(made):
    """`index_dependency` names every file of its snapshot in ``paths``."""
    _newer_version_rebuilds(made)
    out = index_folder(str(made.root), paths=["a.py", "b.py"], replace_newer=True,
                       use_ai_summaries=False, storage_path=made.storage)
    assert out["success"], out
    assert "NEWER" not in repr(_contents(made)[0])
    tree = ast.parse((SRC / "tools" / "index_dependency.py").read_text(encoding="utf-8"))
    call = next(c for c in ast.walk(tree) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "index_folder")
    assert any(k.arg == "replace_newer" and k.value.value is True for k in call.keywords)


def test_a_full_rebuild_that_fails_leaves_the_newer_index(made, monkeypatch):
    _newer_version_rebuilds(made)
    rows = _contents(made)[0]

    def broken(self, conn, index):
        raise RuntimeError("stopped half way")

    monkeypatch.setattr(type(made.store._sqlite), "_write_meta", broken)
    out = index_folder(str(made.root), use_ai_summaries=False, storage_path=made.storage)
    assert out["success"] is False, out
    assert _contents(made)[0] == rows


@pytest.mark.parametrize("left", ["nothing", "an empty file", "a file without tables"])
def test_an_index_another_process_deleted_can_be_made_again(made, left):
    """This process still thought its tables were there: "no such table: meta"."""
    for p in Path(made.storage).glob(made.db.name + "*"):
        p.unlink()
    if left == "an empty file":
        made.db.write_bytes(b"")
    elif left == "a file without tables":
        _sql(made.db, "PRAGMA journal_mode = WAL")
        assert made.db.stat().st_size
    out = index_folder(str(made.root), use_ai_summaries=False, storage_path=made.storage)
    assert out["success"] and out["symbol_count"] == 2, out


@pytest.mark.parametrize("by_hand", ["index_folder", "deleted"])
@pytest.mark.parametrize("caller_indexed", [True, False])
def test_the_watcher_says_it_once_and_goes_on_when_it_can(made, monkeypatch, caplog, caller_indexed, by_hand):
    watcher = importlib.import_module("jcodemunch_mcp.watcher")
    calls, said, seen = [], [], []
    inner = watcher.index_folder

    def recording(**kwargs):
        calls.append(kwargs)
        return inner(**kwargs)

    def edit(n):
        (made.root / "a.py").write_text(f"def a_{n}():\n    return {n}\n", encoding="utf-8")
        from watchfiles import Change

        return {(Change.modified, str(made.root / "a.py"))}

    done = asyncio.Event()

    async def events(*args, **kwargs):
        if not caller_indexed:
            seen.append(len(calls))
        for n in (2, 3, 4):
            yield edit(n)
            yield set()
        seen.append(len(calls))
        status = get_reindex_status(made.repo)
        seen.append((status.get("index_stale"), status.get("reindex_error"), status.get("reindex_retry_at")))
        seen.append(_contents(made) == before)
        # The person goes back to this version, and edits after that.
        if by_hand == "index_folder":
            assert inner(str(made.root), use_ai_summaries=False, storage_path=made.storage)["success"]
        else:
            for p in Path(made.storage).glob(made.db.name + "*"):
                p.unlink()
        (made.root / "b.py").write_text("def b_two():\n    return 2\n", encoding="utf-8")
        yield edit(5)
        done.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(watcher, "index_folder", recording)
    monkeypatch.setattr(watcher, "_safe_awatch", events)
    monkeypatch.setattr(watcher, "_watcher_output", lambda msg, **kw: said.append(msg))
    _newer_version_rebuilds(made)
    before = _contents(made)

    async def scenario():
        task = asyncio.create_task(watcher._watch_single(
            str(made.root), 200, False, made.storage, None, False,
            skip_initial_index=caller_indexed, quiet=True, context_providers=False))
        waiter = asyncio.create_task(done.wait())
        finished, _ = await asyncio.wait({task, waiter}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        assert waiter in finished, (said, task.done() and task.exception())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())

    if not caller_indexed:
        assert seen.pop(0) == 1, "the initial index"
    attempts, (stale, error, retry_at), untouched = seen
    assert attempts == 1, "three edits, one refused attempt"
    assert stale and "newer version" in (error or "") and retry_at is None, seen
    assert untouched
    assert sum("newer version" in m for m in said) == 1, said
    names = {s["name"] for s in made.store.load_index(made.owner, made.name).symbols}
    assert names == {"a_5", "b_two"}


def test_an_edit_during_the_rebuild_is_not_lost_and_the_error_goes(made, monkeypatch):
    """The watcher hears of that edit once, while the index is still newer."""
    watcher = importlib.import_module("jcodemunch_mcp.watcher")
    from watchfiles import Change

    seen, checks = {}, []
    done = asyncio.Event()
    asked = IndexStore.newer_format_error
    monkeypatch.setattr(IndexStore, "newer_format_error", lambda self, *a: checks.append(1) or asked(self, *a))

    async def events(*args, **kwargs):
        (made.root / "a.py").write_text("def a_two():\n    return 2\n", encoding="utf-8")
        yield {(Change.modified, str(made.root / "a.py"))}
        # The person's full index reads the tree; then an edit; then it saves.
        out = index_folder(str(made.root), use_ai_summaries=False, storage_path=made.storage)
        assert out["success"], out
        _set_format(made, INDEX_VERSION + 1)
        (made.root / "a.py").write_text("def a_three():\n    return 33\n", encoding="utf-8")
        yield {(Change.modified, str(made.root / "a.py"))}
        before = len(checks)
        for _ in range(5):
            yield set()
        seen["checks while nothing moved"] = len(checks) - before
        _set_format(made, INDEX_VERSION)
        yield set()
        yield set()
        seen["error"] = get_reindex_status(made.repo).get("reindex_error")
        done.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(watcher, "_safe_awatch", events)
    _newer_version_rebuilds(made)

    async def scenario():
        task = asyncio.create_task(watcher._watch_single(
            str(made.root), 200, False, made.storage, None, False,
            skip_initial_index=True, quiet=True, context_providers=False))
        waiter = asyncio.create_task(done.wait())
        finished, _ = await asyncio.wait({task, waiter}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        assert waiter in finished, task.done() and task.exception()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    names = {s["name"] for s in made.store.load_index(made.owner, made.name).symbols}
    assert names == {"a_three", "b_one"}
    assert seen == {"checks while nothing moved": 0, "error": None}


#: Functions that open a database of their own and write it, and why the check
#: does not belong there.
NOT_AN_INDEX_SAVE = {
    ("cli/install_pack.py", "_clear_builder_paths"),  # the pack file it has just installed
    ("org/store.py", "record_seat_report"),
    ("parser/parse_cache.py", "cached_parse_file"),
    ("storage/text_filter.py", "store_rows"),
    ("storage/text_filter.py", "forget"),
    ("storage/token_tracker.py", "_persist_session_yield_locked"),
    ("storage/token_tracker.py", "record_ranking_event"),
    ("storage/token_tracker.py", "_persist_perf_locked"),
}


def _writers_without_the_check(tree):
    """Functions that write SQL on a connection nobody handed them, unchecked."""
    found = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any("conn" in a.arg for a in fn.args.args):
            continue  # the function that opened the connection is the writer
        writes = any(
            isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.args
            and c.func.attr in ("execute", "executemany", "executescript")
            and any(
                isinstance(k, ast.Constant) and isinstance(k.value, str)
                and k.value.lstrip().upper().startswith(("INSERT ", "UPDATE ", "DELETE FROM"))
                for k in ast.walk(c.args[0]))
            for c in ast.walk(fn))
        checks = any(
            isinstance(c, ast.Call) and getattr(c.func, "id", getattr(c.func, "attr", ""))
            in ("refuse_newer_format", "newer_format") for c in ast.walk(fn))
        if writes and not checks:
            found.add(fn.name)
    return found


def test_every_automatic_run_says_nobody_asked_for_it():
    tree = ast.parse((SRC / "watcher.py").read_text(encoding="utf-8"))
    runs = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
            and any(getattr(a, "id", "") == "index_folder" for a in [c.func, *c.args])]
    assert len(runs) >= 5
    for c in runs:
        assert any(k.arg == "replace_newer" and k.value.value is False for k in c.keywords), c.lineno


def test_every_function_that_writes_an_index_asks_first():
    found = {
        (p.relative_to(SRC).as_posix(), name)
        for p in SRC.rglob("*.py")
        for name in _writers_without_the_check(ast.parse(p.read_text(encoding="utf-8")))
    }
    assert found == NOT_AN_INDEX_SAVE


def test_the_scan_sees_a_writer_that_lost_the_check():
    text = (SRC / "storage" / "sqlite_store.py").read_text(encoding="utf-8")
    assert _writers_without_the_check(ast.parse(text)) == set()
    lost = _writers_without_the_check(ast.parse(text.replace("refuse_newer_format(conn)", "pass")))
    assert {"_incremental_save_locked", "update_symbol_summaries", "set_coverage"} <= lost
