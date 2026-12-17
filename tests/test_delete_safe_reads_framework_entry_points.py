"""check_delete_safe treats a framework-declared entry point as live (L-445).

A Next.js App Router handler (``app/users/route.ts``, ``export async function
GET``) is called by the framework over HTTP and imported by no module. The
framework profile persisted at index time declares it a root, and
``find_dead_code`` reads that declaration (#561, #562). ``check_delete_safe``
did not: its entry-point signal looked only at decorators and a few names, so
the "no refs at all" path graded the live handler ``safe_to_delete``. The
deletion investigator used the same signal and had the same gap. Both now ask
``_entry_points.declared_entry_point``, which reads the sources the dead-code
tools root on.

The assertions run against a Next.js layout on disk, never against the profile
constant (Practice 9).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder

_HANDLER = (
    "import { query } from '../../lib/db';" + chr(10)
    + "export async function GET() { return Response.json({ n: query() }) }" + chr(10)
)


@pytest.fixture(scope="module")
def next_repo(tmp_path_factory) -> tuple[str, str]:
    root: Path = tmp_path_factory.mktemp("next_app_router")
    (root / "package.json").write_text(
        '{"name":"app","dependencies":{"next":"14.2.0","react":"18.3.0"}}\n',
        encoding="utf-8",
    )
    (root / "next.config.js").write_text("module.exports = {}\n", encoding="utf-8")
    users = root / "app" / "users"
    users.mkdir(parents=True)
    (users / "route.ts").write_text(_HANDLER, encoding="utf-8")
    (root / "lib").mkdir()
    (root / "lib" / "db.ts").write_text(
        "export function query() { return 1 }\n", encoding="utf-8"
    )
    # A helper nothing calls, outside every declared root: still deletable.
    (root / "lib" / "unused.ts").write_text(
        "export function neverCalled() { return 2 }\n", encoding="utf-8"
    )
    storage = str(tmp_path_factory.mktemp("store"))
    result = index_folder(str(root), use_ai_summaries=False, storage_path=storage)
    return result["repo"], storage


def _symbol_id(repo: str, storage: str, file: str, name: str) -> str:
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools._utils import resolve_repo

    owner, repo_name = resolve_repo(repo, storage)
    index = IndexStore(base_path=storage).load_index(owner, repo_name)
    for s in index.symbols:
        if s.get("file") == file and s.get("name") == name:
            return s["id"]
    raise AssertionError(f"{name} not indexed in {file}")


def test_the_route_file_is_a_declared_root(next_repo):
    """Non-vacuity: the profile declares the file and find_dead_code honours it."""
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    repo, storage = next_repo
    out = find_dead_code(repo, granularity="file", min_confidence=0.0, storage_path=storage)
    dead = {e.get("file") for e in (out.get("dead_files") or out.get("results") or [])}
    assert "app/users/route.ts" not in dead


def test_a_live_route_handler_is_not_safe_to_delete(next_repo):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = next_repo
    sid = _symbol_id(repo, storage, "app/users/route.ts", "GET")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    assert out.get("verdict") == "entry_point", out.get("verdict")
    kinds = [b.get("kind") for b in out.get("blockers") or []]
    assert "entry_point" in kinds


def test_an_undeclared_unused_helper_is_still_not_an_entry_point(next_repo):
    """The fix must not turn every file into a root."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = next_repo
    sid = _symbol_id(repo, storage, "lib/unused.ts", "neverCalled")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    assert out.get("verdict") != "entry_point", out


def test_the_signal_names_the_profile_and_pattern(next_repo):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = next_repo
    sid = _symbol_id(repo, storage, "app/users/route.ts", "GET")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    detail = next(b["detail"] for b in out["blockers"] if b.get("kind") == "entry_point")
    assert detail.startswith("declared:framework:next:"), detail


def test_the_deletion_investigator_does_not_clear_a_live_route_handler(next_repo):
    from jcodemunch_mcp.investigator.deletion_safety import investigate_deletion_safety

    repo, storage = next_repo
    sid = _symbol_id(repo, storage, "app/users/route.ts", "GET")
    out = investigate_deletion_safety(repo, sid, storage_path=storage)
    entry = next(o for o in out["obligations"] if o["obligation"] == "not_entry_point")
    assert entry["status"] == "refuted", entry


def test_a_package_json_entry_is_declared(tmp_path):
    """Another source the dead-code tools root on: a file package.json names."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    root = tmp_path / "lib_repo"
    (root / "lib").mkdir(parents=True)
    (root / "package.json").write_text('{"name":"lib","main":"lib/entry.js"}\n', encoding="utf-8")
    (root / "lib" / "entry.js").write_text("export function start() { return 1 }\n", encoding="utf-8")
    storage = str(tmp_path / "store")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    sid = _symbol_id(repo, storage, "lib/entry.js", "start")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    assert out.get("verdict") == "entry_point", out.get("verdict")


def test_every_file_the_next_profile_declares_is_declared_to_the_delete_check(next_repo):
    """Agreement on the framework profile only: a file it declares is never
    dead to find_dead_code and deletable to check_delete_safe. The other roots
    find_dead_code reads (Python entry filenames, __init__.py, tests, a caller's
    patterns) are a separate ledger row."""
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools._entry_points import declared_entry_point, entry_point_spec
    from jcodemunch_mcp.tools._utils import resolve_repo

    repo, storage = next_repo
    owner, name = resolve_repo(repo, storage)
    store = IndexStore(base_path=storage)
    index = store.load_index(owner, name)
    spec = entry_point_spec(index)
    roots = [f for f in index.source_files if spec.matches(f)]
    assert roots, "non-vacuity: the profile declared no file"
    assert all(declared_entry_point(index, store, owner, name, f) for f in roots)


def _spring_repo(tmp_path):
    root = tmp_path / "spring_app"
    pkg = root / "src" / "main" / "java" / "com" / "x"
    pkg.mkdir(parents=True)
    (root / "pom.xml").write_text(
        "<project><parent><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-parent</artifactId></parent></project>\n",
        encoding="utf-8",
    )
    (pkg / "Util.java").write_text(
        "package com.x;\npublic class Util {\n    public static int neverCalled() { return 1; }\n}\n",
        encoding="utf-8",
    )
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


def test_a_dead_method_in_a_spring_repo_stays_deletable(tmp_path):
    """The review's probe. Spring Boot's profile declares every Java source file;
    read as entry points, nothing in a Spring repo could be deleted."""
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools._utils import resolve_repo
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = _spring_repo(tmp_path)
    owner, name = resolve_repo(repo, storage)
    meta = IndexStore(base_path=storage).load_index(owner, name).context_metadata or {}
    assert (meta.get("framework_profile") or {}).get("name") == "spring-boot"  # non-vacuity
    sid = _symbol_id(repo, storage, "src/main/java/com/x/Util.java", "neverCalled")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    assert out.get("verdict") != "entry_point", out.get("blockers")


def test_every_source_tree_pattern_is_one_its_profile_declares():
    """The set names patterns by spelling; a renamed pattern must fail here
    rather than silently start declaring a whole tree again."""
    from jcodemunch_mcp.parser.context import framework_profiles as fp
    from jcodemunch_mcp.tools._entry_points import SOURCE_TREE_PATTERNS

    declared = {
        p for x in vars(fp).values() if isinstance(x, fp.FrameworkProfile)
        for p in x.entry_point_patterns
    }
    assert SOURCE_TREE_PATTERNS <= declared, sorted(SOURCE_TREE_PATTERNS - declared)


def test_a_gin_internal_file_is_not_declared():
    from types import SimpleNamespace

    from jcodemunch_mcp.tools import _entry_points as ep

    index = SimpleNamespace(context_metadata={"framework_profile": {
        "name": "gin", "entry_point_patterns": ["main.go", "cmd/", "internal/"],
    }})
    assert ep.entry_point_spec(index).matches("internal/store/db.go")  # non-vacuity
    orig_pkg, orig_go = ep.package_json_entries, ep.go_main_entries
    try:
        ep.package_json_entries = lambda *a: set()
        ep.go_main_entries = lambda *a: set()
        assert ep.declared_entry_point(index, None, "o", "r", "internal/store/db.go") is None
        assert ep.declared_entry_point(index, None, "o", "r", "main.go") == "framework:gin:main.go"
    finally:
        ep.package_json_entries, ep.go_main_entries = orig_pkg, orig_go


def test_positive_use_outranks_a_file_declaration(next_repo, monkeypatch):
    """A file other repos import keeps cross_repo_blocking, its confidence and
    its action, even when its file is a declared entry point."""
    import importlib

    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    fi = importlib.import_module("jcodemunch_mcp.tools.find_importers")

    repo, storage = next_repo
    sid = _symbol_id(repo, storage, "app/users/route.ts", "GET")
    monkeypatch.setattr(fi, "find_importers", lambda **kw: {"importers": [
        {"file": "web/client.ts", "cross_repo": True, "source_repo": "local/other"},
    ]})
    out = check_delete_safe(repo, sid, cross_repo=True, storage_path=storage)
    assert out.get("verdict") == "cross_repo_blocking", out.get("verdict")
    assert "entry_point" in [b.get("kind") for b in out.get("blockers") or []]


def test_the_reply_names_a_source_tree_pattern_it_left_out(tmp_path):
    """A verdict reached without the profile's word must say so, or a reader
    takes it as the framework's word that nothing invokes the file."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = _spring_repo(tmp_path)
    sid = _symbol_id(repo, storage, "src/main/java/com/x/Util.java", "neverCalled")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    excluded = (out.get("signals") or {}).get("entry_point_pattern_excluded")
    assert excluded == {"profile": "spring-boot", "pattern": "src/main/java/**/*.java"}, out.get("signals")
    assert "src/main/java/**/*.java" in out.get("recommended_action", ""), out.get("recommended_action")


def test_a_declared_file_carries_no_exclusion_note(next_repo):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = next_repo
    sid = _symbol_id(repo, storage, "app/users/route.ts", "GET")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    assert out.get("verdict") == "entry_point"  # non-vacuity
    assert "entry_point_pattern_excluded" not in (out.get("signals") or {})


def _gin_repo(tmp_path):
    root = tmp_path / "gin_app"
    (root / "cmd" / "server").mkdir(parents=True)
    (root / "internal" / "store").mkdir(parents=True)
    (root / "go.mod").write_text(
        "module example.com/app\n\ngo 1.22\n\nrequire github.com/gin-gonic/gin v1.10.0\n",
        encoding="utf-8",
    )
    (root / "cmd" / "server" / "main.go").write_text(
        "package main\n\nfunc setup() int { return 1 }\n\nfunc main() { _ = 2 }\n",
        encoding="utf-8",
    )
    (root / "internal" / "store" / "db.go").write_text(
        "package store\n\nfunc NeverCalled() int { return 1 }\n",
        encoding="utf-8",
    )
    storage = str(tmp_path / "store_idx")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


def test_a_gin_cmd_main_still_reads_entry_point_through_the_go_main_check(tmp_path):
    """`cmd/` is left out as a profile pattern; the Go main check still roots a
    `package main` program there. `setup` is used by nothing and is not named
    like an entry point, so only the file's declaration can keep it live."""
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools._utils import resolve_repo
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = _gin_repo(tmp_path)
    owner, name = resolve_repo(repo, storage)
    meta = IndexStore(base_path=storage).load_index(owner, name).context_metadata or {}
    assert (meta.get("framework_profile") or {}).get("name") == "gin"  # non-vacuity
    sid = _symbol_id(repo, storage, "cmd/server/main.go", "setup")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    assert out.get("verdict") == "entry_point", out.get("blockers")
    assert out["signals"]["entry_point"] == "declared:go_main", out["signals"]
    assert "entry_point_pattern_excluded" not in out["signals"]


def test_a_gin_internal_dead_function_names_the_excluded_pattern(tmp_path):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = _gin_repo(tmp_path)
    sid = _symbol_id(repo, storage, "internal/store/db.go", "NeverCalled")
    out = check_delete_safe(repo, sid, cross_repo=False, storage_path=storage)
    assert out.get("verdict") != "entry_point", out.get("blockers")
    assert out["signals"].get("entry_point_pattern_excluded") == {"profile": "gin", "pattern": "internal/"}
