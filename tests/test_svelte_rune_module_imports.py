"""(#1638, @mmashwani) A `.svelte` import resolves to a `.svelte.js` / `.svelte.ts` rune module.

Vite's default extension lookup loads `./lib/state.svelte` from
`state.svelte.ts` (or `state.svelte.js`) when no `state.svelte` component
exists, and Svelte names those files as rune modules. `_candidates` treated
`.svelte` as an exact filename and tried nothing else, so the import resolved
to `None` and `get_dependency_graph` / `find_importers` dropped a real edge.

The precedence is the reporter's measured Vite order: an exact `.svelte`
component first, then `.svelte.js`, then `.svelte.ts`; a missing target stays
unresolved.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.imports import _candidates, _own_forms, resolve_specifier

IMPORTER = "src/App.svelte"
ALIASES = {"$lib/*": ["src/lib/*"]}


@pytest.mark.parametrize(
    "files,specifier,target",
    [
        # The reported case, relative and through the `$lib` alias.
        ({"src/lib/state.svelte.ts"}, "./lib/state.svelte", "src/lib/state.svelte.ts"),
        ({"src/lib/state.svelte.ts"}, "$lib/state.svelte", "src/lib/state.svelte.ts"),
        # A JavaScript rune module alone, and `.js` ahead of `.ts` when both exist.
        (
            {"src/lib/onlyjs.svelte.js"},
            "./lib/onlyjs.svelte",
            "src/lib/onlyjs.svelte.js",
        ),
        (
            {"src/lib/both.svelte.js", "src/lib/both.svelte.ts"},
            "./lib/both.svelte",
            "src/lib/both.svelte.js",
        ),
        # An exact component wins over a module of the same stem.
        (
            {"src/lib/exact.svelte", "src/lib/exact.svelte.ts"},
            "./lib/exact.svelte",
            "src/lib/exact.svelte",
        ),
        # The explicit `.svelte.js` specifier still reaches a `.svelte.ts` source.
        (
            {"src/lib/state.svelte.ts"},
            "./lib/state.svelte.js",
            "src/lib/state.svelte.ts",
        ),
    ],
)
def test_a_svelte_specifier_resolves_like_vite(files, specifier, target):
    source = frozenset({IMPORTER, *files})
    assert resolve_specifier(specifier, IMPORTER, source, ALIASES) == target


def test_a_missing_target_stays_unresolved():
    # No `.svelte`, `.svelte.js` or `.svelte.ts` file: no edge is invented.
    source = frozenset({IMPORTER, "src/lib/other.svelte.ts"})
    assert resolve_specifier("./lib/state.svelte", IMPORTER, source, ALIASES) is None


def test_a_python_or_ruby_importer_gains_no_svelte_fallback():
    # The fallback is the JavaScript-family host's rule; an importer whose
    # language reads only its own forms is unchanged.
    for importer in ("pkg/mod.py", "lib/task.rb"):
        cands = _candidates("src/lib/state.svelte", _own_forms(importer))
        assert not any(c.endswith((".svelte.js", ".svelte.ts")) for c in cands), (
            importer,
            cands,
        )


def test_find_importers_sees_the_rune_module_edge(tmp_path):
    # The user's entry point: the edge reaches the importer tool, not only the resolver.
    from jcodemunch_mcp.tools.find_importers import find_importers
    from jcodemunch_mcp.tools.index_folder import index_folder

    root, store = tmp_path / "repo", tmp_path / "store"
    files = {
        "src/App.svelte": (
            "<script>\n"
            "  import { value } from './lib/state.svelte';\n"
            "</script>\n"
            "<p>{value}</p>\n"
        ),
        "src/lib/state.svelte.ts": "export const value = 1;\n",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    out = find_importers(r["repo"], "src/lib/state.svelte.ts", storage_path=str(store))
    importers = [row.get("file") for row in out.get("importers", [])]
    assert "src/App.svelte" in importers, out
