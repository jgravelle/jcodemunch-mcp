"""A legal new name is not refused, and one that breaks the file is.

The new-name check knew one rule per language, a variable's. JavaScript lets a
method be called `delete` and a private member `#compute`; C# writes `@class`
and Rust `r#type`. All four were refused with "renaming to it would break the
file". The other way, `_` in Rust, Go and Kotlin and `constructor` for a
JavaScript method were called fine.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools._identifier_rules import check_identifier
from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

JS = "class Store {\n  #hidden = 1;\n  remove() {}\n}\nfunction free() {}\nexports.drop = function () {};\n"


def _ask(tmp_path, rel, text, symbol, new):
    src = tmp_path / "proj"
    src.mkdir()
    (src / rel).write_text(text, encoding="utf-8")
    store = str(tmp_path / "store")
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    return (
        check_rename_safe(repo, symbol, new, storage_path=store),
        plan_refactoring(repo, symbol, "rename", new_name=new, storage_path=store),
    )


@pytest.mark.parametrize("rel", ["s.js", "s.ts"])
@pytest.mark.parametrize(
    "symbol,new,validity",
    [
        ("remove", "delete", "not_checked"),
        ("drop", "delete", "not_checked"),
        ("#hidden", "#compute", "valid"),
        ("#hidden", "#delete", "valid"),
        ("remove", "erase", "valid"),
    ],
)
def test_a_member_may_take_a_name_a_variable_may_not(tmp_path, rel, symbol, new, validity):
    r, plan = _ask(tmp_path, rel, JS, symbol, new)
    assert "error" not in r and r["name_validity"] == validity and r["safe"] is True, r
    assert "error" not in plan, plan


@pytest.mark.parametrize("rel", ["s.js", "s.ts"])
@pytest.mark.parametrize(
    "symbol,new,reason",
    [
        ("free", "delete", "reserved_word"),
        ("free", "#compute", "not_an_identifier"),
        ("remove", "#compute", "not_an_identifier"),
        ("#hidden", "#constructor", "the_constructor"),
        ("remove", "constructor", "the_constructor"),
        ("remove", "a-b", "not_an_identifier"),
        ("#hidden", "##compute", "not_an_identifier"),
    ],
)
def test_a_name_that_breaks_the_file_is_still_refused(tmp_path, rel, symbol, new, reason):
    r, plan = _ask(tmp_path, rel, JS, symbol, new)
    assert r["invalid_name"]["reason"] == reason, r
    assert plan["invalid_name"]["reason"] == reason, plan


def test_its_own_name_is_not_in_use(tmp_path):
    r, _plan = _ask(tmp_path, "a.py", "def helper():\n    return helper\n", "helper", "helper")
    assert r["safe"] is True, r


def test_the_escaped_and_the_blank_names():
    want = {
        ("csharp", "@class"): ("valid", None),
        ("csharp", "@go"): ("invalid", "needless_escape"),
        ("csharp", "@1"): ("invalid", "not_an_identifier"),
        ("csharp", "class"): ("invalid", "reserved_word"),
        ("rust", "r#type"): ("valid", None),
        ("rust", "r#self"): ("invalid", "not_an_identifier"),
        ("rust", "r#go"): ("invalid", "needless_escape"),
        ("rust", "_"): ("invalid", "reserved_word"),
        ("rust", "_go"): ("valid", None),
        ("go", "_"): ("invalid", "reserved_word"),
        ("kotlin", "_"): ("invalid", "reserved_word"),
        ("kotlin", "__"): ("invalid", "reserved_word"),
        ("kotlin", "_go"): ("valid", None),
        ("kotlin", "`when`"): ("not_checked", None),
        ("kotlin", "`a.b`"): ("invalid", "not_an_identifier"),
        ("kotlin", "``"): ("invalid", "not_an_identifier"),
        ("python", "_"): ("valid", None),
        ("javascript", "constructor"): ("valid", None),
    }
    got = {key: check_identifier(key[1], key[0]) for key in want}
    assert got == want
