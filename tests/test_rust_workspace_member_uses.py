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

from jcodemunch_mcp.tools.find_importers import find_importers
from jcodemunch_mcp.tools.index_folder import index_folder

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


def test_the_added_edge_is_served_and_not_stored(tmp_path):
    repo, store = _index(tmp_path, WORKSPACE)
    edges = _stored_and_served_edges(tmp_path, repo, store, "crates/printer/src/lib.rs")
    assert any(e.get("rust_crate_of") for e in edges["served"])
    assert edges["stored"], "the file's written edges are stored"
    assert not any(e.get("rust_crate_of") for e in edges["stored"])
