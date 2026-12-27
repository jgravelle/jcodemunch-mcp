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
language asks the import extractor which occurrences of a name are imports:
each word of the file's import record is replaced, occurrence by occurrence,
with a placeholder, and an occurrence whose placeholder reaches the new record
is part of an import. A multi-line import, a CommonJS destructure, a re-export
and a module path named after the function are not uses; a use on the same
line as an import, after `require('./h').` or inside a bracketed statement
still is. A form the extractor records without the local name still reads as a
use (LEDGER L-413).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jcodemunch_mcp.tools import get_untested_symbols as gus
from jcodemunch_mcp.tools.get_untested_symbols import get_untested_symbols
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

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


def _uses(text: str, language: str, names: set[str]) -> bool:
    """The text route's verdict on *text*."""
    return gus._TextTestFile("t.test", language, text).uses(names)


IMPORT_SPELLINGS = [
    ("import foo.bar.helper\n", "kotlin"),
    ("import com.x.Helper;\nimport static com.x.Helper.helper;\n", "java"),
    ("use App\\Util\\helper;\n", "php"),
    ("const { helper } = require('./m')\n", "javascript"),
    ("import {\n  other,\n  helper,\n} from './m'\n", "javascript"),
    ("const {\n  other,\n  helper,\n} = require('./m')\n", "javascript"),
    ("export {\n  helper,\n} from './m'\n", "javascript"),
    ("import type {\n  helper,\n} from './m'\n", "typescript"),
    ("use app::{\n    other,\n    helper,\n};\n", "rust"),
    # Review round 4: a module named after its function writes the name twice.
    ("import { helper } from './helper'\n", "javascript"),
    ("import helper from '../lib/helper'\n", "javascript"),
    ("const { helper } = require('./helper')\n", "javascript"),
    ("export * from './helper'\n", "javascript"),
    ('#include "../lib/helper.h"\n', "c"),
    ("require 'helper'\n", "ruby"),
    ("use crate::helper::helper;\n", "rust"),
    ("import com.x.helper.Util;\n", "java"),
]


def test_an_import_in_any_layout_is_not_a_use():
    for text, language in IMPORT_SPELLINGS:
        assert not _uses(text, language, {"helper"}), (language, text)
        assert _uses(text + "helper()\n", language, {"helper"}), (language, text)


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
    assert out["reached_basis"] == {
        "code_token_files": 1, "text_files": 1, "unreadable_files": 0, "text_files_imports_unread": 0,
    }, out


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


def test_a_use_inside_a_bracketed_statement_still_reaches():
    """Review round 3: carrying an import across lines must never hide a use."""
    cases = [
        ("using App;\nusing (var r = new Reader()) {\n    Assert.Equal(1, helper());\n}\n", "csharp"),
        ("import('./m').then((m) => {\n  helper()\n})\n", "javascript"),
        ("import { other } from './m'; describe('x', () => {\n  helper()\n})\n", "javascript"),
        ("import x from './a{b'\nhelper()\n", "javascript"),
        ("import {\n  other,\n} from './m'\ntest('t', () => { helper() })\n", "javascript"),
        # Review round 5: a use on the same line as an import, or after a body require.
        ("import { other } from './m'; helper()\n", "javascript"),
        ("import {\n  other,\n} from './m'; helper()\n", "javascript"),
        ("const { other } = require('./m')\ntest('x', () => { expect(require('./h').helper()).toBe(1) })\n", "javascript"),
        ("test('x', async () => {\n  const { helper } = await import('./h'); helper()\n})\n", "javascript"),
        ('package x\nimport "a/b"; var _ = helper()\n', "go"),
        ("require 'm'; helper()\n", "ruby"),
    ]
    for text, language in cases:
        assert _uses(text, language, {"helper"}), (language, text)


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


def test_js_module_named_after_its_function_does_not_reach(tmp_path):
    """Review round 4: the import path names the function too."""
    repo, store = _repo(tmp_path, {
        "src/slugify.js": "export function slugify(s) { return s }\n",
        "src/used.js": "export function used() { return 1 }\n",
        "src/m.test.js": (
            "import { slugify } from './slugify'\n"
            "import { used } from './used'\n"
            "test('u', () => { expect(used()).toBe(1) })\n"
        ),
    })
    untested = _untested(repo, store)
    assert "used" not in untested, untested
    assert untested.get("slugify") == "imported_not_called", untested


def test_a_file_whose_imports_cannot_be_read_is_disclosed():
    """Review round 5: no extractor means every mention counts, and the file says so."""
    f = gus._TextTestFile("t.cob", "cobol", "import helper\n")
    assert f.uses({"helper"})
    assert f.imports_read is False


def test_a_module_path_word_that_spells_import_syntax_is_left_alone():
    """Review round 6: `./from` must not turn the probe into a different statement."""
    for text, language in [
        ("import { helper } from './from'\n", "javascript"),
        ("import { helper } from './import'\n", "javascript"),
        ("const { helper } = require('./require')\n", "javascript"),
        ("const { helper } = require('./const')\n", "javascript"),
        ("import type { helper } from './type'\n", "typescript"),
    ]:
        f = gus._TextTestFile("t.test", language, text)
        assert f.imports_read, (language, text)
        assert not f.uses({"helper"}), (language, text)
        assert gus._TextTestFile("t.test", language, text + "helper()\n").uses({"helper"}), text


def test_a_probe_that_loses_an_import_word_is_disclosed_as_unread(monkeypatch):
    """If the second extraction drops a word, the reading is not established.

    No real input is known to trip this once import keywords are left alone;
    Dart's `show` did before it joined `_IMPORT_SYNTAX_WORDS`. So the second
    extraction is replaced here, and the arms below pin the real inputs.
    """
    calls = []
    real = gus.extract_imports

    def first_only(content, path, language, *a, **k):
        calls.append(path)
        return real(content, path, language, *a, **k) if len(calls) == 1 else []

    monkeypatch.setattr(gus, "extract_imports", first_only)
    f = gus._TextTestFile("t.test", "javascript", "import { helper } from './m'\n")
    assert len(calls) == 2
    assert f.imports_read is False
    assert f.uses({"helper"})


def test_dart_show_clause_is_read_as_an_import():
    text = "import 'package:x/show.dart' show helper;\n"
    f = gus._TextTestFile("t_test.dart", "dart", text)
    assert f.imports_read
    assert not f.uses({"helper"})
    assert gus._TextTestFile("t_test.dart", "dart", text + "void main() { helper(); }\n").uses({"helper"})


def test_a_vue_test_file_is_read_as_before_and_disclosed():
    """A Vue template use is recorded as an import edge, so the probe cannot tell them apart."""
    text = "<script>\nimport MyWidget from './MyWidget.vue'\n</script>\n<template><my-widget/></template>\n"
    f = gus._TextTestFile("t.spec.vue", "vue", text)
    assert f.imports_read is False
    assert f.uses({"MyWidget"})


def test_a_call_inside_an_f_string_reaches_on_every_python():
    """Review round 8: before 3.12 an f-string is one STRING token."""
    names = gus._python_code_names('from m import helper\n\ndef test_x():\n    assert f"{helper(2)}" == "4"\n')
    assert "helper" in names
    assert "m" not in names


def test_a_default_or_whole_module_binding_reaches_the_function_its_path_names(tmp_path):
    """Review round 9: `import foo from './helper'` records `foo` exactly as
    `import { foo }` would, so the module path is the only place `helper` is
    written. A used binding reaches it, as main did; an unused one does not.
    `const u = require('./util')` records no local name; it is covered by
    the round-12 arm below."""
    repo, store = _repo(tmp_path, {
        "src/helper.js": "export default function helper() { return 1 }\n",
        "src/lonely.js": "export default function lonely() { return 3 }\n",
        "src/m.test.js": (
            "import foo from './helper'\n"
            "import bar from './lonely'\n"
            "test('x', () => { expect(foo()).toBe(1) })\n"
        ),
    })
    untested = _untested(repo, store)
    assert "helper" not in untested, untested
    assert untested.get("lonely") == "imported_not_called", untested


def test_a_default_binding_rule_on_the_text_reader():
    f = gus._TextTestFile("t.test.ts", "typescript", "import foo from './helper'\ntest('x', () => foo())\n")
    assert f.uses({"helper"})
    unused = gus._TextTestFile("t.test.ts", "typescript", "import foo from './helper'\ntest('x', () => 1)\n")
    assert not unused.uses({"helper"})


def test_a_call_in_a_field_with_a_nested_format_spec_reaches():
    """Review round 9: a field may nest another in its format spec."""
    for src in ('assert f"{helper(2):>{w}}"\n', 'assert f"{d[\'k\']:{helper()}}"\n'):
        names = gus._python_code_names("from m import helper\n\ndef test_x():\n    " + src)
        assert "helper" in names, src
    assert "helper" not in gus._python_code_names('x = f"{{helper}}"\n')
    # Python 3.12+ tokenizes the fields itself, so the pre-3.12 reader is
    # pinned directly: it must see the outer field's call through a nested spec.
    assert "helper" in gus._fstring_field_text("{helper(2):>{w}}")
    assert "helper" in gus._fstring_field_text("{d['k']:{helper()}}")


def test_only_the_module_name_of_a_path_counts_for_a_used_binding():
    """Review round 10: the module's own name, not every word of its path."""
    # An index file stands for its directory.
    assert _uses("import foo from './helper/index'\ntest('x', () => foo())\n", "javascript", {"helper"})
    # A file extension is not the module's name.
    assert _uses("import foo from '../lib/helper.js'\ntest('x', () => foo())\n", "javascript", {"helper"})
    # The package words before a qualified module name are not it.
    java = "import com.acme.util.Other;\n\nclass T { void t() { new Other(); } }\n"
    assert not _uses(java, "java", {"util"})
    assert not _uses(java, "java", {"acme"})
    # Disclosed in LEDGER L-413: the record cannot tell a default import from
    # a named one, so a used sibling export still reaches the module's name.
    assert _uses("import { other } from './helper'\ntest('x', () => other())\n", "javascript", {"helper"})


def test_a_mod_file_and_a_python_relative_module_name_their_module():
    """Review round 11: `mod` is import syntax the probe leaves alone, and a
    Python relative specifier (text route) has no path separator."""
    assert _uses("import foo from './helper/mod'\ntest('x', () => foo())\n", "javascript", {"helper"})
    assert _uses("from .helper import foo\n\nfoo()\n", "python", {"helper"})
    assert _uses("from ..pkg.helper import foo\n\nfoo()\n", "python", {"helper"})
    assert not _uses("from ..pkg.helper import foo\n\nfoo()\n", "python", {"pkg"})


def test_a_nameless_js_import_reaches_its_module_as_main_did():
    """Review round 12: the extractor records no local name for
    `const h = require('./helper')`, so the binding cannot be checked and the
    module's name counts as a use, as main's whole-file match read it. A
    re-export, a C include and a Ruby require stay imports."""
    assert _uses("const h = require('./helper')\ntest('x', () => h())\n", "javascript", {"helper"})
    assert _uses("const h = require('./lib/helper.js')\ntest('x', () => h())\n", "typescript", {"helper"})
    assert not _uses("const h = require('./helper')\n", "javascript", {"lib"})
    assert not _uses("export * from './helper'\n", "javascript", {"helper"})
    assert not _uses('#include "../lib/helper.h"\n', "c", {"helper"})
    assert not _uses("require 'helper'\n", "ruby", {"helper"})


def test_a_python_alias_through_a_package_reexport_reaches(tmp_path):
    """Review round 13: `from pkg import helper as h` resolves to
    `pkg/__init__.py`, while the test reaches `pkg/helper.py` through its
    re-export, so an alias map keyed by the resolved file never met it."""
    repo, store = _repo(tmp_path, {
        "pkg/__init__.py": "from .helper import helper, other\n",
        "pkg/helper.py": "def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
        "tests/test_h.py": "from pkg import helper as h, other\n\n\ndef test_h():\n    assert h() == 1\n",
    })
    untested = _untested(repo, store)
    assert "helper" not in untested, untested
    assert untested.get("other") == "imported_not_called", untested


def test_a_local_alias_reused_for_two_imports_reaches_both(tmp_path):
    """Review round 14: one dict per test file kept only the last binding of
    a reused local name, the per-test `as sut` pattern."""
    repo, store = _repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/parse.py": "def parse():\n    return 1\n",
        "pkg/render.py": "def render():\n    return 2\n",
        "tests/test_sut.py": (
            "def test_parse():\n    from pkg.parse import parse as sut\n    assert sut() == 1\n\n\n"
            "def test_render():\n    from pkg.render import render as sut\n    assert sut() == 2\n"
        ),
    })
    untested = _untested(repo, store)
    assert "parse" not in untested, untested
    assert "render" not in untested, untested
