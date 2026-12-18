"""`get_impact_preview` does not report a C# symbol as affecting nothing (LEDGER L-458).

The walk looks for callers only in files that import the symbol's file, and the
index has no C# file edges (a `using` names a namespace, L-456). So for a
method `Program.cs` calls, the preview returned `affected_files: 0` with no
reason, which reads as "nothing breaks". The preview now names
`csharp_namespace_imports` in `affected_files_unresolvable` for every C# file
the walk could not look past, and says the counts are a lower bound, the rule
`get_blast_radius` follows (L-457).
"""

from __future__ import annotations

from jcodemunch_mcp.tools.get_impact_preview import get_impact_preview
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.search_symbols import search_symbols

FILES = {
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
    "lib.py": "def helper():\n    return 1\n",
    "app.py": "from lib import helper\n\n\ndef main():\n    return helper()\n",
}


def _build(tmp_path):
    root = tmp_path / "fx"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    store = str(tmp_path / "store")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    assert res["success"], res
    return res["repo"], store


def _sid(repo, store, query, file):
    hits = search_symbols(repo=repo, query=query, storage_path=store)["results"]
    return next(h["id"] for h in hits if h["file"] == file)


def test_a_csharp_symbol_names_the_gap(tmp_path):
    repo, store = _build(tmp_path)
    out = get_impact_preview(repo=repo, symbol_id=_sid(repo, store, "Total", "Services/PriceCalculator.cs"), storage_path=store)
    assert "error" not in out, out
    gap = out.get("affected_files_unresolvable")
    assert gap and gap["reason"] == "csharp_namespace_imports", out
    assert gap["lower_bound"] is True
    assert "Services/PriceCalculator.cs" in gap["files"], gap


def test_a_python_symbol_reports_its_callers_with_no_gap(tmp_path):
    repo, store = _build(tmp_path)
    out = get_impact_preview(repo=repo, symbol_id=_sid(repo, store, "helper", "lib.py"), storage_path=store)
    assert out["affected_files"] == 1, out
    assert "affected_files_unresolvable" not in out, out


def test_the_files_list_is_capped_and_says_so(tmp_path, monkeypatch):
    """Review of L-458: a list field on 1.x ships with its cap and disclosure keys."""
    from jcodemunch_mcp.tools import get_impact_preview as gip

    repo, store = _build(tmp_path)
    sid = _sid(repo, store, "Total", "Services/PriceCalculator.cs")
    gap = gip.get_impact_preview(repo=repo, symbol_id=sid, storage_path=store)["affected_files_unresolvable"]
    assert gap["files_total"] == len(gap["files"]) and gap["files_truncated"] is False, gap
    monkeypatch.setattr(gip, "_UNSEEN_FILES_CAP", 0)
    gap = gip.get_impact_preview(repo=repo, symbol_id=sid, storage_path=store)["affected_files_unresolvable"]
    assert gap["files"] == [] and gap["files_total"] >= 1 and gap["files_truncated"] is True, gap


def test_the_gap_survives_the_response_limit_cut(tmp_path):
    from jcodemunch_mcp.tools.get_impact_preview import _keep_first

    repo, store = _build(tmp_path)
    out = get_impact_preview(repo=repo, symbol_id=_sid(repo, store, "Total", "Services/PriceCalculator.cs"), storage_path=store)
    cut = _keep_first(out, 0)
    assert cut["affected_files_unresolvable"] == out["affected_files_unresolvable"], cut
