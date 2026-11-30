"""(L-379) A moved Java method keeps its `import static` line, `static` included.

The extractor read `import static java.lang.Math.max;` and kept no trace of
`static`, so a `plan_refactoring` move wrote `import java.lang.Math.max;`,
which does not compile: `max` is a member, not a type. A static wildcard,
`import static java.lang.Math.*;`, was written `import java.lang.Math;` when
it was kept at all, and its members are unnamed, so the body could never be
checked against it.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

FILES = {
    "src/shop/Pricing.java": "package shop;\n\npublic class Pricing {\n    public static int round(int x) { return x; }\n}\n",
    # A named static import the body calls.
    "src/shop/Fees.java": (
        "package shop;\n"
        "\n"
        "import static java.lang.Math.max;\n"
        "import java.util.List;\n"
        "\n"
        "public class Fees {\n"
        "    public static int fee(List<Integer> xs) {\n"
        "        return max(xs.size(), 1);\n"
        "    }\n"
        "}\n"
    ),
    # A static wildcard: the body calls `abs`, which the line never names.
    "src/shop/Tolls.java": (
        "package shop;\n"
        "\n"
        "import static java.lang.Math.*;\n"
        "\n"
        "public class Tolls {\n"
        "    public static int toll(int x) {\n"
        "        return abs(x);\n"
        "    }\n"
        "}\n"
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
    return r["repo"], str(store)


def _needed(repo, symbol, new_file):
    name, store = repo
    plan = plan_refactoring(name, symbol, "move", new_file=new_file, storage_path=store)
    assert "error" not in plan, plan
    return plan["destination"]["needed_imports"]


def test_a_named_static_import_keeps_static(repo):
    needed = _needed(repo, "fee", "src/shop/Fees2.java")
    assert "import static java.lang.Math.max;" in needed, needed
    # The type import beside it is still a plain import.
    assert "import java.util.List;" in needed, needed


def test_a_static_wildcard_moves_with_the_body(repo):
    needed = _needed(repo, "toll", "src/shop/Tolls2.java")
    assert "import static java.lang.Math.*;" in needed, needed


@pytest.mark.parametrize(
    "imp,line",
    [
        (
            {"specifier": "java.lang.Math.max", "names": ["max"], "static": True},
            "import static java.lang.Math.max;",
        ),
        (
            {"specifier": "java.lang.Math", "names": [], "static": True},
            "import static java.lang.Math.*;",
        ),
        # A plain type import is unchanged.
        ({"specifier": "java.util.List", "names": ["List"]}, "import java.util.List;"),
    ],
)
def test_the_written_line_keeps_static(imp, line):
    from jcodemunch_mcp.tools.plan_refactoring import _format_import_line

    assert _format_import_line(imp, "java") == line


def test_the_stored_records_are_not_marked(repo):
    # The mark goes on a copy; the index's own records keep no `static` key.
    from jcodemunch_mcp.storage.sqlite_store import SQLiteIndexStore

    name, store = repo
    _needed(repo, "fee", "src/shop/Fees2.java")
    owner, repo_name = name.split("/", 1)
    index = SQLiteIndexStore(base_path=store).load_index(owner, repo_name)
    assert all("static" not in imp for imp in index.imports["src/shop/Fees.java"])


def test_a_kotlin_import_is_written_as_before():
    from jcodemunch_mcp.tools.plan_refactoring import _format_import_line

    imp = {"specifier": "kotlin.math.max", "names": ["max"]}
    assert _format_import_line(imp, "kotlin") == "import kotlin.math.max"
