"""Register file edits to invalidate caches."""

import time
import logging
from typing import Optional

from ..path_arguments import in_project
from ..storage import IndexStore
from ._utils import index_status_to_tool_error, resolve_repo

_logger = logging.getLogger(__name__)

#: Most ``reindex_failed`` entries one response carries; ``reindex_failed_total``
#: counts them all and ``reindex_failed_truncated`` says when some were left out.
REINDEX_FAILED_CAP = 20

#: Longest ``error`` text one entry carries; a longer one is cut and ends in "...".
REINDEX_ERROR_MAX_CHARS = 500


def _short(text: str) -> str:
    if len(text) <= REINDEX_ERROR_MAX_CHARS:
        return text
    return text[: REINDEX_ERROR_MAX_CHARS - 3] + "..."


def register_edit(
    repo: str,
    file_paths: list[str],
    reindex: bool = False,
    storage_path: Optional[str] = None,
    _journal=None,  # For testing - inject journal
) -> dict:
    """Register file edits to invalidate caches.

    Call this after editing files to:
    1. Record the edit in the session journal
    2. Clear BM25 cache for the repo
    3. Invalidate search result cache for the repo

    Args:
        repo: Repository identifier.
        file_paths: List of file paths that were edited.
        reindex: If True, also reindex the files (calls index_file for each).
        storage_path: Custom storage path.

    Returns:
        Dict with registered count, invalidated_symbols, bm25_cache_cleared, and _meta.
        When a reindex did not take a file: ``reindex_failed`` (each ``file``,
        its ``error``, and ``skipped`` for a file the index refuses),
        ``reindex_failed_total`` and ``reindex_failed_truncated``.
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

    # Get journal for recording
    if _journal is None:
        from .session_journal import get_journal
        journal = get_journal()
    else:
        journal = _journal

    # Record edits in journal
    for fp in file_paths:
        journal.record_edit(fp)

    # Invalidate symbol tokens for edited files
    # An editor sends full paths; the index holds each file's path in the project.
    root = getattr(index, "source_root", "") or ""
    edited_set = set(file_paths) | {in_project(fp, root) for fp in file_paths if not index.has_source_file(fp)}
    invalidated_symbols = 0
    for sym in index.symbols:
        if sym.get("file") in edited_set:
            # Clear cached tokens
            sym.pop("_tokens", None)
            sym.pop("_tf", None)
            sym.pop("_dl", None)
            invalidated_symbols += 1

    # Clear BM25 cache (under the build lock so a concurrent cold build can't
    # interleave with the clear and leave stale entries, #370)
    _lock = getattr(index, "_bm25_lock", None)
    if _lock is not None:
        with _lock:
            index._bm25_cache.clear()
    else:
        index._bm25_cache.clear()
    bm25_cleared = True

    # Clear import name index
    index._import_name_index = None

    # Invalidate search result cache for this repo
    from .search_symbols import result_cache_invalidate_repo
    result_cache_invalidate_repo(f"{owner}/{name}")

    # Optionally reindex. ⚠⚠ A failure is reported in the result (#1794): it
    # used to reach only the debug log, so a reindex that never happened --
    # a stuck index-write lock, every call for 14 minutes -- read as done.
    failed: list[dict] = []
    if reindex:
        from .index_file import index_file
        for fp in file_paths:
            try:
                outcome = index_file(path=fp, storage_path=storage_path)
            except Exception as e:
                _logger.debug("reindex of %s raised", fp, exc_info=True)
                _logger.warning("Failed to reindex %s: %s", fp, e)
                failed.append({"file": fp, "error": _short(str(e) or type(e).__name__)})
                continue
            if isinstance(outcome, dict) and outcome.get("success"):
                continue
            outcome = outcome if isinstance(outcome, dict) else {}
            entry = {"file": fp, "error": _short(str(outcome.get("error") or "index_file reported no success"))}
            if outcome.get("skipped"):
                # A file the index refuses by design (wrong type, excluded):
                # named, but not a warning on every edit of a README.
                entry["skipped"] = outcome["skipped"]
                _logger.info("Reindex skipped %s: %s", fp, entry["error"])
            else:
                _logger.warning("Failed to reindex %s: %s", fp, entry["error"])
            failed.append(entry)

    elapsed = (time.perf_counter() - start) * 1000

    result: dict = {
        "registered": len(file_paths),
        "invalidated_symbols": invalidated_symbols,
        "bm25_cache_cleared": bm25_cleared,
        "_meta": {
            "timing_ms": round(elapsed, 1),
        },
    }
    if failed:
        result["reindex_failed"] = failed[:REINDEX_FAILED_CAP]
        result["reindex_failed_total"] = len(failed)
        result["reindex_failed_truncated"] = len(failed) > REINDEX_FAILED_CAP
    return result
