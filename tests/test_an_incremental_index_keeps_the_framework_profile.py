"""An incremental index keeps the framework profile (L-442).

The full pass merges ``profile_to_meta(...)`` -- the ``framework_profile`` key,
which carries a framework's entry-point patterns -- into ``context_metadata``.
Every incremental writer (``index_folder``'s two incremental passes,
``index_file``, which the reindex hook and ``register_edit`` run after an
edit) built its metadata from the context providers that ran on the delta,
and ``incremental_save`` REPLACED the stored ``context_metadata`` with any dict
it was given. So one edit removed the profile, ``entry_point_spec`` found no
declaration, and a Next.js repository's route handlers and pages read dead:
#562 again, reached through the incremental path. Found by jcm-v2 (v2 row 65).

The fix is in ``incremental_save``, which now merges the caller's dict over
the stored one, so every writer inherits it. Every assertion is written against
a Next.js layout on disk after a real edit and a real re-index, through each
writer, never against the profile constant.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder

_HANDLER = (
    "import { query } from '../../../lib/db';" + chr(10) +
    "export async function GET() { return Response.json({ n: query() }) }" + chr(10)
)


def _profile(repo_id: str, storage: str):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools._utils import resolve_repo

    owner, name = resolve_repo(repo_id, storage)
    index = IndexStore(base_path=storage).load_index(owner, name)
    return (getattr(index, "context_metadata", None) or {}).get("framework_profile")


def _dead_files(repo_id: str, storage: str) -> set[str]:
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    out = find_dead_code(repo_id, storage_path=storage, min_confidence=0.0)
    return {row["file"] for row in out.get("dead_files", [])}


@pytest.fixture
def next_repo(tmp_path) -> tuple[str, str, Path]:
    root = tmp_path / "next_app"
    root.mkdir()
    (root / "package.json").write_text(
        '{"name":"app","dependencies":{"next":"14.2.0","react":"18.3.0"}}\n',
        encoding="utf-8",
    )
    (root / "next.config.js").write_text("module.exports = {}\n", encoding="utf-8")
    for name in ("users", "orders", "health"):
        d = root / "src" / "app" / "api" / name
        d.mkdir(parents=True)
        (d / "route.ts").write_text(_HANDLER, encoding="utf-8")
    (root / "src" / "app" / "page.tsx").write_text(
        "export default function Page() { return null }\n", encoding="utf-8"
    )
    (root / "src" / "lib").mkdir(parents=True)
    (root / "src" / "lib" / "db.ts").write_text(
        "export function query() { return 1 }\n", encoding="utf-8"
    )
    storage = str(tmp_path / "store")
    result = index_folder(str(root), use_ai_summaries=False, storage_path=storage)
    return result["repo"], storage, root


def _edit_and_reindex(root: Path, storage: str) -> dict:
    db = root / "src" / "lib" / "db.ts"
    db.write_text("export function query() { return 2 }\n", encoding="utf-8")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)


def test_the_full_index_detects_next(next_repo):
    """Non-vacuity: without detection the assertions below pass trivially."""
    repo_id, storage, _ = next_repo
    block = _profile(repo_id, storage)
    assert block and block["name"] == "next"


def test_one_edit_and_an_incremental_index_keep_the_profile(next_repo):
    repo_id, storage, root = next_repo
    result = _edit_and_reindex(root, storage)
    assert result.get("incremental") is True, result  # the path under test ran
    block = _profile(repo_id, storage)
    assert block, "the incremental index dropped framework_profile"
    assert block["name"] == "next"


def test_route_handlers_and_pages_stay_live_after_an_incremental_index(next_repo):
    repo_id, storage, root = next_repo
    _edit_and_reindex(root, storage)
    dead = _dead_files(repo_id, storage)
    assert not {f for f in dead if f.endswith(("route.ts", "page.tsx"))}, sorted(dead)


def _stored_meta(repo_id: str, storage: str) -> dict:
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools._utils import resolve_repo

    owner, name = resolve_repo(repo_id, storage)
    return getattr(IndexStore(base_path=storage).load_index(owner, name), "context_metadata", None) or {}


def test_an_incremental_index_keeps_the_lsp_edges_a_full_pass_stored(tmp_path, monkeypatch):
    """The same replace-the-whole-dict save dropped every key only a full pass
    writes, not just the profile. LSP edges are the other one: written by a full
    pass with LSP on, read by the call graph, and lost to the next incremental
    pass that did not recompute them."""
    from jcodemunch_mcp.enrichment import lsp_bridge

    edge = {"caller": "src/app/api/users/route.ts::GET", "callee": "src/lib/db.ts::query", "source": "lsp"}
    monkeypatch.setattr(lsp_bridge, "is_lsp_enabled", lambda repo=None: True)
    monkeypatch.setattr(lsp_bridge, "enrich_call_graph_with_lsp", lambda **kw: [edge])
    monkeypatch.setattr(lsp_bridge, "enrich_dispatch_edges", lambda **kw: [])

    root = tmp_path / "next_app"
    (root / "src" / "app" / "api" / "users").mkdir(parents=True)
    (root / "package.json").write_text('{"name":"app","dependencies":{"next":"14.2.0"}}\n', encoding="utf-8")
    (root / "next.config.js").write_text("module.exports = {}\n", encoding="utf-8")
    (root / "src" / "app" / "api" / "users" / "route.ts").write_text(_HANDLER, encoding="utf-8")
    (root / "src" / "lib").mkdir(parents=True)
    (root / "src" / "lib" / "db.ts").write_text("export function query() { return 1 }\n", encoding="utf-8")
    storage = str(tmp_path / "store")
    repo_id = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    assert _stored_meta(repo_id, storage).get("lsp_edges") == [edge]  # non-vacuity

    monkeypatch.setattr(lsp_bridge, "is_lsp_enabled", lambda repo=None: False)
    result = _edit_and_reindex(root, storage)
    assert result.get("incremental") is True, result
    assert _stored_meta(repo_id, storage).get("lsp_edges") == [edge]


def test_index_file_after_an_edit_keeps_the_profile(next_repo):
    """The default edit path: the reindex hook and ``register_edit`` both run
    ``index_file`` on the edited file, never ``index_folder``."""
    from jcodemunch_mcp.tools.index_file import index_file

    repo_id, storage, root = next_repo
    db = root / "src" / "lib" / "db.ts"
    db.write_text("export function query() { return 3 }\n", encoding="utf-8")
    out = index_file(str(db), use_ai_summaries=False, storage_path=storage)
    assert "error" not in out, out
    block = _profile(repo_id, storage)
    assert block and block["name"] == "next", "index_file dropped framework_profile"
    dead = _dead_files(repo_id, storage)
    assert not {f for f in dead if f.endswith(("route.ts", "page.tsx"))}, sorted(dead)


def test_lsp_edges_without_provider_metadata_keep_the_profile(tmp_path, monkeypatch):
    """No provider wrote metadata this pass, so the LSP block built its dict from
    nothing; saved, that dict replaced the profile with ``lsp_edges`` alone."""
    from jcodemunch_mcp.enrichment import lsp_bridge
    from jcodemunch_mcp.tools import index_folder as index_folder_mod

    monkeypatch.setattr(index_folder_mod, "collect_metadata", lambda providers: None)
    root = tmp_path / "next_app"
    (root / "src" / "app" / "api" / "users").mkdir(parents=True)
    (root / "package.json").write_text('{"name":"app","dependencies":{"next":"14.2.0"}}\n', encoding="utf-8")
    (root / "next.config.js").write_text("module.exports = {}\n", encoding="utf-8")
    (root / "src" / "app" / "api" / "users" / "route.ts").write_text(_HANDLER, encoding="utf-8")
    (root / "src" / "lib").mkdir(parents=True)
    (root / "src" / "lib" / "db.ts").write_text("export function query() { return 1 }\n", encoding="utf-8")
    storage = str(tmp_path / "store")
    repo_id = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    assert (_profile(repo_id, storage) or {}).get("name") == "next"  # non-vacuity

    edge = {"caller": "src/app/api/users/route.ts::GET", "callee": "src/lib/db.ts::query", "source": "lsp"}
    monkeypatch.setattr(lsp_bridge, "is_lsp_enabled", lambda repo=None: True)
    monkeypatch.setattr(lsp_bridge, "enrich_call_graph_with_lsp", lambda **kw: [edge])
    monkeypatch.setattr(lsp_bridge, "enrich_dispatch_edges", lambda **kw: [])
    result = _edit_and_reindex(root, storage)
    assert result.get("incremental") is True, result
    meta = _stored_meta(repo_id, storage)
    assert (meta.get("framework_profile") or {}).get("name") == "next", sorted(meta)
    assert meta.get("lsp_edges") == [edge]


def test_incremental_save_carries_full_pass_keys_and_replaces_provider_output(next_repo):
    """The store-level property every writer inherits. A full-pass key the
    caller omits keeps its stored value; provider output is still replaced, so
    a provider that ran and found nothing clears its stale key."""
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools._utils import resolve_repo

    repo_id, storage, _ = next_repo
    owner, name = resolve_repo(repo_id, storage)
    before = _stored_meta(repo_id, storage)
    provider_keys = [k for k in before if k != "framework_profile"]
    assert provider_keys, "non-vacuity: the Next.js provider wrote nothing to replace"
    IndexStore(base_path=storage).incremental_save(
        owner=owner, name=name, changed_files=[], new_files=[], deleted_files=[],
        new_symbols=[], raw_files={}, context_metadata={"probe_key": 1},
    )
    meta = _stored_meta(repo_id, storage)
    assert meta.get("probe_key") == 1
    assert (meta.get("framework_profile") or {}).get("name") == "next"
    assert not [k for k in provider_keys if k in meta], sorted(meta)


def test_every_key_the_full_pass_adds_is_carried():
    """Drift guard: a key the full pass writes beside the provider output must be
    in FULL_PASS_METADATA_KEYS, or the next delta drops it (the L-442 shape)."""
    import ast
    import inspect

    from jcodemunch_mcp.parser.context.framework_profiles import FrameworkProfile, profile_to_meta
    from jcodemunch_mcp.storage.sqlite_store import FULL_PASS_METADATA_KEYS
    from jcodemunch_mcp.tools import index_folder as mod

    profile = FrameworkProfile(name="x", entry_point_patterns=[], layer_definitions=[], high_value_paths=[])
    assert set(profile_to_meta(profile)) <= set(FULL_PASS_METADATA_KEYS)
    tree = ast.parse(inspect.getsource(mod))
    written = {
        node.slice.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store)
        and isinstance(node.value, ast.Name) and node.value.id.endswith("context_metadata")
        and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)
    }
    assert written, "non-vacuity: the scan found no key written into context metadata"
    assert written <= set(FULL_PASS_METADATA_KEYS), sorted(written - set(FULL_PASS_METADATA_KEYS))
