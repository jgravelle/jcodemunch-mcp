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

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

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
    # The same two lines in the other order: the first record keeps names.
    "pkg/rev.py": "from pkg.h import a as b\nfrom pkg.h import *\n\n\ndef rev():\n    return b() + c()\n",
    # A listed name the body does not call, then the star.
    "pkg/named.py": "from pkg.h import a\nfrom pkg.h import *\n\n\ndef nam():\n    return c()\n",
    # `import pkg.h` and the star share one record; the body uses both.
    "pkg/dotted.py": "import pkg.h\nfrom pkg.h import *\n\n\ndef dot():\n    return pkg.h.a() + c()\n",
    # A relative star.
    "pkg/rel.py": "from .h import *\n\n\ndef rel():\n    return c()\n",
    # No `import` line: a parameter that shares the module's name, a relative
    # module used through an attribute, and the module's name in a string.
    "pkg/param.py": "from pkg.h import *\n\n\ndef par(pkg):\n    return pkg.h.real + c()\n",
    "pkg/relattr.py": "from .h import *\n\n\ndef rat(o):\n    return o.h + c()\n",
    "pkg/text.py": "from pkg.h import *\n\n\ndef txt():\n    return 'pkg.h' + str(c())\n",
    # Two functions extracted together from a star-and-rename file.
    "pkg/two.py": (
        "from pkg.h import *\n"
        "from pkg.h import a as b\n"
        "\n"
        "\n"
        "def g1():\n"
        "    return b()\n"
        "\n"
        "\n"
        "def g2():\n"
        "    return c()\n"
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


def test_the_line_order_does_not_matter(repo):
    needed = _needed(repo, "rev", "pkg/rev2.py")
    assert "from pkg.h import *" in needed, needed
    assert "from pkg.h import a as b" in needed, needed


def test_a_listed_name_the_body_does_not_call_stays(repo):
    assert _needed(repo, "nam", "pkg/named2.py") == ["from pkg.h import *"]


def test_a_module_import_beside_the_star_moves_when_used(repo):
    needed = _needed(repo, "dot", "pkg/dotted2.py")
    assert "from pkg.h import *" in needed, needed
    assert "import pkg.h" in needed, needed


@pytest.mark.parametrize(
    "symbol,new_file,star",
    [
        ("par", "pkg/param2.py", "from pkg.h import *"),
        ("rat", "pkg/relattr2.py", "from .h import *"),
        ("txt", "pkg/text2.py", "from pkg.h import *"),
    ],
)
def test_no_import_line_is_written_that_the_file_lacks(repo, symbol, new_file, star):
    assert _needed(repo, symbol, new_file) == [star]


def test_a_relative_star_moves(repo):
    assert "from .h import *" in _needed(repo, "rel", "pkg/rel2.py")


def test_an_extract_keeps_the_star_and_the_rename(repo):
    name, store = repo
    plan = plan_refactoring(
        name, "g1,g2", "extract", new_file="pkg/two2.py", storage_path=store
    )
    assert "error" not in plan, plan
    lines = plan["new_file"]["content"].splitlines()
    assert "from pkg.h import *" in lines, lines
    assert "from pkg.h import a as b" in lines, lines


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
