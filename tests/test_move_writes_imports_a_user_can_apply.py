"""(row 52) A Python move plan writes imports a user can apply as written.

Four faults in `plan_refactoring`'s Python move, each of which broke the
importers of a plan applied verbatim:

1. A body using `from pkg import b` was given `from pkg.b import b` beside the
   real line. The index stores a submodule candidate edge (`pkg.b`) next to
   every `from X import y` (#550, #566), and the move copied that edge out as
   if the file had written it.
2. A src-layout package kept its `src.` prefix: the module path was the file
   path, so `add_import` read `from src.pkg.helpers import f` and no importer
   was rewritten (the line says `pkg.a`, the plan looked for `src.pkg.a`).
4. A destination that already imported the moved symbol was rewritten to
   import it from itself.
5. Only `from pkg.a import f` was rewritten. `import pkg.a` ... `pkg.a.f()` and
   `from pkg import a` ... `a.f()` were left calling the old module.

The duplicate rewrite seen on v2 (fault 3) is checked here as a property:
no plan lists the same line of the same file twice.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

A = (
    "from pkg import b\n"
    "from pkg.globals import request\n"
    "from .globals import session\n"
    "\n"
    "\n"
    "def f():\n"
    "    return b.helper(), request, session\n"
    "\n"
    "\n"
    "def g():\n"
    "    return f()\n"
)

BODY = {
    "pkg/__init__.py": "",
    "pkg/b.py": "def helper():\n    return 1\n",
    "pkg/globals.py": "request = 1\nsession = 2\n",
    "pkg/a.py": A,
    # A plain importer and a two-name importer.
    "pkg/c.py": "from pkg.a import f\n\n\ndef use():\n    return f()\n",
    "pkg/d.py": "from pkg.a import f, g\n\n\ndef use2():\n    return f(), g()\n",
    # A relative importer, imported twice (once under TYPE_CHECKING).
    "pkg/r.py": (
        "import typing as t\n"
        "\n"
        "from .a import f\n"
        "\n"
        "if t.TYPE_CHECKING:\n"
        "    from .a import f as _f\n"
        "\n"
        "\n"
        "def rel():\n"
        "    return f()\n"
    ),
    # Importers that use the module, not the name.
    "pkg/e.py": "import pkg.a\n\n\ndef use3():\n    return pkg.a.f()\n",
    "pkg/m.py": "from pkg import a\n\n\ndef use4():\n    return a.f() + a.g()\n",
    # The destination already imports the moved function, once alone and once
    # beside a name that stays.
    "pkg/helpers.py": (
        "from pkg.a import f\n"
        "from pkg.a import f as ff, g\n"
        "\n"
        "\n"
        "def existing():\n"
        "    return f(), ff(), g()\n"
    ),
    # A parenthesised import (F5).
    "pkg/p.py": "from pkg.a import (\n    f,\n    g,\n)\n\n\ndef par():\n    return f(), g()\n",
    # The same import inside a docstring, twice, and in code once (F3, F7).
    "pkg/doc.py": (
        '"""Example::\n'
        "\n"
        "    from pkg.a import f\n"
        "    from pkg.a import f\n"
        '"""\n'
        "from pkg.a import f\n"
        "\n"
        "\n"
        "def d():\n"
        "    return f()\n"
    ),
    # A name `f` from another module, and the old module under an alias (F7, F4).
    "pkg/other.py": (
        "from pkg import a as alias_a\n"
        "from pkg.globals import request as f\n"
        "\n"
        "\n"
        "def o():\n"
        "    return alias_a.f(), f\n"
    ),
}


def _build(tmp_path, prefix):
    root, store = tmp_path / "repo", tmp_path / "store"
    for rel, text in BODY.items():
        p = root / prefix / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    assert r.get("success"), r
    return r["repo"], str(store)


@pytest.fixture(params=["", "src/"], ids=["flat", "src_layout"])
def plan(request, tmp_path):
    prefix = request.param
    repo, store = _build(tmp_path, prefix)
    out = plan_refactoring(
        repo, "f", "move", new_file=f"{prefix}pkg/helpers.py", storage_path=store
    )
    assert "error" not in out, out
    return prefix, out


def _rewrites(out, prefix):
    rel = {}
    for r in out["import_rewrites"]:
        assert r["file"].startswith(prefix), r
        rel.setdefault(r["file"][len(prefix) :], []).append(
            (r["old_text"], r["new_text"])
        )
    return rel


def test_no_twin_import_is_written_for_a_from_import(plan):
    _, out = plan
    assert out["destination"]["needed_imports"] == [
        "from pkg import b",
        "from pkg.globals import request",
        "from .globals import session",
    ]


def test_the_module_path_has_no_src_prefix(plan):
    _, out = plan
    assert out["add_import"]["import_line"] == "from pkg.helpers import f"
    failed = [
        w for w in out.get("warnings", []) if w.get("reason") == "import_rewrite_failed"
    ]
    assert not failed, failed


def test_a_plain_importer_is_rewritten(plan):
    prefix, out = plan
    rw = _rewrites(out, prefix)
    assert rw["pkg/c.py"] == [("from pkg.a import f", "from pkg.helpers import f")]
    assert rw["pkg/d.py"] == [
        ("from pkg.a import f, g", "from pkg.a import g\nfrom pkg.helpers import f")
    ]


def _applied(out, prefix, rel):
    """The file after its rewrites, applied in order as a user's editor would:
    each ``old_text`` must occur exactly once when its turn comes."""
    text = BODY[rel]
    for old, new in _rewrites(out, prefix).get(rel, []):
        assert text.count(old) == 1, (rel, old, text)
        text = text.replace(old, new)
    return text


def test_a_relative_importer_is_rewritten_once_per_line(plan):
    prefix, out = plan
    assert _applied(out, prefix, "pkg/r.py") == (
        "import typing as t\n"
        "\n"
        "from .helpers import f\n"
        "\n"
        "if t.TYPE_CHECKING:\n"
        "    from .helpers import f as _f\n"
        "\n"
        "\n"
        "def rel():\n"
        "    return f()\n"
    )


def test_the_destination_drops_its_import_of_the_moved_symbol(plan):
    prefix, out = plan
    assert _applied(out, prefix, "pkg/helpers.py") == (
        "from pkg.a import g\n\n\ndef existing():\n    return f(), ff(), g()\n"
    )
    # An alias cannot be kept by importing the file's own name, so the plan
    # names it instead of writing an import of the file from itself.
    assert any(
        w.get("reason") == "alias_of_moved_symbol" and w.get("alias") == "ff"
        for w in out.get("warnings", [])
    ), out.get("warnings")


def test_a_module_qualified_use_is_rewritten(plan):
    prefix, out = plan
    rw = _rewrites(out, prefix)
    assert rw["pkg/e.py"] == [
        ("import pkg.a", "import pkg.a\nimport pkg.helpers"),
        ("    return pkg.a.f()", "    return pkg.helpers.f()"),
    ]
    assert rw["pkg/m.py"] == [
        ("from pkg import a", "from pkg import a\nfrom pkg import helpers"),
        ("    return a.f() + a.g()", "    return helpers.f() + a.g()"),
    ]


def test_a_parenthesised_import_is_one_statement(plan):
    prefix, out = plan
    assert _applied(out, prefix, "pkg/p.py") == (
        "from pkg.a import g\nfrom pkg.helpers import f\n\n\ndef par():\n    return f(), g()\n"
    )


def test_a_docstring_is_never_rewritten(plan):
    prefix, out = plan
    assert _applied(out, prefix, "pkg/doc.py") == (
        '"""Example::\n'
        "\n"
        "    from pkg.a import f\n"
        "    from pkg.a import f\n"
        '"""\n'
        "from pkg.helpers import f\n"
        "\n"
        "\n"
        "def d():\n"
        "    return f()\n"
    )


def test_a_line_from_another_module_is_left_alone(plan):
    prefix, out = plan
    assert _applied(out, prefix, "pkg/other.py") == (
        "from pkg import a as alias_a\n"
        "import pkg.helpers\n"
        "from pkg.globals import request as f\n"
        "\n"
        "\n"
        "def o():\n"
        "    return pkg.helpers.f(), f\n"
    )


def test_no_line_is_listed_twice(plan):
    _, out = plan
    seen = [(r["file"], r["old_text"]) for r in out["import_rewrites"]]
    assert len(seen) == len(set(seen)), seen
    assert out["summary"]["importers_rewritten"] == len(out["import_rewrites"])


# ---------------------------------------------------------------------------
# Shapes from the first review: each one broke an importer or was silent.
# ---------------------------------------------------------------------------


def _repo(tmp_path, files):
    root, store = tmp_path / "repo", tmp_path / "store"
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    assert r.get("success"), r
    return r["repo"], str(store)


def _apply_all(out, files, key="import_rewrites"):
    texts = dict(files)
    for r in out[key]:
        text = texts[r["file"]]
        assert text.count(r["old_text"]) == 1, (r, text)
        texts[r["file"]] = text.replace(r["old_text"], r["new_text"])
    return texts


SMALL = {
    "pkg/__init__.py": "",
    "pkg/a.py": "def f():\n    return 1\n\n\ndef g():\n    return 2\n",
}


def test_a_parenthesised_import_opening_on_the_symbol_stays_valid(tmp_path):
    files = {
        **SMALL,
        "pkg/c.py": "from pkg.a import (f,\n    g)\n\n\ndef c():\n    return f(), g()\n",
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    after = _apply_all(out, files)["pkg/c.py"]
    assert (
        after
        == "from pkg.a import g\nfrom pkg.h import f\n\n\ndef c():\n    return f(), g()\n"
    )
    compile(after, "c.py", "exec")


def test_a_namespace_top_package_keeps_its_name(tmp_path):
    # `proj` has no __init__.py; `proj/sub` is a regular package under it.
    files = {
        "proj/sub/__init__.py": "",
        "proj/sub/a.py": "def f():\n    return 1\n",
        "proj/sub/c.py": "from proj.sub.a import f\n\n\ndef c():\n    return f()\n",
        "proj/main.py": "from proj.sub.a import f\n\n\ndef m():\n    return f()\n",
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(
        repo, "f", "move", new_file="proj/sub/h.py", storage_path=store
    )
    after = _apply_all(out, files)
    assert after["proj/sub/c.py"].startswith("from proj.sub.h import f\n")
    assert after["proj/main.py"].startswith("from proj.sub.h import f\n")


def test_an_extract_of_two_names_edits_each_statement_once(tmp_path):
    files = {
        **SMALL,
        "pkg/c.py": "from pkg.a import f, g\n\n\ndef c():\n    return f(), g()\n",
        "pkg/m.py": "import pkg.a\n\n\ndef m():\n    return pkg.a.f() + pkg.a.g()\n",
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(
        repo, "f,g", "extract", new_file="pkg/h.py", storage_path=store
    )
    assert "error" not in out, out
    seen = [(r["file"], r["old_text"]) for r in out["import_rewrites"]]
    assert len(seen) == len(set(seen)), seen
    after = _apply_all(out, files)
    assert after["pkg/c.py"].startswith("from pkg.h import f, g\n"), after["pkg/c.py"]
    assert "return pkg.h.f() + pkg.h.g()" in after["pkg/m.py"], after["pkg/m.py"]


def test_a_string_on_the_same_line_is_not_rewritten(tmp_path):
    files = {
        **SMALL,
        "pkg/s.py": "import pkg.a\n\n\ndef s():\n    return pkg.a.f(), 'pkg.a.f is old'  # pkg.a.f\n",
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    after = _apply_all(out, files)["pkg/s.py"]
    assert "return pkg.h.f(), 'pkg.a.f is old'  # pkg.a.f" in after, after


def _needed(out):
    return out["destination"]["needed_imports"]


def test_a_submodule_edge_does_not_hide_a_real_import_from_that_submodule(tmp_path):
    a = (
        "from pkg import b\n"
        "from pkg.b import helper\n"
        "\n"
        "\n"
        "def f():\n"
        "    return b.helper() + helper()\n"
    )
    files = {
        "pkg/__init__.py": "",
        "pkg/b.py": "def helper():\n    return 1\n",
        "pkg/a.py": a,
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    assert _needed(out) == ["from pkg import b", "from pkg.b import helper"], _needed(
        out
    )


def test_the_same_statement_in_two_functions_applies_in_order(tmp_path):
    c = (
        "def one():\n"
        "    import pkg.a\n"
        "    return pkg.a.f()\n"
        "\n"
        "\n"
        "def two():\n"
        "    import pkg.a\n"
        "    return pkg.a.f()\n"
    )
    files = {**SMALL, "pkg/c.py": c}
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    after = _apply_all(out, files)["pkg/c.py"]
    assert after.count("return pkg.h.f()") == 2, after
    assert "pkg.a.f" not in after, after
    compile(after, "c.py", "exec")


def test_a_use_the_plan_cannot_cut_is_named_in_a_warning(tmp_path):
    c = "import pkg.a\n\nx = (pkg.a\n     .f())\nz = getattr(pkg.a, 'f')\n"
    files = {**SMALL, "pkg/c.py": c}
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    lines = sorted(
        w["line"]
        for w in out.get("warnings", [])
        if w.get("reason") == "module_use_not_rewritten"
    )
    assert lines == [3, 5], out.get("warnings")


def test_a_top_level_package_with_the_shorter_name_is_left_alone(tmp_path):
    # `proj` is a namespace package, so `proj/sub/a.py` could be spelled
    # `sub.a`; a real top-level `sub/a.py` owns that name.
    files = {
        "proj/sub/__init__.py": "",
        "proj/sub/a.py": "def f():\n    return 1\n\n\ndef g():\n    return 2\n",
        "sub/__init__.py": "",
        "sub/a.py": "def k():\n    return 9\n",
        "proj/sub/c.py": "from sub.a import k, g\nfrom proj.sub.a import f\n\nf()\n",
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(
        repo, "g", "move", new_file="proj/sub/h.py", storage_path=store
    )
    after = _apply_all(out, files)["proj/sub/c.py"]
    assert after.startswith("from sub.a import k, g\n"), after


def test_an_optional_import_moves_with_its_fallback(tmp_path):
    a = (
        "try:\n"
        "    import ujson as json\n"
        "except ImportError:\n"
        "    import json\n"
        "\n"
        "\n"
        "def f():\n"
        "    return json.dumps(1)\n"
    )
    files = {"pkg/__init__.py": "", "pkg/a.py": a}
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    needed = _needed(out)
    assert needed == [
        "try:\n    import ujson as json\nexcept ImportError:\n    import json"
    ], needed


def test_a_type_checking_import_stays_guarded(tmp_path):
    a = (
        "from typing import TYPE_CHECKING\n"
        "\n"
        "if TYPE_CHECKING:\n"
        "    from pkg.t import T\n"
        "\n"
        "\n"
        "def f(x: 'T') -> int:\n"
        "    return 1\n"
    )
    files = {"pkg/__init__.py": "", "pkg/t.py": "class T:\n    pass\n", "pkg/a.py": a}
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    needed = _needed(out)
    assert needed == [
        "from typing import TYPE_CHECKING",
        "if TYPE_CHECKING:\n    from pkg.t import T",
    ], needed


def test_a_module_a_guard_reads_moves_with_the_guard(tmp_path):
    a = (
        "import sys\n"
        "\n"
        "if sys.version_info >= (3, 11):\n"
        "    import json\n"
        "else:\n"
        "    import simplejson as json\n"
        "\n"
        "\n"
        "def f():\n"
        "    return json.dumps(1)\n"
    )
    files = {"pkg/__init__.py": "", "pkg/a.py": a}
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    needed = _needed(out)
    assert needed[0] == "import sys", needed
    assert needed[1].startswith("if sys.version_info >= (3, 11):\n"), needed


def test_a_top_level_package_under_src_has_its_importers_rewritten(tmp_path):
    # `src/blk/__init__.py` is imported as `blk`, which the importer graph
    # did not resolve: its importers got no rewrite and no warning.
    files = {
        "pyproject.toml": "[project]\nname = 'blk'\n",
        "src/blk/__init__.py": "def f():\n    return 1\n\n\ndef g():\n    return 2\n",
        "tests/test_blk.py": (
            "import blk\n"
            "from blk import (\n"
            "    f,\n"
            "    g,\n"
            ")\n"
            "\n"
            "\n"
            "def test_it():\n"
            "    assert blk.f() == f() and g()\n"
        ),
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(
        repo, "f", "move", new_file="src/blk/h.py", storage_path=store
    )
    assert "error" not in out, out
    after = _apply_all(out, files)["tests/test_blk.py"]
    assert "from blk.h import f" in after, after
    assert "blk.h.f()" in after, after
    assert "from blk import (\n    g,\n)" in after or "from blk import g" in after, (
        after
    )
    compile(after, "test_blk.py", "exec")


def test_a_decorated_function_moves_with_its_decorator(tmp_path):
    a = (
        "from pkg.reg import register, Tags\n"
        "\n"
        "\n"
        "def keep():\n"
        "    return 0\n"
        "\n"
        "\n"
        "@register(\n"
        "    Tags.database,\n"
        ")\n"
        "@staticmethod\n"
        "def f():\n"
        "    return 1\n"
    )
    files = {
        "pkg/__init__.py": "",
        "pkg/reg.py": "class Tags:\n    database = 1\n\n\ndef register(t):\n    return lambda fn: fn\n",
        "pkg/a.py": a,
    }
    repo, store = _repo(tmp_path, files)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    assert "error" not in out, out
    removal = out["source_removal"]
    assert removal["old_text"].startswith("@register(\n"), removal
    left = files["pkg/a.py"].replace(removal["old_text"], removal["new_text"], 1)
    compile(left, "a.py", "exec")
    assert "@" not in left, left
    moved = out["destination"]["symbol_source"]
    assert moved.startswith(
        "@register(\n    Tags.database,\n)\n@staticmethod\ndef f():"
    ), moved
    assert out["destination"]["needed_imports"] == [
        "from pkg.reg import register, Tags"
    ], out["destination"]


def test_the_importer_scan_reads_only_files_that_import_the_module(
    tmp_path, monkeypatch
):
    # Reading every .py file on each move cost a Django move 22x its time;
    # the scan asks the index's stored imports first.
    import jcodemunch_mcp.tools.plan_refactoring as pr

    files = {**SMALL, "pkg/c.py": "from pkg.a import f\n\n\ndef c():\n    return f()\n"}
    for i in range(30):
        files[f"pkg/other{i}.py"] = (
            f"from pkg import b{i}\n\n\ndef f{i}():\n    return 1\n"
        )
    repo, store = _repo(tmp_path, files)
    read = []
    real = pr._get_file_content_safe

    def counting(store_, owner, name, path):
        read.append(path)
        return real(store_, owner, name, path)

    monkeypatch.setattr(pr, "_get_file_content_safe", counting)
    out = plan_refactoring(repo, "f", "move", new_file="pkg/h.py", storage_path=store)
    assert "error" not in out, out
    assert not [p for p in read if "other" in p], sorted(set(read))
