"""(L-368) A Rust `use` that names an item by its full path is matched by that name.

`use crate::pricing::compute_fee;` is recorded with specifier
`crate::pricing::compute_fee` and `names: []`. The name-matching tools read a
specifier's stem as `splitext(basename(spec))`, which keeps the whole `::`
path, so `find_references("compute_fee")` and `check_references` found no
import of it. `plan_refactoring`'s move split the specifier on `.` alone, so a
moved function that calls `compute_fee()` (or `tax()` through
`use ... as tax`) carried neither `use` line with it. The brace form
(`use crate::pricing::{compute_fee}`) records the name and was matched.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools.check_references import check_references
from jcodemunch_mcp.tools.find_references import find_references
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

FILES = {
    "Cargo.toml": '[package]\nname = "shop"\n',
    "src/lib.rs": "pub mod pricing;\npub mod billing;\npub mod ledger;\n",
    "src/pricing.rs": "pub fn compute_fee() -> u32 { 1 }\npub fn compute_tax() -> u32 { 2 }\n",
    "src/billing.rs": (
        "use crate::pricing::compute_fee;\n"
        "use crate::pricing::compute_tax as tax;\n"
        "use std::collections::HashMap;\n"
        "\n"
        "pub fn bill() -> u32 {\n"
        "    compute_fee() + tax()\n"
        "}\n"
    ),
    # A glob brings in items it does not name; `as _` binds no name at all.
    "src/ledger.rs": (
        "use crate::pricing::*;\n"
        "use crate::pricing::Fee as _;\n"
        "use crate::pricing::compute_tax;\n"
        "\n"
        "pub fn total() -> u32 {\n"
        "    compute_fee()\n"
        "}\n"
    ),
}


@pytest.fixture
def repo(tmp_path):
    root, store = tmp_path / "repo", tmp_path / "store"
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    return r["repo"], str(store)


@pytest.mark.parametrize(
    "spec,stem",
    [
        ("crate::pricing::compute_fee", "compute_fee"),
        ("crate::pricing", "pricing"),
        ("std::collections::HashMap", "HashMap"),
        # Every other spelling keeps the stem it had.
        ("./utils/helpers.js", "helpers"),
        ("../lib/foo.ts", "foo"),
        ("os.path", "os"),
        ("react", "react"),
        ("github.com/x/y/pkg", "pkg"),
        ("", ""),
    ],
)
def test_the_stem_of_a_specifier(spec, stem):
    from jcodemunch_mcp.parser.imports import specifier_stem

    assert specifier_stem(spec) == stem


def _files(refs):
    return {r["file"] for r in refs or []}


def test_find_references_matches_a_full_path_use_by_its_item(repo):
    name, store = repo
    got = find_references(name, "compute_fee", storage_path=store)
    assert "src/billing.rs" in _files(got.get("references"))


def test_find_references_matches_a_renamed_full_path_use_by_its_item(repo):
    name, store = repo
    got = find_references(name, "compute_tax", storage_path=store)
    assert "src/billing.rs" in _files(got.get("references"))


def test_check_references_counts_a_full_path_use_as_an_import(repo):
    name, store = repo
    got = check_references(name, "compute_fee", search_content=False, storage_path=store)
    assert "src/billing.rs" in _files(got.get("import_references"))


def test_a_path_segment_that_is_not_the_item_is_not_matched(repo):
    # `crate::pricing::compute_fee` imports `compute_fee`, not `crate`.
    name, store = repo
    got = find_references(name, "crate", storage_path=store)
    assert "src/billing.rs" not in _files(got.get("references"))


def test_a_moved_function_carries_the_full_path_uses_it_calls(repo):
    name, store = repo
    plan = plan_refactoring(name, "bill", "move", new_file="src/invoice.rs", storage_path=store)
    needed = plan["destination"]["needed_imports"]
    assert "use crate::pricing::compute_fee;" in needed
    assert "use crate::pricing::compute_tax as tax;" in needed  # `bill` calls `tax()`
    assert not any("HashMap" in line for line in needed)  # imported, never used by `bill`


def test_a_moved_function_carries_a_glob_and_an_unnamed_use(repo):
    # The body cannot be checked against either, so both move with it; the
    # named use it never calls stays behind.
    name, store = repo
    plan = plan_refactoring(name, "total", "move", new_file="src/sum.rs", storage_path=store)
    needed = plan["destination"]["needed_imports"]
    assert any("crate::pricing::*" in line for line in needed), needed
    assert any("Fee as _" in line for line in needed), needed
    assert not any("compute_tax" in line for line in needed), needed


# The stem rule written again, in the spellings the scan reads: a `splitext`
# whose argument holds a `basename` (any variable, any line breaks), a
# `basename` of a name that says specifier, and `Path(...).stem` of one.
# Functions that take the stem of a SOURCE FILE, never a specifier, are named
# here with that reason.
_FILE_STEM_FUNCTIONS = {
    ("parser/extractor.py", "_parse_ejs_symbols"),  # the template file's own name
    ("parser/imports.py", "_sql_stems_for"),  # a source file's stem, for dbt refs
    ("parser/imports.py", "specifier_stem"),  # the one copy
}


def _names_a_specifier(node) -> bool:
    import ast

    # `spec`, `specifier`, `imp["specifier"]`; `importer_path` names a file.
    return "spec" in ast.unparse(node).lower()


def _stem_copies(text: str, rel: str = "") -> list[str]:
    import ast

    def fname(f):
        return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")

    tree = ast.parse(text)
    skipped = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and (rel, fn.name) in _FILE_STEM_FUNCTIONS:
            skipped.update(id(n) for n in ast.walk(fn))
    hits = []
    for n in ast.walk(tree):
        if id(n) in skipped:
            continue
        if isinstance(n, ast.Call) and fname(n.func) == "splitext":
            if any(isinstance(m, ast.Call) and fname(m.func) == "basename" for m in ast.walk(n)):
                hits.append(ast.unparse(n))
        elif isinstance(n, ast.Call) and fname(n.func) == "basename" and n.args:
            if _names_a_specifier(n.args[0]):
                hits.append(ast.unparse(n))
        elif isinstance(n, ast.Attribute) and n.attr == "stem" and isinstance(n.value, ast.Call):
            if n.value.args and _names_a_specifier(n.value.args[0]):
                hits.append(ast.unparse(n))
    return sorted(set(hits))


def test_the_stem_rule_is_written_once():
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "jcodemunch_mcp"
    found = {}
    for path in src.rglob("*.py"):
        rel = path.relative_to(src).as_posix()
        copies = _stem_copies(path.read_text(encoding="utf-8"), rel)
        if copies:
            found[rel] = copies
    assert found == {}, f"read the stem through parser.imports.specifier_stem: {found}"


@pytest.mark.parametrize(
    "code",
    [
        # The four copies this fix removed, as they were written.
        'def f(imp):\n    return posixpath.splitext(posixpath.basename(imp["specifier"]))[0].lower()\n',
        "def f(spec):\n    return _fold(posixpath.splitext(posixpath.basename(spec))[0])\n",
        'def f(spec):\n    return os.path.splitext(os.path.basename(spec.replace("x", "/")))[0]\n',
        # Other spellings of the same rule.
        "def f(m):\n    return posixpath.splitext(\n        posixpath.basename(m)\n    )[0]\n",
        "def f(spec):\n    b = posixpath.basename(spec)\n    return posixpath.splitext(b)[0]\n",
        'def f(imp):\n    return PurePosixPath(imp["specifier"]).stem\n',
        "def f(spec):\n    return Path(spec).stem\n",
    ],
)
def test_the_stem_ratchet_sees_a_reintroduced_copy(code):
    assert _stem_copies(code, "tools/new_tool.py")


def test_the_stem_ratchet_names_a_file_stem_function_it_skips():
    # The allowlist is by (file, function): the same call elsewhere is a hit.
    code = "def _sql_stems_for(sf):\n    return posixpath.splitext(posixpath.basename(sf))[0]\n"
    assert _stem_copies(code, "parser/imports.py") == []
    assert _stem_copies(code, "tools/new_tool.py")
