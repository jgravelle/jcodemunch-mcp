"""(L-362) A Rust `use crate::`/`self::`/`super::` path resolves to the file that defines it.

`resolve_specifier` had no Rust rule, so `use crate::pricing::compute_fee;`
resolved to no file and `src/pricing.rs` had no importer. `get_call_hierarchy`
scans importers for callers, so a Rust function called from another file had
no caller there, aliased or not. The extractor also kept one edge per first
path segment, so a file's second `use crate::...` recorded no edge at all, and
a single-line `use a::b as c` kept ` as c` in its specifier.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.imports import extract_imports, resolve_specifier
from jcodemunch_mcp.tools.get_call_hierarchy import get_call_hierarchy
from jcodemunch_mcp.tools.index_folder import index_folder

FILES = {
    "src/lib.rs",
    "src/pricing.rs",
    "src/returns.rs",
    "src/shop/mod.rs",
    "src/shop/helpers.rs",
    "src/shop/cart.rs",
    "src/tax.rs",
    "src/tax/rates.rs",
    "crates/util/src/main.rs",
    "crates/util/src/fmt.rs",
}


@pytest.mark.parametrize(
    "specifier,importer,expected",
    [
        # A function in a module file.
        ("crate::pricing::compute_fee", "src/returns.rs", "src/pricing.rs"),
        # The braced form records the module as the specifier.
        ("crate::pricing", "src/returns.rs", "src/pricing.rs"),
        # A module directory with mod.rs, one level deeper.
        ("crate::shop::helpers::slug", "src/returns.rs", "src/shop/helpers.rs"),
        ("crate::shop::Shop", "src/returns.rs", "src/shop/mod.rs"),
        # A module file with a sibling directory of children (no mod.rs).
        ("crate::tax::rates::VAT", "src/returns.rs", "src/tax/rates.rs"),
        ("crate::tax::apply", "src/returns.rs", "src/tax.rs"),
        # An item of the crate root.
        ("crate::compute_all", "src/returns.rs", "src/lib.rs"),
        # self:: from a mod.rs and from a non-mod.rs module file.
        ("self::helpers::slug", "src/shop/mod.rs", "src/shop/helpers.rs"),
        ("self::rates::VAT", "src/tax.rs", "src/tax/rates.rs"),
        # super:: climbs one module.
        ("super::helpers::slug", "src/shop/cart.rs", "src/shop/helpers.rs"),
        ("super::pricing::compute_fee", "src/shop/mod.rs", "src/pricing.rs"),
        ("super::Shop", "src/shop/cart.rs", "src/shop/mod.rs"),
        ("super::super::pricing::compute_fee", "src/shop/cart.rs", "src/pricing.rs"),
        # A second crate's root is its own main.rs.
        ("crate::fmt::pad", "crates/util/src/main.rs", "crates/util/src/fmt.rs"),
        # Each file under tests/ is a crate root of its own: `crate::common`
        # is the shared test module beside it, not the library.
        ("crate::common::span", "tests/test_parse.rs", "tests/common/mod.rs"),
        ("self::common::span", "tests/test_parse.rs", "tests/common/mod.rs"),
        ("crate::common::visit::walk", "tests/test_parse.rs", "tests/common/visit.rs"),
        ("crate::common::eq", "tests/common/visit.rs", "tests/common/eq.rs"),
        ("super::eq::Eq", "tests/common/visit.rs", "tests/common/eq.rs"),
        ("crate::cli::run", "src/bin/tool.rs", "src/bin/cli.rs"),
        # A `tests` module inside src/ is an ordinary module of the library.
        ("crate::pricing::f", "src/tests/mod.rs", "src/pricing.rs"),
    ],
)
def test_a_crate_relative_path_resolves(specifier, importer, expected):
    extra = {
        "tests/test_parse.rs", "tests/common/mod.rs", "tests/common/visit.rs",
        "tests/common/eq.rs", "src/bin/tool.rs", "src/bin/cli.rs", "src/tests/mod.rs",
    }
    assert resolve_specifier(specifier, importer, FILES | extra) == expected


@pytest.mark.parametrize(
    "specifier,importer",
    [
        # Another crate, the standard library: nothing in this tree.
        ("std::collections::HashMap", "src/returns.rs"),
        ("serde::Deserialize", "src/returns.rs"),
        # self:: naming an item of the importer itself is no edge to itself.
        ("self::Local", "src/returns.rs"),
        # A crate path naming the importer's own module: no edge to itself,
        # and not the crate root either.
        ("crate::returns::helper", "src/returns.rs"),
        # A test crate names no library item through `crate::`.
        ("crate::pricing::compute_fee", "tests/test_parse.rs"),
        # super:: above the crate root names nothing.
        ("super::x", "src/lib.rs"),
        # No crate root anywhere above the importer.
        ("crate::pricing::f", "loose/a.rs"),
    ],
)
def test_a_path_outside_the_crate_resolves_to_nothing(specifier, importer):
    assert resolve_specifier(specifier, importer, FILES | {"loose/a.rs", "loose/pricing.rs"}) is None


def test_super_never_climbs_above_the_crate_root():
    # Cargo keeps a build script beside `src/`; `super::` from the crate root
    # names nothing, so it must not reach it.
    assert resolve_specifier("super::build", "src/lib.rs", FILES | {"build.rs"}) is None


def test_every_use_statement_is_its_own_edge():
    text = (
        "use crate::pricing::compute_fee as fee;\n"
        "use crate::shop::{helpers, cart::Cart};\n"
        "use std::fmt;\n"
        "use crate::tax::*;\n"
    )
    edges = extract_imports(text, "src/returns.rs", "rust")
    specs = [e["specifier"] for e in edges]
    # (L-366) `cart::Cart` inside the braces is a path of its own.
    assert specs == [
        "crate::pricing::compute_fee", "crate::shop", "crate::shop::cart::Cart", "std::fmt", "crate::tax",
    ]
    assert edges[0]["aliases"] == {"fee": "compute_fee"}


@pytest.mark.parametrize(
    "text,spec",
    [
        ("pub use crate::pricing::compute_fee;\n", "crate::pricing::compute_fee"),
        ("pub(crate) use crate::pricing::compute_fee;\n", "crate::pricing::compute_fee"),
        ("mod inner {\n    use crate::pricing::compute_fee;\n}\n", "crate::pricing::compute_fee"),
        ("fn f() {\n\tuse crate::pricing::compute_fee;\n}\n", "crate::pricing::compute_fee"),
        # (L-366) A path inside the braces is its own edge; it used to
        # record `crate` and reach the crate root instead.
        ("use crate::{\n    pricing::compute_fee,\n};\n", "crate::pricing::compute_fee"),
    ],
)
def test_each_spelling_of_a_use_statement_is_an_edge(text, spec):
    assert [e["specifier"] for e in extract_imports(text, "src/returns.rs", "rust")] == [spec]


@pytest.mark.parametrize(
    "text",
    [
        "/// use crate::pricing::compute_fee;\n",
        "// use crate::pricing::compute_fee;\n",
        'const S: &str = "use crate::x;";\n',
        "fn reuse() {}\n",
    ],
)
def test_a_comment_or_a_word_is_no_edge(text):
    assert extract_imports(text, "src/returns.rs", "rust") == []


@pytest.mark.parametrize(
    "text",
    [
        # The commonest Rust test idiom: inside the inline module, `super` is
        # this file's own module, so no edge (review of L-362).
        "pub fn f() {}\n\n#[cfg(test)]\nmod tests {\n    use super::*;\n    use super::f;\n}\n",
        "mod inner {\n    use self::deep::X;\n}\n",
    ],
)
def test_an_indented_relative_use_makes_no_edge(text):
    assert extract_imports(text, "src/shop/cart.rs", "rust") == []


@pytest.mark.parametrize(
    "line",
    [
        "use crate::pricing::compute_fee as fee;",
        "use crate::pricing::Trait as _;",
        "use crate::tax::*;",
        "use crate::shop::{helpers, cart as c};",
        "use crate::pricing::compute_fee;",
    ],
)
def test_plan_refactoring_writes_the_use_line_back(line):
    # The specifier no longer carries ` as c` or `::*`; the edge does, and
    # the rebuilt line keeps them (review of L-362).
    from jcodemunch_mcp.tools.plan_refactoring import _format_import_line

    (edge,) = extract_imports(line + "\n", "src/returns.rs", "rust")
    assert _format_import_line(edge, "rust") == line


RUST = {
    "src/lib.rs": "mod pricing;\nmod returns;\nmod shop;\n",
    "src/pricing.rs": "pub fn compute_fee(w: i32) -> i32 { w * 5 }\n",
    "src/shop/mod.rs": "pub mod cart;\npub fn open() -> i32 { 1 }\n",
    "src/shop/cart.rs": (
        "use super::open;\nuse crate::pricing::compute_fee;\n\n"
        "pub fn total(w: i32) -> i32 { open() + compute_fee(w) }\n"
    ),
    "src/returns.rs": (
        "use crate::shop::open;\nuse crate::pricing::compute_fee as fee;\n\n"
        "pub fn refund(w: i32) -> i32 { -fee(w) }\n"
    ),
}


def _callers(tmp_path, target):
    root = tmp_path / "repo"
    for rel, text in RUST.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    store = tmp_path / "store"
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    assert r.get("success"), r
    h = get_call_hierarchy(repo=r["repo"], symbol_id=target, direction="callers", storage_path=str(store))
    assert "error" not in h, h
    return {c["name"] for c in h["callers"]}


def test_a_rust_caller_in_another_file_is_found(tmp_path):
    # `refund` reaches compute_fee through its SECOND use statement, under an
    # alias; `total` through a plain one.
    assert _callers(tmp_path, "src/pricing.rs::compute_fee#function") == {"total", "refund"}


def test_a_super_import_makes_a_caller(tmp_path):
    # `refund` imports `open` and never calls it, so it is no caller.
    assert _callers(tmp_path, "src/shop/mod.rs::open#function") == {"total"}
