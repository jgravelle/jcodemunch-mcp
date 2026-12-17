"""get_impact_preview: transitive impact analysis for removal or rename of a symbol."""

import time
from collections import defaultdict, deque
from typing import Optional

from ..retrieval.verdict import symbol_not_found
from ..storage import IndexStore
from ._csharp_imports import csharp_file_without_import_graph
from ._utils import index_status_to_tool_error, resolve_repo
from .get_blast_radius import _build_reverse_adjacency, _find_symbol, with_same_package_peers
from ._call_graph import build_symbols_by_file, find_direct_callers
from .decision_context import resolve_decision_context

# Max traversal depth to bound compute on pathological graphs
_MAX_DEPTH = 5
# (L-458) C# files named in `affected_files_unresolvable`; the rest are counted.
_UNSEEN_FILES_CAP = 20


def get_impact_preview(
    repo: str,
    symbol_id: str,
    storage_path: Optional[str] = None,
    include_decisions: bool = False,
) -> dict:
    """Show what breaks if a symbol is removed or renamed.

    Walks the call graph transitively from the target symbol outward — who
    calls it, who calls those callers, and so on — returning all affected
    symbols grouped by file, with call-chain paths showing how each affected
    symbol is reached.

    Args:
        repo: Repository identifier (owner/repo or just repo name).
        symbol_id: Symbol name or full ID to analyse. Use search_symbols to find IDs.
        storage_path: Custom storage path.
        include_decisions: When True, attach a read-only ``decisions`` block —
            decision-bearing commits (revert/perf/refactor/rename/bugfix) mined
            from the git history of the focal symbol's file and the impacted
            files, plus a volatility read. Surface-only; nothing is persisted.
            Default False (it spends a few git-log calls).

    Returns:
        Dict with:
          - symbol: the target symbol
          - affected_files: count of distinct files containing affected symbols
          - affected_symbols: flat list of {id, name, kind, file, line, call_chain}
          - affected_by_file: affected symbols grouped by file path
          - call_chains: list of {symbol_id, chain} where chain is
            [target_id, ..., caller_id] showing the path
          - affected_files_unresolvable: present when the walk reached a C#
            file, whose callers in other C# files the index cannot see
            (reason, lower_bound, files capped at _UNSEEN_FILES_CAP, files_total,
            files_truncated); the counts above are then a lower bound
          - _meta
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
                "to enable impact preview analysis."
            )
        }

    matches = _find_symbol(index, symbol_id)
    if not matches:
        return symbol_not_found(symbol_id, index.symbols)
    if len(matches) > 1:
        ambiguous = [{"name": s["name"], "file": s["file"], "id": s["id"]} for s in matches]
        return {
            "error": (
                f"Ambiguous symbol '{symbol_id}': found {len(matches)} definitions. "
                "Use the symbol 'id' field to disambiguate."
            ),
            "candidates": ambiguous,
        }

    sym = matches[0]
    sym_id = sym.get("id", "")

    symbols_by_file = build_symbols_by_file(index)
    reverse_adj = _build_reverse_adjacency(
        index.imports,
        frozenset(index.source_files),
        getattr(index, "alias_map", None),
        getattr(index, "psr4_map", None),
    )
    # A Go file's package siblings call it with no import (L-262).
    reverse_adj = with_same_package_peers(
        reverse_adj, getattr(index, "file_languages", None)
    )
    symbol_index: dict[str, dict] = getattr(index, "_symbol_index", {})

    # Breadth-first walk collecting call chains (L-428).
    # visited maps symbol_id → the chain that reached it. A queue taken from
    # the front reaches every symbol by a shortest path first, so a symbol is
    # never marked visited at a depth that stops its own callers from being
    # looked up while a shorter path to it exists. Depth first did exactly
    # that, and which callers went missing depended on the process.
    # chain = [sym_id (target), ..., caller_id]
    visited: dict[str, list[str]] = {sym_id: [sym_id]}
    affected_symbols: list[dict] = []

    # Queue entries: (sym_dict, chain_up_to_this_sym)
    queue: deque[tuple[dict, list[str]]] = deque([(sym, [sym_id])])

    # (L-458) C# files whose callers the walk looked for: the index has no C#
    # import edges, so a caller in another C# file is invisible to it.
    csharp_unseen: set[str] = set()

    while queue:
        curr_sym, curr_chain = queue.popleft()

        if len(curr_chain) > _MAX_DEPTH:
            continue
        if csharp_file_without_import_graph(curr_sym.get("file", "")):
            csharp_unseen.add(curr_sym.get("file", ""))

        callers = find_direct_callers(
            index, store, owner, name, curr_sym, reverse_adj, symbols_by_file
        )
        # A fixed order, so the reply and any cut of it (L-412) are the same
        # in every process.
        callers = sorted(
            callers, key=lambda c: (c.get("file") or "", c.get("line") or 0, c["id"])
        )

        for caller in callers:
            cid = caller["id"]
            if cid in visited:
                continue
            new_chain = curr_chain + [cid]
            visited[cid] = new_chain

            affected_symbols.append({
                "id": cid,
                "name": caller["name"],
                "kind": caller["kind"],
                "file": caller["file"],
                "line": caller["line"],
                "call_chain": new_chain,
            })

            caller_full = symbol_index.get(cid)
            if caller_full:
                queue.append((caller_full, new_chain))

    # Group by file
    by_file: dict[str, list[dict]] = defaultdict(list)
    for entry in affected_symbols:
        by_file[entry["file"]].append(entry)

    elapsed = (time.perf_counter() - start) * 1000

    # Determine methodology based on available data
    get_callers = getattr(index, "get_callers_by_name", None)
    callers_by_name = get_callers() if get_callers else None
    has_call_data = bool(callers_by_name)
    if has_call_data:
        methodology = "ast_call_references"
        confidence = "medium"
        source = "ast_call_references"
        tip = (
            "AST-based: shows every symbol that transitively calls this one via stored "
            "call references. More precise than text heuristic. "
            "call_chain = [target_id, intermediate..., caller_id]. "
            "Use get_call_hierarchy for a structured caller/callee tree."
        )
    else:
        methodology = "text_heuristic"
        confidence = "low"
        source = "text_heuristic"
        tip = (
            "Text-heuristic: shows every symbol that transitively calls this one "
            "via word-token matching. May have false positives for common names. "
            "call_chain = [target_id, intermediate..., caller_id]. "
            "Use get_call_hierarchy for a structured caller/callee tree."
        )

    result = {
        "repo": f"{owner}/{name}",
        "symbol": {
            "id": sym.get("id", ""),
            "name": sym.get("name", ""),
            "kind": sym.get("kind", ""),
            "file": sym.get("file", ""),
            "line": sym.get("line", 0),
        },
        "affected_files": len(by_file),
        "affected_symbol_count": len(affected_symbols),
        "affected_symbols": affected_symbols,
        "affected_by_file": {
            f: [
                {"id": s["id"], "name": s["name"], "kind": s["kind"], "line": s["line"]}
                for s in syms
            ]
            for f, syms in sorted(by_file.items())
        },
        "call_chains": [
            {"symbol_id": s["id"], "chain": s["call_chain"]}
            for s in affected_symbols
        ],
        "_meta": {
            "timing_ms": round(elapsed, 1),
            "methodology": methodology,
            "confidence_level": confidence,
            "source": source,
            "tip": tip,
        },
    }

    if csharp_unseen:
        files = sorted(csharp_unseen)
        result["affected_files_unresolvable"] = {
            "reason": "csharp_namespace_imports",
            "lower_bound": True,
            "files": files[:_UNSEEN_FILES_CAP],
            "files_total": len(files),
            "files_truncated": len(files) > _UNSEEN_FILES_CAP,
            "note": (
                f"{len(files)} C# file(s) in this walk, e.g. {files[0]}: a C# `using` "
                "names a namespace, not a file, so the index has no C# import edges "
                "and callers in other C# files may be missing. The counts here are "
                "a lower bound; search for the type and member names instead."
            ),
        }

    # Surface decision context (read-only git archaeology) only on request — the
    # focal symbol's file first, then the impacted files. Additive: absent the
    # flag the response is byte-identical to prior behavior.
    if include_decisions:
        decision_files = [sym.get("file", "")] + sorted(by_file.keys())
        result["decisions"] = resolve_decision_context(
            getattr(index, "source_root", None), decision_files,
        )

    return result


def _keep_first(result: dict, n: int) -> dict:
    """``result`` with its affected-symbol lists cut to the walk's first ``n`` rows.

    The walk appends a caller only after the symbol it calls, so the first
    ``n`` rows are closed under ``call_chain``: every id a kept chain names is
    kept too. ``affected_symbol_count`` and ``affected_files`` keep describing
    the whole walk; ``affected_symbols_total`` / ``affected_symbols_truncated``
    say the lists are a prefix of it.
    """
    full = result["affected_symbols"]
    kept = full[:n]
    kept_ids = {s["id"] for s in kept}
    out: dict = {}
    for key, value in result.items():
        if key == "affected_symbols":
            value = kept
        elif key == "affected_by_file":
            value = {
                f: [s for s in rows if s["id"] in kept_ids]
                for f, rows in value.items()
            }
            value = {f: rows for f, rows in value.items() if rows}
        elif key == "call_chains":
            value = [c for c in value if c["symbol_id"] in kept_ids]
        out[key] = value
        if key == "affected_symbol_count":
            out["affected_symbols_total"] = len(full)
            out["affected_symbols_truncated"] = True
    if "affected_symbols_total" not in out:
        out["affected_symbols_total"] = len(full)
        out["affected_symbols_truncated"] = True
    return out


def fit_to_response_limit(result, render, limit: int):
    """Cut a reply that would exceed the single-response limit to what fits (L-412).

    ``render`` turns a result into the exact text the dispatcher would serve, so
    the size compared here is the size the limit would refuse. A reply that
    renders within ``limit`` is returned as the SAME object, so it is served
    byte for byte as before; the cut engages only where the whole reply used to
    be refused. ``limit <= 0`` means uncapped. When not even an empty list fits,
    the original is returned and the dispatcher's refusal stands.
    """
    if limit <= 0 or not isinstance(result, dict) or "error" in result:
        return result
    rows = result.get("affected_symbols")
    if not isinstance(rows, list) or not rows:
        return result
    size = len(render(result).encode("utf-8"))
    if size <= limit:
        return result
    n = min(len(rows) - 1, int(len(rows) * limit / size))
    while n >= 0:
        candidate = _keep_first(result, n)
        if len(render(candidate).encode("utf-8")) <= limit:
            return candidate
        n = min(n - 1, int(n * 0.9))
    return result
