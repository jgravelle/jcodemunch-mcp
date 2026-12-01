"""(L-383) A plain Scala import names its member, and a comma import keeps every clause.

`import shop.pricing.roundIt` was recorded as `names: []`, so a
`plan_refactoring` move of a function calling `roundIt(x)` matched nothing and
moved with `needed_imports: []`. Java and Kotlin record the last segment of a
single-type import as its name and keep the full specifier, which is what the
JVM resolver reads; Scala now does the same. Scala also joins import clauses
with commas, `import a.b.C, c.d.E as F`, and only the first clause was read.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.imports import extract_imports
from jcodemunch_mcp.storage.index_store import PARSER_GENERATION
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import _format_import_line, plan_refactoring


def _edges(text):
    return [
        {k: e[k] for k in ("specifier", "names", "aliases", "member") if k in e}
        for e in extract_imports(text, "M.scala", "scala")
    ]


@pytest.mark.parametrize(
    "text,edges",
    [
        (
            "import shop.pricing.roundIt\n",
            [
                {
                    "specifier": "shop.pricing.roundIt",
                    "names": ["roundIt"],
                    "member": True,
                }
            ],
        ),
        (
            "  import shop.models.Order\n",
            [{"specifier": "shop.models.Order", "names": ["Order"], "member": True}],
        ),
        # A wildcard and `given` select no member name.
        ("import shop.pricing._\n", [{"specifier": "shop.pricing._", "names": []}]),
        ("import shop.pricing.*\n", [{"specifier": "shop.pricing", "names": []}]),
        (
            "import shop.pricing.given\n",
            [{"specifier": "shop.pricing.given", "names": []}],
        ),
        # A single segment names a package, not a member.
        ("import shop\n", [{"specifier": "shop", "names": []}]),
        # The brace form is no plain import, even when its one selector
        # repeats the last segment.
        ("import shop.Fees.{Fees}\n", [{"specifier": "shop.Fees", "names": ["Fees"]}]),
        # Comma-joined clauses: every one is an edge, in source order.
        (
            "import a.b.C, c.d.E as F\n",
            [
                {"specifier": "a.b.C", "names": ["C"], "member": True},
                {"specifier": "c.d", "names": ["E"], "aliases": {"F": "E"}},
            ],
        ),
        (
            "import a.b.{C, D}, e.f.G\n",
            [
                {"specifier": "a.b", "names": ["C", "D"]},
                {"specifier": "e.f.G", "names": ["G"], "member": True},
            ],
        ),
        (
            "import a.b.C , e.f._, g.h.{I => J}\n",
            [
                {"specifier": "a.b.C", "names": ["C"], "member": True},
                {"specifier": "e.f._", "names": []},
                {"specifier": "g.h", "names": ["I"], "aliases": {"J": "I"}},
            ],
        ),
        (
            "import a.b.*, e.f.G\n",
            [
                {"specifier": "a.b", "names": []},
                {"specifier": "e.f.G", "names": ["G"], "member": True},
            ],
        ),
        # A comma inside a selector is not a clause separator.
        (
            "import a.b.{C, D => E}\n",
            [{"specifier": "a.b", "names": ["C", "D"], "aliases": {"E": "D"}}],
        ),
        # A statement cannot begin with `,` or end with one, so a newline
        # on either side of the comma does not end the import (review of
        # this fix): a formatter writes a long comma import this way.
        (
            "import a.b.C,\n  d.e.F\n",
            [
                {"specifier": "a.b.C", "names": ["C"], "member": True},
                {"specifier": "d.e.F", "names": ["F"], "member": True},
            ],
        ),
        (
            "import a.b.C\n  , x.y.Z\n",
            [
                {"specifier": "a.b.C", "names": ["C"], "member": True},
                {"specifier": "x.y.Z", "names": ["Z"], "member": True},
            ],
        ),
        # A line with no comma ends the import.
        (
            "import a.b.C\nval x = 1\n",
            [{"specifier": "a.b.C", "names": ["C"], "member": True}],
        ),
    ],
)
def test_each_clause_is_recorded(text, edges):
    assert _edges(text) == edges


@pytest.mark.parametrize(
    "imp,line",
    [
        # A plain import: the specifier already ends in the member.
        (
            {"specifier": "shop.pricing.roundIt", "names": ["roundIt"], "member": True},
            "import shop.pricing.roundIt",
        ),
        # The brace form with one selector is written as before, even when
        # the selector repeats the last segment (review of this fix: a rule
        # keyed on the specifier's ending wrote `import shop.Fees`).
        (
            {"specifier": "shop.Fees", "names": ["Fees"]},
            "import shop.Fees.Fees",
        ),
        (
            {"specifier": "shop.pricing", "names": ["roundIt"]},
            "import shop.pricing.roundIt",
        ),
        (
            {"specifier": "c.d", "names": ["E"], "aliases": {"F": "E"}},
            "import c.d.{E => F}",
        ),
    ],
)
def test_the_written_line_does_not_repeat_the_member(imp, line):
    assert _format_import_line(imp, "scala") == line


@pytest.mark.parametrize(
    "text,line",
    [
        ("import shop.pricing.roundIt\n", "import shop.pricing.roundIt"),
        ("import shop.Fees.{Fees}\n", "import shop.Fees.Fees"),
        (
            "import shop.pricing.roundIt as rnd\n",
            "import shop.pricing.{roundIt => rnd}",
        ),
    ],
)
def test_a_recorded_import_is_written_back_as_the_same_import(text, line):
    (edge,) = extract_imports(text, "M.scala", "scala")
    assert _format_import_line(edge, "scala") == line


FILES = {
    "src/shop/pricing.scala": "package shop\n\nobject pricing {\n  def roundIt(x: Int): Int = x\n}\n",
    "src/shop/tax.scala": "package shop\n\nobject tax {\n  def addTax(x: Int): Int = x\n}\n",
    "src/shop/fees.scala": (
        "package shop\n"
        "\n"
        "import shop.pricing.roundIt\n"
        "import shop.pricing.roundIt, shop.tax.addTax as tx\n"
        "\n"
        "object fees {\n"
        "  def fee(x: Int): Int = roundIt(x) + 1\n"
        "  def taxed(x: Int): Int = tx(x)\n"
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


def test_a_moved_function_keeps_its_plain_import(repo):
    name, store = repo
    plan = plan_refactoring(
        name, "fee", "move", new_file="src/shop/fees2.scala", storage_path=store
    )
    assert "error" not in plan, plan
    assert "import shop.pricing.roundIt" in plan["destination"]["needed_imports"], plan[
        "destination"
    ]


def test_a_moved_function_keeps_its_second_clause(repo):
    name, store = repo
    plan = plan_refactoring(
        name, "taxed", "move", new_file="src/shop/fees2.scala", storage_path=store
    )
    assert "error" not in plan, plan
    assert "import shop.tax.{addTax => tx}" in plan["destination"]["needed_imports"], (
        plan["destination"]
    )


TOP_LEVEL = {
    "scala": {
        "src/main/scala/shop/util.scala": "package shop\n\ndef helper(x: Int): Int = x\n",
        "src/main/scala/app/fees.scala": (
            "package app\n\nimport shop.helper\n\nobject fees {\n"
            "  def fee(x: Int): Int = helper(x) + 1\n}\n"
        ),
        "dest": "src/main/scala/app/fees2.scala",
        "want": ["import shop.helper"],
    },
    "kotlin": {
        "src/main/kotlin/shop/Util.kt": "package shop\n\nfun helper(x: Int): Int = x\n",
        "src/main/kotlin/app/Fees.kt": (
            "package app\n\nimport shop.helper\n\nfun fee(x: Int): Int = helper(x) + 1\n"
        ),
        "dest": "src/main/kotlin/app/Fees2.kt",
        "want": ["import shop.helper"],
    },
}


@pytest.mark.parametrize("lang", sorted(TOP_LEVEL))
def test_a_move_writes_no_derived_edge(tmp_path, lang):
    """(L-383 review) `import shop.helper` of a top-level function makes the
    index derive an edge to the declaring file (`declared_by`, #1376). That
    edge is no line of the file, so a move must not write it: it wrote
    `import shop.util`, which names no object in Scala, and
    `import shop.Util.helper` in Kotlin."""
    case = dict(TOP_LEVEL[lang])
    dest, want = case.pop("dest"), case.pop("want")
    root, store = tmp_path / "repo", tmp_path / "store"
    for rel, text in case.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8", newline="\n")
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    assert r.get("success"), r
    plan = plan_refactoring(
        r["repo"], "fee", "move", new_file=dest, storage_path=str(store)
    )
    assert "error" not in plan, plan
    assert plan["destination"]["needed_imports"] == want, plan["destination"]


def test_parser_generation_moved():
    # Stored Scala records change on unchanged content, so every index re-parses.
    assert PARSER_GENERATION >= 39
