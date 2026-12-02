"""(L-377) A Scala import rename is recorded, and the code that reads aliases sees it.

`import shop.pricing.{roundIt => rnd}` was recorded as `names: ["roundIt"]`
with no `aliases`, so a `plan_refactoring` move of a function calling `rnd()`
kept no import for it, and the call graph could not match the call written
under its local name once Scala imports resolve (L-382). L-360 gave every other extractor that reads a rename
`aliases: {local: imported}`; the Scala one was missed. Scala 3 spells the
same rename `{roundIt as rnd}` inside braces and `roundIt as rnd` without.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.imports import extract_imports
from jcodemunch_mcp.storage.index_store import PARSER_GENERATION
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import _format_import_line, plan_refactoring


def _edges(text):
    return {e["specifier"]: e for e in extract_imports(text, "M.scala", "scala")}


@pytest.mark.parametrize(
    "text,names,aliases",
    [
        ("import shop.pricing.{roundIt => rnd}\n", ["roundIt"], {"rnd": "roundIt"}),
        (
            "import shop.pricing.{roundIt => rnd, other}\n",
            ["roundIt", "other"],
            {"rnd": "roundIt"},
        ),
        (
            "import shop.pricing.{roundIt as rnd, other}\n",
            ["roundIt", "other"],
            {"rnd": "roundIt"},
        ),
        (
            "import shop.pricing.{\n  roundIt => rnd,\n  other\n}\n",
            ["roundIt", "other"],
            {"rnd": "roundIt"},
        ),
        # Scala 3 renames a single member without braces; it means the same
        # as the brace form, so it is recorded the same way.
        ("import shop.pricing.roundIt as rnd\n", ["roundIt"], {"rnd": "roundIt"}),
    ],
)
def test_a_rename_is_recorded_as_an_alias(text, names, aliases):
    edge = _edges(text)["shop.pricing"]
    assert edge["names"] == names
    assert edge.get("aliases") == aliases


@pytest.mark.parametrize(
    "text,spec,names",
    [
        # A hidden name binds nothing, so it is no alias.
        ("import shop.pricing.{roundIt => _, other}\n", "shop.pricing", ["other"]),
        (
            "import shop.pricing.{roundIt, other}\n",
            "shop.pricing",
            ["roundIt", "other"],
        ),
        # (L-383) A plain import names its member; it recorded none.
        ("import shop.pricing.roundIt\n", "shop.pricing.roundIt", ["roundIt"]),
        # A rename to the same name is no rename.
        ("import shop.pricing.{roundIt => roundIt}\n", "shop.pricing", ["roundIt"]),
        # The bare form hides the same way the brace form does.
        ("import shop.pricing.roundIt as _\n", "shop.pricing", []),
        # `given` is no member name, as in the brace form.
        ("import shop.pricing.given as G\n", "shop.pricing.given", []),
        # The rename word must sit on the import's own line.
        ("import shop.pricing.roundIt\nas rnd\n", "shop.pricing.roundIt", ["roundIt"]),
        ("import shop.pricing.roundIt // as rnd\n", "shop.pricing.roundIt", ["roundIt"]),
    ],
)
def test_no_rename_records_no_alias(text, spec, names):
    edge = _edges(text)[spec]
    assert edge["names"] == names
    assert "aliases" not in edge


@pytest.mark.parametrize(
    "imp,line",
    [
        (
            {
                "specifier": "shop.pricing",
                "names": ["roundIt"],
                "aliases": {"rnd": "roundIt"},
            },
            "import shop.pricing.{roundIt => rnd}",
        ),
        (
            {
                "specifier": "shop.pricing",
                "names": ["other", "roundIt"],
                "aliases": {"rnd": "roundIt"},
            },
            "import shop.pricing.{other, roundIt => rnd}",
        ),
        # One name bound plain and renamed, and one name renamed twice:
        # every binding is written once.
        (
            {"specifier": "a.b", "names": ["C", "C"], "aliases": {"D": "C"}},
            "import a.b.{C, C => D}",
        ),
        (
            {"specifier": "a.b", "names": ["C", "C"], "aliases": {"D": "C", "E": "C"}},
            "import a.b.{C => D, C => E}",
        ),
        # Without a rename the line is written as before.
        (
            {"specifier": "shop.pricing", "names": ["roundIt"]},
            "import shop.pricing.roundIt",
        ),
        (
            {"specifier": "shop.pricing", "names": ["a", "b"]},
            "import shop.pricing.{a, b}",
        ),
    ],
)
def test_the_written_line_keeps_the_rename(imp, line):
    assert _format_import_line(imp, "scala") == line


FILES = {
    "src/shop/pricing.scala": "package shop\n\nobject pricing {\n  def roundIt(x: Int): Int = x\n}\n",
    "src/shop/fees.scala": (
        "package shop\n"
        "\n"
        "import shop.pricing.{roundIt => rnd}\n"
        "\n"
        "object fees {\n"
        "  def fee(x: Int): Int = rnd(x) + 1\n"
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
    assert r.get("success"), r
    return r["repo"], str(store)


def test_a_moved_function_keeps_its_renamed_import(repo):
    name, store = repo
    plan = plan_refactoring(
        name, "fee", "move", new_file="src/shop/fees2.scala", storage_path=store
    )
    assert "error" not in plan, plan
    assert (
        "import shop.pricing.{roundIt => rnd}" in plan["destination"]["needed_imports"]
    ), plan["destination"]


def test_parser_generation_moved():
    # Stored Scala records change on unchanged content, so every index re-parses.
    assert PARSER_GENERATION >= 37
