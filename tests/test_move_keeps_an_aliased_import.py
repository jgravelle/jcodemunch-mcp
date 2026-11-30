"""(L-373) A moved function keeps an import it calls through an `as` name.

`plan_refactoring`'s move matched an import's `names` against the body and
never its `aliases`, so a function calling `rnd()` through
`use crate::pricing::{round as rnd};` moved with `needed_imports: []` and did
not compile. Every extractor that records `aliases` (Rust, Python, JS/TS,
Kotlin) had the same gap: the body names the LOCAL name, and only the
imported one was looked for. And the line written for Python, JS and Kotlin
dropped the `as` name, so even a kept import left the call unbound.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

# Each body calls `rnd`, bound by an `as`; `flr` is imported the same way from
# ANOTHER module (so the two are separate edges) and never called.
FILES = {
    "Cargo.toml": '[package]\nname = "shop"\n',
    "src/lib.rs": "pub mod pricing;\npub mod rounding;\npub mod billing;\n",
    "src/pricing.rs": "pub fn round(x: u32) -> u32 { x }\n",
    "src/rounding.rs": "pub fn floor(x: u32) -> u32 { x }\n",
    "src/billing.rs": (
        "use crate::pricing::{round as rnd};\n"
        "use crate::rounding::{floor as flr};\n"
        "\n"
        "pub fn bill_rs() -> u32 {\n"
        "    rnd(3)\n"
        "}\n"
    ),
    "py/helpers.py": "def round_it(x):\n    return x\n",
    "py/other.py": "def floor_it(x):\n    return x\n",
    "py/billing.py": (
        "from helpers import round_it as rnd\n"
        "from other import floor_it as flr\n"
        "\n"
        "\n"
        "def bill_py():\n"
        "    return rnd(3)\n"
    ),
    # The same module on two lines: the extractor merges the second line's
    # alias into the first entry but not its name.
    "py/money.py": "def cents(x):\n    return x\n\n\ndef dollars(x):\n    return x\n",
    "py/ledger.py": (
        "from money import cents\n"
        "from money import dollars as dol\n"
        "\n"
        "\n"
        "def post_py():\n"
        "    return dol(cents(3))\n"
    ),
    # One name imported plain on one line and renamed on the next. The merged
    # record has the shape of a lone `base as b2`, so only the body can say
    # whether the plain `base` is called.
    "py/rates.py": "def base(x):\n    return x\n",
    "py/fees.py": (
        "from rates import base\n"
        "from rates import base as b2\n"
        "\n"
        "\n"
        "def fee_py():\n"
        "    return base(1) + b2(2)\n"
    ),
    "py/tolls.py": (
        "from rates import base\n"
        "from rates import base as spare\n"
        "\n"
        "\n"
        "def toll_py():\n"
        "    return base(1)\n"
    ),
    # Two functions extracted together, each calling a different binding of one
    # imported name: the extract must write both bindings, not the first.
    "py/twin.py": (
        "from rates import base as x, base as y\n"
        "\n"
        "\n"
        "def g1():\n"
        "    return x(1)\n"
        "\n"
        "\n"
        "def g2():\n"
        "    return y(2)\n"
    ),
    "py/split.py": (
        "from rates import base\n"
        "from rates import base as b2\n"
        "\n"
        "\n"
        "def f1():\n"
        "    return base(1)\n"
        "\n"
        "\n"
        "def f2():\n"
        "    return b2(2)\n"
    ),
    "js/rates.js": "export function base(x) { return x; }\n",
    "js/fees.js": (
        "import { base } from './rates.js';\n"
        "import { base as b2 } from './rates.js';\n"
        "\n"
        "export function fee_js() {\n"
        "  return base(1) + b2(2);\n"
        "}\n"
    ),
    "js/tolls.js": (
        "import { base } from './rates.js';\n"
        "import { base as spare } from './rates.js';\n"
        "\n"
        "export function toll_js() {\n"
        "  return base(1);\n"
        "}\n"
    ),
    "js/helpers.js": "export function roundIt(x) { return x; }\n",
    "js/other.js": "export function floorIt(x) { return x; }\n",
    "js/billing.js": (
        "import { roundIt as rnd } from './helpers.js';\n"
        "import { floorIt as flr } from './other.js';\n"
        "\n"
        "export function bill_js() {\n"
        "  return rnd(3);\n"
        "}\n"
    ),
    "kt/Billing.kt": (
        "package shop\n"
        "\n"
        "import shop.pricing.roundIt as rnd\n"
        "import shop.other.floorIt as flr\n"
        "\n"
        "fun billKt(): Int {\n"
        "    return rnd(3)\n"
        "}\n"
    ),
}

CASES = [
    # (symbol, new file, the line kept for the call, a fragment of the line never called)
    ("bill_rs", "src/invoice.rs", "use crate::pricing::{round as rnd};", "floor"),
    ("bill_py", "py/invoice.py", "from helpers import round_it as rnd", "floor_it"),
    ("post_py", "py/journal.py", "from money import cents, dollars as dol", "floor_it"),
    ("fee_py", "py/fee2.py", "from rates import base, base as b2", "floor_it"),
    ("toll_py", "py/toll2.py", "from rates import base", "spare"),
    (
        "fee_js",
        "js/fee2.js",
        "import { base, base as b2 } from './rates.js';",
        "floorIt",
    ),
    ("toll_js", "js/toll2.js", "import { base } from './rates.js';", "spare"),
    (
        "bill_js",
        "js/invoice.js",
        "import { roundIt as rnd } from './helpers.js';",
        "floorIt",
    ),
    ("billKt", "kt/Invoice.kt", "import shop.pricing.roundIt as rnd", "floorIt"),
]


@pytest.fixture
def repo(tmp_path):
    root, store = tmp_path / "repo", tmp_path / "store"
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    return r["repo"], str(store)


def _needed(repo, symbol, new_file):
    name, store = repo
    plan = plan_refactoring(name, symbol, "move", new_file=new_file, storage_path=store)
    assert "error" not in plan, plan
    return plan["destination"]["needed_imports"]


def test_a_moved_function_keeps_the_aliased_import_it_calls_with_its_as_name(repo):
    misses = []
    for symbol, new_file, line, _ in CASES:
        needed = _needed(repo, symbol, new_file)
        if line not in needed:
            misses.append((symbol, needed))
    assert not misses, misses


def test_an_aliased_import_the_body_never_calls_stays_behind(repo):
    # Non-vacuity: matching the alias must not keep every aliased import.
    kept = []
    for symbol, new_file, _, unused in CASES:
        needed = _needed(repo, symbol, new_file)
        if any(unused in line for line in needed):
            kept.append((symbol, needed))
    assert not kept, kept


@pytest.mark.parametrize(
    "symbols,new_file,line",
    [
        ("g1,g2", "py/twin2.py", "from rates import base as x, base as y"),
        ("f1,f2", "py/split2.py", "from rates import base, base as b2"),
    ],
)
def test_an_extract_of_two_functions_binds_what_each_one_calls(
    repo, symbols, new_file, line
):
    # (L-373 review 3) Each body's import is narrowed to what IT calls, so two
    # bodies return two narrowed copies of one import; both bindings are kept.
    name, store = repo
    plan = plan_refactoring(
        name, symbols, "extract", new_file=new_file, storage_path=store
    )
    assert "error" not in plan, plan
    assert line in plan["new_file"]["content"].splitlines(), plan["new_file"]["content"]


@pytest.mark.parametrize(
    "imp,language,line",
    [
        # The shape the extractor writes: the specifier ends in the type.
        (
            {"specifier": "java.util.List", "names": ["List"]},
            "java",
            "import java.util.List;",
        ),
        (
            {
                "specifier": "shop.pricing.roundIt",
                "names": ["roundIt"],
                "aliases": {"rnd": "roundIt"},
            },
            "kotlin",
            "import shop.pricing.roundIt as rnd",
        ),
        (
            {
                "specifier": "helpers",
                "names": ["round_it"],
                "aliases": {"rnd": "round_it"},
            },
            "python",
            "from helpers import round_it as rnd",
        ),
        (
            {"specifier": "./h.js", "names": ["a", "b"], "aliases": {"x": "b"}},
            "javascript",
            "import { a, b as x } from './h.js';",
        ),
        # A name imported plain AND renamed keeps both bindings.
        (
            {"specifier": "h", "names": ["a", "a"], "aliases": {"b": "a"}},
            "python",
            "from h import a, a as b",
        ),
        (
            {"specifier": "./h.js", "names": ["a", "a"], "aliases": {"b": "a"}},
            "javascript",
            "import { a, a as b } from './h.js';",
        ),
        # Two renames of one name, and no plain binding.
        (
            {"specifier": "h", "names": ["a", "a"], "aliases": {"b": "a", "c": "a"}},
            "python",
            "from h import a as b, a as c",
        ),
        # An alias whose imported name is missing from `names` is still written.
        (
            {"specifier": "h", "names": ["a"], "aliases": {"d": "c"}},
            "python",
            "from h import a, c as d",
        ),
    ],
)
def test_the_written_line_binds_the_name_the_body_calls(imp, language, line):
    from jcodemunch_mcp.tools.plan_refactoring import _format_import_line

    assert _format_import_line(imp, language) == line


@pytest.mark.parametrize(
    "records,language,lines",
    [
        # A Rust full-path rename has no `names` and is written from `rename`.
        (
            [
                {
                    "specifier": "crate::p::fee",
                    "names": [],
                    "aliases": {"fee": "fee_x"},
                    "rename": "fee",
                }
            ],
            "rust",
            ["use crate::p::fee as fee;"],
        ),
        # Two narrowed copies of one record, one rename each.
        (
            [
                {"specifier": "r", "names": ["base"], "aliases": {"x": "base"}},
                {"specifier": "r", "names": ["base"], "aliases": {"y": "base"}},
            ],
            "python",
            ["from r import base as x, base as y"],
        ),
        # A plain-only narrowed copy carries no aliases and still merges.
        (
            [
                {"specifier": "r", "names": ["base"]},
                {"specifier": "r", "names": ["base"], "aliases": {"b2": "base"}},
            ],
            "python",
            ["from r import base, base as b2"],
        ),
        # A specifier with no rename anywhere passes through.
        ([{"specifier": "r", "names": ["a", "c"]}], "python", ["from r import a, c"]),
    ],
)
def test_narrowed_copies_of_one_import_merge_into_one_line(records, language, lines):
    from jcodemunch_mcp.tools.plan_refactoring import (
        _format_import_line,
        _merge_renamed_records,
    )

    assert [
        _format_import_line(i, language) for i in _merge_renamed_records(records)
    ] == lines
