"""L-366: the Rust `use` forms L-362 left without a file.

- a path inside a brace group (`use crate::{pricing::compute_fee}`), nested
  groups included, is its own edge;
- any head other than `crate`, `self` or `super` resolves to nothing, a
  sibling workspace crate included: its name is a `Cargo.toml` package name,
  and a directory name is not one;
- an indented `self::`/`super::` path is no edge, inside a brace group too;
- a `tests/` directory of a crate nested under a top-level `src/` is a crate
  root of its own, not a module of the outer crate;
- in a crate with both `lib.rs` and `main.rs`, an item of "the crate root"
  is not assumed to be in `lib.rs`.

Each resolver case errs toward no edge: another crate's path and a crate
root that cannot be told resolve to nothing.
"""
from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.imports import extract_imports, resolve_specifier
from jcodemunch_mcp.tools.get_call_hierarchy import get_call_hierarchy
from jcodemunch_mcp.tools.index_folder import index_folder


def _edges(text: str) -> list[dict]:
    return extract_imports(text, "src/returns.rs", "rust")


# ------------------------------------------------------------ brace groups


def test_a_nested_brace_use_makes_one_edge_per_path():
    edges = _edges(
        "use crate::{pricing::compute_fee, shop::{helpers, cart::Cart as C}, tax::*};\n"
    )
    by = {e["specifier"]: e for e in edges}
    assert [e["specifier"] for e in edges] == [
        "crate::pricing::compute_fee",
        "crate::shop",
        "crate::shop::cart::Cart",
        "crate::tax",
    ]
    assert by["crate::shop"]["names"] == ["helpers"]
    assert by["crate::shop::cart::Cart"]["rename"] == "C"
    assert by["crate::shop::cart::Cart"]["aliases"] == {"C": "Cart"}
    assert by["crate::tax"].get("glob") is True
    # No edge to the crate root: nothing was imported from it.
    assert "crate" not in by


def test_plain_names_and_a_glob_in_one_group_stay_on_that_group():
    edges = _edges("use crate::shop::{helpers, cart as c, *};\n")
    assert len(edges) == 1
    assert edges[0]["specifier"] == "crate::shop"
    assert edges[0]["names"] == ["helpers", "cart"]
    assert edges[0]["aliases"] == {"c": "cart"}
    assert edges[0]["glob"] is True


@pytest.mark.parametrize(
    "text,importer,expected",
    [
        # Plain names in the root group: the edge is the bare `crate` (or
        # `super`), and it still reaches the root or parent module. Found on
        # syn when the first draft gated the resolver on `::`.
        ("use crate::{Error, Result};\n", "src/lit.rs", "src/lib.rs"),
        ("use super::{Lite, Present};\n", "tests/debug/gen.rs", "tests/debug/mod.rs"),
    ],
)
def test_a_root_group_of_plain_names_still_resolves(text, importer, expected):
    files = {"src/lib.rs", "src/lit.rs", "tests/debug/mod.rs", "tests/debug/gen.rs", "tests/test_x.rs"}
    (edge,) = extract_imports(text, importer, "rust")
    assert resolve_specifier(edge["specifier"], importer, files) == expected


def test_a_brace_path_resolves_to_the_file_it_names():
    files = {"src/lib.rs", "src/pricing.rs", "src/returns.rs"}
    (edge,) = _edges("use crate::{pricing::compute_fee};\n")
    assert resolve_specifier(edge["specifier"], "src/returns.rs", files) == "src/pricing.rs"


# ------------------------------------------------------------ other crates

WS = {
    "crates/app/src/main.rs",
    "crates/app/src/cmd.rs",
    "crates/billing/src/lib.rs",
    "crates/billing/src/fee.rs",
    # ripgrep's layout: the package `grep-regex` lives in `crates/regex/`.
    "crates/regex/src/lib.rs",
    "crates/regex/src/matcher.rs",
}


@pytest.mark.parametrize(
    "specifier,importer",
    [
        ("std::collections::HashMap", "crates/app/src/main.rs"),
        ("serde::Deserialize", "crates/app/src/main.rs"),
        # A sibling workspace member: its crate name is its package name,
        # which a path cannot tell, so no edge rather than a guessed one.
        ("billing::fee::compute", "crates/app/src/main.rs"),
        # The registry crate `regex`, in a tree whose `crates/regex/` holds
        # the package `grep-regex` (ripgrep): a directory-name rule would
        # bind it to the wrong library.
        ("regex::Regex", "crates/regex/src/matcher.rs"),
        ("regex::Regex", "crates/app/src/main.rs"),
    ],
)
def test_another_crates_path_resolves_to_nothing(specifier, importer):
    assert resolve_specifier(specifier, importer, WS) is None


@pytest.mark.parametrize(
    "specifier,importer",
    [
        # A head that is a child module's name is not resolved either: inside
        # an inline `mod` or a Cargo target root the file-level child is not
        # in scope, so it may name an extern crate (L-366 review).
        ("cmd::run", "crates/app/src/main.rs"),
        ("billing::fee::compute", "crates/app/src/main.rs"),
    ],
)
def test_a_child_module_head_resolves_to_nothing(specifier, importer):
    files = WS | {"crates/app/src/billing.rs"}
    assert resolve_specifier(specifier, importer, files) is None


def test_a_leading_double_colon_is_kept():
    # `::helper` names an extern crate only (Rust 2018), never a local file.
    edges = _edges("use ::helper::x;\nuse ::std::{fmt, io};\n")
    assert [e["specifier"] for e in edges] == ["::helper::x", "::std"]


def test_a_bare_crate_name_still_falls_through_unchanged():
    # `use billing;` is not a `::` path and keeps the resolution it had.
    assert resolve_specifier("billing", "crates/app/src/main.rs", WS) is None


# ------------------------------------------------------------ indented uses


@pytest.mark.parametrize(
    "text,specs",
    [
        # The guard reads every path a brace group emits, not the statement's
        # first token: `{super::*, ...}` starts with a brace (ripgrep writes
        # this style inside `mod tests`).
        ("mod tests {\n    use {super::*, std::fmt};\n}\n", ["std::fmt"]),
        ("mod tests {\n    use {self::a::B, crate::pricing::f};\n}\n", ["crate::pricing::f"]),
        ("fn f() {\n    use crate::{super_x::y};\n}\n", ["crate::super_x::y"]),
        # Unindented, the same group keeps its `super` path.
        ("use {super::*, std::fmt};\n", ["super", "std::fmt"]),
    ],
)
def test_an_indented_relative_path_inside_a_group_makes_no_edge(text, specs):
    assert [e["specifier"] for e in _edges(text)] == specs


# ------------------------------------------------------------ nested crates


NESTED = {
    "src/lib.rs",
    "src/common.rs",
    "src/crates/x/src/lib.rs",
    "src/crates/x/tests/a.rs",
    "src/crates/x/tests/common/mod.rs",
}


def test_a_test_crate_nested_under_a_top_level_src_is_its_own_root():
    got = resolve_specifier("crate::common::span", "src/crates/x/tests/a.rs", NESTED)
    assert got == "src/crates/x/tests/common/mod.rs"


def test_a_tests_module_of_the_outer_library_is_still_a_module():
    files = {"src/lib.rs", "src/pricing.rs", "src/tests/mod.rs"}
    assert resolve_specifier("crate::pricing::f", "src/tests/mod.rs", files) == "src/pricing.rs"


# ------------------------------------------------------------ lib.rs and main.rs

BOTH = {"src/lib.rs", "src/main.rs", "src/cli.rs", "src/other.rs"}


def test_an_item_of_the_root_is_unknown_when_the_crate_has_two_roots():
    # `crate::run` from a module file: lib.rs or main.rs, which declares it is
    # not in the path. It used to resolve to lib.rs.
    assert resolve_specifier("crate::run", "src/other.rs", BOTH) is None


def test_a_root_naming_its_own_item_is_no_edge():
    assert resolve_specifier("crate::helper", "src/main.rs", BOTH) is None
    assert resolve_specifier("crate::helper", "src/lib.rs", BOTH) is None


def test_a_module_file_still_resolves_in_a_two_root_crate():
    assert resolve_specifier("crate::cli::run", "src/other.rs", BOTH) == "src/cli.rs"


def test_a_single_root_crate_is_unchanged():
    files = {"src/main.rs", "src/cli.rs"}
    assert resolve_specifier("crate::run", "src/cli.rs", files) == "src/main.rs"


# ------------------------------------------------------------ end to end

TREE = {
    "src/lib.rs": "mod pricing;\nmod shop;\nmod report;\n",
    "src/pricing.rs": "pub fn compute_fee(w: i32) -> i32 { w * 5 }\n",
    "src/shop/mod.rs": "pub mod cart;\n",
    "src/shop/cart.rs": (
        "use crate::{pricing::compute_fee as fee};\n\n"
        "pub fn total(w: i32) -> i32 { fee(w) }\n"
    ),
    "src/report.rs": (
        "use crate::{shop::{cart}, pricing::compute_fee};\n\n"
        "pub fn summary(w: i32) -> i32 { compute_fee(w) + cart::total(w) }\n"
    ),
}


def test_a_caller_through_a_nested_brace_path_is_found(tmp_path):
    root = tmp_path / "repo"
    for rel, text in TREE.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    store = tmp_path / "store"
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    assert r.get("success"), r
    h = get_call_hierarchy(
        repo=r["repo"],
        symbol_id="src/pricing.rs::compute_fee#function",
        direction="callers",
        storage_path=str(store),
    )
    assert "error" not in h, h
    # `total` through a brace path under an alias, `summary` through a brace
    # path beside a nested group. Before, both recorded only `crate`.
    assert {c["name"] for c in h["callers"]} == {"total", "summary"}
