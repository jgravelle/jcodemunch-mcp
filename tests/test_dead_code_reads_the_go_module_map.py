"""`find_dead_code` does not prove a Go file dead when no `go.mod` maps its imports (LEDGER L-59).

#415: a Go import names a module path (`import "example.com/app/repository"`),
not a file. Only `go.mod` maps a module path to a directory; L-264 adds those
edges when the index loads. Where no readable `go.mod` covers a Go file (none
in the tree, or an `index_repo` snapshot with no local tree), its import graph
could not be built, and `find_dead_code` published every such file with no
importer as `zero_importers` at confidence 1.0, documented as provably
unreachable. Now the file is capped like any other unproven absence and names
`go_module_unknown`.

The rule reads by MODULE, never by name. Review of the first three drafts
measured a name match (an unresolved specifier against a directory) withholding
real dead files beside stdlib and dependency imports in every language:
`import logging` and `logging/`, `"events"` and `events/`, Go's `"net/http"`
and `http/`, `github.com/pkg/errors` and `errors/`. Those keep 1.0 here.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools._corpus_adequacy import UNPROVEN_CEILING
from jcodemunch_mcp.tools.find_dead_code import find_dead_code
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

ORDER_REPO_GO = "package repository\n\ntype OrderRepo struct{ db string }\n"
PICK_SERVICE_GO = (
    'package pkg\n\nimport "example.com/app/repository"\n\n'
    "type PickService struct{ orderRepo *repository.OrderRepo }\n"
)
ORPHAN_GO = "package orphan\n\nfunc Unused() int { return 1 }\n"


def _build(tmp_path, files: dict[str, str]):
    root = tmp_path / "fx"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    store = str(tmp_path / "store")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    assert res["success"], res
    return res["repo"], store


def _dead(repo, store, **kw):
    out = find_dead_code(repo=repo, storage_path=store, **kw)
    assert "error" not in out, out
    return out, {e["file"]: e for e in out["dead_files"]}


GO_FILES = {
    "repository/order_repo.go": ORDER_REPO_GO,
    "pkg/pick_service.go": PICK_SERVICE_GO,
    "orphan/orphan.go": ORPHAN_GO,
}


def test_a_go_file_under_no_go_mod_is_not_proven_dead(tmp_path):
    out, dead = _dead(*_build(tmp_path, GO_FILES), min_confidence=0)
    for f in ("repository/order_repo.go", "orphan/orphan.go"):
        assert dead[f]["confidence"] <= UNPROVEN_CEILING, dead[f]
        assert dead[f]["uncapped_confidence"] == 1.0
        assert "go_module_unknown" in dead[f]["confidence_capped_by"]


def test_the_default_call_withholds_them_and_says_how_many(tmp_path):
    out, dead = _dead(*_build(tmp_path, GO_FILES))
    assert not {"repository/order_repo.go", "orphan/orphan.go"} & set(dead)
    # All three Go files have no importer here, the importer included.
    assert out["go_module_unknown_withheld"] == 3


@pytest.mark.usefixtures("the_disk_confirms")
def test_under_a_go_mod_the_graph_answers_and_nothing_is_capped(tmp_path):
    """L-264 maps the import through `go.mod`: the imported package is live,
    the orphan is proven dead at 1.0, and nothing is withheld."""
    files = dict(GO_FILES, **{"go.mod": "module example.com/app\n\ngo 1.22\n"})
    out, dead = _dead(*_build(tmp_path, files), min_confidence=0)
    assert "repository/order_repo.go" not in dead
    assert dead["orphan/orphan.go"]["confidence"] == 1.0
    assert "confidence_capped_by" not in dead["orphan/orphan.go"]
    assert "go_module_unknown_withheld" not in _dead(*_build(tmp_path / "again", files))[0]


def test_a_stdlib_or_dependency_name_does_not_hide_a_dead_file(tmp_path):
    """The shapes review measured against a name match: each dead file sits in
    a directory named like an import that resolves to no file, one level deep
    and at the root, in Python, JS and Go. All keep 1.0."""
    files = {
        "go.mod": "module example.com/app\n\ngo 1.22\n",
        "cmd/main.go": (
            'package main\n\nimport (\n\t"errors"\n\t"net/http"\n'
            '\tpkgerr "github.com/pkg/errors"\n)\n\n'
            "func main() { _ = errors.New(\"x\"); _ = http.StatusOK; _ = pkgerr.New(\"y\") }\n"
        ),
        "errors/dead.go": "package errors\n\nfunc Unused() int { return 1 }\n",
        "http/dead.go": "package http\n\nfunc Unused() int { return 1 }\n",
        "main.py": "import logging\nimport http\n",
        "app/main.py": "import logging\n",
        "logging/handlers.py": "def unused():\n    return 1\n",
        "app/logging/handlers.py": "def unused():\n    return 1\n",
        "index.js": 'import { EventEmitter } from "events";\n\nexport const f = EventEmitter;\n',
        "events/dead.js": "export function unused() { return 1; }\n",
        "web/events/dead.js": "export function unused() { return 1; }\n",
    }
    out, dead = _dead(*_build(tmp_path, files), min_confidence=0)
    for f in (
        "errors/dead.go",
        "http/dead.go",
        "logging/handlers.py",
        "app/logging/handlers.py",
        "events/dead.js",
        "web/events/dead.js",
    ):
        assert dead[f]["confidence"] == 1.0, dead[f]
        assert "confidence_capped_by" not in dead[f]


def test_a_non_go_file_is_never_capped_for_a_go_module(tmp_path):
    """No `go.mod` anywhere: a dead Python file beside unmapped Go keeps 1.0."""
    files = dict(GO_FILES, **{"tools/dead.py": "def unused():\n    return 1\n"})
    out, dead = _dead(*_build(tmp_path, files), min_confidence=0)
    assert dead["tools/dead.py"]["confidence"] == 1.0
    assert "confidence_capped_by" not in dead["tools/dead.py"]


def test_a_nested_go_mod_covers_only_its_tree(tmp_path):
    """A `go.mod` in `svc/` maps `svc/`, not `svcx/` beside it, nor `other/`."""
    files = {
        "svc/go.mod": "module example.com/svc\n\ngo 1.22\n",
        "svc/orphan/o.go": ORPHAN_GO,
        "svcx/b/b.go": ORPHAN_GO,
        "other/o.go": ORPHAN_GO,
    }
    out, dead = _dead(*_build(tmp_path, files), min_confidence=0)
    assert dead["svc/orphan/o.go"]["confidence"] == 1.0
    for f in ("svcx/b/b.go", "other/o.go"):
        assert "go_module_unknown" in dead[f]["confidence_capped_by"], f


def test_an_unreadable_go_mod_maps_nothing(tmp_path):
    """A `go.mod` that cannot be read (here a directory) is no map."""
    out, dead = _dead(*_build(tmp_path, dict(GO_FILES, **{"go.mod/x.txt": "x\n"})), min_confidence=0)
    assert "go_module_unknown" in dead["orphan/orphan.go"]["confidence_capped_by"]


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_go_mod_written_after_the_index_loaded_does_not_lift_the_cap(tmp_path):
    """Review of L-59: the cap reads the map the index built its edges from.
    A fresh read of a `go.mod` written later lifted the cap while the edges
    were still stale, publishing an imported file as proven dead."""
    repo, store = _build(tmp_path, GO_FILES)
    _out, first = _dead(repo, store, min_confidence=0)
    (tmp_path / "fx" / "go.mod").write_text("module example.com/app\n\ngo 1.22\n")
    _out, second = _dead(repo, store, min_confidence=0)
    assert second["repository/order_repo.go"]["confidence"] == first["repository/order_repo.go"]["confidence"]
    assert second["repository/order_repo.go"]["confidence"] <= UNPROVEN_CEILING


def test_an_index_with_no_local_tree_maps_no_go_file():
    """An `index_repo` snapshot has no source root, so no map was read."""
    from jcodemunch_mcp.storage.index_store import CodeIndex
    from jcodemunch_mcp.tools.find_dead_code import go_file_outside_module_map

    idx = CodeIndex(
        repo="o/r", owner="o", name="r", indexed_at="", symbols=[], source_files=["a/a.go"],
        languages={"go": 1}, imports={"a/a.go": [{"specifier": "example.com/r/b", "names": []}]},
    )
    assert idx.go_module_dirs == ()
    assert go_file_outside_module_map(idx, "a/a.go") is True
    assert go_file_outside_module_map(idx, "a/a.py") is False


@pytest.mark.usefixtures("the_disk_confirms")
def test_check_delete_safe_does_not_certify_an_unmapped_go_symbol(tmp_path):
    """Capping the report does not cap the tool that acts on it (09-01)."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, store = _build(tmp_path, GO_FILES)
    out = check_delete_safe(repo=repo, symbol="orphan/orphan.go::Unused#function", storage_path=store)
    assert out["verdict"] == "dynamic_import_boundary", out
    assert any(b["kind"] == "go_module_unknown" for b in out["blockers"]), out
    assert out["confidence"] <= UNPROVEN_CEILING

    files = dict(GO_FILES, **{"go.mod": "module example.com/app\n\ngo 1.22\n"})
    repo, store = _build(tmp_path / "mapped", files)
    out = check_delete_safe(repo=repo, symbol="orphan/orphan.go::Unused#function", storage_path=store)
    assert out["verdict"] == "safe_to_delete", out


# get_dead_code_v2's signal 1 (`unreachable_file`) is computed from the same
# import graph: where no `go.mod` maps a Go file's imports, "no entry point
# reaches it" is unknown for that file, so the signal is undecided there.

V2_FILES = {
    "repository/order_repo.go": "package repository\n\nfunc NewOrderRepo() int { return 1 }\n",
    "cmd/main.go": (
        'package main\n\nimport "example.com/app/repository"\n\n'
        "func main() { _ = repository.NewOrderRepo(); _ = helper() }\n\n"
        "func helper() int { return 2 }\n"
    ),
    "orphan/orphan.go": ORPHAN_GO,
    # A Python half, so `unreachable_file` discriminates on this repository
    # and votes (a signal that fires on everything is not counted at all).
    "main.py": "from lib import a, b, c, d\n\n\ndef main():\n    return a() + b() + c() + d()\n",
    "lib.py": "".join(f"def {n}():\n    return 1\n\n\n" for n in "abcde"),
    "lonely.py": "def lonely():\n    return 2\n",
}


def _v2(repo, store):
    from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2

    out = get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0)
    assert "error" not in out, out
    assert "unreachable_file" in out["_meta"]["signal_diagnostics"]["informative"], out["_meta"]
    return out, {e["name"]: e for e in out["dead_symbols"]}


def test_v2_leaves_unreachable_undecided_for_an_unmapped_go_file(tmp_path):
    out, dead = _v2(*_build(tmp_path, V2_FILES))
    # Imported by cmd/main.go, which nothing could map: not evidence of death.
    assert "unreachable_file" not in dead["NewOrderRepo"]["signals"], dead["NewOrderRepo"]
    assert dead["NewOrderRepo"]["undecided_signals"] == ["unreachable_file"]
    assert dead["NewOrderRepo"]["confidence"] == 0.0
    # The orphan keeps the vote it can prove (no callers), not the one it cannot.
    assert dead["Unused"]["undecided_signals"] == ["unreachable_file"]
    assert dead["Unused"]["confidence"] == round(1 / 3, 2)
    assert out["go_module_unknown"]["files"] == 2
    assert out["go_module_unknown"]["symbols"] == 2
    assert "unseen_consumer_boundary" not in out
    assert "dynamic_import_boundary" not in out


def test_v2_never_undecides_a_non_go_file(tmp_path):
    _out, dead = _v2(*_build(tmp_path, V2_FILES))
    assert "unreachable_file" in dead["lonely"]["signals"]
    assert "undecided_signals" not in dead["lonely"]
    assert dead["lonely"]["confidence"] == round(2 / 3, 2)


def test_v2_under_a_go_mod_decides_unreachable_as_before(tmp_path):
    files = dict(V2_FILES, **{"go.mod": "module example.com/app\n\ngo 1.22\n"})
    out, dead = _v2(*_build(tmp_path, files))
    assert "go_module_unknown" not in out
    assert "unreachable_file" not in dead["NewOrderRepo"]["signals"]
    assert "undecided_signals" not in dead["NewOrderRepo"]
    assert "unreachable_file" in dead["Unused"]["signals"]
    assert "undecided_signals" not in dead["Unused"]
    assert dead["Unused"]["confidence"] == round(2 / 3, 2)


def test_v2_leaves_unreachable_undecided_for_what_an_unmapped_go_file_imports(tmp_path):
    """Review of the v2 change: `augment_go_module_edges` adds a module-path
    edge for any Go importer, so an unmapped file can import a mapped package
    of a nested module. Whether that package is reached is as unknown as
    whether its importer is."""
    files = {
        "svc/go.mod": "module example.com/svc\n\ngo 1.22\n",
        "svc/x/x.go": "package x\n\nfunc X() int { return 1 }\n",
        "lib/lib.go": 'package lib\n\nimport "example.com/svc/x"\n\nfunc L() int { return x.X() }\n',
        "main.py": "from pl import a, b, c, d\n\n\ndef main():\n    return a() + b() + c() + d()\n",
        "pl.py": "".join(f"def {n}():\n    return 1\n\n\n" for n in "abcde"),
        "lonely.py": "def lonely():\n    return 2\n",
    }
    out, dead = _v2(*_build(tmp_path, files))
    for name in ("L", "X"):
        assert "unreachable_file" not in dead[name]["signals"], dead[name]
        assert dead[name]["undecided_signals"] == ["unreachable_file"]
    assert out["go_module_unknown"]["files"] == 2
    assert out["go_module_unknown"]["symbols"] == 2
