"""A C# file that uses a type has an import edge to the file that declares it.

A C# namespace is no folder and code in a namespace uses that namespace's types
with no `using`, so no C# `using` resolved to a file and the import graph held
no C# edge: `find_importers` was empty for every C# file, `find_dead_code`
reported used files dead, and cycles and coupling read clean because there was
nothing to count.

The absence tests matter as much: an edge to a file that only shares a name
hides a dead file and invents a dependency, and nothing shows that it happened.
"""

from __future__ import annotations

import gc
import time

import pytest

from jcodemunch_mcp.parser import parse_file
from jcodemunch_mcp.parser import imports as imports_module
from jcodemunch_mcp.parser.imports import _extract_csharp_imports, written_imports
from jcodemunch_mcp.tools.find_dead_code import find_dead_code
from jcodemunch_mcp.tools.find_importers import find_importers
from jcodemunch_mcp.tools.get_blast_radius import get_blast_radius
from jcodemunch_mcp.tools.get_coupling_metrics import get_coupling_metrics
from jcodemunch_mcp.tools.get_dependency_cycles import get_dependency_cycles
from jcodemunch_mcp.tools.index_folder import index_folder

ORDER = "namespace Shop.Models;\npublic class Order { public int Id { get; set; } }\n"


def _edges(files: dict[str, str]) -> dict[str, list[str]]:
    """``{file: [files it has a type edge to]}`` for a tree given as text."""
    imports, symbols = {}, []
    for name, text in files.items():
        if not name.endswith(".cs"):
            continue
        imports[name] = _extract_csharp_imports(text)
        symbols += [
            {"file": name, "name": s.name, "kind": s.kind, "parent": s.parent,
             "signature": s.signature, "call_references": s.call_references}
            for s in parse_file(text, name, "csharp")
        ]
    written = {f: len(e) for f, e in imports.items()}
    imports_module.augment_csharp_type_edges(imports, frozenset(files), symbols)
    return {f: sorted(e["specifier"] for e in edges[written[f]:]) for f, edges in imports.items()}


def _index(tmp_path, files: dict[str, str]) -> tuple[str, str]:
    proj = tmp_path / "proj"
    for rel, text in files.items():
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    store = str(tmp_path / "store")
    r = index_folder(str(proj), use_ai_summaries=False, storage_path=store)
    assert r["success"], r
    return r["repo"], store


# One user of `Shop.Models.Order` per way C# code can name it.
USES = {
    "block_namespace": "namespace Shop.Models { public class U { Order o; } }",
    "file_scoped_namespace": "namespace Shop.Models;\npublic class U { Order o; }",
    "enclosing_namespace": "namespace Shop.Models.Reports;\npublic class U { Order o; }",
    "nested_block_namespaces": "namespace Shop { namespace Models { public class U { Order o; } } }",
    "using": "using Shop.Models;\nnamespace Web;\npublic class U { Order o; }",
    "using_inside_namespace": "namespace Web {\n    using Shop.Models;\n    public class U { Order o; }\n}",
    "using_static": "using static Shop.Models.Order;\nnamespace Web;\npublic class U { }",
    "type_alias": "using Bought = Shop.Models.Order;\nnamespace Web;\npublic class U { Bought o; }",
    "namespace_alias": "using M = Shop.Models;\nnamespace Web;\npublic class U { M.Order o; }",
    "qualified_name": "namespace Web;\npublic class U { Shop.Models.Order o; }",
    "relative_qualified_name": "namespace Shop.Web;\npublic class U { Models.Order o; }",
    "global_qualifier": "namespace Web;\npublic class U { global::Shop.Models.Order o; }",
    "base_type": "using Shop.Models;\nnamespace Web;\npublic class U : Order { }",
    "generic_argument": "using Shop.Models;\nnamespace Web;\npublic class U { List<Order> o; }",
    "static_member": "using Shop.Models;\nnamespace Web;\npublic class U { int M() { return Order.Count; } }",
    "after_a_verbatim_string": 'namespace Shop.Models;\npublic class U { string s = @"""a"" b"; Order o; }',
    "new": "using Shop.Models;\nnamespace Web;\npublic class U { object M() { return new Order(); } }",
}


@pytest.mark.parametrize("form", USES)
def test_each_way_to_name_a_type_is_an_edge(form):
    got = _edges({"Order.cs": ORDER, "U.cs": USES[form]})
    assert got["U.cs"] == ["Order.cs"]
    assert got["Order.cs"] == []


def test_a_global_using_reaches_the_other_files_of_its_project():
    got = _edges({
        "Order.cs": ORDER,
        "Usings.cs": "global using Shop.Models;\n",
        "U.cs": "namespace Web;\npublic class U { Order o; }",
    })
    assert got["U.cs"] == ["Order.cs"]


NOT_USES = {
    "same_name_in_an_unrelated_namespace": "namespace Web;\npublic class U { Order o; }",
    "line_comment": "namespace Shop.Models;\n// see Order\npublic class U { }",
    "block_comment": "namespace Shop.Models;\n/* Order o; */\npublic class U { }",
    "string": 'namespace Shop.Models;\npublic class U { string s = "Order o"; }',
    "verbatim_string": 'namespace Shop.Models;\npublic class U { string s = @"a "" Order o"; }',
    "raw_string": 'namespace Shop.Models;\npublic class U { string s = """ " Order o """; }',
    "type_parameter": "namespace Shop.Models;\npublic class U<Order> { Order o; }",
    "anonymous_member": "namespace Shop.Models;\npublic class U { object M() { return new { Order = 1 }; } }",
    "own_member": "namespace Shop.Models;\npublic class U { int Order; int M() { return Order + 1; } }",
}


@pytest.mark.parametrize("form", NOT_USES)
def test_a_name_that_is_not_the_type_is_no_edge(form):
    assert _edges({"Order.cs": ORDER, "U.cs": NOT_USES[form]})["U.cs"] == []


def test_an_inherited_member_is_no_use_of_a_type_with_its_name():
    got = _edges({
        "Title.cs": "namespace A;\npublic class Title { }",
        "Base.cs": "namespace A;\npublic class Base { public string Title { get; set; } }",
        "Mid.cs": "namespace A;\npublic class Mid : Base { }",
        "U.cs": 'namespace A;\npublic class U : Mid { bool M() { return Title.Length > 1; } }',
    })
    assert got["U.cs"] == ["Mid.cs"]


def test_a_base_class_private_member_hides_nothing():
    got = _edges({
        "Title.cs": "namespace A;\npublic class Title { public static int Max; }",
        "Base.cs": "namespace A;\npublic class Base { private string Title; }",
        "U.cs": "namespace A;\npublic class U : Base { int M() { return Title.Max; } }",
    })
    assert got["U.cs"] == ["Base.cs", "Title.cs"]


def test_a_member_named_after_its_type_keeps_the_type_edge():
    got = _edges({
        "Color.cs": "namespace A;\npublic enum Color { Red }",
        "U.cs": "namespace A;\npublic class U { public Color Color { get; set; } }",
    })
    assert got["U.cs"] == ["Color.cs"]


def test_an_inherited_member_named_after_its_type_keeps_the_type_edge():
    got = _edges({
        "Color.cs": "namespace A;\npublic enum Color { Red }",
        "Base.cs": "namespace A;\npublic class Base { public Color Color { get; set; } }",
        "U.cs": "namespace A;\npublic class U : Base { bool M() { return Color == Color.Red; } }",
    })
    assert got["U.cs"] == ["Base.cs", "Color.cs"]


def test_a_global_using_stops_at_its_project():
    files = {
        "lib/Lib.csproj": "<Project />",
        "lib/Order.cs": ORDER,
        "one/One.csproj": "<Project />",
        "one/Usings.cs": "global using Shop.Models;\n",
        "one/sub/U.cs": "namespace One;\npublic class U { Order o; }",
        "two/Two.csproj": "<Project />",
        "two/U.cs": "namespace Two;\npublic class U { Order o; }",
    }
    got = _edges(files)
    assert got["one/sub/U.cs"] == ["lib/Order.cs"]
    assert got["two/U.cs"] == []


def test_a_nested_type_hides_a_name_inside_its_own_type_only():
    got = _edges({
        "Item.cs": "namespace App.Core;\npublic class Item { }",
        "Inside.cs": "using App.Core;\nnamespace App.Ui;\npublic class Outer { class Item { } Item i; }",
        "Beside.cs": (
            "using App.Core;\nnamespace App.Ui;\n"
            "public class Outer2 { class Item { } }\npublic class Beside { Item i; }"
        ),
    })
    assert got["Inside.cs"] == []
    assert got["Beside.cs"] == ["Item.cs"]


PARTIAL = {
    "P1.cs": "namespace A;\npublic partial class P { int a; }\n",
    "P2.cs": "namespace A;\npublic partial class P { int b; }\n",
}


def test_parts_of_one_type_are_importers_but_no_cycle_and_no_coupling(tmp_path):
    repo, store = _index(tmp_path, PARTIAL)
    importers = find_importers(repo=repo, file_path="P1.cs", storage_path=store)["importers"]
    assert [i["file"] for i in importers] == ["P2.cs"]
    radius = get_blast_radius(repo=repo, symbol="P1.cs::A.P#class", storage_path=store)
    if "error" in radius:
        radius = get_blast_radius(repo=repo, symbol="P1.cs::P#class", storage_path=store)
    assert "P2.cs" in str(radius), radius
    assert get_dependency_cycles(repo=repo, storage_path=store)["cycle_count"] == 0
    coupling = get_coupling_metrics(repo=repo, module_path="P1.cs", storage_path=store)
    assert (coupling["ca"], coupling["ce"]) == (0, 0)


def test_a_real_use_between_parts_is_still_counted(tmp_path):
    repo, store = _index(tmp_path, {
        "P1.cs": "namespace A;\npublic partial class P { Helper h; }\n",
        "P2.cs": "namespace A;\npublic partial class P { }\npublic class Helper { }\n",
    })
    coupling = get_coupling_metrics(repo=repo, module_path="P1.cs", storage_path=store)
    assert (coupling["ca"], coupling["ce"]) == (0, 1)


def test_two_classes_that_use_each_other_are_a_cycle(tmp_path):
    repo, store = _index(tmp_path, {
        "X.cs": "namespace A;\npublic class X { Y y; }\n",
        "Y.cs": "namespace A;\npublic class Y { X x; }\n",
    })
    assert get_dependency_cycles(repo=repo, storage_path=store)["cycle_count"] == 1


def test_a_used_file_is_not_dead_and_an_unused_one_is(tmp_path):
    repo, store = _index(tmp_path, {
        "Program.cs": "using Shop.Models;\nnamespace Web;\npublic class Program { static void Main() { new Order(); } }\n",
        "Order.cs": ORDER,
        "Orphan.cs": "namespace Shop.Models;\npublic class Orphan { }\n",
    })
    importers = find_importers(repo=repo, file_path="Order.cs", storage_path=store)["importers"]
    assert [i["file"] for i in importers] == ["Program.cs"]
    dead = find_dead_code(
        repo=repo, granularity="file", min_confidence=0.0, entry_point_patterns=["Program.cs"], storage_path=store
    )
    files = {d["file"] for d in dead["dead_files"]}
    assert "Orphan.cs" in files and "Order.cs" not in files


def test_a_derived_edge_is_never_stored():
    imports = {"Order.cs": _extract_csharp_imports(ORDER), "U.cs": _extract_csharp_imports(USES["using"])}
    before = [dict(e) for e in imports["U.cs"]]
    for _ in range(2):
        imports_module.augment_csharp_type_edges(imports, frozenset(imports))
        assert len(imports["U.cs"]) == len(before) + 1
    assert written_imports(imports["U.cs"]) == before


# Bodies that made extraction quadratic: each repeats a construct whose scan
# could restart over the rest of the file, or nests one level deeper each time.
HOSTILE = {
    "unclosed_comment": "/* a b c d\n",
    "unclosed_raw_string": '""" x\n" y\n',
    "many_classes": "public class Cls%06d { int a; }\n",
    "many_uses": "Type%06d a;\n",
    "open_generic": "A<B ",
    "spaces": " " * 40,
    "open_bracket": "[A ",
    "unclosed_verbatim": '@"a',
    "dollars": "$",
    "nested_braces": "{",
    "nested_classes": "class C%06d { ",
    "nested_generic_classes": "class G%06d<T%06d> { ",
}

# The smaller body is grown until it costs this much, so the ratio below is
# read off times the clock resolves and never off a floor: a quadratic body
# costing under a floor would pass any ratio.
_MEASURABLE = 0.05
# A body this large that still costs under `_MEASURABLE` is linear: a
# quadratic one costs seconds well before it.
_LARGEST = 8_000_000
# The larger body is this many times the smaller: 8x the cost when linear,
# 64x when quadratic. The limit sits between them with a wide margin on both
# sides, because under the full suite's load one time can be several times
# another for the same work (CI measured 12.7x for a 4x growth that runs
# linear on its own).
_GROWTH = 8
_LIMIT = 24


@pytest.mark.parametrize("shape", HOSTILE)
def test_extraction_time_grows_with_the_file_and_not_its_square(shape):
    unit = HOSTILE[shape]

    def cost(size: int, under: float = 0.0) -> float:
        """The best of three runs, stopping at the first one under ``under``.

        The collector is off while timing: under the full suite the heap is
        large, and a full collection set off by the walk's allocations costs
        the size of that heap, not of the file, so more text could trigger
        more of them and read as superlinear.
        """
        n = size // len(unit)
        body = "namespace A;\n" + "".join(unit.replace("%06d", f"{i:06d}") for i in range(n))
        best = float("inf")
        enabled = gc.isenabled()
        gc.collect()
        gc.disable()
        try:
            for _ in range(3):
                start = time.perf_counter()
                _extract_csharp_imports(body)
                best = min(best, time.perf_counter() - start)
                if best < under:
                    break
        finally:
            if enabled:
                gc.enable()
        return best

    # Small to start, so a quadratic body fails in seconds instead of minutes.
    # One run under `_MEASURABLE` settles that the best of three is under it too.
    size = 4_000
    small = cost(size, under=_MEASURABLE)
    while small < _MEASURABLE and size * _GROWTH <= _LARGEST:
        size *= 2
        small = cost(size, under=_MEASURABLE)
    if small < _MEASURABLE:
        return  # linear: a quadratic body this size could not cost this little
    large = cost(size * _GROWTH, under=small * _LIMIT)
    assert large < small * _LIMIT, (shape, size, small, large)


def test_a_type_declared_in_each_branch_of_an_if_chain_is_declared_once():
    """Only one branch of an `#if` chain is read for structure: the compiler sees one.

    Read together, the two `{` of `class A` open two scopes and one `}` closes
    one, so every later type read as nested in `A` and a use of it made no edge.
    """
    lib = (
        "namespace Lib;\n"
        "#if NET8\n"
        "public class A {\n"
        "#elif NET6\n"
        "public class A : Base {\n"
        "#else\n"
        "public class A : Base, IOther {\n"
        "#endif\n"
        "}\n"
        "public class Later { }\n"
    )
    use = "using Lib;\nnamespace App;\npublic class U { Later l; A a; }\n"
    assert _edges({"Lib.cs": lib, "U.cs": use})["U.cs"] == ["Lib.cs"]
    scope = next(e for e in _extract_csharp_imports(lib) if imports_module.CSHARP_SCOPE_KEY in e)
    assert set(scope[imports_module.CSHARP_SCOPE_KEY]["declares"]["Lib"]) == {"A", "Later"}


def test_a_nested_if_chain_reads_its_first_branch_inside_the_outer_one():
    lib = (
        "namespace Lib;\n"
        "#if A\n"
        "#if B\n"
        "public class X {\n"
        "#else\n"
        "public class X : Y {\n"
        "#endif\n"
        "#else\n"
        "public class X : Z {\n"
        "#endif\n"
        "}\n"
        "public class Later { }\n"
    )
    use = "using Lib;\nnamespace App;\npublic class U { Later l; }\n"
    assert _edges({"Lib.cs": lib, "U.cs": use})["U.cs"] == ["Lib.cs"]


def test_a_use_in_a_branch_not_read_for_structure_is_still_an_edge():
    use = (
        "namespace App;\npublic class U {\n"
        "#if NET8\n    int x;\n#else\n    Order o;\n#endif\n}\n"
    )
    assert _edges({"Order.cs": ORDER, "U.cs": "using Shop.Models;\n" + use})["U.cs"] == ["Order.cs"]
