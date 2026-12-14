"""Untested symbol detection — find symbols with no evidence of test-file reachability."""

from __future__ import annotations

import io
import logging
import re
import time
import tokenize
from typing import Optional

from .. import path_glob
from ..parser import get_language_for_path
from ..storage import IndexStore
from ..parser.imports import resolve_specifier
from ._utils import index_status_to_tool_error, resolve_repo
from ._call_graph import _word_match
from .find_dead_code import _is_test_file

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _build_reverse_adjacency(
    imports: dict, source_files: frozenset, alias_map: Optional[dict] = None,
    psr4_map: Optional[dict] = None,
) -> dict[str, list[str]]:
    """Return {file: [files_that_import_it]} from raw import data."""
    rev: dict[str, list[str]] = {}
    for src_file, file_imports in imports.items():
        for imp in file_imports:
            target = resolve_specifier(imp["specifier"], src_file, source_files, alias_map, psr4_map)
            if target and target != src_file:
                rev.setdefault(target, []).append(src_file)
    return {k: list(dict.fromkeys(v)) for k, v in rev.items()}


def _test_files_that_import(file_path: str, rev: dict[str, list[str]]) -> list[str]:
    """Return test files that directly import *file_path*."""
    return [f for f in rev.get(file_path, []) if _is_test_file(f)]


# A line that only brings a name into scope. Naming a function there is not
# using it (L-397), whatever the language.
_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:import\b|from\s+\S+\s+import\b|use\b|using\b|#\s*include\b|require\b|"
    r"(?:const|let|var)\s+.*=\s*require\s*\(|export\s+(?:\*|\{)[^;]*\bfrom\b)"
)

# Languages read by their own tokenizer: a name counts only as a code token
# outside an import statement, so a comment, a string or a docstring that
# names a function is not a reference to it. A property read, a function put
# in a list or saved for later is still a reference, which a call-only reading
# would miss.
_TOKEN_READ_LANGUAGES = frozenset({"python"})


def _python_code_names(content: str) -> Optional[set[str]]:
    """Every NAME token outside an import statement, or None if it cannot be tokenized."""
    names: set[str] = set()
    in_import = False
    at_line_start = True
    try:
        for tok in tokenize.generate_tokens(io.StringIO(content).readline):
            if tok.type in (tokenize.NEWLINE, tokenize.ENDMARKER) or (
                tok.type == tokenize.OP and tok.string == ";"
            ):
                # A statement ends at a newline or at `;`, so `import a; a()` uses `a`.
                in_import, at_line_start = False, True
                continue
            if tok.type in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT):
                continue
            if at_line_start:
                at_line_start = False
                in_import = tok.type == tokenize.NAME and tok.string in ("import", "from")
            if tok.type == tokenize.NAME and not in_import:
                names.add(tok.string)
    except (tokenize.TokenError, SyntaxError):
        return None
    return names


_OPENERS = "{(["
_CLOSERS = "})]"


def _bracket_balance(line: str) -> int:
    return sum(line.count(c) for c in _OPENERS) - sum(line.count(c) for c in _CLOSERS)


def _lines_outside_imports(content: str):
    """Every line that is not part of an import statement.

    An import can span lines (`import {\n  a,\n  b,\n} from './m'`, a Rust
    `use a::{...}`, a Go `import (...)`): a line that opens an import with an
    unclosed bracket carries the import on to the line that closes it, so the
    names listed on the lines between are not read as uses.
    """
    depth = 0
    for line in content.splitlines():
        if depth > 0:
            depth = max(depth + _bracket_balance(line), 0)
            continue
        if _IMPORT_LINE_RE.match(line):
            depth = max(_bracket_balance(line), 0)
            continue
        yield line


def _named_outside_imports(content: str, names: set[str]) -> bool:
    """Whether any of *names* appears as a word outside an import statement."""
    return any(
        _word_match(line, name)
        for line in _lines_outside_imports(content)
        for name in names
    )


def _test_file_uses(
    tf: str, names: set[str], index, store: IndexStore, owner: str, repo_name: str,
    calls_cache: dict,
) -> bool:
    """Whether test file *tf* refers to any of *names* (the symbol and its import aliases).

    A Python test file is tokenized: a name counts only as a code token
    outside an import statement. Any other file, or one that cannot be
    tokenized, is matched as text on every line except its imports. Each file
    is read once per call; ``calls_cache`` records which route answered it,
    for ``reached_basis``.
    """
    if tf not in calls_cache:
        content = store.get_file_content(owner, repo_name, tf)
        language = (getattr(index, "file_languages", {}) or {}).get(tf) or get_language_for_path(tf) or ""
        code_names: Optional[set[str]] = None
        if content is not None and language in _TOKEN_READ_LANGUAGES:
            code_names = _python_code_names(content)
            if code_names is None:
                logger.debug("could not tokenize %s; reading it as text", tf)
        calls_cache[tf] = (code_names, content)
    code_names, content = calls_cache[tf]
    if code_names is not None:
        return bool(code_names & names)
    return bool(content) and _named_outside_imports(content, names)


def _symbol_reached_by_tests(
    sym: dict,
    test_importers: list[str],
    index,
    store: IndexStore,
    owner: str,
    repo_name: str,
    calls_cache: Optional[dict] = None,
    aliases: Optional[dict] = None,
) -> tuple[bool, float, str]:
    """Check whether any test file that imports *sym*'s file uses it.

    *aliases* maps a test file to ``{local_name: imported_name}`` for its
    imports of *sym*'s file, so ``from m import helper as h`` then ``h()``
    reaches ``helper``.

    Returns (reached: bool, confidence: float, reason: str).
    """
    sym_name: str = sym.get("name", "")
    sym_file: str = sym.get("file", "")
    if not sym_name or not sym_file:
        return False, 1.0, "unreached"

    if not test_importers:
        return False, 1.0, "unreached"

    def _names_in(tf: str) -> set[str]:
        bound = (aliases or {}).get(tf) or {}
        return {sym_name} | {local for local, imported in bound.items() if imported == sym_name}

    # --- AST path: check call_references on test symbols ---
    get_callers = getattr(index, "get_callers_by_name", None)
    callers_by_name = get_callers() if get_callers else None

    if callers_by_name:
        for tf in dict.fromkeys(test_importers):
            if any(callers_by_name.get((tf, n)) for n in _names_in(tf)):
                return True, 0.0, "reached"

    # --- Fallback: a reference outside any stored call (module level, a
    # callable passed along, a property read, a rendered component). A name on
    # an import line, in a comment or in a string is not one (L-397).
    if calls_cache is None:
        calls_cache = {}
    for tf in test_importers:
        if _test_file_uses(tf, _names_in(tf), index, store, owner, repo_name, calls_cache):
            return True, 0.0, "reached"

    # Test file imports the module but no test references this specific symbol
    return False, 0.7, "imported_not_called"


# ---------------------------------------------------------------------------
# Public tool function
# ---------------------------------------------------------------------------

def get_untested_symbols(
    repo: str,
    file_pattern: Optional[str] = None,
    min_confidence: float = 0.5,
    max_results: int = 100,
    storage_path: Optional[str] = None,
) -> dict:
    """Find symbols with no evidence of being exercised by any test file.

    Uses import-graph reachability + name matching (AST call_references when
    available; then code tokens outside imports for a Python test file, or a
    word match outside import lines for any other; `reached_basis` counts each
    route, L-397).  This is heuristic
    reachability, NOT runtime coverage — it answers "does any test reference
    this symbol?" rather than "what % of lines are covered."

    Args:
        repo: Repository identifier (owner/repo or just repo name).
        file_pattern: Optional glob to narrow which source files are analysed.
        min_confidence: Minimum confidence to include (0.0–1.0, default 0.5).
        max_results: Cap on returned symbols (default 100). Bounds the
            `symbols` page only -- `untested_count` and `reached_pct` are
            measured over the whole repository regardless (#559).
        storage_path: Custom storage path.

    Returns:
        Dict with untested_count (repo-wide, NOT capped by max_results),
        returned_count (the length of the returned page), total_non_test_symbols,
        reached_pct, and a symbols list sorted by file.
    """
    start = time.perf_counter()

    try:
        owner, name = resolve_repo(repo, storage_path)
    except ValueError as e:
        return {"error": str(e)}

    store = IndexStore(base_path=storage_path)
    index = store.load_index(owner, name)
    if not index:
        return index_status_to_tool_error(store.inspect_index(owner, name))

    if index.imports is None:
        return {
            "error": (
                "No import data available. Re-index with jcodemunch-mcp >= 1.3.0 "
                "to enable untested symbol detection."
            )
        }

    source_files = frozenset(index.source_files)
    rev = _build_reverse_adjacency(
        index.imports, source_files, index.alias_map,
        getattr(index, "psr4_map", None),
    )
    # (L-397) {target file: {test file: {local name: imported name}}}, the
    # import aliases a test binds, as get_extraction_candidates reads them.
    aliases_by_target: dict[str, dict[str, dict[str, str]]] = {}
    for src_file, file_imports in index.imports.items():
        if not _is_test_file(src_file):
            continue
        for imp in file_imports:
            bound = imp.get("aliases") or {}
            if not bound:
                continue
            target = resolve_specifier(
                imp["specifier"], src_file, source_files, index.alias_map, getattr(index, "psr4_map", None),
            )
            if target and target != src_file:
                aliases_by_target.setdefault(target, {}).setdefault(src_file, {}).update(bound)

    # Partition: which files are tests?
    test_file_set = frozenset(f for f in index.source_files if _is_test_file(f))

    # Pre-compute: for each non-test file, which test files import it?
    test_importers_cache: dict[str, list[str]] = {}
    calls_cache: dict = {}  # test file -> (call names or None, content)

    symbols: list[dict] = []
    total_non_test = 0

    for sym in index.symbols:
        kind = sym.get("kind", "")
        if kind not in ("function", "method"):
            continue

        sym_file = sym.get("file", "")
        if not sym_file or sym_file in test_file_set:
            continue

        # Apply optional file_pattern filter
        if file_pattern:
            if not path_glob.matches(sym_file, file_pattern):
                continue

        total_non_test += 1

        # Get cached test importers for this file
        if sym_file not in test_importers_cache:
            test_importers_cache[sym_file] = _test_files_that_import(sym_file, rev)
        test_importers = test_importers_cache[sym_file]

        reached, confidence, reason = _symbol_reached_by_tests(
            sym, test_importers, index, store, owner, name, calls_cache,
            aliases_by_target.get(sym_file),
        )

        if reached:
            continue

        if confidence < min_confidence:
            continue

        symbols.append({
            "symbol_id": sym.get("id", ""),
            "name": sym.get("name", ""),
            "kind": kind,
            "file": sym_file,
            "line": sym.get("line", 0),
            "confidence": confidence,
            "reason": reason,
        })

    # Sort by file, then line
    symbols.sort(key=lambda s: (s["file"], s["line"]))

    # ⚠⚠ The count is taken BEFORE the page is cut (#559, @lilubot).
    # `untested_count` used to be `len(symbols)` computed after the slice, so
    # it described the PAGE and not the repository -- and `reached_pct`
    # divided by it. `get_repo_health` asks for `max_results=1` because it
    # "only needs the count", which made every repo with untested code score a
    # perfect test axis: measured 4,893 untested of 6,352 (23.0% reached)
    # published as 100.
    #
    # ⚠ The page size is still reported, under `returned_count`, which is the
    # name that says what it is. A caller wanting the page length has it; a
    # caller wanting the repository's number can no longer get the page's by
    # accident.
    untested_count = len(symbols)
    reached_pct = round(
        ((total_non_test - untested_count) / total_non_test * 100)
        if total_non_test > 0 else 100.0,
        1,
    )

    # Apply max_results cap
    truncated = untested_count > max_results
    symbols = symbols[:max_results]

    elapsed = (time.perf_counter() - start) * 1000
    result: dict = {
        "repo": f"{owner}/{name}",
        "untested_count": untested_count,
        "returned_count": len(symbols),
        "total_non_test_symbols": total_non_test,
        "reached_pct": reached_pct,
        # (L-397) How the test files consulted after the call graph were read:
        # as code tokens outside imports (a comment or a string is not a
        # reference) or as text outside import lines, where one still is.
        "reached_basis": {
            "code_token_files": sum(1 for called, _ in calls_cache.values() if called is not None),
            "text_files": sum(1 for called, content in calls_cache.values() if called is None and content),
            "unreadable_files": sum(1 for _, content in calls_cache.values() if content is None),
        },
        "symbols": symbols,
        "_meta": {"timing_ms": round(elapsed, 1)},
    }
    if truncated:
        result["_meta"]["truncated"] = True
        result["_meta"]["note"] = f"Results capped at max_results={max_results}"
    return result
