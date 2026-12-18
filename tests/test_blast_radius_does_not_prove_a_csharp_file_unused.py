"""The importer walk does not publish absence for a C# file (LEDGER L-457).

A C# `using` names a namespace, not a file, and the index builds no edge from
one C# file to another (L-456). `get_blast_radius` walked that empty graph and,
for a method `Program.cs` calls, published `confirmed_count: 0`,
`overall_risk_score: 0.0` and `_meta.verdict.state: "absent"`, calling it
strong evidence the target has no dependents. `blast_verdict` is the one
authority every importer walk asks (#879), so the C# gap is answered there:
the walk names `csharp_namespace_imports` and withholds the risk score, and
`check_rename_safe`, `get_pr_risk_profile` and `get_changed_symbols` inherit it.
"""

from __future__ import annotations

from jcodemunch_mcp.tools.get_blast_radius import blast_verdict, get_blast_radius
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.search_symbols import search_symbols
from jcodemunch_mcp.storage import IndexStore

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
    "tools/orphan.py": "def orphan():\n    return 1\n",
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


def test_a_called_csharp_method_is_not_published_as_absent(tmp_path):
    repo, store = _build(tmp_path)
    out = get_blast_radius(repo=repo, symbol=_sid(repo, store, "Total", "Services/PriceCalculator.cs"), storage_path=store)
    assert "error" not in out, out
    assert out["overall_risk_score"] is None, out
    verdict = out["_meta"]["verdict"]
    assert verdict["state"] != "absent", verdict
    assert verdict["incomplete"]["reason"] == "csharp_namespace_imports", verdict


def test_blast_verdict_names_the_csharp_gap(tmp_path):
    repo, store = _build(tmp_path)
    owner, name = repo.split("/", 1)
    index = IndexStore(base_path=store).load_index(owner, name)
    sources = frozenset(index.source_files)
    _verdict, gap = blast_verdict(index, sources, "Services/PriceCalculator.cs", 0)
    assert gap and gap["reason"] == "csharp_namespace_imports", gap
    assert gap["file"] == "Services/PriceCalculator.cs"


def test_a_python_file_with_no_importer_is_still_absent(tmp_path):
    repo, store = _build(tmp_path)
    out = get_blast_radius(repo=repo, symbol=_sid(repo, store, "orphan", "tools/orphan.py"), storage_path=store)
    assert out["_meta"]["verdict"]["state"] == "absent", out["_meta"]["verdict"]
    assert out["overall_risk_score"] == 0.0


def test_check_rename_safe_inherits_the_gap(tmp_path):
    from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe

    repo, store = _build(tmp_path)
    sid = _sid(repo, store, "Total", "Services/PriceCalculator.cs")
    out = check_rename_safe(repo=repo, symbol_id=sid, new_name="Sum", storage_path=store)
    assert out["safe"] is None, out
    assert out["unresolvable"]["reason"] == "csharp_namespace_imports", out


# Review of L-457: the gap is a property of the C# file, not of an empty walk.
# A markup importer is evidence about the markup and says nothing about the C#
# files that call the same class.

WEB = {
    "Web.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web">\n</Project>\n',
    "Default.aspx": (
        '<%@ Page Language="C#" CodeBehind="Default.aspx.cs" Inherits="App.DefaultPage" %>\n'
        "<html><body></body></html>\n"
    ),
    "Default.aspx.cs": (
        "namespace App\n{\n    public partial class DefaultPage\n    {\n"
        "        public int Total(int n) { return n * 2; }\n    }\n}\n"
    ),
    "Other.cs": (
        "namespace App\n{\n    public class Other\n    {\n"
        "        public int Run() { var p = new DefaultPage(); return p.Total(1); }\n    }\n}\n"
    ),
}


def _build_files(tmp_path, files, git=False):
    import subprocess

    root = tmp_path / "fx"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    if git:
        g = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*g, "init", "-q"], check=True, capture_output=True)
        subprocess.run([*g, "add", "-A"], check=True, capture_output=True)
        subprocess.run([*g, "commit", "-qm", "a"], check=True, capture_output=True)
    store = str(tmp_path / "store")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    assert res["success"], res
    return res["repo"], store, root


def test_a_codebehind_with_a_markup_importer_is_a_lower_bound(tmp_path):
    repo, store, _ = _build_files(tmp_path, WEB)
    sid = _sid(repo, store, "Total", "Default.aspx.cs")
    out = get_blast_radius(repo=repo, symbol=sid, storage_path=store)
    assert out["importer_count"] >= 1, out  # the markup is found
    assert out["overall_risk_score"] is None, out
    inc = out["_meta"]["verdict"]["incomplete"]
    assert inc["reason"] == "csharp_namespace_imports" and inc["lower_bound"] is True, inc


def test_check_rename_safe_does_not_certify_a_codebehind_rename(tmp_path):
    from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe

    repo, store, _ = _build_files(tmp_path, WEB)
    # Not `Run`: `Other.cs` uses `DefaultPage`, a type edge, so the check reads
    # it and refuses `Run` for its own collision before the C# gap is asked.
    out = check_rename_safe(repo=repo, symbol_id=_sid(repo, store, "Total", "Default.aspx.cs"), new_name="Sum", storage_path=store)
    assert out["safe"] is None, out
    assert out["unresolvable"]["reason"] == "csharp_namespace_imports", out


def _commit_edit(root, rel, old, new):
    import subprocess

    p = root / rel
    p.write_text(p.read_text().replace(old, new))
    g = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*g, "commit", "-qam", "b"], check=True, capture_output=True)


def test_pr_risk_withholds_the_score_for_a_csharp_only_change(tmp_path):
    from jcodemunch_mcp.tools.get_pr_risk_profile import get_pr_risk_profile

    # `Program.cs`: no file imports it. `PriceCalculator.cs` has an importer
    # now that a type use is an edge, which the next test reads.
    _repo, _store, root = _build_files(tmp_path / "a", FILES, git=True)
    _commit_edit(root, "Program.cs", "c.Total(2)", "c.Total(3)")
    store = str(tmp_path / "b")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    out = get_pr_risk_profile(repo=res["repo"], base_ref="HEAD~1", head_ref="HEAD", storage_path=store)
    assert "error" not in out, out
    assert out["risk_score"] is None and out["risk_level"] is None, out
    assert out["unmeasurable_axes"] == ["blast_radius"], out


def test_pr_risk_marks_a_change_to_an_imported_csharp_file_a_lower_bound(tmp_path):
    """Its C# importers are found by type use; one that names no type is not."""
    from jcodemunch_mcp.tools.get_pr_risk_profile import get_pr_risk_profile

    _repo, _store, root = _build_files(tmp_path / "a", FILES, git=True)
    _commit_edit(root, "Services/PriceCalculator.cs", "n * 2", "n * 3")
    store = str(tmp_path / "b")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    out = get_pr_risk_profile(repo=res["repo"], base_ref="HEAD~1", head_ref="HEAD", storage_path=store)
    assert "error" not in out, out
    assert out["risk_score"] is not None, out
    assert out["risk_score_is_lower_bound"] is True, out


def test_pr_risk_marks_a_codebehind_change_a_lower_bound(tmp_path):
    from jcodemunch_mcp.tools.get_pr_risk_profile import get_pr_risk_profile

    _r, _s, root = _build_files(tmp_path / "a", WEB, git=True)
    _commit_edit(root, "Default.aspx.cs", "n * 2", "n * 3")
    store = str(tmp_path / "b")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    out = get_pr_risk_profile(repo=res["repo"], base_ref="HEAD~1", head_ref="HEAD", storage_path=store)
    assert "error" not in out, out
    assert out.get("risk_score_is_lower_bound") is True, out
    assert out["signal_breakdown"]["blast_radius"]["unresolvable_files"] == ["Default.aspx.cs"], out


def test_changed_symbols_names_the_csharp_gap(tmp_path):
    from jcodemunch_mcp.tools.get_changed_symbols import get_changed_symbols

    _r, _s, root = _build_files(tmp_path / "a", WEB, git=True)
    _commit_edit(root, "Default.aspx.cs", "n * 2", "n * 3")
    store = str(tmp_path / "b")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    out = get_changed_symbols(repo=res["repo"], since_sha="HEAD~1", include_blast_radius=True, storage_path=store)
    assert "error" not in out, out
    entries = [e for e in out["changed_symbols"] if e.get("file") == "Default.aspx.cs"]
    assert entries, out
    assert all(e["blast_verdict"]["reason"] == "csharp_namespace_imports" for e in entries), entries


def test_plan_refactoring_rename_names_the_csharp_gap(tmp_path):
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    repo, store = _build(tmp_path)
    sid = _sid(repo, store, "Total", "Services/PriceCalculator.cs")
    out = plan_refactoring(repo=repo, symbol=sid, refactor_type="rename", new_name="Sum", storage_path=store)
    assert "error" not in out, out
    gap = out.get("affected_files_unresolvable")
    assert gap and gap["reason"] == "csharp_namespace_imports", out
    assert out["collision_check"]["safe"] is None, out["collision_check"]


def test_plan_refactoring_rename_of_a_codebehind_names_the_gap(tmp_path):
    """Review of L-457: the shared walker asks for a C# file with a markup importer."""
    from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

    repo, store, _ = _build_files(tmp_path, WEB)
    sid = _sid(repo, store, "Total", "Default.aspx.cs")
    out = plan_refactoring(repo=repo, symbol=sid, refactor_type="rename", new_name="Sum", storage_path=store)
    assert "error" not in out, out
    gap = out.get("affected_files_unresolvable")
    assert gap and gap["reason"] == "csharp_namespace_imports", out
    assert out["collision_check"]["safe"] is None, out["collision_check"]


def test_pr_risk_marks_a_page_and_codebehind_change_a_lower_bound(tmp_path):
    """Review of L-457: a C# file and its only markup importer changed together
    leave nothing outside the diff, and the C# callers cannot be seen. The C#
    file is probed like any file the walk found nothing for, so the axis is
    withheld when it is the only file probed (the C#-only test above), and a
    lower bound beside a page the walk measured (the page has no importer)."""
    from jcodemunch_mcp.tools.get_pr_risk_profile import get_pr_risk_profile

    _r, _s, root = _build_files(tmp_path / "a", WEB, git=True)
    (root / "Default.aspx").write_text((root / "Default.aspx").read_text().replace("<body>", "<body><p>x</p>"))
    _commit_edit(root, "Default.aspx.cs", "n * 2", "n * 3")
    store = str(tmp_path / "b")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    out = get_pr_risk_profile(repo=res["repo"], base_ref="HEAD~1", head_ref="HEAD", storage_path=store)
    assert "error" not in out, out
    blast = out["signal_breakdown"]["blast_radius"]
    assert blast["unresolvable_files"] == ["Default.aspx.cs"], blast
    # The page was probed and measured (nothing imports a page), so the C# gap
    # makes the score a lower bound rather than withholding it.
    assert out["risk_score"] is not None, out
    assert out["risk_score_is_lower_bound"] is True, out
    assert blast["score_is_lower_bound"] is True, blast
