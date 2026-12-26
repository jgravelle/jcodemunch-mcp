"""Git diff → affected symbols: identify which symbols changed between two commits."""

from __future__ import annotations

import logging
import re
import subprocess
import time
import warnings
from pathlib import Path
from typing import Optional

from ._csharp_imports import csharp_file_without_import_graph
from ..storage import IndexStore
from ..parser import parse_file, get_language_for_path
from ..parser.symbols import compute_content_hash
from ..word_rule import word_pattern
from ._utils import index_status_to_tool_error, resolve_repo
from .get_blast_radius import _build_reverse_adjacency, _bfs_importers, blast_verdict
from ..git_read import git_env, git_read, renames_note, why_not_read

logger = logging.getLogger(__name__)


def _run_git(args: list[str], cwd: str, timeout: int = 10) -> tuple[int, str, str]:
    """Run a git command; return (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(
            git_read(cwd, *args), env=git_env(),
            cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return -1, "", "git not found on PATH"
    except subprocess.TimeoutExpired:
        return -2, "", "git command timed out"
    except Exception as exc:  # pragma: no cover
        logger.debug("git subprocess error: %s", exc, exc_info=True)
        return -3, "", str(exc)


def _resolve_sha(sha: str, cwd: str) -> Optional[str]:
    """Expand a SHA/ref to full 40-char hex. Returns None on failure."""
    rc, out, _ = _run_git(["rev-parse", "--verify", sha], cwd=cwd)
    return out if rc == 0 and len(out) >= 7 else None


def _get_file_content_at(sha: str, file_path: str, cwd: str) -> Optional[str]:
    """Return file content at a given git SHA, or None (binary / not present)."""
    # `<sha>:<path>` is relative to the git TOP LEVEL; `<sha>:./<path>` is
    # relative to cwd, which is the index root the path came from (#685).
    rc, out, _ = _run_git(["show", f"{sha}:./{file_path}"], cwd=cwd, timeout=15)
    if rc != 0:
        return None
    return out


def _parse_symbols_from_content(content: str, rel_path: str, repo: str | None = None) -> Optional[dict[str, dict]]:
    """Parse content → dict keyed by symbol qualified_name#kind → symbol dict.

    ``None`` when the parser raised (#874): ``{}`` is a file with no symbols,
    and the two used to be the same answer.
    """
    language = get_language_for_path(rel_path)
    if not language:
        return {}
    try:
        symbols = parse_file(content, rel_path, language, repo=repo)
    except Exception:
        logger.debug("parse_file failed for %s", rel_path, exc_info=True)
        return None
    # Build a lines array for extracting symbol bodies when byte offsets are absent
    lines = content.splitlines(keepends=True)
    result: dict[str, dict] = {}
    for sym in symbols:
        key = f"{sym.qualified_name}#{sym.kind}"
        # Prefer the content_hash set by parse_file (computed from actual source bytes).
        # Fall back to hashing the extracted line range when content_hash is empty.
        ch = sym.content_hash
        if not ch:
            if sym.line and sym.end_line:
                body = "".join(lines[sym.line - 1:sym.end_line])
            else:
                body = sym.signature
            ch = compute_content_hash(body.encode("utf-8"))
        result[key] = {
            "symbol_id": sym.id,
            "name": sym.name,
            "qualified_name": sym.qualified_name,
            "kind": sym.kind,
            "file": rel_path,
            "line": sym.line,
            "content_hash": ch,
            _RENAME_SPAN: (sym.byte_offset, sym.byte_length, sym.line, sym.end_line),
        }
    return result


# (L-322) Where a symbol's body is: (byte_offset, byte_length, line,
# end_line). Read only for the symbols left unmatched, to pair renames.
# Internal to the diff; `_public` strips it from every published row.
_RENAME_SPAN = "_rename_span"


def _rename_shape(sym: dict, raw: bytes, lines: list[str]) -> Optional[tuple]:
    """(kind, parent, hash of the body with the symbol's own name masked).

    Two symbols with the same shape and different names are one symbol
    renamed. ``raw`` is the file encoded once; the parser's offsets are bytes.
    """
    name = sym.get("name") or ""
    qn = sym.get("qualified_name") or ""
    if not name or not qn.endswith(name):
        return None
    offset, length, line, end_line = sym[_RENAME_SPAN]
    if length:
        body = raw[offset:offset + length].decode("utf-8", errors="replace")
    elif line and end_line:
        body = "".join(lines[line - 1:end_line])
    else:
        return None
    masked = re.sub(word_pattern(name), "\x00", body)
    if masked == body:
        return None
    return (sym.get("kind"), qn[: len(qn) - len(name)], compute_content_hash(masked.encode("utf-8")))


def _public(sym: dict) -> dict:
    return {k: v for k, v in sym.items() if k != _RENAME_SPAN}


def _pair_renames(
    removed: set, added: set, before_syms: dict, after_syms: dict,
    before_content: Optional[str], after_content: Optional[str],
) -> list[tuple]:
    """(removed key, added key) pairs that are one symbol renamed.

    A shape pairs only when exactly one removed and exactly one added symbol
    carry it: two candidates with the same masked body are not a rename the
    diff can name, so both stay `added` and `removed`. Shapes are computed
    only for the unmatched keys, so a diff with no add-and-remove pays nothing.
    """
    if not removed or not added or before_content is None or after_content is None:
        return []

    def group(keys, syms, content):
        raw, lines = content.encode("utf-8"), content.splitlines(keepends=True)
        out: dict = {}
        for k in keys:
            shape = _rename_shape(syms[k], raw, lines)
            if shape is not None:
                out.setdefault(shape, []).append(k)
        return out

    gone = group(removed, before_syms, before_content)
    new = group(added, after_syms, after_content)
    return [(r[0], new[s][0]) for s, r in gone.items() if len(r) == 1 and len(new.get(s, ())) == 1]


def get_changed_symbols(
    repo: str,
    since_sha: Optional[str] = None,
    until_sha: str = "HEAD",
    include_blast_radius: bool = False,
    max_blast_depth: int = 3,
    suppress_meta: bool = False,
    storage_path: Optional[str] = None,
    cross_repo: Optional[bool] = None,
) -> dict:
    """Return symbols that changed between two git commits for a locally indexed repo.

    Uses ``git diff --name-only`` to find changed files, re-parses both versions
    of each file, and diffs the symbol sets. Optionally includes downstream blast
    radius for each changed symbol.

    Args:
        repo: Repository identifier (must be locally indexed with index_folder).
        since_sha: Compare from this SHA. Defaults to the SHA stored at index time.
        until_sha: Compare to this SHA (default "HEAD").
        include_blast_radius: Also return downstream importers for each changed symbol.
        max_blast_depth: Hop limit for blast radius traversal (capped at 5).
        suppress_meta: Strip the _meta envelope from the response.
        storage_path: Custom storage path.
        cross_repo: Deprecated and ignored (L-57); passing it warns.

    Returns:
        Dict with from_sha, to_sha, changed_files, changed_symbols, added_symbols,
        removed_symbols, and optionally blast_radius per symbol. An EMPTY
        blast_radius carries `blast_verdict` (state / absence_refused / reason);
        the full verdict per file is in `blast_verdicts`, their shared coverage in
        `blast_coverage`, and `blast_radius_unavailable` says why none was
        computed (#718). When the index is not at `until_sha`, importers absent
        at `until_sha` are dropped and listed per file in
        `blast_dropped_absent_at_until`, and a non-empty blast carries
        `blast_graph_sha`, the revision its importer graph describes (#878);
        `blast_existence_unchecked` names the files whose check could not run.
        Every changed file is symbol-diffed or listed in
        `unparsed_changed_files` with its reason (`no_language`, `unreadable`,
        `parse_failed`); `symbol_diff_complete` is true only when none was
        skipped (#874). A renamed file is diffed against its old path, so a
        moved symbol with an unchanged body is no change; `renamed_files`
        lists each move as `{from, to}` (L-67).
    """
    start = time.perf_counter()
    max_blast_depth = max(1, min(max_blast_depth, 5))
    # (L-57) `cross_repo` was accepted and never read: the MCP schema never
    # offered it and the blast walk is local-only. Removing it would break a
    # direct Python caller on 1.x, so it stays and says it does nothing.
    if cross_repo is not None:
        warnings.warn(
            "get_changed_symbols: cross_repo has no effect (the blast radius is "
            "local-only) and is deprecated",
            FutureWarning,
            stacklevel=2,
        )

    try:
        owner, name = resolve_repo(repo, storage_path)
    except ValueError as e:
        return {"error": str(e)}

    store = IndexStore(base_path=storage_path)
    index = store.load_index(owner, name)
    if not index:
        return index_status_to_tool_error(store.inspect_index(owner, name))

    if not index.source_root:
        return {
            "error": "get_changed_symbols requires a locally indexed repo (index_folder). "
                     "GitHub-indexed repos (index_repo) do not have a local git working tree.",
            "is_local": False,
        }

    cwd = index.source_root

    # Verify git is available and this is a git repo
    rc, _, err = _run_git(["rev-parse", "--git-dir"], cwd=cwd)
    if rc != 0:
        if rc == -1:
            return {"error": "git not found on PATH. Install git and ensure it is in PATH."}
        return {"error": f"Not a git repository or git unavailable: {err}"}

    # Resolve since_sha — default to the SHA stored at index time
    if since_sha is None:
        if not index.git_head:
            return {
                "error": "No SHA stored at index time. Re-run index_folder, or provide since_sha explicitly.",
                "is_local": True,
                "source_root": cwd,
            }
        since_sha = index.git_head

    resolved_since = _resolve_sha(since_sha, cwd)
    if not resolved_since:
        return {"error": f"since_sha not found in git history: {since_sha!r}"}

    resolved_until = _resolve_sha(until_sha, cwd)
    if not resolved_until:
        return {"error": f"until_sha not found: {until_sha!r}"}

    # Count commits spanned
    rc2, count_out, _ = _run_git(
        ["rev-list", "--count", f"{resolved_since}..{resolved_until}"], cwd=cwd
    )
    commits_spanned = int(count_out) if rc2 == 0 and count_out.isdigit() else None

    # Get changed files (name-only diff, exclude binary files)
    rc3, diff_out, diff_err = _run_git(
        # (#685) `--relative`: index-root-relative paths, so they match the
        # index for a root below the git top level; `_get_file_content_at`
        # reads them with the `./` form for the same reason.
        # `-z` (LEDGER L-64): without it `core.quotePath` C-quotes a non-ASCII
        # path, every content read of the quoted name fails, and the file reads
        # as unchanged while `changed_files` publishes the quoted string.
        # `--name-status` (review of #874): the status says which sides of the
        # diff exist, so a side that should exist and cannot be read is
        # `unreadable`, never diffed against nothing.
        # `-M` (LEDGER L-67): rename detection is asked for, not left to the
        # repository's `diff.renames`, so a move reads the same everywhere.
        ["diff", "--relative", "--name-status", "-z", "-M", "--diff-filter=ACDMRT", resolved_since, resolved_until],
        cwd=cwd,
    )
    if rc3 != 0:
        return {"error": f"git diff failed: {diff_err} {why_not_read(cwd)}".rstrip()}

    all_diff_files: list[str] = []
    status_by_path: dict[str, str] = {}
    # (L-67) A renamed file's before side lives at its OLD path; reading it at
    # the new one found nothing and published every symbol as added.
    old_path_by_path: dict[str, str] = {}
    _fields = diff_out.split("\0") if diff_out else []
    _i = 0
    while _i < len(_fields):
        _status = _fields[_i]
        if not _status:
            _i += 1
            continue
        # A rename or copy carries two paths (old, new); every other status one.
        _span = 2 if _status[0] in "RC" else 1
        _path = _fields[_i + _span] if _i + _span < len(_fields) else ""
        _i += _span + 1
        if _path.strip():
            all_diff_files.append(_path)
            status_by_path[_path] = _status[0]
            if _status[0] == "R":
                old_path_by_path[_path] = _fields[_i - 2]

    # Exclude any files that live inside the index storage directory when it
    # happens to be under the repo root (e.g. .index/ as a test-time storage dir).
    storage_exclude_prefix: str = ""
    if storage_path:
        try:
            rel = Path(storage_path).relative_to(cwd)
            storage_exclude_prefix = rel.as_posix() + "/"
        except ValueError:
            pass  # storage_path is outside the repo — no exclusion needed

    changed_files = [
        f for f in all_diff_files
        if not (storage_exclude_prefix and f.startswith(storage_exclude_prefix))
    ]

    # For blast radius: build reverse adjacency from current index
    rev_adj = None
    source_files: frozenset = frozenset()
    if include_blast_radius and index.imports is not None:
        source_files = frozenset(index.source_files)
        rev_adj = _build_reverse_adjacency(index.imports, source_files, index.alias_map, getattr(index, "psr4_map", None))

    # (#718) The walk alone cannot tell "nothing depends on this" from "the
    # graph cannot reach this", and this path shipped a bare `[]` that read as
    # no downstream impact. `blast_verdict` is the one answer standalone
    # `get_blast_radius` already gives, asked only for an EMPTY blast, because a
    # found importer is positive evidence.
    # ⚠ The verdict describes the FILE's importer walk, so it is asked once per
    # file and published once, in `blast_verdicts`; each entry carries the three
    # keys a consumer branches on. The `coverage` block every verdict carries is
    # the same for all of them and is published once, in `blast_coverage`.
    _blast_by_file: dict[str, list[str]] = {}
    blast_verdicts: dict[str, dict] = {}
    blast_coverage: Optional[dict] = None
    index_head = index.git_head or ""

    def _graph_gap(file_path: str) -> Optional[dict]:
        """Why the index's graph cannot answer for `until_sha`, or None.

        ⚠⚠ The graph is the INDEX's, and the default `since_sha` IS the indexed
        commit, so in the tool's default mode the graph predates `until_sha`.
        An importer added in the diff is then invisible to it while this very
        response lists the file in `changed_files` (review round 1 of #718).
        The graph still answers when it IS `until_sha`'s, or when it is
        `since_sha`'s and no other file changed, since only another file can
        add an importer.
        """
        if index_head and resolved_until.startswith(index_head[:40]):
            return None
        others = [f for f in changed_files if f != file_path]
        if index_head and resolved_since.startswith(index_head[:40]) and not others:
            return None
        return {
            "reason": "graph_not_at_until_sha",
            "graph_sha": index_head[:12] or None,
            "until_sha": resolved_until[:12],
            "other_changed_files": len(others),
            "note": (
                f"The importer graph is the index's (at {index_head[:12] or 'an unknown commit'}), "
                f"not {resolved_until[:12]}'s, and {len(others)} other file(s) differ "
                "between the two, so an importer at the target commit may be one this "
                "graph never saw. An empty result here is NOT evidence that nothing "
                "depends on this; re-index at the target commit and ask again."
            ),
        }

    # (#878) A FOUND importer is positive evidence only about the graph's own
    # revision. From an index built after `until_sha` it may not exist yet, and
    # from one built before it the diff may have deleted it. Either way the
    # graph is not `until_sha`'s exactly when `_graph_gap` says so, so the walk
    # is re-run over the importers that exist at `until_sha`: one dropped takes
    # the importers reached only through it with it. An importer that exists
    # but gained its import later is invisible to an existence check, so every
    # such list names the revision it describes in `blast_graph_sha`.
    _graph_sha_by_file: dict[str, Optional[str]] = {}
    _present_at_until: list = []  # [frozenset | None], filled on first use
    _until_rev_adj: list = []
    blast_dropped: dict[str, list[str]] = {}
    blast_unchecked: list[str] = []
    graph_sha = index_head[:12] or None

    def _until_adjacency(adj: dict[str, list[str]]) -> Optional[dict]:
        if not _present_at_until:
            # `-z`: without it `core.quotePath` C-quotes a non-ASCII path
            # (`"caf\303\251.py"`), which is then never in the set, and a real
            # importer is published as absent (review of #878).
            rc_t, tree_out, _ = _run_git(["ls-tree", "-r", "-z", "--name-only", resolved_until], cwd=cwd)
            _present_at_until.append(
                frozenset(p for p in tree_out.split("\0") if p) if rc_t == 0 and tree_out else None
            )
        present = _present_at_until[0]
        if present is None:
            return None
        if not _until_rev_adj:
            _until_rev_adj.append(
                {k: [v for v in vs if v in present] for k, vs in adj.items()}
            )
        return _until_rev_adj[0]

    def _attach_blast(entry: dict, file_path: str) -> None:
        nonlocal blast_coverage
        adj = rev_adj
        if adj is None:  # every caller checks; this narrows it for the type check
            return
        if file_path not in _blast_by_file:
            flat, _ = _bfs_importers(file_path, adj, max_blast_depth)
            if flat and _graph_gap(file_path) is not None:
                until_adj = _until_adjacency(adj)
                if until_adj is not None:
                    kept, _ = _bfs_importers(file_path, until_adj, max_blast_depth)
                    kept_set = set(kept)
                    dropped = [f for f in flat if f not in kept_set]
                    if dropped:
                        blast_dropped[file_path] = dropped
                    flat = kept
                else:
                    # UNKNOWN is not "nothing dropped": say the check never ran.
                    blast_unchecked.append(file_path)
                if flat:
                    _graph_sha_by_file[file_path] = graph_sha
            _blast_by_file[file_path] = flat
            # (L-457) A C# file is asked even when markup imports it: the list
            # is a lower bound there, and the verdict says why.
            if not flat or csharp_file_without_import_graph(file_path):
                verdict = blast_verdict(
                    index, source_files, file_path, len(flat), probe=not flat,
                    graph_gap=_graph_gap(file_path),
                )[0]
                cov = verdict.pop("coverage", None)
                if cov is not None:
                    blast_coverage = cov
                inc = verdict.get("incomplete")
                if inc and inc.get("note") == verdict.get("note"):
                    inc.pop("note")
                blast_verdicts[file_path] = verdict
        entry["blast_radius"] = list(_blast_by_file[file_path])
        if file_path in _graph_sha_by_file:
            entry["blast_graph_sha"] = _graph_sha_by_file[file_path]
        verdict = blast_verdicts.get(file_path)
        if verdict is not None:
            entry["blast_verdict"] = {
                "state": verdict["state"],
                "absence_refused": bool(verdict.get("absence_refused")),
                "reason": (verdict.get("incomplete") or {}).get("reason"),
            }
            if verdict.get("dynamic_imports_unfollowed"):
                entry["blast_verdict"]["dynamic_imports_unfollowed"] = verdict["dynamic_imports_unfollowed"]

    # For each changed file, parse both versions and diff symbol sets
    added_symbols: list[dict] = []
    removed_symbols: list[dict] = []
    changed_symbols: list[dict] = []

    # (#874) Every changed file is either symbol-diffed or named here with the
    # reason it was not; "no changed symbols" otherwise could not tell a change
    # that touched no symbol from a file that was never parsed.
    unparsed: list[dict] = []
    parsed_count = 0

    for file_path in changed_files:
        language = get_language_for_path(file_path)
        if not language:
            unparsed.append({"file": file_path, "reason": "no_language"})
            continue

        # A rename's before side is read, and parsed, at its old path (L-67), so
        # a moved symbol whose body did not change is not a change and one
        # deleted in the move is removed where it was.
        before_path = old_path_by_path.get(file_path, file_path)
        before_content = _get_file_content_at(resolved_since, before_path, cwd)
        after_content = _get_file_content_at(resolved_until, file_path, cwd)
        # The before side exists unless the file was added (or arrived by a
        # copy, which is read at its new path, so its symbols are new); the
        # after side exists unless it was deleted. A side that exists and could
        # not be read would diff against nothing and publish every symbol as
        # added or removed.
        _st = status_by_path.get(file_path, "M")
        if (before_content is None and _st not in "AC") or (after_content is None and _st != "D"):
            unparsed.append({"file": file_path, "reason": "unreadable"})
            continue

        before_parsed: Optional[dict[str, dict]] = {}
        after_parsed: Optional[dict[str, dict]] = {}
        if before_content is not None:
            before_parsed = _parse_symbols_from_content(before_content, before_path, repo=cwd)
        if after_content is not None:
            after_parsed = _parse_symbols_from_content(after_content, file_path, repo=cwd)
        if before_parsed is None or after_parsed is None:
            unparsed.append({"file": file_path, "reason": "parse_failed"})
            continue
        parsed_count += 1
        before_syms: dict[str, dict] = before_parsed
        after_syms: dict[str, dict] = after_parsed

        before_keys = set(before_syms)
        after_keys = set(after_syms)
        added_keys = after_keys - before_keys
        removed_keys = before_keys - after_keys

        for old_key, new_key in _pair_renames(
            removed_keys, added_keys, before_syms, after_syms, before_content, after_content,
        ):
            removed_keys.discard(old_key)
            added_keys.discard(new_key)
            entry = _public(after_syms[new_key])
            entry["change_type"] = "renamed"
            entry["previous_name"] = before_syms[old_key]["name"]
            entry["previous_symbol_id"] = before_syms[old_key]["symbol_id"]
            if include_blast_radius and rev_adj is not None:
                _attach_blast(entry, file_path)
            changed_symbols.append(entry)

        for key in added_keys:
            entry = _public(after_syms[key])
            entry["change_type"] = "added"
            if include_blast_radius and rev_adj is not None:
                _attach_blast(entry, file_path)
            added_symbols.append(entry)

        for key in removed_keys:
            entry = _public(before_syms[key])
            entry["change_type"] = "removed"
            if include_blast_radius and rev_adj is not None:
                # A removed symbol is named at the path it was removed from, so
                # its blast is that path's importers (review of L-67).
                _attach_blast(entry, before_path)
            removed_symbols.append(entry)

        for key in before_keys & after_keys:
            b = before_syms[key]
            a = after_syms[key]
            # The same key is the same qualified name, so a rename never
            # reaches here; it is paired above (L-322).
            if b["content_hash"] != a["content_hash"] and (b["content_hash"] or a["content_hash"]):
                entry = _public(a)
                entry["change_type"] = "modified"
                if include_blast_radius and rev_adj is not None:
                    _attach_blast(entry, file_path)
                changed_symbols.append(entry)

    def _sort_key(e: dict) -> tuple:
        return (e.get("file", ""), e.get("name", ""))

    added_symbols.sort(key=_sort_key)
    removed_symbols.sort(key=_sort_key)
    changed_symbols.sort(key=_sort_key)

    # Compiler-diagnostics snapshot (docs/prd-compiler-diagnostics.md): each
    # added/changed entry says whether the checker already flags it. None
    # means no data was ingested and nothing is rendered; `diagnostics_current`
    # compares the snapshot's HEAD with until_sha and is tri-state.
    from ._diagnostics_consume import (  # noqa: PLC0415
        diagnostics_currency, diagnostics_snapshot, load_symbol_diagnostics,
    )
    _db_path = store._sqlite._db_path(owner, name)  # type: ignore[attr-defined]
    _live_entries = added_symbols + changed_symbols
    diag_map = load_symbol_diagnostics(_db_path, [e.get("symbol_id", "") for e in _live_entries])
    diag_snapshot = diagnostics_snapshot(_db_path) if diag_map is not None else None
    if diag_map is not None:
        for e in _live_entries:
            d = diag_map.get(e.get("symbol_id", ""))
            if d is None:
                continue
            e["diagnostics"] = {"errors": d["errors"], "warnings": d["warnings"], "tools": d["tools"]}

    elapsed = (time.perf_counter() - start) * 1000
    result: dict = {
        "from_sha": resolved_since[:12],
        "to_sha": resolved_until[:12],
        "commits_spanned": commits_spanned,
        "is_local": True,
        "changed_files": changed_files,
        "changed_files_count": len(changed_files),
        # (L-67) One row per renamed file in `changed_files`, so it is bounded
        # by that list; a pure move otherwise shows no symbol change at all.
        "renamed_files": [
            {"from": old_path_by_path[f], "to": f} for f in changed_files if f in old_path_by_path
        ],
        "parsed_changed_files_count": parsed_count,
        "unparsed_changed_files": unparsed,
        "symbol_diff_complete": not unparsed,
        "added_symbols": added_symbols,
        "removed_symbols": removed_symbols,
        "changed_symbols": changed_symbols,
        "added_count": len(added_symbols),
        "removed_count": len(removed_symbols),
        "changed_count": len(changed_symbols),
    }
    if any(u["reason"] == "unreadable" for u in unparsed):
        note = why_not_read(cwd)
        if note:
            result["unreadable_note"] = note
    if changed_files:
        result.update(renames_note(cwd))
    if blast_dropped:
        result["blast_dropped_absent_at_until"] = blast_dropped
    if blast_unchecked:
        # The tree at `until_sha` could not be listed, so these blasts are the
        # index's graph unfiltered, not a filtered list that dropped nothing.
        result["blast_existence_unchecked"] = blast_unchecked
    if blast_verdicts:
        result["blast_verdicts"] = blast_verdicts
        if blast_coverage is not None:
            result["blast_coverage"] = blast_coverage
    if include_blast_radius and rev_adj is None:
        # (#718) Asked for and not computable: say so, or the absent
        # `blast_radius` keys read as a request that was ignored.
        result["blast_radius_unavailable"] = (
            "this index holds no import graph, so no blast radius was computed; "
            "re-index the repository to build one"
        )
    if diag_snapshot is not None:
        result["diagnostics_as_of"] = diag_snapshot.get("as_of")
        result["diagnostics_current"] = diagnostics_currency(diag_snapshot.get("as_of"), resolved_until)

    if not suppress_meta:
        result["_meta"] = {
            "timing_ms": round(elapsed, 1),
            "tip": (
                "changed_symbols = body modified; added_symbols = new; "
                "removed_symbols = deleted; renamed = same body, different name. "
                "Set include_blast_radius=true to see downstream impact."
            ),
        }

    return result
