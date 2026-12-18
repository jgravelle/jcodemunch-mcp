"""A Kotlin annotation the grammar reads as an expression is kept (L-462).

tree-sitter-kotlin reads `@GetMapping("/x")` above an expression-bodied
`fun f() = g(this)` followed by another declaration as a `prefix_expression`
(the annotation `@GetMapping` applied to the parenthesised expression
`("/x")`, really its argument list) that sits BEFORE the function, so the
annotation never reaches the function's `modifiers` and the function recorded
none. The misread happens at the top level of a file (a class body parses
correctly, pinned below), which is where Jetpack Compose writes its
`@Preview("Light") fun X() = ...` functions. Only that shape is read back: an
annotated expression statement in a function body or a `.kts` script is a
real statement and records nothing.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.extractor import parse_file


def _decorators(source):
    return {s.name: list(s.decorators or []) for s in parse_file(source, "a.kt", "kotlin")}


CASES = [
    ('@B("x")\nfun f(): Int = g(this)\nfun h() = 2\n', {"f": ['@B("x")'], "h": []}),
    ('@A\n@GetMapping("/x")\nfun f(): String = g(this)\nfun h() = 2\n',
     {"f": ["@A", '@GetMapping("/x")'], "h": []}),
    ('class C {\n    @GetMapping("/x")\n    fun f(): String = g(this)\n    fun h() = 2\n}\n',
     {"C": [], "f": ['@GetMapping("/x")'], "h": []}),
    # A multi-line argument list keeps its source text.
    ('@B(\n    "x"\n)\nfun f(): Int = g(this)\nfun h() = 2\n', {"f": ['@B(\n    "x"\n)'], "h": []}),
]


def _decorators_in(source, filename):
    return {s.name: list(s.decorators or []) for s in parse_file(source, filename, "kotlin")}


# An annotated expression STATEMENT is not a misread annotation: its operand is
# not an argument list glued to the annotation's name.
STATEMENTS = [
    ('fun outer() {\n  @Suppress("DEPRECATION")\n  legacy()\n  fun local() = 1\n}\n', "a.kt", "local"),
    ('@Suppress("DEPRECATION")\nprintln("hi")\nval v = 1\n', "s.kts", "v"),
    ('@Suppress("UNCHECKED_CAST")\n(x as List<String>).forEach { }\nfun f() = 1\n', "build.gradle.kts", "f"),
    ('@Suppress("X")\n(y)\nfun f() = 1\n', "s.kts", "f"),
]


@pytest.mark.parametrize("source,filename,name", STATEMENTS)
def test_an_annotated_expression_statement_is_not_taken(source, filename, name):
    assert _decorators_in(source, filename)[name] == []


@pytest.mark.parametrize("source,expected", CASES)
def test_the_misread_annotation_is_recorded_on_the_function(source, expected):
    assert _decorators(source) == expected


def test_an_annotation_the_grammar_reads_correctly_is_unchanged():
    assert _decorators('@B\nfun f() = 1\n') == {"f": ["@B"]}


def test_an_annotation_followed_by_a_blank_line_is_not_moved():
    """Non-vacuity: only an annotation that ends on the line before the
    declaration is taken. Across a blank line it is not attributed."""
    assert _decorators('val y = 1\n@B("x")\n\nfun f(): Int = g(this)\nfun h() = 2\n')["f"] == []


_SCREENS = """package com.x

@Composable
@Preview("Light")
fun GreetingPreview() = Greeting("x", this)
fun plain() = 1
"""


def test_search_symbols_finds_the_function_by_its_annotation(tmp_path):
    """End to end: a top-level expression-bodied function (the Jetpack
    Compose shape) is found by its annotation through the decorator filter."""
    from jcodemunch_mcp.tools.index_folder import index_folder
    from jcodemunch_mcp.tools.search_symbols import search_symbols

    root = tmp_path / "app"
    root.mkdir()
    (root / "Screens.kt").write_text(_SCREENS, encoding="utf-8")
    storage = str(tmp_path / "store")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    out = search_symbols(repo, query="greeting preview plain", decorator="Preview", storage_path=storage)
    assert sorted(r["name"] for r in out.get("results", [])) == ["GreetingPreview"], out.get("results")


def test_the_parser_generation_moves_so_old_indexes_re_parse():
    from jcodemunch_mcp.storage.index_store import PARSER_GENERATION

    assert PARSER_GENERATION >= 45
