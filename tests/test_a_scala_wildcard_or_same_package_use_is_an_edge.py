"""A Scala wildcard import or same-package use is an edge (L-387).

`import shop._` (Scala 2) and `import shop.*` (Scala 3) bring in every type
the package declares, and a class used from its own package needs no import
at all. Java and Kotlin already turn both into one edge per type name the file
uses (#1375, #1377). Scala recorded `shop._` as one edge that resolves to no
file, and nothing for the same package, so the class's file:
- was listed dead by `find_dead_code` at 1.0;
- had an empty blast radius.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _all_languages_enabled(monkeypatch):
    import jcodemunch_mcp.config as config

    monkeypatch.setattr(config, "is_language_enabled", lambda *a, **k: True)


def _edges(content, path="src/main/scala/app/Main.scala"):
    from jcodemunch_mcp.parser.imports import extract_imports

    return extract_imports(content, path, "scala")


MAIN_WILDCARD = "package app\n\nimport shop._\n\nobject Main {\n  def main(args: Array[String]): Unit = println(Pricing.rate())\n}\n"


@pytest.mark.parametrize("line", ["import shop._", "import shop.*"])
def test_a_wildcard_import_names_each_type_the_file_uses(line):
    src = MAIN_WILDCARD.replace("import shop._", line)
    wild = [e for e in _edges(src) if e.get("wildcard")]
    assert {"specifier": "shop.Pricing", "names": ["Pricing"], "wildcard": "shop.*"} in wild, wild


def test_the_own_package_is_an_implicit_wildcard():
    src = "package shop\n\nobject Main {\n  def main(args: Array[String]): Unit = println(Pricing.rate())\n}\n"
    same = [e for e in _edges(src, "src/main/scala/shop/Main.scala") if e.get("same_package")]
    # One edge per type name used, as Java's; `shop.String` resolves to no
    # file and is dropped at query time (the non-vacuity test below).
    assert "shop.Pricing" in [e["specifier"] for e in same], same
    assert all(e["wildcard"] == "shop.*" for e in same), same


def test_a_name_imported_explicitly_or_declared_here_is_not_a_wildcard_edge():
    src = "package app\n\nimport shop._\nimport other.Pricing\n\nobject Main {\n  val a = Pricing.rate()\n}\n"
    specs = [e["specifier"] for e in _edges(src) if e.get("wildcard")]
    assert "shop.Pricing" not in specs and "shop.Main" not in specs, specs


def test_an_explicit_import_is_unchanged():
    src = "package app\n\nimport shop.Pricing\n\nobject Main\n"
    assert {"specifier": "shop.Pricing", "names": ["Pricing"], "member": True} in _edges(src)


SBT = 'name := "x"\nscalaVersion := "3.3.1"\n'
PRICING = "package shop\n\nobject Pricing {\n  def rate(): Int = 2\n}\n"


def _index(tmp_path, files):
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "app"
    for rel, src in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


CASES = {
    "wildcard": {"build.sbt": SBT, "src/main/scala/shop/Pricing.scala": PRICING,
                 "src/main/scala/app/Main.scala": MAIN_WILDCARD},
    "same_package": {"build.sbt": SBT, "src/main/scala/shop/Pricing.scala": PRICING,
                     "src/main/scala/shop/Main.scala": "package shop\n\nobject Main {\n  def main(args: Array[String]): Unit = println(Pricing.rate())\n}\n"},
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_used_file_is_not_dead_and_has_a_dependent(tmp_path, case):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code
    from jcodemunch_mcp.tools.get_blast_radius import get_blast_radius

    repo, storage = _index(tmp_path, CASES[case])
    out = find_dead_code(repo, storage_path=storage)
    dead = {d["file"] for d in out.get("dead_files", [])} | {d["file"] for d in out.get("dead_symbols", [])}
    assert "src/main/scala/shop/Pricing.scala" not in dead, dead
    index = IndexStore(base_path=storage).load_index(*repo.split("/", 1))
    sid = next(s["id"] for s in index.symbols if s["name"] == "Pricing")
    assert get_blast_radius(repo, sid, storage_path=storage)["importer_count"] >= 1


def test_an_unused_scala_file_is_still_reported(tmp_path):
    """Non-vacuity: a wildcard reaches only the names the file uses."""
    files = dict(CASES["wildcard"], **{"src/main/scala/shop/Unused.scala": "package shop\n\nobject Unused {\n  def never(): Int = 1\n}\n"})
    repo, storage = _index(tmp_path, files)
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    out = find_dead_code(repo, storage_path=storage)
    dead = {d["file"] for d in out.get("dead_files", [])}
    assert "src/main/scala/shop/Unused.scala" in dead, dead
