"""A Scala import written below column 0 is recorded (L-386).

`_SCALA_IMPORT` matched `^import`, so every import that Scala allows inside a
block was dropped: in a nested `package a { package b { ... } }`, in an
`object` or `class` body, and in a method. The file had no edge to what those
imports name, and every graph tool read the file as importing less than it
does.

The extractor now accepts indentation and reads the text with comments and
string literals removed first, the JVM package reader's rule, so an `import`
line inside a block comment, a doc comment or a multi-line string is still
not an import. Stored Scala records change, so `PARSER_GENERATION` moves.
"""

from __future__ import annotations

from jcodemunch_mcp.parser.imports import extract_imports
from jcodemunch_mcp.storage.index_store import PARSER_GENERATION


def _specs(src: str) -> list[str]:
    return [
        e["specifier"]
        for e in extract_imports(src, "src/main/scala/a/Main.scala", "scala")
    ]


def test_an_import_in_a_nested_package_block_is_recorded():
    src = "package a {\n  package b {\n    import shop.Cart\n    object Main\n  }\n}\n"
    assert _specs(src) == ["shop.Cart"]


def test_an_import_in_an_object_class_and_method_is_recorded():
    src = (
        "package a\n\n"
        "object Main {\n"
        "  import shop.pricing.{roundIt => rnd}\n"
        "  class Inner {\n"
        "    import shop.Cart\n"
        "    def run(): Unit = {\n"
        "      import scala.util.Try\n"
        "      ()\n"
        "    }\n"
        "  }\n"
        "}\n"
    )
    # (L-387) The same-package edges (`a.Unit`, marked `wildcard`) are the
    # wildcard test's subject; this one is about the written lines.
    edges = [e for e in extract_imports(src, "src/main/scala/a/Main.scala", "scala") if not e.get("wildcard")]
    assert [e["specifier"] for e in edges] == [
        "shop.pricing",
        "shop.Cart",
        "scala.util.Try",
    ]
    assert edges[0]["aliases"] == {"rnd": "roundIt"}


def test_a_tab_indented_rename_without_braces_is_recorded():
    src = "object Main {\n\timport shop.pricing.roundIt as rnd\n}\n"
    edges = extract_imports(src, "x.scala", "scala")
    assert edges == [
        {
            "specifier": "shop.pricing",
            "names": ["roundIt"],
            "aliases": {"rnd": "roundIt"},
        }
    ]


def test_an_import_in_a_comment_or_a_string_is_not_recorded():
    src = (
        "package a\n"
        "/* old code:\n"
        "   import legacy.Gone\n"
        "*/\n"
        "/**\n"
        "  import doc.Example\n"
        " */\n"
        "// import line.Comment\n"
        'object Main {\n  val s = """\n    import in.Text\n  """\n'
        '  val t = "import in.String"\n'
        "  import real.Thing\n"
        "}\n"
    )
    assert _specs(src) == ["real.Thing"]


def test_column_zero_imports_are_unchanged():
    src = "package a\n\nimport shop.Cart\nimport shop.pricing.{roundIt, Price => P}\nimport shop._\n"
    edges = extract_imports(src, "x.scala", "scala")
    assert edges == [
        # (L-383) A plain import names its member.
        {"specifier": "shop.Cart", "names": ["Cart"], "member": True},
        {
            "specifier": "shop.pricing",
            "names": ["roundIt", "Price"],
            "aliases": {"P": "Price"},
        },
        {"specifier": "shop._", "names": []},
    ]


def test_a_nested_block_comment_hides_its_whole_body():
    """Scala block comments nest. A strip that stops at the first `*/` left
    `import fake.X` as code (review round 1 of this fix)."""
    src = (
        "object Main {\n"
        "  /* outer /* inner */\n"
        "     import fake.X\n"
        "  */\n"
        "  import real.Thing\n"
        "}\n"
    )
    assert _specs(src) == ["real.Thing"]


def test_literals_that_look_like_delimiters_keep_the_real_import():
    """A char literal, a symbol, a backticked name, an interpolated string
    and a `//` inside a string end where Scala ends them, so the import
    after them is still read."""
    src = (
        "object Main {\n"
        "  val q = '\"'\n"
        "  val e = '\\''\n"
        "  val sym = 'foo\n"
        "  val `it's` = 1\n"
        '  val url = "http://example.com/*"\n'
        '  val s = s"${q}/*"\n'
        "  import real.Thing\n"
        "}\n"
    )
    assert _specs(src) == ["real.Thing"]


def test_an_unclosed_comment_opener_never_hides_a_later_import():
    """A `/*` the scanner cannot close (inside an interpolation it misread,
    or in XML text) is read as code. Treated as running to the end of the
    file, it dropped every later import, column-0 ones included, which the
    column-0 extractor before this fix recorded (review round 2)."""
    for line in (
        'val s = s"${"/*"}"',
        'val s = s"${ if (x) "/*" else "b" }"',
        "val x = <p>/* x</p>",
        'val t = """never closed /*',
    ):
        src = f"{line}\nimport a.B\nobject Main {{\n  import c.D\n}}\n"
        assert _specs(src) == ["a.B", "c.D"], line


class _CountingPattern:
    def __init__(self, pattern):
        self.pattern, self.calls = pattern, 0

    def search(self, *args):
        self.calls += 1
        return self.pattern.search(*args)


def test_many_unclosed_openers_cost_one_pass(monkeypatch):
    """Each unclosed `/*` rescanned to the end of the file, so N of them cost
    O(N x size): 13 s on 103 KB (review round 3). The comment scan now
    settles every opener once. Counted in marker searches, not seconds, so a
    slow box cannot fail it and a fast one cannot hide a rescan."""
    from jcodemunch_mcp.parser import imports

    lines = 2000
    for tail in ("", "*/\n", '"""\n'):
        counter = _CountingPattern(imports._SCALA_COMMENT_MARK)
        monkeypatch.setattr(imports, "_SCALA_COMMENT_MARK", counter)
        src = (
            "import a.B\n"
            + 'val x = <p>/* t</p> val t = """\n' * lines
            + tail
            + "object Main {\n  import c.D\n}\n"
        )
        assert _specs(src) == ["a.B", "c.D"], repr(tail)
        assert counter.calls <= 3 * lines + 10, (repr(tail), counter.calls)


def test_an_inner_quote_in_an_interpolation_does_not_end_the_string():
    src = 'object Main {\n  val s = s"${"x"} /* still the string */"\n  import real.Thing\n}\n'
    assert _specs(src) == ["real.Thing"]


def test_a_multi_line_selector_inside_a_block_is_recorded():
    src = "object Main {\n  import shop.{\n    Cart,\n    Price => P\n  }\n}\n"
    edges = extract_imports(src, "x.scala", "scala")
    assert edges == [
        {"specifier": "shop", "names": ["Cart", "Price"], "aliases": {"P": "Price"}}
    ]


def test_an_identifier_ending_in_import_is_not_an_import():
    src = "object Main {\n  val reimport = 1\n  def doimport(x: Int) = x\n}\n"
    assert _specs(src) == []


def test_the_parser_generation_moved():
    """Stored Scala records change on unchanged content: every index re-parses once."""
    assert PARSER_GENERATION >= 38
