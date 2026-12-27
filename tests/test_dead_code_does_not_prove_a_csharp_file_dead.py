"""The dead-code tools do not prove a C# file dead from a missing import edge.

A C# `using` names a namespace, not a file, and the index built no C# file
edge. So every C# file read as having no importer, and `find_dead_code`
published `Services/PriceCalculator.cs` as `zero_importers` at confidence 1.0
while `Program.cs` used it; `check_delete_safe` certified a C# symbol with no
reference anywhere as `safe_to_delete` at 1.0. Type uses are edges
now, but an extension-method call and reflection are not. The same rule as an unmapped Go
file (L-59): the absence is unknown, so the file is capped and names
`csharp_namespace_imports`, the delete preflight refuses, and
`get_dead_code_v2` leaves `unreachable_file` undecided.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools._corpus_adequacy import UNPROVEN_CEILING
from jcodemunch_mcp.tools.find_dead_code import find_dead_code
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

CS_FILES = {
    "App.csproj": '<Project Sdk="Microsoft.NET.Sdk">\n</Project>\n',
    "Program.cs": (
        "using App.Services;\n\nnamespace App\n{\n    public static class Program\n    {\n"
        "        public static void Main()\n        {\n"
        "            var c = new PriceCalculator();\n            c.Total(2);\n        }\n    }\n}\n"
    ),
    "Services/PriceCalculator.cs": (
        "namespace App.Services\n{\n    public class PriceCalculator\n    {\n"
        "        public int Total(int n) { return n * 2; }\n    }\n}\n"
    ),
    "Services/Unused.cs": (
        "namespace App.Services\n{\n    public static class Unused\n    {\n"
        "        public static int Never() { return 1; }\n    }\n}\n"
    ),
}


def _build(tmp_path, files: dict[str, str]):
    root = tmp_path / "fx"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    store = str(tmp_path / "store")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    assert res["success"], res
    return res["repo"], store


def _dead(repo, store, **kw):
    out = find_dead_code(repo=repo, storage_path=store, **kw)
    assert "error" not in out, out
    return out, {e["file"]: e for e in out["dead_files"]}


def test_a_csharp_file_with_no_import_edge_is_not_proven_dead(tmp_path):
    _out, dead = _dead(*_build(tmp_path, CS_FILES), min_confidence=0)
    for f in ("Services/PriceCalculator.cs", "Services/Unused.cs"):
        if f in dead:
            assert dead[f]["confidence"] <= UNPROVEN_CEILING, dead[f]
            assert "csharp_namespace_imports" in dead[f]["confidence_capped_by"]
    assert not any(e["confidence"] == 1.0 for e in dead.values() if e["file"].endswith(".cs")), dead


def test_the_default_call_withholds_them_and_says_how_many(tmp_path):
    out, dead = _dead(*_build(tmp_path, CS_FILES))
    assert not [f for f in dead if f.endswith(".cs")], dead
    assert out["csharp_namespace_imports_withheld"] >= 2, out


def test_a_non_csharp_file_is_never_capped_for_csharp(tmp_path):
    files = dict(CS_FILES, **{"tools/orphan.py": "def orphan():\n    return 1\n"})
    _out, dead = _dead(*_build(tmp_path, files), min_confidence=0)
    assert dead["tools/orphan.py"]["confidence"] == 1.0, dead["tools/orphan.py"]
    assert "confidence_capped_by" not in dead["tools/orphan.py"]


def test_check_delete_safe_does_not_certify_a_csharp_symbol(tmp_path):
    """Capping the report does not cap the tool that acts on it (09-01)."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, store = _build(tmp_path, CS_FILES)
    out = check_delete_safe(repo=repo, symbol="Services/Unused.cs::App.Services.Unused.Never#method", storage_path=store)
    if "error" in out:  # the id spelling differs; find it by name
        from jcodemunch_mcp.tools.search_symbols import search_symbols

        hits = search_symbols(repo=repo, query="Never", storage_path=store)["results"]
        sid = next(h["id"] for h in hits if h["file"] == "Services/Unused.cs")
        out = check_delete_safe(repo=repo, symbol=sid, storage_path=store)
    assert out["verdict"] == "dynamic_import_boundary", out
    assert any(b["kind"] == "csharp_namespace_imports" for b in out["blockers"]), out
    assert out["confidence"] <= UNPROVEN_CEILING


def test_check_delete_safe_still_blocks_a_csharp_symbol_that_is_used(tmp_path):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
    from jcodemunch_mcp.tools.search_symbols import search_symbols

    repo, store = _build(tmp_path, CS_FILES)
    hits = search_symbols(repo=repo, query="PriceCalculator", storage_path=store)["results"]
    sid = next(h["id"] for h in hits if h["file"] == "Services/PriceCalculator.cs" and h["kind"] == "class")
    out = check_delete_safe(repo=repo, symbol=sid, storage_path=store)
    assert out["verdict"] not in ("safe_to_delete", "dynamic_import_boundary"), out


V2_FILES = dict(
    CS_FILES,
    **{
        # A Python half, so `unreachable_file` discriminates on this repository
        # and votes (a signal that fires on everything is not counted at all).
        "main.py": "from lib import a, b, c, d\n\n\ndef main():\n    return a() + b() + c() + d()\n",
        "lib.py": "".join(f"def {n}():\n    return 1\n\n\n" for n in "abcde"),
        "lonely.py": "def lonely():\n    return 2\n",
    },
)


def _v2(repo, store):
    from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2

    out = get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0)
    assert "error" not in out, out
    return out, {e["name"]: e for e in out["dead_symbols"]}


def test_v2_leaves_unreachable_undecided_for_a_csharp_file(tmp_path):
    out, dead = _v2(*_build(tmp_path, V2_FILES))
    for name, e in dead.items():
        if e["file"].endswith(".cs"):
            assert "unreachable_file" not in e["signals"], e
    assert out["csharp_namespace_imports"]["files"] >= 2, out
    # A Python file keeps its vote.
    assert "unreachable_file" in dead["lonely"]["signals"]
    assert "undecided_signals" not in dead["lonely"]


def test_a_csharp_file_whose_importers_are_all_dead_is_not_proven_dead(tmp_path):
    """An importer the graph calls dead may be reached by an edge it cannot see.

    `Helper.cs` is imported only by `Unused.cs`, which nothing imports. Reading
    `Unused.cs` as dead is the unproven step, so `Helper.cs`'s
    `all_importers_dead` is unproven too and takes the same cap.
    """
    files = dict(
        CS_FILES,
        **{
            "Services/Unused.cs": (
                "namespace App.Services\n{\n    public static class Unused\n    {\n"
                "        public static int Never() { return Helper.One(); }\n    }\n}\n"
            ),
            "Services/Helper.cs": (
                "namespace App.Services\n{\n    public static class Helper\n    {\n"
                "        public static int One() { return 1; }\n    }\n}\n"
            ),
        },
    )
    out, dead = _dead(*_build(tmp_path, files), min_confidence=0)
    helper = dead["Services/Helper.cs"]
    assert helper["reason"] == "all_importers_dead", helper
    assert "csharp_namespace_imports" in helper.get("confidence_capped_by", []), helper
    assert helper["confidence"] <= UNPROVEN_CEILING, helper


def test_file_import_only_on_a_csharp_symbol_keeps_the_csharp_gap(tmp_path):
    """A type use is an edge now, so a C# symbol can reach `file_import_only`.

    That verdict is an absence claim over the importers the graph holds, and a
    C# file's are a lower bound, so it carries the same blocker as the others.
    """
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
    from jcodemunch_mcp.tools.search_symbols import search_symbols

    files = {
        "App.csproj": CS_FILES["App.csproj"],
        "Lib/Calc.cs": (
            "namespace App.Lib\n{\n    public class Calc\n    {\n"
            "        public int Used() { return 1; }\n"
            "        public int Spare() { return 2; }\n    }\n}\n"
        ),
        "Program.cs": (
            "using App.Lib;\n\nnamespace App\n{\n    public static class Program\n    {\n"
            "        public static int Main() { return new Calc().Used(); }\n    }\n}\n"
        ),
    }
    repo, store = _build(tmp_path, files)
    hits = search_symbols(repo=repo, query="Spare", storage_path=store)["results"]
    sid = next(h["id"] for h in hits if h["file"] == "Lib/Calc.cs")
    out = check_delete_safe(repo=repo, symbol=sid, storage_path=store)
    assert out["verdict"] == "file_import_only", out
    assert any(b["kind"] == "csharp_namespace_imports" for b in out["blockers"]), out["blockers"]
