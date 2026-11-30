"""A comment inside a Rust `use` brace group does not drop the statement.

`_RUST_USE` read the group as word characters, braces, commas and
whitespace, so the first `/` of a `//` or `/* */` comment ended the match and
the whole statement made no edge. rust-analyzer's
`crates/ide-diagnostics/src/handlers/incorrect_case.rs` and
`crates/hir/src/lib.rs`, and tokio's `benches/fs.rs`, all hold one.
"""

from __future__ import annotations

import time

import pytest

from jcodemunch_mcp.parser.imports import extract_imports, resolve_specifier
from jcodemunch_mcp.storage.index_store import PARSER_GENERATION

FILES = {"src/lib.rs", "src/pricing.rs", "src/tax.rs", "src/returns.rs"}


def _edges(text: str) -> list[dict]:
    return extract_imports(text, "src/returns.rs", "rust")


@pytest.mark.parametrize(
    "text",
    [
        "use crate::{pricing::fee, // the fee\n    tax::rate};\n",
        "use crate::{\n    pricing::fee,\n    // tax::old,\n    tax::rate,\n};\n",
        "use crate::{pricing::fee /* the fee */, tax::rate};\n",
        "use crate::{pricing::fee, tax::rate /*tax::old*/};\n",
        "pub use crate::{\n    pricing::fee, // :fee\n    tax::rate, // :rate\n};\n",
    ],
)
def test_a_comment_in_a_group_keeps_the_paths(text):
    got = sorted(e["specifier"] for e in _edges(text))
    assert got == ["crate::pricing::fee", "crate::tax::rate"]
    assert [resolve_specifier(s, "src/returns.rs", FILES) for s in got] == [
        "src/pricing.rs",
        "src/tax.rs",
    ]


def test_a_comment_in_a_plain_name_group_keeps_the_names():
    text = "use tokio_util::codec::{BytesCodec, FramedRead /*FramedWrite*/};\n"
    assert _edges(text) == [
        {"specifier": "tokio_util::codec", "names": ["BytesCodec", "FramedRead"]}
    ]


def test_a_comment_with_a_semicolon_or_brace_is_not_read():
    text = "use crate::{\n    pricing::fee, // use crate::gone::{a, b};\n    tax::rate, /* } ; */\n};\n"
    assert sorted(e["specifier"] for e in _edges(text)) == [
        "crate::pricing::fee",
        "crate::tax::rate",
    ]


def test_a_statement_after_a_commented_group_is_still_read():
    text = "use crate::{a, // x\n b};\nuse crate::pricing::fee;\n"
    assert "crate::pricing::fee" in [e["specifier"] for e in _edges(text)]


@pytest.mark.parametrize(
    "text,expected",
    [
        # A comment after the `;` holds no statement.
        (
            "use crate::pricing::fee; // use crate::tax::rate;\n",
            ["crate::pricing::fee"],
        ),
        ("// use crate::{a, // b\n// c};\n", []),
        # A bare `use` before a statement is not part of it.
        ("use\nuse crate::tax::rate;\n", ["crate::tax::rate"]),
    ],
)
def test_nothing_else_changes(text, expected):
    assert [e["specifier"] for e in _edges(text)] == expected


@pytest.mark.parametrize(
    "unit",
    [
        "use a::{b /* x\n",
        "use a::{b // x\n",
        "use a::{/* c */ b,",
        "use a::b\n",
        "use a::{/*",
    ],
)
def test_hostile_input_of_50kb_is_read_in_linear_time(unit):
    text = unit * (50_000 // len(unit))
    start = time.perf_counter()
    _edges(text)
    assert time.perf_counter() - start < 2.0


def test_an_existing_index_re_parses_its_rust_files():
    # `files.imports` changes on unchanged content, so an index built before
    # the fix keeps the dropped edges unless the generation moves (#1629).
    assert PARSER_GENERATION >= 36
