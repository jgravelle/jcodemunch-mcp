"""Full-text search across indexed file contents."""

import itertools
import logging
import re
import time
from pathlib import Path
from ._enclosing import attach_enclosing_symbols
from typing import Optional

from ..redact import mask_file_text
from ..storage import IndexStore, record_savings, cost_avoided
from ..storage.read_ahead import read_ahead
from ._utils import index_status_to_tool_error, resolve_repo

logger = logging.getLogger(__name__)

# Detect nested quantifiers that cause catastrophic backtracking in Python's re engine.
# Matches patterns like (a+)+, (a*)+, (a+)*, (?:a+){2,}, etc.
_NESTED_QUANTIFIER_RE = re.compile(
    r'[+*]\s*\)'    # quantifier before closing group
    r'\s*[+*{]'     # quantifier after closing group
)

_MAX_REGEX_LEN = 200
_MAX_QUERY_LEN = 500


def validate_query_args(query, is_regex: bool) -> Optional[dict]:
    """Cheap argument validation, shared with server pre-dispatch (jcm#329).

    Returns an error dict, or None when the arguments pass. call_tool runs
    this BEFORE strict-freshness waits and auto-watch reindexing, so a call
    doomed to be rejected fails in milliseconds instead of first paying an
    unbounded pre-dispatch reindex (29s observed in the field).
    """
    if not isinstance(query, str):
        return {"error": "query must be a string"}
    if len(query) > _MAX_QUERY_LEN:
        return {"error": f"Query too long ({len(query)} chars, max {_MAX_QUERY_LEN})"}
    if is_regex:
        if len(query) > _MAX_REGEX_LEN:
            return {"error": f"Regex too long ({len(query)} chars, max {_MAX_REGEX_LEN})"}
        if _NESTED_QUANTIFIER_RE.search(query):
            return {"error": "Regex rejected: nested quantifiers can cause catastrophic backtracking"}
        try:
            re.compile(query, re.IGNORECASE)
        except re.error as e:
            return {"error": f"Invalid regex: {e}"}
    return None


# Wall-clock budget for regex evaluation across all files in a single
# search_text call. Python's `re` has no per-call timeout and the existing
# nested-quantifier guard only catches `(a+)+`-shape patterns; alternation
# overlap and look-ahead-driven blowup slip through. Cap total regex time
# so a crafted pattern can't pin a worker thread indefinitely.
_REGEX_BUDGET_SEC = 2.0

# Brace alternation in file_pattern: `a/{b,c}/**` is `a/b/**` or `a/c/**`.
# fnmatch has no braces, so an agent that wrote one got an empty scope and
# then ran one search per directory. The pattern as written is always tried
# too, so a path with literal braces (a `{{cookiecutter.name}}` template
# directory) keeps matching. Bounded: nested or unclosed braces, or more than
# MAX_BRACE_ALTERNATIVES patterns in all, are matched as written only.
MAX_BRACE_ALTERNATIVES = 32

# A page cut at max_results names the matching files it left off, with a
# count each, so the next search can go straight to them. Capped; the total
# and whether the list was cut ride beside it.
MORE_FILES_CAP = 20

# When a page's matches sit inside a few small symbols, the body carries each
# symbol's source once (`sources`), so the agent can edit from the answer
# instead of opening the file. Bounded three ways; `sources_total`,
# `sources_omitted` and `sources_omitted_reason` say what was left out.
# Seeded values, not calibrated: a short fix's code usually sits in one or two
# functions of a few dozen lines.
SOURCE_MAX_SYMBOLS = 3
SOURCE_MAX_LINES = 60
SOURCE_MAX_BYTES = 8000

# The most matching lines one `scan_limit` call collects. A ceiling on memory
# for an in-process caller, not a page size: the MCP tool keeps its 100.
SCAN_LIMIT_MAX = 5000


def _file_patterns(file_pattern: str) -> list[str]:
    """The pattern as written, then its brace expansions (bounded, no nesting)."""
    pieces: list[list[str]] = []
    literal, group, in_group = "", "", False
    for ch in file_pattern:
        if ch == "{":
            if in_group:
                return [file_pattern]
            in_group, group = True, ""
        elif ch == "}" and in_group:
            in_group = False
            if "," in group:
                pieces.append([literal])
                pieces.append(group.split(","))
                literal = ""
            else:
                literal += "{" + group + "}"
        elif in_group:
            group += ch
        else:
            literal += ch
    if in_group:
        return [file_pattern]
    pieces.append([literal])
    total = 1
    for alternatives in pieces:
        total *= len(alternatives)
    if total == 1 or total > MAX_BRACE_ALTERNATIVES:
        return [file_pattern]
    out = [file_pattern]
    for combo in itertools.product(*pieces):
        expanded = "".join(combo)
        if expanded not in out:
            out.append(expanded)
    return out


def _count_matching_lines(lines, pattern, query_lower, deadline) -> tuple[int, bool]:
    """Lines that match, the same test the page uses; (count, finished)."""
    n = 0
    for line_index, line in enumerate(lines):
        if deadline is not None and (line_index & 0xFF) == 0 and time.perf_counter() > deadline:
            return n, False
        line = line.rstrip("\n")
        if pattern.search(line) if pattern else (query_lower in line.lower()):
            n += 1
    return n, True


def _count_matches(store, content_dir, files, pattern, query_lower, deadline, text_filter=None):
    """Matching-line counts per file; (counts, complete, unreadable)."""
    counts: dict[str, int] = {}
    unreadable = 0
    # Most files in a broad scope hold no match. For an ASCII query over an
    # ASCII file, a bytes search on the lowered file rules it out without
    # decoding. A non-ASCII file always takes the full test: str.lower() maps
    # some non-ASCII letters to ASCII (U+212A KELVIN SIGN to "k", U+0130 to
    # "i" plus a dot), which bytes.lower() cannot see.
    probe = query_lower.encode("ascii") if query_lower is not None and query_lower.isascii() else None

    def entries():
        for file_path in files:
            if text_filter is not None and text_filter.rules_out(file_path)[0]:
                continue
            yield file_path, store._safe_content_path(content_dir, file_path)

    def read(entry):
        with open(entry[1], "rb") as f:
            return f.read()

    # The files are opened ahead on a few threads (first opens of fresh
    # cached copies are slow on Windows); matching stays here, in order.
    reader = read_ahead(entries(), read, skip=lambda e: not e[1])
    try:
        return _count_read(reader, counts, unreadable, probe, pattern, query_lower, deadline)
    finally:
        reader.close()


def _count_read(reader, counts, unreadable, probe, pattern, query_lower, deadline):
    for (file_path, full_path), raw, err in reader:
        if deadline is not None and time.perf_counter() > deadline:
            return counts, False, unreadable
        if not full_path or err is not None or raw is None:
            unreadable += 1
            continue
        if probe is not None and raw.isascii() and probe not in raw.lower():
            continue
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        if pattern is None and query_lower not in text.lower():
            continue
        # Split as readlines() does (text mode already turned \r\n into \n);
        # splitlines() would also break on \f, \x1c and friends and count
        # lines the page never sees.
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        n, finished = _count_matching_lines(lines, pattern, query_lower, deadline)
        if n:
            counts[file_path] = n
        if not finished:
            return counts, False, unreadable
    return counts, True, unreadable


def _read_stored_lines(store, content_dir, file_path: str) -> list[str]:
    """The index's stored copy of one file, as lines; [] if it cannot be read."""
    full_path = store._safe_content_path(content_dir, file_path)
    if not full_path:
        return []
    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            return f.readlines()
    except OSError:
        logger.debug("search_text: could not re-read %s for its source", file_path, exc_info=True)
        return []


def _symbols_of_matched_files(store, owner: str, name: str, index, results: list):
    """The symbols the enclosing-symbol step needs: those of the matched files.

    A warm cached index (or one already promoted) answers from memory. A
    selective view reads just the matched files' symbol rows in a second
    selective read, and uses them only if both reads report the same
    ``indexed_at`` and the same database mtime.

    ⚠ The ``indexed_at`` half is what catches a write between the two reads:
    ``open_selective`` samples the mtime before its transaction starts, and
    every writer that moves symbol spans (full and incremental save) re-stamps
    ``indexed_at``. The summaries writer does not, and is harmless here only
    because enclosing names read ``file``/``kind``/``line``/``end_line``/``id``
    and no summary. A new span writer must stamp ``indexed_at`` or this check
    can pass across it.

    Anything else falls back to ``index.symbols``, which loads the current
    index: the scan then ran on the first read's file list and the names come
    from the newer index. The verdict already reports the index as changed
    since load in that case.
    """
    from ..storage.selective import SelectiveIndexView

    if not isinstance(index, SelectiveIndexView) or index.promoted:
        return index.symbols
    files = list(dict.fromkeys(group["file"] for group in results))
    if not files:
        return []
    # Meta and symbol rows only: the view already holds the file list, and
    # reading the files table again decodes every file row a second time.
    narrow = store.read_file_symbols(owner, name, files)
    if (
        narrow is not None
        and index.generation is not None
        and narrow[0] == index.generation
        and narrow[1] == index._loaded_mtime_ns
    ):
        return narrow[2]
    return index.symbols


def _attach_sources(body: dict, results: list, read_lines) -> None:
    """Add the source of the symbols a page's matches sit in, when they are few and small.

    The lines are read from the index's stored copy of each file, the same text
    the spans were taken from, and only for the at most SOURCE_MAX_SYMBOLS
    symbols that qualify: the scan keeps no file's lines alive.
    """
    order: dict[str, tuple] = {}
    for group in results:
        for match in group["matches"]:
            enclosing = match.get("in")
            if enclosing and enclosing.get("id") not in order:
                order[enclosing["id"]] = (group["file"], enclosing["line"], enclosing["end_line"])
    # A page spread over many symbols is a survey, not a fix; it gets no source
    # and no keys, so the common broad search pays nothing for this.
    if not order or len(order) > SOURCE_MAX_SYMBOLS:
        return
    sources: list[dict] = []
    reasons: list[str] = []
    used = 0
    for sym_id, (file_path, start, end) in order.items():
        if end - start + 1 > SOURCE_MAX_LINES:
            reason = "too_long"
        else:
            lines = read_lines(file_path)
            if len(lines) < end:
                # The stored copy could not be read, or is shorter than the
                # span (rewritten since the scan): a partial or empty body
                # would read as the symbol's whole source, so it is left out.
                reason = "unreadable"
                if reason not in reasons:
                    reasons.append(reason)
                continue
            source = "\n".join(v.rstrip("\r\n") for v in lines[start - 1:end])
            size = len(source.encode("utf-8"))
            if used + size <= SOURCE_MAX_BYTES:
                used += size
                sources.append({"id": sym_id, "source": source})
                continue
            reason = "byte_cap"
        if reason not in reasons:
            reasons.append(reason)
    if sources:
        body["sources"] = sources
    body["sources_total"] = len(order)
    body["sources_omitted"] = len(order) - len(sources)
    if reasons:
        body["sources_omitted_reason"] = ",".join(reasons)


def search_text(
    repo: str,
    query: str,
    file_pattern: Optional[str] = None,
    max_results: int = 20,
    context_lines: int = 0,
    is_regex: bool = False,
    storage_path: Optional[str] = None,
    *,
    selective_load: bool = False,
    scan_limit: Optional[int] = None,
    _index=None,
    _read_root: Optional[str] = None,
) -> dict:
    """Search for text across all indexed files in a repository.

    ``selective_load`` is for a caller that runs once in a fresh process, such
    as the Grep redirect hook: it reads the file metadata and only the matched
    files' symbols instead of the whole index, and caches nothing. A server
    leaves it off, so its first search loads and caches the full index and the
    next ones answer from memory. Not an MCP argument.

    ``_index`` is an index or selective view the caller already opened for
    this repo, so a one-shot caller that read it for another check doesn't pay
    the same read twice. Not an MCP argument.

    ``scan_limit`` replaces ``max_results`` and its 100-line clamp, up to
    SCAN_LIMIT_MAX, for an in-process caller that needs the whole match set
    (the Grep-answer hook counts it before deciding to answer). The server
    never passes it, so the tool's page size is unchanged. Not an MCP argument.

    ``_read_root`` reads each file's text from that directory (the indexed
    source root) instead of the index's cached copy. Only for a caller that
    has just proved every file in scope unchanged since indexing, as the
    Grep-answer hook does by comparing each file's mtime with its indexed one:
    the cached copy is the source as read at index time, decoded the same way,
    so the text is the same. On a just-indexed workspace the source is a file
    the indexer already opened, while the cached copy was just written, and on
    Windows that first open is slow (15.2 ms against 0.08 ms per file measured
    on a fresh Home Assistant index). A path that leaves the root is not read.
    Not an MCP argument.

    Useful when symbol search misses — e.g., searching for string literals,
    comments, configuration values, or patterns not captured as symbols.

    Args:
        repo: Repository identifier (owner/repo or just repo name).
        query: Text to search for. Case-insensitive substring by default;
               set is_regex=True for full regex (e.g. 'estimateToken|tokenEstimat').
               Limits: 500 chars plain, 200 chars regex; nested quantifiers
               (e.g. '(a+)+') are rejected to prevent catastrophic backtracking.
        file_pattern: Optional glob pattern to filter files.
        max_results: Maximum number of matching lines to return.
        context_lines: Lines of context before/after each match (like grep -C).
        is_regex: When True, treat query as a Python regex (re.search, IGNORECASE).
        storage_path: Custom storage path.

    Returns:
        Dict with matching lines grouped by file, plus _meta envelope.
    """
    arg_err = validate_query_args(query, is_regex)
    if arg_err is not None:
        return arg_err

    start = time.perf_counter()
    if scan_limit is not None:
        max_results = max(1, min(int(scan_limit), SCAN_LIMIT_MAX))
    else:
        max_results = max(1, min(max_results, 100))
    context_lines = max(0, min(context_lines, 10))

    # For regex mode, compile the user pattern. For substring mode, use
    # Python's optimized `in` operator (faster than re.search per line).
    # Compile can't fail here — validate_query_args already vetted it
    # (re's internal cache makes the second compile free).
    pattern = re.compile(query, re.IGNORECASE) if is_regex else None
    query_lower = None if is_regex else query.lower()

    try:
        owner, name = resolve_repo(repo, storage_path)
    except ValueError as e:
        return {"error": str(e)}

    store = IndexStore(base_path=storage_path)
    # The scan needs the file list and metadata; only the enclosing-symbol
    # step needs symbols, and only those of the matched files. A one-shot
    # caller opens the selective view (files table, no symbol rows; a warm
    # cached index comes back as is). A server loads and caches the full
    # index, so later calls are memory reads. None from open_selective means
    # "take the ordinary path", never an absence.
    index = _index or (
        store.open_selective(owner, name) if selective_load else None
    ) or store.load_index(owner, name)

    if not index:
        return index_status_to_tool_error(store.inspect_index(owner, name))

    # Pre-compile file pattern into a single regex (avoids double fnmatch per file)
    files = index.source_files
    scope_patterns = _file_patterns(file_pattern) if file_pattern else []
    if file_pattern:
        from .. import path_glob
        pat_re = path_glob.compile_patterns(scope_patterns)
        files = [f for f in files if pat_re.match(f)]

    # #377 item 6: identity before the scan, compared after it. search_text
    # walks files one by one, so it is the tool most likely to still be reading
    # when a watcher reindex or a checkout lands underneath it.
    from ..retrieval import subject_state as _subject
    _state_before = _subject.capture(index)

    content_dir = store._content_dir(owner, name)
    # Where file text is read from: the cached copies, or the source root a
    # caller proved unchanged. The trigram filter always reads the content dir.
    read_base = Path(_read_root) if _read_root else content_dir
    from ..storage.text_filter import Filter as _TextFilter

    text_filter = _TextFilter(content_dir, query_lower)
    results = []
    result_count = 0
    files_searched = 0
    files_eligible = len(files)
    files_unreadable = 0
    truncated = False
    timed_out = False

    # Only enforce the wall-clock budget for regex mode — substring (`in`)
    # is linear and not a ReDoS vector.
    _budget_deadline = (start + _REGEX_BUDGET_SEC) if pattern is not None else None

    cut_index = -1
    cut_rest: list[str] = []

    # The trigram test runs here, in order, a little ahead of the scan; only
    # the opening and reading of a candidate goes to the read-ahead threads.
    # A ruled-out file is still yielded (and not opened), so the counts below
    # never include a file the scan didn't reach.
    def scan_entries():
        for file_index, file_path in enumerate(files):
            ruled_out, stamp = text_filter.rules_out(file_path)
            full_path = None if ruled_out else store._safe_content_path(read_base, file_path)
            yield file_index, file_path, ruled_out, stamp, full_path

    def read_lines(entry):
        with open(entry[4], "r", encoding="utf-8", errors="replace") as f:
            return f.readlines()

    reader = read_ahead(scan_entries(), read_lines, skip=lambda e: e[2] or not e[4])
    try:
        for (file_index, file_path, ruled_out, stamp, full_path), lines, read_error in reader:
            if _budget_deadline is not None and time.perf_counter() > _budget_deadline:
                timed_out = True
                break
            # #377 hardening item 7: an eligible file the scan could not read is a
            # gap in the scan, not a file that contained no match. Counted so a
            # zero-result response cannot present a partial sweep as exhaustive.
            # A file whose current trigram bitmap rules the query out holds no
            # match, so it counts as searched without being opened.
            if ruled_out:
                files_searched += 1
                continue
            if not full_path or read_error is not None or lines is None:
                files_unreadable += 1
                continue
            # The trigram row is keyed by the cached copy's stamp, so only the
            # cached copy's text may write it. A source read would record the
            # source under that stamp, and a later search for text only the
            # cached copy holds would be ruled out and come back empty.
            if not _read_root:
                text_filter.note_read(file_path, stamp, "".join(lines))

            files_searched += 1
            file_matches = []
            shown = None
            for line_index, line in enumerate(lines):
                # Check the budget every 256 lines — cheap, and bounds worst-case
                # blowup on any single regex/line pair.
                if (
                    _budget_deadline is not None
                    and (line_index & 0xFF) == 0
                    and time.perf_counter() > _budget_deadline
                ):
                    timed_out = True
                    break
                line = line.rstrip("\n")
                hit = pattern.search(line) if pattern else (query_lower in line.lower())
                if not hit:
                    continue
                if shown is None:
                    # Found in the file's own text, shown from the masked one:
                    # a matching line can be the middle of a private key.
                    shown = mask_file_text("".join(lines)).split("\n")
                text = shown[line_index].rstrip()[:200]
                match = {
                    "line": line_index + 1,
                    "text": text,
                }
                if context_lines > 0:
                    before_start = max(0, line_index - context_lines)
                    after_end = min(len(lines), line_index + context_lines + 1)
                    before = [v.rstrip()[:200] for v in shown[before_start:line_index]]
                    after = [v.rstrip()[:200] for v in shown[line_index + 1:after_end]]
                    match["before"] = before
                    match["after"] = after
                file_matches.append(match)
                result_count += 1
                if result_count >= max_results:
                    truncated = True
                    cut_index, cut_rest = file_index, lines[line_index + 1:]
                    break

            if file_matches:
                results.append({"file": file_path, "matches": file_matches})

            if truncated or timed_out:
                break
    finally:
        reader.close()

    # A cut page names the files it left off. The rest of the scope is
    # counted with the page's own line test and inside its time budget.
    more_files = None
    if truncated and not timed_out:
        rest_in_cut, finished = _count_matching_lines(cut_rest, pattern, query_lower, _budget_deadline)
        counts: dict[str, int] = {}
        if rest_in_cut:
            counts[files[cut_index]] = rest_in_cut
        complete = finished
        if finished:
            later, complete, unreadable = _count_matches(
                store, read_base, files[cut_index + 1:], pattern, query_lower, _budget_deadline,
                # Only a substring query has trigrams to test.
                **({"text_filter": text_filter} if text_filter.grams else {}),
            )
            counts.update(later)
            complete = complete and unreadable == 0
        ranked = sorted(counts.items(), key=lambda kv: -kv[1])  # stable: index order on ties
        more_files = {
            "more_files": [{"file": f, "matches": n} for f, n in ranked[:MORE_FILES_CAP]],
            "more_files_total": len(ranked),
            "more_files_truncated": len(ranked) > MORE_FILES_CAP,
            "more_files_complete": complete,
        }

    text_filter.flush()
    attach_enclosing_symbols(results, _symbols_of_matched_files(store, owner, name, index, results))

    elapsed = (time.perf_counter() - start) * 1000

    # L-180: no credit. The answer is the matching lines, which Grep returns
    # as well; the old figure credited every matching file's whole size.
    # Zero until a measurement supports a number (savings_credit.py).
    tokens_saved = 0
    total_saved = record_savings(tokens_saved, tool_name="search_text")

    from ..retrieval.verdict import build_verdict as _build_verdict
    from ..retrieval.verdict import index_changed_since_load as _index_changed_since_load
    from ..retrieval.verdict import index_coverage_meta as _index_coverage_meta
    from ..retrieval.verdict import index_truncation_meta as _index_truncation_meta
    # #377 hardening items 7 and 9: nothing here may present a scan that never
    # ran, or ran over part of its inputs, as proof of absence.
    _incomplete = None
    if files_eligible == 0:
        _incomplete = {
            "reason": "empty_scope",
            "files_eligible": 0,
            "note": (
                "No indexed file matched this scope, so nothing was searched. "
                "An empty eligible set proves nothing about the corpus."
            ),
        }
    elif files_unreadable:
        _incomplete = {
            "reason": "unreadable_inputs",
            "files_eligible": files_eligible,
            "files_searched": files_searched,
            "files_unreadable": files_unreadable,
            "note": (
                f"{files_unreadable} of {files_eligible} eligible file(s) could not "
                "be read, so this scan was partial and absence is NOT proven."
            ),
        }
    # #377 hardening: search_text never passed freshness into the verdict, so a
    # stale-index scan could reach `absent` and mint a citable ref without the
    # stale gate its sibling tools enforce.
    from ..retrieval.freshness import FreshnessProbe as _FreshnessProbe
    _probe = _FreshnessProbe(
        source_root=getattr(index, "source_root", "") or None,
        indexed_at=getattr(index, "indexed_at", ""),
        index_sha=getattr(index, "git_head", None),
        file_mtimes=getattr(index, "file_mtimes", None),
    )
    _vres = _build_verdict(
        result_count=result_count,
        scanned_files=files_searched,
        query_terms=(query.lower().split() if not is_regex else None),
        source_files=index.source_files,
        timed_out=timed_out,
        coverage=_index_coverage_meta(index),
        index_changed=_index_changed_since_load(index),
        index_stale=_probe.repo_is_stale,
        freshness=_probe.repo_freshness,
        incomplete=_incomplete,
        moved_during_scan=_subject.moved_during_scan(
            _state_before, index, result_count=result_count
        ),
        working_tree=(
            _subject.working_tree_state(
                index, scope=file_pattern, freshness=_probe.repo_freshness
            )
            if result_count == 0 else None
        ),
    )
    _meta = {
        "timing_ms": round(elapsed, 1),
        "files_searched": files_searched,
        "truncated": truncated,
        "timed_out": timed_out,
        "tokens_saved": tokens_saved,
        "total_tokens_saved": total_saved,
        "verdict": _vres["verdict"],
        **cost_avoided(tokens_saved, total_saved),
    }
    _cap = getattr(index, "file_cap_status", None)
    if _cap and _cap.get("truncated"):
        _meta["index_truncated"] = _index_truncation_meta(_cap)
    from ..retrieval.verdict import index_withheld_meta as _index_withheld_meta

    _withheld = _index_withheld_meta(index)
    if _withheld:
        # L-309 review: the count is repo-wide, so a scoped search reads it
        # as "a file this search could have matched is missing" only if one
        # is. Tri-state: None when the stored names are cut or absent.
        _cov = getattr(index, "coverage", None) or {}
        _names = list((_cov.get("withheld_files") or {}).keys())
        if not file_pattern:
            _withheld["in_scope"] = True
        elif not _names or _cov.get("withheld_files_truncated"):
            _withheld["in_scope"] = None
        else:
            _withheld["in_scope"] = any(pat_re.match(n) for n in _names)
        _meta["index_withheld"] = _withheld
    # In the body, not only _meta: _meta is stripped on a default install,
    # and a list cut short read as complete sends the agent searching again.
    # `truncated` is the max_results cut; `timed_out` is the regex time budget.
    body = {
        "result_count": result_count,
        "truncated": truncated,
        "timed_out": timed_out,
        "results": results,
    }
    if more_files is not None:
        body.update(more_files)
    _attach_sources(body, results, lambda f: _read_stored_lines(store, read_base, f))
    if files_eligible == 0 and file_pattern:
        # An empty result over a scope that matched no file is not an absence.
        note = f"file_pattern {file_pattern!r} matched no indexed file, so nothing was searched."
        if len(scope_patterns) == 1 and "{" in file_pattern and "," in file_pattern:
            note += (
                f" Brace alternation ({{a,b}}) is expanded only without nesting and up to "
                f"{MAX_BRACE_ALTERNATIVES} patterns, so this one was matched as written."
            )
        body["note"] = note
    body["_meta"] = _meta
    return body
