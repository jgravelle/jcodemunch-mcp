"""Whether the index can know a file's importers, for C# (LEDGER L-456).

A C# file gets an edge to each file that declares a type it names, but a call
to an extension method and reflection name no type. So a C# file with no
importer in the graph is not evidence that nothing uses it. The dead-code tools and the delete check read
this one predicate; it asks the language the index assigns, never an
extension, so a new C# spelling inherits the rule.
"""

from __future__ import annotations

from ..parser.languages import get_language_for_path


def csharp_file_without_import_graph(path: str) -> bool:
    """True for a file the index parses as C#, whose importers it cannot all know."""
    return get_language_for_path(path or "") == "csharp"
