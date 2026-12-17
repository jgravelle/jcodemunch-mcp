"""A Rust `mod x;` is an edge, and a crate root is an entry file (L-472).

`mod pricing;` in `src/main.rs` declares that `src/pricing.rs` is part of the
crate, and `pricing::rate()` then calls into it with no `use` line. The import
extractor read only `use`, so `pricing.rs` had no importer:
- `find_dead_code` listed it dead at 1.0;
- `get_blast_radius` reported no dependents.
`src/main.rs` itself was listed dead at 1.0 even when every other edge
resolved, because nothing imports a crate root: Cargo builds it.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _all_languages_enabled(monkeypatch):
    import jcodemunch_mcp.config as config

    monkeypatch.setattr(config, "is_language_enabled", lambda *a, **k: True)


def _edges(content, path="src/main.rs"):
    from jcodemunch_mcp.parser.imports import extract_imports

    return extract_imports(content, path, "rust")


def test_a_module_declaration_is_an_edge():
    specs = [e["specifier"] for e in _edges("mod pricing;\npub mod tax;\npub(crate) mod util;\n")]
    assert specs == ["self::pricing", "self::tax", "self::util"]


def test_an_inline_module_and_an_indented_declaration_are_not_edges():
    """`mod tests { ... }` has its body in this file, and an indented `mod x;`
    sits inside an inline module, so read at file scope it names the wrong
    directory."""
    src = "mod tests {\n    use super::*;\n    mod nested;\n}\n#[cfg(test)]\nmod helpers {\n}\n"
    assert _edges(src) == []


def test_a_declaration_in_a_comment_or_string_is_not_an_edge():
    src = "// mod old;\n/* mod gone; */\nconst S: &str = \"mod fake;\";\n"
    assert _edges(src) == []


def test_a_module_under_a_path_attribute_is_not_an_edge():
    """`#[path = "x.rs"] mod y;` loads `x.rs`; an edge to `y.rs` would keep an unrelated file live."""
    src = '#[path = "x.rs"]\nmod y;\n#[cfg(test)]\n#[path="t.rs"]\nmod w;\nmod z;\n'
    assert [e["specifier"] for e in _edges(src)] == ["self::z"]


CARGO = '[package]\nname = "shop"\nversion = "0.1.0"\n'
PRICING = "pub fn rate() -> i32 {\n    2\n}\n"


def _index(tmp_path, files):
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "app"
    for rel, src in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


def _dead_files(repo, storage):
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    out = find_dead_code(repo, storage_path=storage)
    return {d["file"] for d in out.get("dead_files", [])} | {d["file"] for d in out.get("dead_symbols", [])}


LAYOUTS = {
    "binary": {
        "Cargo.toml": CARGO,
        "src/main.rs": "mod pricing;\n\nfn main() {\n    println!(\"{}\", pricing::rate());\n}\n",
        "src/pricing.rs": PRICING,
    },
    "nested_module": {
        "Cargo.toml": CARGO,
        "src/main.rs": "mod shop;\n\nfn main() {\n    println!(\"{}\", shop::pricing::rate());\n}\n",
        "src/shop.rs": "pub mod pricing;\n",
        "src/shop/pricing.rs": PRICING,
    },
    "mod_rs": {
        "Cargo.toml": CARGO,
        "src/lib.rs": "pub mod shop;\n",
        "src/shop/mod.rs": "pub mod pricing;\n",
        "src/shop/pricing.rs": PRICING,
    },
}


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_declared_module_and_its_crate_root_are_not_dead(tmp_path, layout):
    repo, storage = _index(tmp_path, LAYOUTS[layout])
    dead = _dead_files(repo, storage)
    assert not {f for f in dead if f.endswith(".rs")}, dead


def test_the_blast_radius_of_a_declared_module_names_its_declarer(tmp_path):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.get_blast_radius import get_blast_radius

    repo, storage = _index(tmp_path, LAYOUTS["binary"])
    index = IndexStore(base_path=storage).load_index(*repo.split("/", 1))
    sid = next(s["id"] for s in index.symbols if s["name"] == "rate")
    out = get_blast_radius(repo, sid, storage_path=storage)
    assert out["importer_count"] >= 1, out


def test_an_undeclared_rust_file_is_still_reported(tmp_path):
    """Non-vacuity: a `.rs` file no `mod` declares and no crate root names is dead."""
    files = dict(LAYOUTS["binary"], **{"src/orphan.rs": "pub fn never() {}\n"})
    repo, storage = _index(tmp_path, files)
    dead = _dead_files(repo, storage)
    assert "src/orphan.rs" in dead, dead
    assert "src/main.rs" not in dead and "src/pricing.rs" not in dead, dead


@pytest.mark.parametrize("path,root", [
    ("src/main.rs", True), ("src/lib.rs", True), ("src/bin/tool.rs", True), ("build.rs", True),
    ("crates/core/src/lib.rs", True), ("examples/demo.rs", True), ("benches/speed.rs", True),
    ("src/pricing.rs", False), ("src/bin/helpers/util.rs", False), ("lib.rs", False), ("main.rs", False),
])
def test_a_crate_root_is_known_by_its_place_beside_a_manifest(path, root):
    from jcodemunch_mcp.tools._entry_points import is_rust_crate_root

    files = {"Cargo.toml", "crates/core/Cargo.toml", path}
    assert is_rust_crate_root(path, files) is root, path


def test_a_crate_root_needs_its_manifest():
    from jcodemunch_mcp.tools._entry_points import is_rust_crate_root

    assert not is_rust_crate_root("src/main.rs", {"src/main.rs"})
