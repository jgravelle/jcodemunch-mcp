"""(L-380) A moved Python function keeps `from h import *`, beside a rename from h or alone.

`from h import *` and `import h` are the same stored record (`{specifier: "h",
names: []}`), so a `plan_refactoring` move wrote `import h` for a star import,
or dropped it: the plain-specifier branch looks for `h` in the body, and a
star-imported name is called bare. A rename from the same module merged into
that record (`names: [], aliases: {"b": "a"}`) and went down the same branch,
so a body calling `b()` and a star-imported `c()` got `needed_imports: []`.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import _format_import_line, plan_refactoring

HELPERS = "def a():\n    return 1\n\n\ndef c():\n    return 3\n"

FILES = {
    "pkg/__init__.py": "",
    "pkg/h.py": HELPERS,
    # A star import and a rename from the same module.
    "pkg/both.py": (
        "from pkg.h import *\n"
        "from pkg.h import a as b\n"
        "\n"
        "\n"
        "def run():\n"
        "    return b() + c()\n"
    ),
    # A star import alone, and a plain module import beside it.
    "pkg/star.py": (
        "import json\nfrom pkg.h import *\n\n\ndef go():\n    return json.dumps(c())\n"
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


def _needed(repo, symbol, new_file):
    name, store = repo
    plan = plan_refactoring(name, symbol, "move", new_file=new_file, storage_path=store)
    assert "error" not in plan, plan
    return plan["destination"]["needed_imports"]


def test_a_star_and_a_rename_both_move(repo):
    needed = _needed(repo, "run", "pkg/both2.py")
    assert "from pkg.h import *" in needed, needed
    assert "from pkg.h import a as b" in needed, needed


def test_a_star_alone_moves_as_a_star(repo):
    needed = _needed(repo, "go", "pkg/star2.py")
    assert "from pkg.h import *" in needed, needed
    assert "import pkg.h" not in needed, needed
    # A plain module import is still matched by its name in the body.
    assert "import json" in needed, needed


@pytest.mark.parametrize(
    "imp,line",
    [
        ({"specifier": "h", "names": [], "star": True}, "from h import *"),
        # A plain module import is written as before.
        ({"specifier": "h", "names": []}, "import h"),
        (
            {"specifier": "h", "names": ["a"], "aliases": {"b": "a"}},
            "from h import a as b",
        ),
    ],
)
def test_the_written_line_keeps_the_star(imp, line):
    assert _format_import_line(imp, "python") == line
