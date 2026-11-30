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
    "src/lib.rs": "pub mod pricing;\npub mod billing;\n",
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


def _stem_copies(text: str) -> list[str]:
    # A line that takes a specifier's basename and strips its extension is the
    # stem rule written again; `specifier_stem` is the one copy.
    return [
        line.strip()
        for line in text.splitlines()
        if "splitext(" in line and "basename(" in line and "spec" in line
    ]


def test_the_stem_rule_is_written_once():
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "jcodemunch_mcp"
    found = {}
    for path in src.rglob("*.py"):
        copies = _stem_copies(path.read_text(encoding="utf-8"))
        if copies:
            found[str(path.relative_to(src))] = copies
    assert found == {}, f"read the stem through parser.imports.specifier_stem: {found}"


def test_the_stem_ratchet_sees_a_reintroduced_copy():
    line = '    spec_stem = posixpath.splitext(posixpath.basename(imp["specifier"]))[0].lower()\n'
    assert _stem_copies(line) == [line.strip()]
