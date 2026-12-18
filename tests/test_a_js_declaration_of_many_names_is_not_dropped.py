"""One JS/TS declaration binding many names parses in linear time (L-467).

`_js_binding_span_node` asked "is this the declaration's only declarator?" by
listing every declarator of the declaration, once per name, so a declaration
binding N names cost N^2, and an 8,000-name `const a0 = 0, a1 = 1, ...` ran
past the per-file parse budget and was skipped with every symbol in it. The
question is now asked of the declarator's neighbours, skipping anything that
is not a declarator (a comment, or an ERROR node from a parse error), so the
span each name records is unchanged.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.extractor import parse_file


def _many(n: int, keyword: str = "const") -> str:
    return keyword + " " + ", ".join(f"a{i} = {i}" for i in range(n)) + ";\n"


@pytest.mark.parametrize("language,filename,keyword", [
    ("javascript", "big.js", "const"),
    ("typescript", "big.ts", "let"),
])
def test_an_8000_name_declaration_keeps_every_name(language, filename, keyword):
    syms = parse_file(_many(8000, keyword), filename, language)
    assert len(syms) == 8000
    assert {s.name for s in syms} == {f"a{i}" for i in range(8000)}


# Spans pinned from main before the change: the declaration (keyword
# included) for a lone declarator, the declarator itself when it has company,
# with a comment between two declarators not counted as company.
SPANS = [
    ("const a = 1;\n", [("a", 0, 12)]),
    ("const a = 1, b = 2;\n", [("a", 6, 5), ("b", 13, 5)]),
    ("let a = 1 /* c */, b = 2;\n", [("a", 4, 5), ("b", 19, 5)]),
    ("let /* c */ a = 1;\n", [("a", 0, 18)]),
    ("const f = () => 1;\n", [("f", 0, 18)]),
    ("export const f = () => 1, g = 2;\n", [("f", 13, 11), ("g", 26, 5)]),
    # A parse error between two declarators does not make each look alone.
    ("const a = 1, = 2, b = 3;\n", [("a", 6, 5), ("b", 18, 5)]),
    ("const a = 1 @@ , b = 2;\n", [("a", 6, 5), ("b", 17, 5)]),
]


@pytest.mark.parametrize("source,expected", SPANS)
def test_the_spans_each_name_records_are_unchanged(source, expected):
    got = sorted((s.name, s.byte_offset, s.byte_length) for s in parse_file(source, "a.js", "javascript"))
    assert got == sorted(expected)
