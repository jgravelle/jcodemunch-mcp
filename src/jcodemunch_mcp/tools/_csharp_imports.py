"""Whether the index can know a file's importers, for C# (LEDGER L-456).

A C# file gets an edge to each file that declares a type it names, but some
uses name no type: a call to an extension method, reflection, DI or assembly
scanning, XAML and source-generated code. So a C# file with no importer in the
graph is not evidence that nothing uses it. The dead-code tools and the delete check read
this one predicate; it asks the language the index assigns, never an
extension, so a new C# spelling inherits the rule.
"""

from __future__ import annotations

from ..parser.languages import get_language_for_path


# Razor (`.razor` components, `.cshtml` views and pages) holds C# in `@code`
# and `@functions` blocks and is reached the same way C# is: a component by
# its TAG (`<Counter />`) in another component, a view by NAME convention
# from a controller, a page by its `@page` route. None of those is an import
# edge, so a Razor file with no importer is no more evidence of disuse than a
# C# one (L-460: `Pages/Index.razor`, a routed page, read dead at 1.0).
# Web Forms (`aspx`) is NOT here: it has directive and handler edges and
# host-invoked roots of its own (#1012).
_LANGUAGES_WITHOUT_IMPORT_GRAPH = frozenset({"csharp", "razor"})


def csharp_file_without_import_graph(path: str) -> bool:
    """True for a C# or Razor file, whose importers the index cannot all know."""
    return get_language_for_path(path or "") in _LANGUAGES_WITHOUT_IMPORT_GRAPH


# Why a file with no importer proves nothing, per language: a refusal's reason
# is part of the answer, so a Razor file is never told it is reached by `using`.
_WHY_NO_IMPORT_GRAPH = {
    "csharp": "the index has no edge for a C# use that names no type (an "
    "extension-method call, reflection, DI or assembly scanning, XAML, "
    "source-generated code)",
    "razor": "a Razor component, page or view is reached by its tag, its "
    "`@page` route or its view name, never by an import, so the index has no "
    "import graph for it",
}

# The same reason for a mixed set of C# and Razor files.
WHY_NO_IMPORT_GRAPH_ANY = (
    "the index has no edge for a C# use that names no type (an extension-method "
    "call, reflection, DI or assembly scanning, XAML, source-generated code), "
    "and a Razor component, page or view is reached by its tag, `@page` route "
    "or view name, never by an import"
)


def why_no_import_graph(path: str) -> str:
    """The reason `path`'s importers cannot be known, in its own language's terms."""
    return _WHY_NO_IMPORT_GRAPH.get(
        get_language_for_path(path or "") or "", _WHY_NO_IMPORT_GRAPH["csharp"]
    )
