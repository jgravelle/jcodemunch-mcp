"""A Razor file is reached by tag, route or name, never by import (L-460).

The rule that keeps the dead-code tools and the delete check from proving a C#
file dead (L-456) asked whether the index parsed the file as `csharp`. Razor
components (`.razor`) and views (`.cshtml`) hold C# in `@code` and
`@functions` blocks and are reached the same way C# is: a component by its tag
in another component, a page by its `@page` route, a view by name convention
from a controller. None of those is an import edge. Before this fix a routed
Blazor page read `safe_to_delete` at 1.0 and `find_dead_code` listed every
Razor file as `zero_importers` at confidence 1.0. The refusal names Razor's
own reach, never a C# `using`.
"""

from __future__ import annotations

import pytest

FILES = {
    "App.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>\n',
    "Pages/Index.razor": '@page "/"\n<h1>Home</h1>\n<Counter />\n',
    "Shared/Counter.razor": (
        '<button @onclick="IncrementCount">Click</button>\n'
        "@code {\n"
        "    private int count;\n"
        "    private void IncrementCount() { count++; }\n"
        "    private int Unused() { return 1; }\n"
        "}\n"
    ),
    "Views/Home/Index.cshtml": (
        "@model string\n<p>@Model</p>\n@functions {\n"
        "    public string Shout(string s) { return s.ToUpper(); }\n}\n"
    ),
    # Control: a plain Python file nothing imports is still reported dead.
    "tools/orphan.py": "def orphan():\n    return 1\n",
}


@pytest.fixture(scope="module")
def indexed(tmp_path_factory):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path_factory.mktemp("blazor") / "app"
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    storage = str(root.parent / "store")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    owner, name = repo.split("/", 1)
    return repo, storage, IndexStore(base_path=storage).load_index(owner, name)


def _sid(index, file, name):
    return next(s["id"] for s in index.symbols if s["file"] == file and s["name"] == name)


@pytest.mark.parametrize("file,name", [
    ("Pages/Index.razor", "Index"),
    ("Shared/Counter.razor", "Unused"),
    ("Views/Home/Index.cshtml", "Index"),
    ("Views/Home/Index.cshtml", "Shout"),
])
def test_the_delete_check_does_not_certify_razor_code(indexed, file, name):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage, index = indexed
    out = check_delete_safe(repo, _sid(index, file, name), cross_repo=False, storage_path=storage)
    assert out.get("verdict") != "safe_to_delete", (file, name, out.get("verdict"), out.get("signals"))
    why = " ".join(b for g in out.get("blockers", []) for b in g.get("blockers", []))
    assert "tag" in why and "`using`" not in why, why


def test_find_dead_code_does_not_prove_a_razor_file_dead(indexed):
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    repo, storage, _ = indexed
    out = find_dead_code(repo, storage_path=storage)
    files = {d.get("file") for d in out.get("dead_files", [])} | {d.get("file") for d in out.get("dead_symbols", [])}
    assert not {f for f in files if f and f.endswith((".razor", ".cshtml"))}, files


def test_a_python_file_nothing_imports_is_still_reported(indexed):
    """Non-vacuity: the cap is Razor's and C#'s, not every file's."""
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    repo, storage, _ = indexed
    out = find_dead_code(repo, storage_path=storage)
    files = {d.get("file") for d in out.get("dead_files", [])} | {d.get("file") for d in out.get("dead_symbols", [])}
    assert "tools/orphan.py" in files, out


def test_each_language_is_given_its_own_reason():
    from jcodemunch_mcp.tools._csharp_imports import why_no_import_graph

    assert "`@page` route" in why_no_import_graph("Pages/Index.razor")
    assert "`@page` route" in why_no_import_graph("Views/Home/Index.cshtml")
    assert "extension-method call" in why_no_import_graph("Services/Price.cs")
    assert "`@page` route" not in why_no_import_graph("Services/Price.cs")


def test_the_predicate_reads_the_language_not_the_extension():
    from jcodemunch_mcp.tools._csharp_imports import csharp_file_without_import_graph

    assert csharp_file_without_import_graph("Pages/Index.razor")
    assert csharp_file_without_import_graph("Views/Home/Index.cshtml")
    assert csharp_file_without_import_graph("Services/Price.cs")
    assert not csharp_file_without_import_graph("Default.aspx")  # Web Forms has its own edges (#1012)
    assert not csharp_file_without_import_graph("tools/orphan.py")
