"""The watcher's hash cache is built without hydrating a symbol (#1628, @mmashwani).

`_watch_single`'s `_build_hash_cache` read `file_hashes` and `source_root`
through `store.load_index`, which decodes every symbol row, although both are
meta fields a selective view copies exactly (`storage/selective.py`
`EXACT_FIELDS`). The reporter measured 0.583 s / 358 MiB against 0.096 s /
55 MiB on an 85.2 MiB index. `_stored_git_head` in the same module already
asked the selective view first. The property here: in `watcher.py`, every
`load_index` call is the fallback of an `open_selective` call in the same
function, inside an `if <view> is None:` fallback, so the next per-event read
inherits the cheap path.
"""

from __future__ import annotations

import ast
import inspect

import pytest

from jcodemunch_mcp import watcher
from jcodemunch_mcp.storage import sqlite_store
from jcodemunch_mcp.storage.sqlite_store import SQLiteIndexStore
from jcodemunch_mcp.tools.index_folder import index_folder


def _indexed(tmp_path):
    repo, store_dir = tmp_path / "repo", tmp_path / "store"
    repo.mkdir()
    (repo / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (repo / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    r = index_folder(path=str(repo), use_ai_summaries=False, storage_path=str(store_dir))
    assert r.get("success"), r
    store = SQLiteIndexStore(base_path=str(store_dir))
    owner, name = store.list_repos()[0]["repo"].split("/", 1)
    return store, owner, name


def test_the_hash_basis_is_read_from_a_selective_view(tmp_path, monkeypatch):
    store, owner, name = _indexed(tmp_path)
    full = store.load_index(owner, name)
    sqlite_store._cache_clear()

    opened = []
    real_open = store.open_selective

    def spy_open(*a, **kw):
        view = real_open(*a, **kw)
        opened.append(view)
        return view

    def no_full_load(*a, **kw):
        raise AssertionError("load_index hydrated the index to read two meta fields")

    monkeypatch.setattr(store, "open_selective", spy_open)
    monkeypatch.setattr(store, "load_index", no_full_load)

    basis = watcher._stored_hash_basis(store, owner, name)
    assert basis is not None
    hashes, source_root = basis
    assert hashes == dict(full.file_hashes)
    assert source_root == (full.source_root or "")
    assert opened and opened[0] is not None
    assert opened[0].promoted is False


def test_the_hash_basis_falls_back_to_a_full_load(tmp_path, monkeypatch):
    store, owner, name = _indexed(tmp_path)
    full = store.load_index(owner, name)
    monkeypatch.setattr(store, "open_selective", lambda *a, **kw: None)
    hashes, source_root = watcher._stored_hash_basis(store, owner, name)
    assert hashes == dict(full.file_hashes)
    assert source_root == (full.source_root or "")


def test_no_index_reads_as_none(tmp_path):
    store = SQLiteIndexStore(base_path=str(tmp_path / "empty"))
    assert watcher._stored_hash_basis(store, "local", "nothing-here") is None


def _is_none_test(test) -> bool:
    """`x is None` (the shape a selective-view fallback takes)."""
    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _unguarded_full_loads(source: str) -> list[str]:
    """Functions with a `load_index` call that is not the fallback of an
    `open_selective` call: the function must call `open_selective`, and every
    `load_index` call must sit inside an `if <x> is None:` body. Nested
    functions are their own scope."""
    tree = ast.parse(source)
    found = []

    def calls(fn, attr):
        """(call, guarded) for each call of `attr` in fn's own body."""
        out = []
        stack = [(n, False) for n in fn.body]
        while stack:
            node, guarded = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == attr:
                out.append((node, guarded))
            if isinstance(node, ast.If) and _is_none_test(node.test):
                stack.extend((n, True) for n in node.body)
                stack.extend((n, guarded) for n in node.orelse)
                stack.append((node.test, guarded))
                continue
            stack.extend((c, guarded) for c in ast.iter_child_nodes(node))
        return out

    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            loads = calls(fn, "load_index")
            if loads and (not calls(fn, "open_selective") or not all(g for _, g in loads)):
                found.append(fn.name)
    return sorted(found)


def test_every_watcher_full_load_is_a_selective_fallback():
    assert _unguarded_full_loads(inspect.getsource(watcher)) == []


@pytest.mark.parametrize(
    "src,expected",
    [
        ("def f(s):\n    return s.load_index('o', 'n')\n", ["f"]),
        (
            "def f(s):\n    v = s.open_selective('o', 'n')\n"
            "    if v is None:\n        v = s.load_index('o', 'n')\n    return v\n",
            [],
        ),
        (
            "def f(s):\n    v = s.open_selective('o', 'n')\n    return s.load_index('o', 'n')\n",
            ["f"],
        ),
        (
            "def f(s):\n    v = s.open_selective('o', 'n')\n"
            "    if v is None:\n        pass\n    else:\n        v = s.load_index('o', 'n')\n",
            ["f"],
        ),
        (
            "def outer(s):\n    v = s.open_selective('o', 'n')\n"
            "    if v is None:\n        v = s.load_index('o', 'n')\n"
            "    def inner():\n        return s.load_index('o', 'n')\n",
            ["inner"],
        ),
    ],
    ids=["bare", "fallback", "unconditional-after-view", "else-branch", "nested-scope"],
)
def test_the_ratchet_sees_a_bare_full_load(src, expected):
    # Non-vacuity: the reported shape (a closure calling load_index alone) is named.
    assert _unguarded_full_loads(src) == expected
