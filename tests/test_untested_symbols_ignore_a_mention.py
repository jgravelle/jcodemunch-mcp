"""LEDGER L-397: a test that only imports or mentions a function does not reach it.

`get_untested_symbols` asked the stored call graph first. When that found no
call from a test file importing the symbol's file, a text fallback marked the
symbol `reached` if its name appeared anywhere in that test file, by a word
match over the whole file. The import line names the symbol, so a test that
imports a function and never calls it, or names it only in a comment or a
string, hid an untested symbol and raised the reach `get_repo_health`
publishes on its test axis.

The fallback now tokenizes a Python test file and counts a name only as a
code token outside an import statement, so a comment, a string or a docstring
is not a reference, while a call, a property read or a function put in a list
still is. A call-only reading (the collector #1682 uses) was tried first and
turned used properties and parametrized functions untested. Any other
language is matched as text outside its import statements, including an
import that spans lines (`import {\n  a,\n} from './m'`), which carries on to
the line that closes its bracket.
"""

from __future__ import annotations

from pathlib import Path

from jcodemunch_mcp.tools import get_untested_symbols as gus
from jcodemunch_mcp.tools.get_untested_symbols import get_untested_symbols
from jcodemunch_mcp.tools.index_folder import index_folder

SRC = (
    "def used():\n    return 1\n\n\n"
    "def imported_only():\n    return 2\n\n\n"
    "def module_level():\n    return 3\n\n\n"
    "def passed_along():\n    return 4\n"
)


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[str, str]:
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    store = str(tmp_path / ".index")
    res = index_folder(str(tmp_path), use_ai_summaries=False, storage_path=store, identity_mode="local")
    assert res["success"] is True, res
    return res["repo"], store


def _untested(repo: str, store: str) -> dict[str, str]:
    out = get_untested_symbols(repo, storage_path=store, max_results=100)
    assert "error" not in out, out
    return {s["name"]: s["reason"] for s in out["symbols"]}


def test_an_imported_but_never_called_function_stays_untested(tmp_path):
    repo, store = _repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/m.py": SRC,
        "tests/test_m.py": (
            "from pkg.m import used, imported_only, module_level, passed_along\n"
            "\n"
            "# imported_only is not exercised here; 'imported_only' in a string is not a call\n"
            "NOTE = 'imported_only'\n"
            "VALUE = module_level()\n"
            "\n"
            "\n"
            "def test_used():\n"
            "    assert used() == 1\n"
            "    assert list(map(passed_along, [])) == []\n"
        ),
    })
    untested = _untested(repo, store)
    # Named on the import line, in a comment and in a string, never called.
    assert untested.get("imported_only") == "imported_not_called", untested
    # Called inside a test function, at module level, and passed as a callable.
    assert "used" not in untested, untested
    assert "module_level" not in untested, untested
    assert "passed_along" not in untested, untested


def test_the_reach_counts_only_called_functions(tmp_path):
    repo, store = _repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/m.py": "def a():\n    return 1\n\n\ndef b():\n    return 2\n",
        "tests/test_m.py": "from pkg.m import a, b\n\n\ndef test_a():\n    assert a() == 1\n",
    })
    out = get_untested_symbols(repo, storage_path=store, max_results=100)
    assert out["untested_count"] == 1, out
    assert out["reached_pct"] == 50.0, out


# --- the fallback for a language the collector cannot read -------------------


def test_outside_imports_skips_import_lines_only():
    text = (
        "import foo.bar.helper\n"
        "from x import helper as h\n"
        "use App\\Util\\helper;\n"
        "using Helper = X.helper;\n"
        "#include \"helper.h\"\n"
        "const { helper } = require('./m')\n"
        "\n"
        "fun test() { other() }\n"
    )
    assert not gus._named_outside_imports(text, {"helper"})
    assert gus._named_outside_imports(text + "fun t2() { helper() }\n", {"helper"})
    assert gus._named_outside_imports(text + "fun t2() { h() }\n", {"helper", "h"})


# --- uses the collector cannot see, and import aliases (review of L-397) ------
#
# Each of these read `reached` on main, and must still: a fix for a mention
# must not turn a used function untested.


def test_a_python_alias_reaches_through_the_local_name(tmp_path):
    repo, store = _repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/m.py": "def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
        "tests/test_m.py": "from pkg.m import helper as h, other\n\n\ndef test_h():\n    assert h() == 1\n",
    })
    untested = _untested(repo, store)
    assert "helper" not in untested, untested
    assert untested.get("other") == "imported_not_called", untested


def test_js_uses_the_collector_does_not_record_still_reach(tmp_path):
    repo, store = _repo(tmp_path, {
        "src/m.js": (
            "export function aliased() { return 1 }\n"
            "export function callback(x) { return x }\n"
            "export function onlyImported() { return 3 }\n"
        ),
        "src/m.test.js": (
            "import { aliased as a, callback, onlyImported } from './m'\n"
            "test('a', () => { expect(a()).toBe(1) })\n"
            "test('cb', () => { expect([1].map(callback)).toEqual([1]) })\n"
        ),
    })
    untested = _untested(repo, store)
    assert "aliased" not in untested, untested
    assert "callback" not in untested, untested
    assert untested.get("onlyImported") == "imported_not_called", untested


def test_a_rendered_jsx_component_reaches(tmp_path):
    repo, store = _repo(tmp_path, {
        "src/Button.tsx": "export function Button() { return <button /> }\nexport function Unused() { return null }\n",
        "src/Button.test.tsx": (
            "import { Button, Unused } from './Button'\n"
            "test('renders', () => { render(<Button />) })\n"
        ),
    })
    untested = _untested(repo, store)
    assert "Button" not in untested, untested
    assert untested.get("Unused") == "imported_not_called", untested


def test_reached_basis_names_how_each_test_file_was_read(tmp_path):
    repo, store = _repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/m.py": "def a():\n    return 1\n",
        "tests/test_m.py": "from pkg.m import a\n",
        "src/m.js": "export function b() { return 1 }\n",
        "src/m.test.js": "import { b } from './m'\n",
    })
    out = get_untested_symbols(repo, storage_path=store, max_results=100)
    assert out["reached_basis"] == {"code_token_files": 1, "text_files": 1, "unreadable_files": 0}, out


def test_python_references_that_are_not_calls_still_reach(tmp_path):
    repo, store = _repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/m.py": (
            "class Box:\n"
            "    @property\n"
            "    def size(self):\n"
            "        return 1\n\n\n"
            "def reader_a():\n    return 1\n\n\n"
            "def reader_b():\n    return 2\n\n\n"
            "def saved():\n    return 3\n\n\n"
            "def docstring_only():\n    return 4\n"
        ),
        "tests/test_m.py": (
            "import pytest\n"
            "from pkg import m\n"
            "from pkg.m import Box, docstring_only\n"
            "\n"
            "\n"
            "@pytest.mark.parametrize('reader', [m.reader_a, m.reader_b])\n"
            "def test_readers(reader):\n"
            '    """Not docstring_only."""\n'
            "    assert reader() in (1, 2)\n"
            "    assert Box().size == 1\n"
            "    real = m.saved\n"
            "    assert real() == 3\n"
        ),
    })
    untested = _untested(repo, store)
    for used in ("size", "reader_a", "reader_b", "saved"):
        assert used not in untested, (used, untested)
    assert untested.get("docstring_only") == "imported_not_called", untested


# --- an import written over several lines (review round 2) ------------------


def test_outside_imports_carries_a_multi_line_import():
    text = (
        "import {\n"
        "  used,\n"
        "  onlyImp,\n"
        "} from './m'\n"
        "use app::{\n"
        "    helper,\n"
        "};\n"
        "test('u', () => { used() })\n"
    )
    assert not gus._named_outside_imports(text, {"onlyImp"})
    assert not gus._named_outside_imports(text, {"helper"})
    assert gus._named_outside_imports(text, {"used"})


def test_js_multi_line_import_does_not_reach(tmp_path):
    repo, store = _repo(tmp_path, {
        "src/m.js": (
            "export function used() { return 1 }\n"
            "export function onlyImp() { return 2 }\n"
        ),
        "src/m.test.js": (
            "import {\n"
            "  used,\n"
            "  onlyImp,\n"
            "} from './m'\n"
            "test('u', () => { expect(used()).toBe(1) })\n"
        ),
    })
    untested = _untested(repo, store)
    assert "used" not in untested, untested
    assert untested.get("onlyImp") == "imported_not_called", untested


def test_python_statement_after_a_semicolon_is_not_an_import():
    names = gus._python_code_names("from pkg.m import a, b; y = a()\n")
    assert "a" in names
    assert "b" not in names
