"""L-367: a Rust `use` of a sibling workspace crate reaches the file it names.

`use grep_searcher::Searcher;` in ripgrep's `crates/printer` names the package
`grep-searcher` in `crates/searcher/`. The resolver reads paths only, and the
crate name in a `use` is not a path: it is the member's `Cargo.toml` package
name with `-` read as `_`, its `[lib] name` when one is set, or the key of a
dependency renamed with `package =`. So every such import reached no file, and
a function called only from another member had no importer.

The edge is ADDED at index construction from each member's `Cargo.toml`, the
Go `go.mod` shape (L-264): the resolver stays path-only, and an added edge is
derived again on every load and never stored.

⚠ A name binds only through a dependency the importer's own `Cargo.toml`
declares. ripgrep keeps the package `grep-regex` in `crates/regex/`, and
`crates/matcher` imports `regex::bytes::Regex` from the registry crate
`regex`: a directory-name rule bound that import to the wrong library (tried
in L-366 and dropped).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from jcodemunch_mcp.tools.find_importers import find_importers
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

# The shape of ripgrep at 3fce3b5b: a root binary package whose source sits in
# `crates/core/`, and library members whose directory names differ from their
# package names.
WORKSPACE = {
    "Cargo.toml": (
        '[package]\nname = "ripgrep"\nversion = "15.2.0"\n'
        'description = """\nA [bracketed] line inside a multi-line string.\nname = "not-a-package"\n"""\n'
        'exclude = [\n  "/ci/",\n  "[odd]",\n]\n\n'
        '[[bin]]\npath = "crates/core/main.rs"\nname = "rg"\n\n'
        '[dependencies]\ngrep = { version = "0.4.1", path = "crates/grep" }\nanyhow = "1.0.75"\n\n'
        '[workspace]\nmembers = ["crates/*"]\n\n'
        '[workspace.dependencies]\nmatcher-renamed = { package = "grep-matcher", path = "crates/matcher" }\n'
    ),
    "crates/core/main.rs": "use grep::searcher::Searcher;\nmod flags;\nfn main() { flags::run(); }\n",
    "crates/core/flags.rs": "use grep::printer::Standard;\npub fn run() {}\n",
    "crates/grep/Cargo.toml": (
        '[package]\nname = "grep"\n\n[dependencies]\n'
        'grep-searcher = { path = "../searcher" }\n'
        'grep-printer = { path = "../printer" }\n'
    ),
    "crates/grep/src/lib.rs": "pub use grep_searcher as searcher;\npub use grep_printer as printer;\n",
    "crates/searcher/Cargo.toml": (
        '[package]\nname = "grep-searcher"\n\n'
        '[dependencies]\ngrep-matcher = { path = "../matcher" }\n'
        'memmap = { package = "memmap2", version = "0.9.0" }\n\n'
        '[dev-dependencies]\nregex = "1.9.5"\n'
    ),
    "crates/searcher/src/lib.rs": "pub mod sink;\npub mod searcher;\npub use crate::searcher::Searcher;\n",
    "crates/searcher/src/sink.rs": "pub trait Sink {}\n",
    "crates/searcher/src/searcher/mod.rs": "use grep_matcher::Matcher;\npub struct Searcher;\n",
    # An integration test uses its own package's library by its crate name,
    # with no dependency declared.
    "crates/searcher/tests/basic.rs": "use grep_searcher::sink::Sink;\n#[test]\nfn t() {}\n",
    "crates/printer/Cargo.toml": (
        '[package]\nname = "grep-printer"\n\n'
        '[dependencies.grep-searcher]\npath = "../searcher"\n\n'
        '[dependencies]\nsearch-alias = { package = "grep-searcher", path = "../searcher" }\n'
        'matcher-renamed = { workspace = true }\n'
    ),
    "crates/printer/src/lib.rs": (
        "use grep_searcher::{Searcher, sink::Sink};\n"
        "use search_alias::sink;\n"
        "use matcher_renamed::Matcher;\n"
        "pub struct Standard;\n"
    ),
    "crates/matcher/Cargo.toml": '[package]\nname = "grep-matcher"\n\n[lib]\nname = "grep_matcher"\n\n[dev-dependencies]\nregex = "1"\n',
    "crates/matcher/src/lib.rs": "pub trait Matcher {}\n",
    # The registry crate `regex`, and a member package `grep-regex` that lives
    # in `crates/regex/`.
    "crates/matcher/tests/util.rs": "use regex::bytes::Regex;\n",
    "crates/regex/Cargo.toml": '[package]\nname = "grep-regex"\n\n[lib]\nname = "rgx"\npath = "src/main_lib.rs"\n',
    "crates/regex/src/main_lib.rs": "pub mod literal;\n",
    "crates/regex/src/literal.rs": "pub fn lit() {}\n",
    # A member that names `grep-regex` gets it under its `[lib] name`.
    "crates/index/Cargo.toml": '[package]\nname = "grep-index"\n\n[target.\'cfg(unix)\'.dependencies]\ngrep-regex = { path = "../regex" }\n',
    "crates/index/src/lib.rs": "use rgx::literal::lit;\nuse grep_regex::literal;\n",
    # A member that imports a sibling it does not declare.
    "crates/cli/Cargo.toml": '[package]\nname = "grep-cli"\n',
    "crates/cli/src/lib.rs": "use grep_searcher::Searcher;\n",
}


def _index(tmp_path, files: dict[str, str]):
    src = tmp_path / "src"
    for rel, text in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    store = tmp_path / "store"
    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"], r
    return r["repo"], str(store)


def _importers(repo, store, path) -> set[str]:
    r = find_importers(repo, file_path=path, storage_path=store)
    assert "error" not in r, r
    return {i["file"] for i in r["importers"]}


def test_a_declared_sibling_crate_reaches_its_library_root(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    assert "crates/printer/src/lib.rs" in _importers(repo, store, "crates/searcher/src/lib.rs")


def test_a_path_into_a_sibling_crate_reaches_the_module_file(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    # `grep_searcher::sink::Sink` from a brace group names `sink.rs`.
    assert "crates/printer/src/lib.rs" in _importers(repo, store, "crates/searcher/src/sink.rs")
    # `grep_matcher::Matcher` from a `mod.rs` file.
    assert "crates/searcher/src/searcher/mod.rs" in _importers(repo, store, "crates/matcher/src/lib.rs")


def test_the_root_package_owns_a_bin_outside_any_member(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    # `crates/core/` has no Cargo.toml; the root package's dependency `grep`
    # is what `use grep::...` names there.
    assert "crates/core/main.rs" in _importers(repo, store, "crates/grep/src/lib.rs")
    assert "crates/core/flags.rs" in _importers(repo, store, "crates/grep/src/lib.rs")


def test_a_renamed_dependency_binds_by_its_key(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    # `search-alias = { package = "grep-searcher" }` and `use search_alias::sink`.
    assert "crates/printer/src/lib.rs" in _importers(repo, store, "crates/searcher/src/sink.rs")
    # Renamed in `[workspace.dependencies]`, taken with `workspace = true`.
    assert "crates/printer/src/lib.rs" in _importers(repo, store, "crates/matcher/src/lib.rs")


def test_a_lib_name_and_lib_path_override_the_package_name(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    # `[lib] name = "rgx"`, `path = "src/main_lib.rs"`, declared in a
    # `[target.'cfg(unix)'.dependencies]` table.
    assert "crates/index/src/lib.rs" in _importers(repo, store, "crates/regex/src/literal.rs")


@pytest.mark.usefixtures("the_disk_confirms")
def test_the_package_name_is_not_the_crate_name_when_lib_name_is_set(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    # `use grep_regex::literal` names no crate: the library is `rgx`. The one
    # importer of `literal.rs` is the `rgx::` line of the same file, so check
    # the specifier instead.
    edges = _stored_and_served_edges(tmp_path, repo, store, "crates/index/src/lib.rs")
    added = [e for e in edges["served"] if e.get("rust_crate_of")]
    assert {e["rust_crate_of"] for e in added} == {"rgx::literal::lit"}


def test_an_integration_test_reaches_its_own_library_by_crate_name(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    assert "crates/searcher/tests/basic.rs" in _importers(repo, store, "crates/searcher/src/sink.rs")


def test_a_registry_crate_does_not_bind_to_a_member_directory(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    # `use regex::bytes::Regex` is the registry crate, not `crates/regex/`.
    for f in ("crates/regex/src/main_lib.rs", "crates/regex/src/literal.rs"):
        assert "crates/matcher/tests/util.rs" not in _importers(repo, store, f)


def test_an_undeclared_sibling_reaches_nothing(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    assert "crates/cli/src/lib.rs" not in _importers(repo, store, "crates/searcher/src/lib.rs")


def test_a_bracket_inside_a_multi_line_string_is_not_a_table(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    # The root package keeps its name and its `[dependencies]` past the
    # description and the `exclude` array.
    assert "crates/core/main.rs" in _importers(repo, store, "crates/grep/src/lib.rs")


def _stored_and_served_edges(tmp_path, repo, store, path):
    from jcodemunch_mcp.storage.index_store import IndexStore

    owner, name = repo.split("/", 1)
    index = IndexStore(base_path=store).load_index(owner, name)
    served = index.imports.get(path) or []
    dbs = list(Path(store).glob("*.db"))
    assert dbs
    stored = []
    for db in dbs:
        con = sqlite3.connect(str(db))
        try:
            row = con.execute("SELECT imports FROM files WHERE path = ?", (path,)).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            con.close()
        if row and row[0]:
            stored = json.loads(row[0])
    return {"served": served, "stored": stored}


@pytest.mark.usefixtures("the_disk_confirms")
def test_the_added_edge_is_served_and_not_stored(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    edges = _stored_and_served_edges(tmp_path, repo, store, "crates/printer/src/lib.rs")
    assert any(e.get("rust_crate_of") for e in edges["served"])
    assert edges["stored"], "the file's written edges are stored"
    assert not any(e.get("rust_crate_of") for e in edges["stored"])


# ------------------------------------------------- review round 1 (L-367)
#
# Each case below is one guard of the reader or the binding rule; the test
# fails when that guard is removed (checked by mutation before review).

SEARCHER = {
    "crates/searcher/Cargo.toml": '[package]\nname = "grep-searcher"\n',
    "crates/searcher/src/lib.rs": "pub mod sink;\n",
    "crates/searcher/src/sink.rs": "pub trait Sink {}\n",
}


def _one(tmp_path, files, importer, target):
    repo, store = _index(tmp_path, {**SEARCHER, **files})
    return importer in _importers(repo, store, target)


def test_a_registry_dependency_does_not_bind_to_a_member_of_its_name(tmp_path):
    # `regex = "1"` is the registry crate even when a member is named `regex`.
    assert not _one(tmp_path, {
        "third/regex/Cargo.toml": '[package]\nname = "regex"\n',
        "third/regex/src/lib.rs": "pub fn r() {}\n",
        "a/Cargo.toml": '[package]\nname = "a"\n\n[dependencies]\nregex = "1"\n',
        "a/src/lib.rs": "use regex::r;\n",
    }, "a/src/lib.rs", "third/regex/src/lib.rs")


def test_a_trailing_comment_is_not_read_as_a_rename(tmp_path):
    files = {
        "g/Cargo.toml": '[package]\nname = "grep"\n',
        "g/src/lib.rs": "pub fn x() {}\n",
        "p/Cargo.toml": (
            '[package]\nname = "p"\n\n[dependencies]\n'
            'grep = { path = "../g" } # formerly package = "grep-searcher", path = "../crates/searcher"\n'
        ),
        "p/src/lib.rs": "use grep::x;\n",
    }
    repo, store = _index(tmp_path, {**SEARCHER, **files})
    assert "p/src/lib.rs" in _importers(repo, store, "g/src/lib.rs")
    assert "p/src/lib.rs" not in _importers(repo, store, "crates/searcher/src/lib.rs")


def test_a_table_inside_a_multi_line_string_is_not_read(tmp_path):
    assert not _one(tmp_path, {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\ndescription = """\n'
            '[dependencies]\ngrep-searcher = { path = "../crates/searcher" }\n"""\n'
        ),
        "cli/src/lib.rs": "use grep_searcher::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")


def test_an_escaped_quote_run_does_not_end_a_multi_line_string(tmp_path):
    bs = chr(92)
    assert not _one(tmp_path, {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\ndescription = """\nhas ' + bs + '""" inside\n'
            '[dependencies]\ngrep-searcher = { path = "../crates/searcher" }\n"""\n'
        ),
        "cli/src/lib.rs": "use grep_searcher::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")


def test_a_table_inside_a_multi_line_array_is_not_read(tmp_path):
    assert not _one(tmp_path, {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\nmetadata = [\n["dependencies"]\n]\n'
            'grep-searcher = { path = "../crates/searcher" }\n'
        ),
        "cli/src/lib.rs": "use grep_searcher::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")


def test_a_multi_line_inline_table_keeps_its_rename(tmp_path):
    assert _one(tmp_path, {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\n\n[dependencies]\nalias = {\n'
            '  package = "grep-searcher",\n  path = "../crates/searcher",\n}\n'
        ),
        "cli/src/lib.rs": "use alias::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")


def test_a_package_name_that_disagrees_with_the_path_binds_nothing(tmp_path):
    assert not _one(tmp_path, {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\n\n[dependencies]\n'
            'alias = { package = "something-else", path = "../crates/searcher" }\n'
        ),
        "cli/src/lib.rs": "use alias::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")


def test_workspace_true_reads_the_nearest_workspace(tmp_path):
    # The outer workspace gives `foo` a path; the inner, independent one takes
    # `foo` from the registry. A member of the inner one binds nothing.
    assert not _one(tmp_path, {
        "Cargo.toml": (
            '[workspace]\nmembers = ["crates/*"]\n\n[workspace.dependencies]\n'
            'foo = { package = "grep-searcher", path = "crates/searcher" }\n'
        ),
        "inner/Cargo.toml": '[workspace]\nmembers = ["m"]\n\n[workspace.dependencies]\nfoo = "1"\n',
        "inner/m/Cargo.toml": '[package]\nname = "m"\n\n[dependencies]\nfoo = { workspace = true }\n',
        "inner/m/src/lib.rs": "use foo::sink::Sink;\n",
    }, "inner/m/src/lib.rs", "crates/searcher/src/sink.rs")


def test_a_library_at_the_package_root_never_reaches_build_rs(tmp_path):
    files = {
        "x/Cargo.toml": '[package]\nname = "x"\n\n[lib]\npath = "lib.rs"\n',
        "x/lib.rs": "pub struct Thing;\n",
        "x/build.rs": "fn main() {}\n",
        "y/Cargo.toml": '[package]\nname = "y"\n\n[dependencies]\nx = { path = "../x" }\n',
        "y/src/lib.rs": "use x::build::Thing;\n",
    }
    repo, store = _index(tmp_path, files)
    assert "y/src/lib.rs" not in _importers(repo, store, "x/build.rs")
    assert "y/src/lib.rs" in _importers(repo, store, "x/lib.rs")


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_target_file_is_never_the_file_a_path_names(tmp_path):
    # `src/bin/tool.rs` is a crate of its own, not the library module
    # `bin::tool`, so the path is an item of the library root. Read the served
    # edges: `find_importers` drops a file importing itself.
    repo, store = _index(tmp_path, {
        "t/Cargo.toml": '[package]\nname = "tool"\n',
        "t/src/lib.rs": "pub mod bin;\n",
        "t/src/bin/tool.rs": "use tool::bin::tool;\nfn main() {}\n",
    })
    edges = _stored_and_served_edges(tmp_path, repo, store, "t/src/bin/tool.rs")["served"]
    added = [e["specifier"] for e in edges if e.get("rust_crate_of")]
    assert added == ["../lib.rs"], edges


def test_a_library_module_naming_its_own_crate_gains_no_edge(tmp_path):
    # Only a target of the package reaches its library by crate name; a
    # module of the library itself (a `/*! use tool::...` doc block, L-370)
    # does not.
    repo, store = _index(tmp_path, {
        "t/Cargo.toml": '[package]\nname = "tool"\n',
        "t/src/lib.rs": "pub mod core;\npub mod util;\n",
        "t/src/core.rs": "pub fn run() {}\n",
        "t/src/util.rs": "use tool::core::run;\n",
    })
    assert "t/src/util.rs" not in _importers(repo, store, "t/src/core.rs")


def test_a_nested_tests_dir_is_not_a_target_of_the_outer_package(tmp_path):
    # Cargo finds targets in `<pkg>/tests`, not in `tools/gen/tests`.
    repo, store = _index(tmp_path, {
        "Cargo.toml": '[package]\nname = "r"\n',
        "src/lib.rs": "pub fn x() {}\n",
        "tools/gen/tests/a.rs": "use r::x;\n",
    })
    assert "tools/gen/tests/a.rs" not in _importers(repo, store, "src/lib.rs")


def test_a_build_dependency_reaches_build_rs_alone(tmp_path):
    files = {
        "b/Cargo.toml": '[package]\nname = "b"\n',
        "b/src/lib.rs": "pub mod m;\n",
        "b/src/m.rs": "pub fn f() {}\n",
        "a/Cargo.toml": '[package]\nname = "a"\n\n[build-dependencies]\nb = { path = "../b" }\n',
        "a/src/lib.rs": "use b::m::f;\n",
        "a/build.rs": "use b::m::f;\nfn main() {}\n",
    }
    repo, store = _index(tmp_path, files)
    got = _importers(repo, store, "b/src/m.rs")
    assert "a/build.rs" in got
    assert "a/src/lib.rs" not in got


def _same_key_in_two_tables(tmp_path, normal: str, build: str):
    # One key in `[dependencies]` and `[build-dependencies]`: Cargo reads each
    # table on its own, so a `path` in one never binds the other.
    files = {
        "b/Cargo.toml": '[package]\nname = "b"\n',
        "b/src/lib.rs": "pub mod m;\n",
        "b/src/m.rs": "pub fn f() {}\n",
        "a/Cargo.toml": (
            '[package]\nname = "a"\n\n[dependencies]\nb = ' + normal
            + '\n\n[build-dependencies]\nb = ' + build + '\n'
        ),
        "a/src/lib.rs": "use b::m::f;\n",
        "a/build.rs": "use b::m::f;\nfn main() {}\n",
    }
    repo, store = _index(tmp_path, files)
    return _importers(repo, store, "b/src/m.rs")


def test_a_build_dependency_path_does_not_bind_a_registry_dependency_of_the_same_key(tmp_path):
    got = _same_key_in_two_tables(tmp_path, '"1"', '{ path = "../b" }')
    assert "a/build.rs" in got
    assert "a/src/lib.rs" not in got


def test_a_dependency_path_does_not_bind_a_registry_build_dependency_of_the_same_key(tmp_path):
    got = _same_key_in_two_tables(tmp_path, '{ path = "../b" }', '"1"')
    assert "a/src/lib.rs" in got
    assert "a/build.rs" not in got


def test_a_package_equal_to_its_key_is_no_rename(tmp_path):
    # `grep-regex = { package = "grep-regex" }` keeps the library's `[lib] name`.
    assert _one(tmp_path, {
        "rx/Cargo.toml": '[package]\nname = "grep-regex"\n\n[lib]\nname = "rgx"\n',
        "rx/src/lib.rs": "pub fn lit() {}\n",
        "u/Cargo.toml": '[package]\nname = "u"\n\n[dependencies]\ngrep-regex = { package = "grep-regex", path = "../rx" }\n',
        "u/src/lib.rs": "use rgx::lit;\n",
    }, "u/src/lib.rs", "rx/src/lib.rs")


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_brace_or_bracket_inside_a_string_does_not_move_the_reader(tmp_path):
    # `registry = "x{"` must not open a multi-line table that swallows the next
    # line's `path`; `"a]"` must not close an array early.
    assert not _one(tmp_path, {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\n\n[dependencies]\n'
            'grep-searcher = { version = "1", registry = "x{" }\n'
            'path = "../crates/searcher" }\n'
        ),
        "cli/src/lib.rs": "use grep_searcher::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")
    assert not _one(tmp_path / "b", {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\nkeywords = [\n  "a]",\n["dependencies"]\n]\n'
            'grep-searcher = { path = "../crates/searcher" }\n'
        ),
        "cli/src/lib.rs": "use grep_searcher::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")


def test_a_multi_line_string_inside_an_array_holds_the_array_open(tmp_path):
    assert not _one(tmp_path, {
        "cli/Cargo.toml": (
            '[package]\nname = "grep-cli"\nmetadata = [\n  """\n]\n[dependencies]\n'
            'grep-searcher = { path = "../crates/searcher" }\n""",\n]\n'
        ),
        "cli/src/lib.rs": "use grep_searcher::sink::Sink;\n",
    }, "cli/src/lib.rs", "crates/searcher/src/sink.rs")


def test_main_rs_benches_and_a_multi_file_example_reach_their_own_library(tmp_path):
    repo, store = _index(tmp_path, {
        "t/Cargo.toml": '[package]\nname = "tool"\n',
        "t/src/lib.rs": "pub mod core;\n",
        "t/src/core.rs": "pub fn run() {}\n",
        "t/src/main.rs": "use tool::core::run;\nfn main() { run() }\n",
        "t/benches/speed.rs": "use tool::core::run;\n",
        "t/examples/demo/main.rs": "use tool::core::run;\nfn main() {}\n",
    })
    got = _importers(repo, store, "t/src/core.rs")
    assert {"t/src/main.rs", "t/benches/speed.rs", "t/examples/demo/main.rs"} <= got


def test_a_re_derive_replaces_the_added_edges_rather_than_adding_to_them():
    from jcodemunch_mcp.parser.imports import RUST_CRATE_EDGE_KEY, augment_rust_workspace_edges

    crates = {
        "a": {"dir": "a", "package": "a", "crate": "a", "lib_file": "a/src/lib.rs",
              "deps": {"dependencies": {"b": {"package": None, "path": "../b", "workspace": False}}}},
        "b": {"dir": "b", "package": "b", "crate": "b", "lib_file": "b/src/lib.rs", "deps": {}},
    }
    files = frozenset({"a/src/lib.rs", "b/src/lib.rs", "b/src/m.rs"})
    imports = {"a/src/lib.rs": [{"specifier": "b::m::X", "names": []}]}
    assert augment_rust_workspace_edges(imports, "/unused", files, crates=crates) == 1
    first = [dict(e) for e in imports["a/src/lib.rs"]]
    # The member moved its module: the stale edge must go, not stay beside the new one.
    files2 = frozenset({"a/src/lib.rs", "b/src/lib.rs"})
    assert augment_rust_workspace_edges(imports, "/unused", files2, crates=crates) == 1
    added = [e for e in imports["a/src/lib.rs"] if RUST_CRATE_EDGE_KEY in e]
    assert [e["specifier"] for e in added] == ["../../b/src/lib.rs"]
    assert any(e["specifier"] == "../../b/src/m.rs" for e in first)
