"""Index local folder tool - walk, parse, summarize, save."""

from collections.abc import Generator
from dataclasses import dataclass, field
import hashlib
import logging
import os
import threading
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional
import re

import pathspec

logger = logging.getLogger(__name__)

from .. import config as _config
from .. import ignore_lines
from ..path_names import join_local, leaves_its_folder, on_another_host
from ..parser import cached_parse_file as parse_file, LANGUAGE_EXTENSIONS, get_language_for_path
from ..parser import grammar_pack
from ..parser.context import discover_providers, enrich_symbols, collect_metadata, collect_extra_imports
from ..parser.context._route_utils import iter_source_files
from ..parser.context.framework_profiles import detect_framework, profile_to_meta
from ..parser.imports import extract_imports, _alias_map_cache as _imap_cache, _LANGUAGE_EXTRACTORS as _IMPORT_EXTRACTORS
from ..security import (
    validate_path,
    is_symlink_escape,
    is_secret_file,
    is_binary_file,
    DEFAULT_MAX_FILE_SIZE,
    get_max_file_size,
    get_max_folder_files,
    get_cli_folder_cap,
    cap_remedy,
    cap_setting,
    get_extra_ignore_patterns,
    get_respect_cachedir_tag,
    get_skip_directories,
    get_skip_msbuild_output,
    get_skip_nuget_packages,
    get_skip_virtualenvs,
    get_skip_generated_migrations,
    is_cache_directory,
    is_dotnet_project_dir,
    is_msbuild_output_directory,
    is_msbuild_output_path,
    is_nuget_packages_directory,
    is_virtualenv_site_packages_directory,
    is_generated_migrations_directory,
    SKIP_FILES
)
from .. import path_prefix
from ..storage import IndexStore
from ..storage.generation import NEWER_FORMAT, NewerIndexFormat
from ..storage.sqlite_store import PROVIDERS_CUT_KEY
from ..storage.git_root import (
    IdentityModeAmbiguous,
    IdentityModeConflict,
    is_linked_worktree,
    resolve_index_identity,
)
from ..storage.index_store import (
    PARSER_GENERATION,
    _file_hash,
    _file_hash_bytes,
    _get_git_head,
    _get_git_branch,
)
from ..reindex_state import WatcherChange
from ..path_map import parse_path_map, remap
from ..git_read import git_env, git_read

SKIP_FILES_REGEX = re.compile("(" + "|".join(re.escape(p) for p in SKIP_FILES) + ")$")


def _file_cap_report(
    skip_counts: dict, max_files: int, cap_key: Optional[str] = None
) -> dict:
    """Summarise whether the max_folder_files walk cap dropped files (#366).

    Returns the full truncation block when the cap was hit, else
    ``{"truncated": False}``. Always a dict so it can be persisted on every
    save path and self-heal (a re-index under a raised cap writes False).
    """
    dropped = int((skip_counts or {}).get("file_limit", 0) or 0)
    if dropped <= 0:
        return {"truncated": False}
    return {
        "truncated": True,
        "files_discovered": max_files + dropped,
        "files_indexed": max_files,
        "files_skipped_cap": dropped,
        "max_folder_files": max_files,
        # The key that set this cap, when it is not max_folder_files (the
        # command line's cli_max_folder_files): the advice raises that one.
        **({"cap_key": cap_key} if cap_key and cap_key != "max_folder_files" else {}),
    }


def _with_cli_remedy(cap: dict, folder_path: Path) -> dict:
    """A cap status over kept files, with the command line's cap that re-parses them."""
    if not cap.get("truncated"):
        return cap
    cli_cap, cli_key = get_cli_folder_cap(str(folder_path))
    return {**cap, "cli_cap": cli_cap, "cli_cap_key": cli_key}


def _cap_kept_warning(
    rebuild_reason: Optional[str],
    max_files: int,
    folder_path: Path,
    discovered: int,
    stale: int = 0,
    cap_key: Optional[str] = None,
) -> str:
    """Why a capped call kept files it did not re-parse, and the call that does."""
    head = f"A full re-parse was due ({rebuild_reason}), but this" if rebuild_reason else "This"
    changed = (
        f" {stale} of them changed on disk since, so a search can't treat a name as "
        "absent until they're re-parsed."
        if stale
        else ""
    )
    remedy = cap_remedy(
        _with_cli_remedy(
            {"truncated": True, "files_discovered": discovered}, folder_path
        )
    )
    return (
        f"{head} call's file cap ({cap_key or 'max_folder_files'} = {max_files}) is below the files the index holds, so "
        f"it kept the files past the cap as they were last parsed.{changed} {remedy}"
    )


def _stale_kept(dropped_paths: list, folder_path: Path, index, rels: set) -> set:
    """The kept files (``rels``) whose disk copy may differ from the stored parse.

    A kept file was not re-read by this call, so it counts as present only when
    its mtime still equals the one stored with it. A file with no stored mtime,
    or one that can't be read, is UNKNOWN and counts as not verified.
    """
    if not rels:
        return set()
    stored = getattr(index, "file_mtimes", None) or {}
    stale: set = set()
    for _p in dropped_paths:
        try:
            rel = _p.relative_to(folder_path).as_posix()
        except ValueError:
            continue
        if rel not in rels:
            continue
        want = stored.get(rel)
        try:
            have = os.stat(_p).st_mtime_ns
        except OSError:
            stale.add(rel)
            continue
        if want is None or int(want) != have:
            stale.add(rel)
    return stale


def _cap_status_to_save(cap: dict, paths, existing) -> dict:
    """The cap status a save records: this call's, or the stored one.

    A call without a path list walks the whole tree, so its status is
    current. A call with one is treated as partial even when the list names
    the whole folder, so it keeps the stored status: writing its own made a
    partial index read as complete. That errs safe, since a stored
    `truncated` only makes searches withhold absence claims until the next
    whole-tree walk. Every save route asks this one rule. With no stored
    index there is nothing to keep, so the call's own status is recorded.
    """
    if paths is None or existing is None:
        return cap
    return dict(getattr(existing, "file_cap_status", None) or {})


def _cap_status_after_promotion(cap: dict, promoted: int) -> dict:
    """The cap status once ``promoted`` cut files were parsed after all.

    They move from skipped to indexed; the files discovered do not change.
    """
    if not cap.get("truncated") or promoted <= 0:
        return cap
    skipped = int(cap.get("files_skipped_cap", 0) or 0) - promoted
    if skipped <= 0:
        return {"truncated": False}
    return {
        **cap,
        "files_indexed": int(cap.get("files_indexed", 0) or 0) + promoted,
        "files_skipped_cap": skipped,
    }


def _cap_status_for_kept(cap: dict, dropped: set, stored: set) -> dict:
    """The cap status of an index that kept the files this walk's cap cut.

    A capped call over an index built past its cap keeps those files, so the
    index holds more than the walk parsed: report what the index holds.
    """
    if not cap.get("truncated"):
        return cap
    missing = len(dropped - stored)
    if missing == 0:
        return {"truncated": False}
    discovered = int(cap.get("files_discovered") or 0)
    out = {**cap, "files_indexed": discovered - missing, "files_skipped_cap": missing}
    out.pop("files_kept", None)
    # L-305: how many of the indexed files this save kept rather than parsed,
    # so a message names them beside the call's cap (`security.cap_setting`).
    kept = len(dropped & stored)
    if kept:
        out["files_kept"] = kept
    return out


def _attach_cap_report(result: dict, cap: Optional[dict]) -> None:
    """Surface a file-cap truncation in an index result dict (#366).

    No-op when the walk wasn't truncated, so a healthy index is unchanged.
    """
    if not isinstance(result, dict) or not cap or not cap.get("truncated"):
        return
    result["truncated"] = True
    result["files_discovered"] = cap["files_discovered"]
    result["files_indexed"] = cap["files_indexed"]
    result["files_skipped_cap"] = cap["files_skipped_cap"]
    # The cap and the key that set it, so a reader of the result (init's
    # summary line) names them the way the stored status does.
    result["max_folder_files"] = cap["max_folder_files"]
    if cap.get("cap_key"):
        result["cap_key"] = cap["cap_key"]
    if cap.get("files_kept"):
        result["files_kept"] = cap["files_kept"]
    result.setdefault("warnings", []).append(
        f"File cap reached: {cap['files_discovered']} files discovered, "
        f"{cap['files_indexed']} indexed, {cap['files_skipped_cap']} dropped "
        f"({cap_setting(cap)}). Entire files are missing "
        "from the index. "
        + (
            cap_remedy(cap)
            or "Raise max_folder_files in config.jsonc (or set "
            "JCODEMUNCH_MAX_FOLDER_FILES) and re-index, or narrow the path."
        )
    )


#: Skip reasons where the file is REAL, CURRENT and WANTED, and we refused it
#: anyway (v1.108.193, reported by @dkiaulakis). Every other reason describes a
#: file that was never a candidate for this corpus: a `.png` is `binary`, a
#: vendored tree is `gitignore`, a `.lock` is `wrong_extension`. Excluding
#: those is the corpus being defined, and a search over it can still prove
#: absence.
#:
#: These are different in kind. The file is source, it is current, an agent
#: asked about it by name, and it is missing because of OUR limit rather than
#: the caller's intent. A zero-result over a corpus that withheld one cannot
#: prove absence: "I never learned that file" and "that file does not exist"
#: are exactly the two things this whole contract exists to keep apart.
WITHHELD_SKIP_REASONS = frozenset({
    "too_large",     # over max_file_size, which until v1.108.193 could not be raised
    "file_limit",    # over max_folder_files / max_index_files
    "unreadable",    # a permission or IO failure, NOT a statement about the file
    "parse_failed",  # its parse ran past the budget or raised: the file is in the
                     # tree, its symbols are not in the index (L-316)
    "not_downloaded",  # index_repo asked GitHub for it and got no answer (L-493)
})

#: Coverage key holding the paths whose most recent parse failed. It lives in
#: the stored coverage so a later run that does not re-parse a file carries its
#: failure forward, and one that re-parses it clears or keeps it. It is not
#: copied into an answer: `index_coverage_meta` reads named keys only, and
#: `withheld.parse_failed` carries the count.
PARSE_FAILED_FILES_KEY = "parse_failed_files"

#: Private history flag, independent of known current coverage gaps. Targeted
#: repairs retain it; only a complete full-root parse can discharge it.
PARSE_HISTORY_UNKNOWN_KEY = "parse_history_unknown"


def _with_withheld_names(coverage: dict, key: str, reason: str, names, unnamed: int = 0) -> dict:
    """``coverage`` with the files withheld for ``reason`` set to ``names``.

    The count goes in ``skip_counts`` and ``withheld`` like every other withheld
    reason: the names plus ``unnamed``, the files withheld with no name. A
    known entry makes ``complete`` False even when the walk could
    not reconcile its counts (``complete: None``), because a file whose
    symbols are missing or unverified is proof of a gap, not the absence of a
    measurement. With no entries left, ``complete`` is recomputed from the
    stored counts. On a walk that could not reconcile them (``complete: None``
    with ``files_indexed`` above ``files_accepted``) the recompute reads False,
    not unknown, until the next full walk: it errs toward refusing absence,
    never toward claiming it.
    """
    cov = dict(coverage or {})
    names = sorted(set(names or ()))
    if names:
        cov[key] = names
    else:
        cov.pop(key, None)
    return _with_withheld_count(cov, reason, len(names) + max(0, int(unnamed or 0)))


def _with_withheld_count(coverage: dict, reason: str, count: int) -> dict:
    """``coverage`` with ``count`` files withheld for ``reason``.

    Sets the skip count, then recomputes ``withheld`` and ``complete`` as
    `_with_withheld_names` describes.
    """
    cov = dict(coverage or {})
    skips = dict(cov.get("skip_counts") or {})
    if count:
        skips[reason] = count
    else:
        skips.pop(reason, None)
    cov["skip_counts"] = skips
    withheld = {
        k: int(v) for k, v in skips.items()
        if k in WITHHELD_SKIP_REASONS and int(v or 0) > 0
    }
    if withheld:
        cov["withheld"] = withheld
    else:
        cov.pop("withheld", None)
    if count:
        cov["complete"] = False
    elif cov.get("complete") is not None and cov.get("files_accepted") is not None:
        cov["complete"] = (
            int(cov.get("files_indexed") or 0) == int(cov["files_accepted"])
            and not cov.get("dropped_after_discovery")
            and not withheld
        )
    if cov.get("complete") is True and cov.get(PARSE_HISTORY_UNKNOWN_KEY) is True:
        cov["complete"] = None
    return cov


def _with_parse_failures(coverage: dict, failed) -> dict:
    """``coverage`` with its parse failures set to ``failed``."""
    return _with_withheld_names(coverage, PARSE_FAILED_FILES_KEY, "parse_failed", failed)


#: Coverage key holding what discovery could not read: files, and directories
#: as ``dir/``. It is THE record of unverified rows (Codex review on #1567):
#: a stored file it names, or one under a directory it names, keeps its rows
#: unread, so its rows may not match the tree.
#:
#: - ``complete`` is False while it has entries, and the ``unreadable`` count is
#:   their number, whichever route wrote coverage last.
#: - A walk replaces only the entries inside its own scope, so a subfolder walk
#:   keeps a sibling's entries (`_carried_unreadable`). The targeted routes
#:   amend it with the parse failures (`_store_parse_failures`).
#: - Any route that finds a recorded file readable again reads it, even with an
#:   unchanged mtime, because a replacement may keep the old one
#:   (`_unverified_to_recheck`). Then the file leaves the record.
#:
#: It is not copied into an answer: `index_coverage_meta` reads named keys only.
UNREADABLE_FILES_KEY = "unreadable_files"

#: Coverage key holding the unreadable files the record cannot name: an index
#: written before the record has an ``unreadable`` count and no names. The
#: targeted routes cannot tell where those files are, so they keep the count.
#: Only an uncapped walk of the whole root replaces it, after it hashes every
#: file (`_moved_mtimes`), because the rows it covers are not known (Codex
#: review on #1567).
UNREADABLE_UNNAMED_KEY = "unreadable_unnamed"


def _stored_unreadable(coverage) -> set[str]:
    return set((coverage or {}).get(UNREADABLE_FILES_KEY) or ())


def _unnamed_unreadable(coverage) -> int:
    """How many unreadable files the stored coverage counts but does not name."""
    cov = coverage or {}
    if UNREADABLE_UNNAMED_KEY in cov:
        return int(cov[UNREADABLE_UNNAMED_KEY] or 0)
    named = len(_stored_unreadable(cov))
    counted = int((cov.get("skip_counts") or {}).get("unreadable", 0) or 0)
    return max(0, counted - named)


def _stored_record(coverage) -> tuple[list, int]:
    """The stored unreadable record, in `_carried_unreadable`'s form."""
    return sorted(_stored_unreadable(coverage)), _unnamed_unreadable(coverage)


def _unreadable_dirs(entries) -> tuple[str, ...]:
    return tuple(e for e in entries if e.endswith("/"))


def _is_unread(fp: str, files, dirs: tuple[str, ...]) -> bool:
    """Is ``fp`` a recorded unreadable file, or under a recorded directory?"""
    return fp in files or fp.startswith(dirs)


def _confirmed_gone(path: Path) -> bool:
    """Does a stat of ``path`` prove that it does not exist?

    Only an absence answer counts. A stat that fails for another reason (a
    directory that denies traversal) proves nothing, so the path may exist.
    """
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False
    return False


def _kept_as_unread(fp: str, root: Path, files, dirs: tuple[str, ...]) -> bool:
    """Does stored ``fp`` keep its rows as unread on this walk?

    Yes when this walk could not read it or its directory, unless a stat
    proves the file is gone: a directory that only denies listing still
    answers a stat, and a deleted file in it must leave the index (Codex
    review on #1567).
    """
    return _is_unread(fp, files, dirs) and not _confirmed_gone(root / fp)


def _carried_unreadable(
    prior_coverage, walk_prefix: str, unread_now, kept_inside=(),
) -> tuple[list, int]:
    """The unreadable record after a walk of ``walk_prefix`` ("" is the root).

    Returns ``(names, unnamed)``. Entries outside the scope stay: this walk
    did not look there. Entries inside it are replaced by what this walk could
    not read (``unread_now``), except the stored files the file cap kept
    unread (``kept_inside``): each one the prior record names, itself or by a
    directory above it, stays as a file entry until a read verifies it. The
    unnamed count stays unless the walk covered the root and the cap kept no
    file unread, because then the walk hashed every file (`_moved_mtimes`).
    """
    prior = _stored_unreadable(prior_coverage)
    outside = {e for e in prior if _file_outside_walk_prefix(e.rstrip("/"), walk_prefix)}
    inside = prior - outside
    inside_dirs = _unreadable_dirs(inside)
    kept = {fp for fp in (kept_inside or ()) if _is_unread(fp, inside, inside_dirs)}
    unnamed = 0 if walk_prefix == "" and not kept_inside else _unnamed_unreadable(prior_coverage)
    return sorted(outside | kept | set(unread_now or ())), unnamed


def _with_unreadable_files(coverage: dict, names, unnamed: int = 0) -> dict:
    """``coverage`` with its unreadable record set to ``names`` and ``unnamed``."""
    cov = _with_withheld_names(coverage, UNREADABLE_FILES_KEY, "unreadable", names, unnamed)
    if unnamed:
        cov[UNREADABLE_UNNAMED_KEY] = int(unnamed)
    else:
        cov.pop(UNREADABLE_UNNAMED_KEY, None)
    return cov


def _unverified_to_recheck(prior_coverage, candidates, stored, settled) -> set[str]:
    """Stored files in ``candidates`` (readable this call) the record names.

    Each is re-read and re-hashed even when its mtime did not move: its rows
    were kept unread, and a replacement that kept the mtime would otherwise
    never be seen.
    """
    entries = _stored_unreadable(prior_coverage)
    if not entries:
        return set()
    dirs = _unreadable_dirs(entries)
    stored = set(stored or ())
    settled = set(settled or ())
    return {
        fp for fp in candidates
        if fp in stored and fp not in settled and _is_unread(fp, entries, dirs)
    }


def _carried_parse_failures(prior_coverage, parsed, failed, present=None) -> list:
    """The files whose last parse failed, after a run that parsed ``parsed``.

    A file this run parsed is judged by this run alone: it is in ``failed`` or
    it is not. A file it did not parse keeps the verdict of the run that last
    did, provided it is still in the index (``present``; None keeps all).
    """
    prior = set((prior_coverage or {}).get(PARSE_FAILED_FILES_KEY) or ())
    keep = prior - set(parsed or ())
    if present is not None:
        keep &= set(present)
    return sorted(keep | set(failed or ()))


def _store_parse_failures(
    store, owner: str, repo_name: str, parsed, failed, deleted=(),
    unread=(), verified=(), scopes=(), kept_inside=(),
) -> None:
    """Amend the stored coverage after a targeted save (best-effort).

    A run that re-parses only named files records no new coverage, so without
    this a file that failed on a watcher or `index_file` re-index left the
    index reading complete, and one that now parses stayed withheld. An index
    with no coverage contract is left alone: its coverage is unknown either way.

    The unreadable record (`UNREADABLE_FILES_KEY`) is amended in the same
    write: ``unread`` joins it, and a file this run read (``verified``) or
    deleted leaves it. ``scopes`` are the listed directories this run read in
    full (`_listed_dir_scopes`): the entries inside them are replaced as a
    walk replaces those of its folder, except the stored files the file cap
    kept unread (``kept_inside``). Other directory entries stay until a walk
    lists them, and the unnamed count (`UNREADABLE_UNNAMED_KEY`) until a walk
    of the root.
    """
    try:
        current = store._sqlite.get_coverage(owner, repo_name) or {}
        if not current:
            return
        names = _carried_parse_failures(
            current, set(parsed or ()) | set(deleted or ()), failed,
        )
        prior_unread = _stored_unreadable(current)
        unnamed = _unnamed_unreadable(current)
        gone = set(verified or ()) | set(deleted or ())
        scopes = tuple(scopes or ())
        inside = {e for e in prior_unread if e.startswith(scopes)} if scopes else set()
        inside_dirs = _unreadable_dirs(inside)
        kept = {fp for fp in (kept_inside or ()) if _is_unread(fp, inside, inside_dirs)}
        unread_names = sorted((prior_unread - inside - gone) | kept | set(unread or ()))
        if (
            names == sorted(current.get(PARSE_FAILED_FILES_KEY) or ())
            and unread_names == sorted(prior_unread)
        ):
            return
        amended = _with_unreadable_files(
            _with_parse_failures(current, names), unread_names, unnamed,
        )
        store._sqlite.set_coverage(owner, repo_name, amended)
    except Exception:
        logger.debug(
            "Failed to record parse failures for %s/%s", owner, repo_name, exc_info=True
        )


def _coverage_report(
    skip_counts: dict, files_indexed: int, no_symbols_count: int,
    files_accepted: Optional[int] = None,
    post_discovery_drops: Optional[dict] = None,
) -> dict:
    """Coverage contract for absence claims, recorded per full discovery walk.

    Persisted to the index meta table so query-time verdicts can disclose what
    the corpus EXCLUDED (unsupported extensions, oversize, binary, secret,
    cap-dropped files) and how many files parsed to zero symbols — a scan
    count alone can't back an ``absent`` verdict when whole files never
    entered the corpus. ``skip_dir`` counts directories, not files, so no
    files_discovered total is derived from ``skip_counts`` (each reason stands
    on its own).

    v1.108.176 (#375 sub-problem C) adds the accounting that makes
    INCOMPLETENESS detectable rather than merely describable. ``files_accepted``
    is what the walk handed downstream; ``files_indexed`` is what survived to
    the index. Anything between the two is a file the walk said belonged in the
    corpus and that is not in it. Named drops are listed; ``unaccounted`` is the
    remainder we cannot explain, and its presence is what flips ``complete`` to
    False.

    ``complete`` is deliberately conservative: it is only ever True when we hold
    both counts AND they reconcile exactly. An older index without
    ``files_accepted`` reports ``complete: None`` — unknown, never True. Absence
    of evidence about coverage must not read as evidence of coverage.
    """
    from datetime import datetime, timezone

    skips = {
        k: int(v) for k, v in (skip_counts or {}).items() if int(v or 0) > 0
    }
    drops = {
        k: int(v) for k, v in (post_discovery_drops or {}).items() if int(v or 0) > 0
    }
    report: dict = {
        "walk": "full",
        "files_indexed": int(files_indexed),
        "skip_counts": skips,
        "no_symbols_count": int(no_symbols_count),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    if files_accepted is None:
        report["complete"] = None
        return report

    report["files_accepted"] = int(files_accepted)
    if drops:
        report["dropped_after_discovery"] = drops
    if int(files_indexed) > int(files_accepted):
        # The index legitimately holds MORE than this walk enumerated: v1.96
        # subdir-merge and branch-delta modes walk a prefix while the index
        # carries the rest. The reconciliation below does not describe that
        # shape, so report unknown rather than a false incomplete.
        report["complete"] = None
        report["reconciliation"] = "partial_walk_over_wider_index"
        return report
    unaccounted = int(files_accepted) - int(files_indexed) - sum(drops.values())
    if unaccounted > 0:
        report["unaccounted"] = unaccounted
    # v1.108.193: withheld files never reach `files_accepted` (they are refused
    # during discovery), so the reconciliation below balances perfectly while a
    # real, wanted source file sits outside the corpus. Counting them keeps
    # `complete` honest about the tree rather than only about the walk.
    withheld = {k: v for k, v in skips.items() if k in WITHHELD_SKIP_REASONS}
    if withheld:
        report["withheld"] = withheld
    report["complete"] = (
        int(files_indexed) == int(files_accepted) and not drops and not withheld
    )
    return report


def _coverage_counts_with_kept(
    skip_counts: dict, files_accepted: int, kept: int
) -> tuple[dict, int]:
    """The coverage inputs of a walk whose save kept ``kept`` files its cap cut.

    Those files are in the index, as last parsed, so they are neither withheld
    nor missing: move them from the cap's skip count to the accepted count.
    """
    if not kept:
        return skip_counts, files_accepted
    adjusted = dict(skip_counts or {})
    adjusted["file_limit"] = max(0, int(adjusted.get("file_limit", 0) or 0) - kept)
    return adjusted, int(files_accepted) + kept


def _build_coverage(
    skip_counts: dict, files_indexed: int, no_symbols_count: int,
    files_accepted: Optional[int] = None,
    post_discovery_drops: Optional[dict] = None,
    parse_failed=(),
    withheld_files: Optional[dict] = None,
    unreadable_files: Optional[tuple] = None,
    prior_coverage: Optional[dict] = None,
    unparsed_files=(),
    full_root: bool = False,
) -> Optional[dict]:
    """Build current coverage before publication; unknown on an assembly failure.

    ``unreadable_files`` is `_carried_unreadable`'s ``(names, unnamed)`` for
    this walk; it replaces the stored record, and the ``unreadable`` count
    becomes its size. An empty record never erases a count the walk measured
    with no entry: that count stays as unnamed.

    ``withheld_files`` is `_withheld_files_for`'s ``{path: (size, limit)}``:
    the files withheld for size, named so the file tools can answer for them
    (#1396).

    ``parse_failed`` is every file in the index whose last parse failed; a walk
    that re-parsed only some files passes the carried set
    (`_carried_parse_failures`).

    Unknown prior parse history is independent of current known gaps. Keep
    its private marker until one complete full-root walk parses all present
    files. Without that marker, known incomplete coverage recovers normally.
    """
    try:
        report = _coverage_report(
            skip_counts, files_indexed, no_symbols_count,
            files_accepted=files_accepted,
            post_discovery_drops=post_discovery_drops,
        )
        if parse_failed:
            report = _with_parse_failures(report, parse_failed)
        _walk_unreadable = int((report.get("skip_counts") or {}).get("unreadable", 0) or 0)
        if unreadable_files is not None:
            _names, _unnamed = unreadable_files
            if _names or _unnamed or not _walk_unreadable:
                report = _with_unreadable_files(report, _names, _unnamed)
        if withheld_files:
            from ..retrieval.verdict import withheld_files_record

            report.update(withheld_files_record(withheld_files))
            # The record keeps the size exclusions outside a subfolder walk,
            # so the count covers them too: a walk of `a/` counted only its
            # own and made coverage complete over a withheld file in `b/`
            # (Codex review on #1567).
            _too_large = int((report.get("skip_counts") or {}).get("too_large", 0) or 0)
            if len(withheld_files) > _too_large:
                report = _with_withheld_count(report, "too_large", len(withheld_files))
        prior = prior_coverage or {}
        unknown_history = prior.get(PARSE_HISTORY_UNKNOWN_KEY) is True or (
            bool(unparsed_files) and prior.get("complete") is None
        )
        fully_parsed = full_root and not unparsed_files and report.get("complete") is True
        if unknown_history and not fully_parsed:
            report[PARSE_HISTORY_UNKNOWN_KEY] = True
            if report.get("complete") is True:
                report["complete"] = None
        return report
    except Exception:
        logger.debug("Failed to build coverage", exc_info=True)
        return None


#: Stored coverage key: what each walk was told by its CALL, by walk prefix.
#: Config is read live and is not here. Without it nothing can tell a file the
#: caller left out (a per-call ignore pattern, size limit or file cap) from one
#: the index is missing, and `refresh_on_read` put the first kind back.
WALK_OPTIONS_KEY = "walk_options"

#: Stored coverage key: when each walk started (ns), by walk prefix. A run that
#: changes nothing leaves `indexed_at` where it was, so a file it recorded as
#: withheld still read as newer than the index, and running `index_folder`, as
#: the refusal says to, never cleared it.
WALKED_AT_KEY = "walked_at"


def _walk_options(extra_ignore_patterns, max_size, follow_symlinks, max_folder_files) -> dict:
    """The per-call options of one walk that differ from the configured walk."""
    given = {
        "extra_ignore_patterns": list(extra_ignore_patterns or ()),
        "max_size": max_size,
        "follow_symlinks": bool(follow_symlinks),
        "max_folder_files": max_folder_files,
    }
    return {k: v for k, v in given.items() if v}


def _with_walk_options(report: Optional[dict], prior, walk_prefix: str, options: dict, started_ns: int) -> Optional[dict]:
    """``report`` with this walk's options and start; another subfolder's walk keeps its own."""
    if report is None:
        return None
    held = {} if not walk_prefix else dict((prior or {}).get(WALK_OPTIONS_KEY) or {})
    times = {} if not walk_prefix else dict((prior or {}).get(WALKED_AT_KEY) or {})
    return {
        **report,
        WALK_OPTIONS_KEY: {**held, walk_prefix: options},
        WALKED_AT_KEY: {**times, walk_prefix: started_ns},
    }


def _record_is_older(names, root: Path, coverage, walk_prefix: str) -> bool:
    """Did a file the walk could not take change after the stored record?"""
    recorded = ((coverage or {}).get(WALKED_AT_KEY) or {}).get(walk_prefix) or 0
    for rel in names:
        try:
            if (root / rel).stat().st_mtime_ns > recorded:
                return True
        except OSError:
            continue
    return False


def _record_coverage(store, owner: str, repo_name: str, report: Optional[dict]) -> None:
    """Persist the prepared coverage after a save (best-effort, never raises)."""
    if report is None:
        return
    try:
        store._sqlite.set_coverage(owner, repo_name, report)
    except Exception:
        logger.debug("Failed to record coverage for %s/%s", owner, repo_name, exc_info=True)


def _withheld_files_for(
    prior_coverage, found, folder_path: Path, walk_prefix: str, paths_given: bool
) -> dict:
    """``{path: (size, limit)}`` for the coverage record after a walk (#1396).

    ``found`` is discovery's ``oversize_out``. Stored paths are relative to the
    git root (``folder_path``). A ``paths=`` run walked no tree, so the prior
    record stands as it was; a subdir walk replaces the entries inside its
    prefix and keeps the rest. A file a later walk indexes leaves the record
    because that walk did not find it oversize.
    """
    from ..retrieval.verdict import WITHHELD_FILES_KEY

    prior = (prior_coverage or {}).get(WITHHELD_FILES_KEY) or {}
    if not isinstance(prior, dict):
        prior = {}
    prior_files = {
        f: (int(e.get("size") or 0), int(e.get("limit") or 0))
        for f, e in prior.items() if isinstance(e, dict)
    }
    if paths_given:
        return prior_files
    files = {
        f: e for f, e in prior_files.items()
        if walk_prefix and _file_outside_walk_prefix(f, walk_prefix)
    }
    for path, size, max_size in found or ():
        try:
            rel = Path(path).resolve().relative_to(folder_path.resolve()).as_posix()
        except (OSError, ValueError):
            continue
        files[rel] = (int(size), int(max_size or 0))
    return files


def _build_skip_dirs_regex(repo: Optional[str] = None) -> re.Pattern:
    """Build regex from config-filtered skip directories (called per-index).

    ``repo`` is the walk root, threaded so a project's
    ``exclude_skip_directories`` applies (#491).
    """
    dirs = get_skip_directories(repo=repo)
    return re.compile("^(" + "|".join(dirs) + ")$")


def _maybe_apply_adaptive(folder_path: str, result: dict) -> None:
    """Apply adaptive language config if enabled. Never raises."""
    if not isinstance(result, dict) or not result.get("success"):
        return
    detected = set(result.get("languages", {}).keys())
    if not detected:
        return
    try:
        from ..config import apply_adaptive_languages
        apply_adaptive_languages(str(folder_path), detected)
    except Exception:
        logger.debug("adaptive language update skipped", exc_info=True)


def get_filtered_files(path: str) -> Generator[str, None, None]:
    """Generator function to filter directories and files"""
    skip_dirs_regex = _build_skip_dirs_regex(repo=path)
    skip_migrations = get_skip_generated_migrations(repo=path)
    # Use os.walk with followlinks=False to avoid infinite loops caused by
    # NTFS junctions or symlinks pointing back to ancestor directories.
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dpath = Path(dirpath)
        # Don't walk directories that should be skipped. Nested linked
        # worktrees (`.git` FILE pointing at `.git/worktrees/<name>`) are
        # separate working trees, not part of this index (#372).
        dirnames[:] = [
            dir for dir in dirnames
            if not skip_dirs_regex.match(dir)
            and not is_linked_worktree(dpath / dir)
            and not (skip_migrations and is_generated_migrations_directory(dir, dpath / dir))
        ]
        for file in filenames:
            if not SKIP_FILES_REGEX.search(file):
                yield dpath / file


def _load_gitignore(folder_path: Path) -> Optional[pathspec.PathSpec]:
    """Load .gitignore from the folder root if it exists."""
    gitignore_path = folder_path / ".gitignore"
    if gitignore_path.is_file():
        try:
            content = gitignore_path.read_text(encoding="utf-8", errors="replace")
            return ignore_lines.from_lines(content.splitlines())
        except Exception:
            pass
    return None


def _load_all_gitignores(root: Path) -> dict[Path, pathspec.PathSpec]:
    """Load all .gitignore files in the tree, keyed by their directory.

    Supports monorepos and poncho-style projects where subdirectories each
    have their own .gitignore (e.g. cap/.gitignore, core/.gitignore).

    Uses os.walk(followlinks=False) to avoid infinite loops caused by
    NTFS junctions or symlinks pointing back to ancestor directories.
    """
    specs: dict[Path, pathspec.PathSpec] = {}
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        # Nested linked worktrees are separate working trees (#372); their
        # .gitignore files belong to their own index, not this one.
        _dpath = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not is_linked_worktree(_dpath / d)]
        if ".gitignore" in filenames:
            gitignore_path = Path(dirpath) / ".gitignore"
            try:
                content = gitignore_path.read_text(encoding="utf-8", errors="replace")
                spec = ignore_lines.from_lines(content.splitlines())
                specs[gitignore_path.parent.resolve()] = spec
            except Exception:
                pass
    return specs


def _is_container() -> bool:
    """Detect whether we're running inside a container (Docker, Podman, devcontainer, Codespaces)."""
    # VS Code devcontainers / GitHub Codespaces set these env vars
    if os.environ.get("REMOTE_CONTAINERS") or os.environ.get("CODESPACES"):
        return True
    # Generic container marker (set by some orchestrators)
    if os.environ.get("container"):
        return True
    # Docker creates this sentinel file (use os.path to avoid pathlib patch interference)
    if os.path.exists("/.dockerenv"):
        return True
    # Podman / cri-o
    if os.path.exists("/run/.containerenv"):
        return True
    return False


def _path_safety_part_count(path: Path) -> int:
    r"""Count path components for the broad-root guard.

    On Windows, pathlib stores a UNC share root such as ``\\server\share\`` as
    one anchor component. Treat that anchor as server + share so
    ``\\server\share\repo`` has the same logical depth as ``C:\Users\repo``,
    while the share root itself remains too broad.
    """
    count = len(path.parts)
    if os.name == "nt" and str(path.drive).startswith("\\\\"):
        count += 1
    return count


def _is_shallow_windows_git_root(path: Path) -> bool:
    r"""Return whether ``path`` is a Git root directly below a local drive.

    ``C:\repo`` has a safety depth of two and normally trips the broad-root
    guard. A ``.git`` directory or file at that exact path proves the caller
    selected a working-tree root rather than the drive itself or a broad parent.
    The corresponding POSIX case was considered and intentionally left unchanged
    so this exception remains scoped to the reported Windows drive-root behavior.

    ⚠ The depth check and the UNC check answer different questions and neither
    is redundant with the other. ``_path_safety_part_count`` is a DEPTH rule;
    ``not drive.startswith("\\\\")`` is a SCOPE rule. A UNC share root has one
    real part and the depth helper adds one for the ``\\server\share`` anchor,
    so it computes to exactly two -- the same value as ``C:\repo``. Dropping the
    UNC test would therefore admit ``\\server\share`` itself, which #321/#322
    classify as too broad whatever it happens to contain.
    """
    drive = str(path.drive)
    return (
        os.name == "nt"
        and _path_safety_part_count(path) == 2
        and bool(drive)
        and not drive.startswith("\\\\")
        and os.path.exists(path / ".git")
    )


def _resolved_entry(entry) -> Optional[Path]:
    """A trusted_folders entry as the folder it names; as written if that fails.

    ⚠ A relative entry (``""``, ``.``, ``src``, Windows ``C:rel``) names no
    folder: resolving it would read it against the SERVER's working directory,
    which can be ``/`` or ``~``. It matches nothing, which is what it matched
    before entries were resolved. The config file refuses one at load; the env
    vars (``JCODEMUNCH_TRUSTED_FOLDERS``, ``JCODEMUNCH_TRUSTED_FOLDERS_ENV``)
    are not validated there, so the comparison must not trust them.
    """
    try:
        path = Path(entry).expanduser()
    except (OSError, RuntimeError, ValueError):
        # POSIX raises for a `~name` naming no user: no folder, so no match.
        # The entry is not logged: it is a path from the environment.
        logger.warning("a trusted_folders entry names no home directory and matches nothing")
        return None
    if not path.is_absolute():
        logger.warning("a trusted_folders entry is not an absolute path and matches nothing")
        return None
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        logger.debug("a trusted_folders entry is not resolvable; compared as written", exc_info=True)
        return path


def trust_of(folder_path: Path) -> tuple[bool, Optional[str]]:
    """``(trusted, why it may not be indexed)`` by the `trusted_folders` settings."""
    trusted_folders = _config.get("trusted_folders", [], repo=str(folder_path))
    whitelist_mode = _config.get(
        "trusted_folders_whitelist_mode", True, repo=str(folder_path)
    )

    # Handle empty blacklist as error
    if not whitelist_mode and not trusted_folders:
        error_msg = (
            "trusted_folders_whitelist_mode is False (blacklist mode) but "
            "trusted_folders is empty. No folders would be trusted. "
            "Add entries to trusted_folders to specify which folders should be untrusted."
        )
        logger.error(error_msg)
        return False, error_msg

    is_trusted = _is_trusted(folder_path, tuple(trusted_folders), whitelist_mode)
    if trusted_folders and not is_trusted:
        return False, f"Resolved path '{folder_path}' is not under trusted_folders."
    return is_trusted, None


@lru_cache(maxsize=512)
def _is_trusted(
    folder_path: Path, trusted_folders: tuple, whitelist_mode: bool = True
) -> bool:
    """Return True when folder_path is trusted.

    whitelist_mode=True (default): trusted_folders contains trusted paths
    whitelist_mode=False: trusted_folders contains untrusted paths (blacklist)

    Empty list returns False (nothing explicitly trusted) for backward compatibility.
    The trust check is skipped for empty list, but the broad check uses this value.

    ⚠ ``folder_path`` arrives resolved, so each absolute entry is resolved the
    same way before comparing, and a relative one matches nothing. The cache
    keeps the first answer, so a symlinked entry retargeted later is read as
    its old target until the process restarts. Compared as written, an entry that names the folder
    through a symlink (macOS's ``/var`` is ``/private/var``) or a ``..``
    segment never matched: a trusted folder was refused, and in blacklist mode
    a listed folder was not refused.
    """
    if not trusted_folders:
        # Empty list: nothing explicitly trusted (backward compatible)
        return False

    is_in_list = any(
        entry is not None and (folder_path == entry or entry in folder_path.parents)
        for entry in map(_resolved_entry, trusted_folders)
    )

    return is_in_list if whitelist_mode else not is_in_list

def _is_gitignored(file_path: Path, gitignore_specs: dict[Path, pathspec.PathSpec]) -> bool:
    """Check if a file is excluded by any .gitignore in its ancestor chain.

    Each spec is applied relative to its own directory, matching standard git behaviour.
    """
    for gitignore_dir, spec in gitignore_specs.items():
        try:
            rel = file_path.relative_to(gitignore_dir)
            if spec.match_file(rel.as_posix()):
                return True
        except ValueError:
            continue
    return False


def _is_gitignored_fast(resolved_str: str, specs: list[tuple[str, "pathspec.PathSpec"]]) -> bool:
    """String-based gitignore check — avoids Path.relative_to() overhead.

    Same semantics as _is_gitignored but uses string prefix matching instead
    of Path operations (~10x faster in the inner loop). Uses os.path.normcase
    for the prefix comparison so the check is case-insensitive on Windows.
    """
    resolved_norm = os.path.normcase(resolved_str)
    for dir_prefix, spec in specs:
        if not resolved_norm.startswith(os.path.normcase(dir_prefix)):
            continue
        rel = resolved_str[len(dir_prefix):].replace("\\", "/")
        if spec.match_file(rel):
            return True
    return False


def _local_repo_name(folder_path: Path) -> str:
    """Stable local repo id derived from basename + resolved path hash."""
    digest = hashlib.sha1(str(folder_path).encode("utf-8")).hexdigest()[:8]
    return f"{folder_path.name}-{digest}"


@dataclass
class _IndexFilters:
    """Pre-computed configuration for ``_should_index_file``.

    Bundled so per-file call sites stay readable and so the helper does
    not have to recompute stable values (root path strings, compiled
    pathspecs, etc.) on every invocation. ``gitignore_specs`` is the
    one piece that may grow during a walk and is passed alongside the
    bundle rather than baked into it.
    """
    root: Path
    root_prefix: str         # path_prefix.dir_prefix(str(root))
    root_str_norm: str       # os.path.normcase(str(root))
    root_prefix_norm: str    # os.path.normcase(root_prefix)
    follow_symlinks: bool = False
    max_size: int = DEFAULT_MAX_FILE_SIZE
    extra_spec: Optional["pathspec.PathSpec"] = None
    forced_paths: set = field(default_factory=set)
    skip_dirs_regex: Optional[re.Pattern] = None
    check_binary: bool = True
    check_filename: bool = True
    respect_cachedir_tag: bool = True
    skip_msbuild_output: bool = True
    skip_nuget_packages: bool = True
    skip_virtualenvs: bool = True
    skip_generated_migrations: bool = True
    #: The indexed subfolder (``dir/``) a change-set run is for; "" is the root.
    walked_from: str = ""


def _config_skip_flags(repo: str) -> dict:
    """The skip switches a project's config sets, read once for one walk root.

    The full walk and the watcher's fast path both take their switches from here,
    so a switch added to one route cannot be missing from the other.
    """
    return {
        "respect_cachedir_tag": get_respect_cachedir_tag(repo=repo),
        "skip_msbuild_output": get_skip_msbuild_output(repo=repo),
        "skip_nuget_packages": get_skip_nuget_packages(repo=repo),
        "skip_virtualenvs": get_skip_virtualenvs(repo=repo),
        "skip_generated_migrations": get_skip_generated_migrations(repo=repo),
    }


# L-197: the containment prefix comes from the one rule (path_prefix.py).
_dir_prefix = path_prefix.dir_prefix


def _build_index_filters(
    root: Path,
    *,
    follow_symlinks: bool = False,
    max_size: int = DEFAULT_MAX_FILE_SIZE,
    extra_spec: Optional["pathspec.PathSpec"] = None,
    forced_paths: Optional[set] = None,
    skip_dirs_regex: Optional[re.Pattern] = None,
    check_binary: bool = True,
    check_filename: bool = True,
    respect_cachedir_tag: bool = True,
    skip_msbuild_output: bool = True,
    skip_nuget_packages: bool = True,
    skip_virtualenvs: bool = True,
    skip_generated_migrations: bool = True,
    walked_from: str = "",
) -> _IndexFilters:
    """Bundle pre-computed filter config for ``_should_index_file``.

    ``root`` must already be resolved by the caller.
    """
    root_str = str(root)
    root_prefix = _dir_prefix(root_str)
    return _IndexFilters(
        root=root,
        root_prefix=root_prefix,
        root_str_norm=os.path.normcase(root_str),
        root_prefix_norm=os.path.normcase(root_prefix),
        follow_symlinks=follow_symlinks,
        max_size=max_size,
        extra_spec=extra_spec,
        forced_paths=forced_paths if forced_paths is not None else set(),
        skip_dirs_regex=skip_dirs_regex,
        check_binary=check_binary,
        check_filename=check_filename,
        respect_cachedir_tag=respect_cachedir_tag,
        skip_msbuild_output=skip_msbuild_output,
        skip_nuget_packages=skip_nuget_packages,
        skip_virtualenvs=skip_virtualenvs,
        skip_generated_migrations=skip_generated_migrations,
        walked_from=walked_from,
    )


def _walk_filter_config(
    root: Path,
    *,
    max_size: Optional[int] = None,
    extra_ignore_patterns: Optional[list[str]] = None,
    follow_symlinks: bool = False,
    per_file: bool = False,
    profile_patterns: Optional[list[str]] = None,
) -> _IndexFilters:
    """The filter config the full walk applies under ``root``.

    ONE assembly of the walk's inputs: the size cap, the merged ignore patterns
    (env, global, project ``.jcodemunch.jsonc`` and per-call, issue #300) and the
    skip switches, each read with ``repo=root``. `discover_local_files` uses it,
    and `index_file` uses it with ``per_file=True`` so the skip-directory rules
    that the walk applies by pruning are applied to one path instead (L-142).
    ``forced_paths`` is left empty; the caller decides when the package.json
    scan is worth paying for.
    """
    root = root.resolve()
    repo = str(root)
    # A framework profile's defaults rank BELOW the user's own patterns (#1398).
    effective_extra = get_extra_ignore_patterns(
        extra_ignore_patterns, repo=repo, profile_patterns=profile_patterns
    )
    extra_spec = None
    if effective_extra:
        try:
            extra_spec = ignore_lines.from_lines(effective_extra)
        except Exception:
            logger.debug("Invalid extra_ignore_patterns for %s", repo, exc_info=True)
    return _build_index_filters(
        root=root,
        follow_symlinks=follow_symlinks,
        max_size=get_max_file_size(max_size, repo=repo),
        extra_spec=extra_spec,
        skip_dirs_regex=_build_skip_dirs_regex(repo=repo) if per_file else None,
        check_binary=True,
        check_filename=True,
        **_config_skip_flags(repo),
    )


def git_tracked_paths(root: Path, timeout: float = 20.0) -> Optional[list]:
    """Paths git tracks under ``root``, relative and posix, or None (#1395).

    None means the count could not be taken: not a git work tree, git missing,
    a timeout, or any other failure. A caller must read None as unknown, never
    as an empty tree.
    """
    import subprocess

    try:
        proc = subprocess.run(
            git_read(str(root), "-C", str(root), "ls-files", "-z"), env=git_env(),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("git ls-files failed under %s", root, exc_info=True)
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf-8", "replace")
    return [p for p in raw.split(chr(0)) if p]


def has_indexable_extension(rel_path: str) -> bool:
    """The extension half of `_should_index_file`'s step 11, with no IO."""
    return (
        Path(rel_path).suffix in LANGUAGE_EXTENSIONS
        or get_language_for_path(rel_path) is not None
    )


def indexable_paths(root: Path, rel_paths) -> list:
    """The ``rel_paths`` the indexer would take under ``root`` (#1395).

    Runs `_should_index_file`, the one per-file rule, with the walk's own
    config for ``root`` (skip directories, the project's ignore patterns,
    secrets, extensions, the size cap). The binary sniff is off, so no file is
    read: a tracked binary file has no indexable extension in practice, and a
    caller counting thousands of files should not open each one. Gitignore is
    not applied, because a tracked file is not ignored by definition.
    """
    from dataclasses import replace

    root = Path(root).resolve()
    cfg = replace(_walk_filter_config(root, per_file=True), check_binary=False)
    kept = []
    for rel in rel_paths:
        if leaves_its_folder(rel):
            continue  # a git tree can hold such a name; no checkout here can
        try:
            ok = _should_index_file(root / rel, cfg)[0]
        except Exception:
            # Counted as eligible: dropping it would shrink the denominator and
            # raise the coverage ratio, the direction this count must not err.
            logger.debug("eligibility check failed for %s", rel, exc_info=True)
            ok = True
        if ok:
            kept.append(rel)
    return kept


def _directory_prune_reason(
    name: str,
    parent: str,
    filenames,
    cfg: "_IndexFilters",
    skip_dirs_regex: "re.Pattern",
    gitignore_specs: list,
    root_str: str,
    dotnet_here: Optional[bool] = None,
) -> Optional[str]:
    """Why the walk does not descend into ``parent/name``, or None to descend.

    THE ONE directory rule. Discovery prunes with it, and so does the watcher's
    census (`watcher._watch_directories`), so the census can be neither
    stricter than discovery (an indexed file nobody watches) nor looser (a tree
    polled that nothing indexes; #1163, 96,191 polled entries, 77% in four
    gitignored trees). ``filenames`` is ``parent``'s own entries, already
    walked, which the .NET marker reads with no IO. ``gitignore_specs`` must
    already hold ``parent``'s own `.gitignore`, so a pattern there prunes its
    child directories.

    The order is behaviour-neutral, since a directory matching any rule is
    pruned; cheap string checks run before the rules that cost an open() or a
    stat, and the gitignore rules run last so a directory both rules match
    keeps its historical count.
    """
    if skip_dirs_regex.match(name):
        return "skip_dir"
    path = Path(parent) / name
    if is_linked_worktree(path):
        return "nested_worktree"
    if dotnet_here is None:
        dotnet_here = is_dotnet_project_dir(filenames)
    if cfg.skip_msbuild_output and dotnet_here and is_msbuild_output_directory(name, filenames):
        return "msbuild_output"
    if cfg.respect_cachedir_tag and is_cache_directory(path):
        return "cache_dir"
    if cfg.skip_virtualenvs and is_virtualenv_site_packages_directory(name, parent):
        return "virtualenv"
    if cfg.skip_nuget_packages and is_nuget_packages_directory(name, path):
        return "nuget_packages"
    if cfg.skip_generated_migrations and is_generated_migrations_directory(name, path):
        return "generated_migrations"
    # A directory a `.gitignore` or the extra patterns name, pruned only when
    # the per-file verdict would ignore EVERYTHING below it (#1163).
    # `index_file` and the watcher fast path judge one file at a time; pruning
    # a directory holding a file they accept makes the walk disagree with them
    # (L-142: `index_file` reports success, the next walk deletes the file).
    # A directory match alone is not enough, and two shapes broke it in review:
    # a `!` pattern re-including a file below (`outdir/**` + `!outdir/keep.py`),
    # and `x/*`, which matches `x/sub/` but not `x/sub/a.py`. So the matcher
    # itself is asked about descendants at two depths (`_DESCENDANT_PROBES`),
    # and no spec reaching the directory may hold a negation. The trailing
    # "/" lets a directory-only pattern (`vcpkg/`) match.
    dir_str = os.path.join(parent, name)
    if (
        gitignore_specs
        and not _a_negation_reaches(dir_str, gitignore_specs)
        and all(
            _is_gitignored_fast(dir_str + "/" + probe, gitignore_specs)
            for probe in ("",) + _DESCENDANT_PROBES
        )
    ):
        return "gitignored_dir"
    if cfg.extra_spec is not None and not _spec_has_negation(cfg.extra_spec):
        rel = os.path.relpath(dir_str, root_str).replace("\\", "/")
        if all(cfg.extra_spec.match_file(rel + "/" + probe) for probe in ("",) + _DESCENDANT_PROBES):
            return "extra_ignore_dir"
    return None


# Names no pattern is written against: a file directly below a directory and
# one a level deeper. A pattern that ignores the directory but not these (`x/*`)
# leaves it walked, so the per-file verdict decides each file as before.
_DESCENDANT_PROBES = ("jcm-probe-0", "jcm-probe-0/jcm-probe-1")


def _spec_has_negation(spec) -> bool:
    return any(getattr(p, "include", True) is False for p in spec.patterns)


def _a_negation_reaches(dir_str: str, specs: list) -> bool:
    """Whether any spec whose directory contains ``dir_str`` holds a `!` pattern."""
    norm = os.path.normcase(dir_str + "/")
    for dir_prefix, spec in specs:
        if norm.startswith(os.path.normcase(dir_prefix)) and _spec_has_negation(spec):
            return True
    return False


def _load_dir_gitignore(dirpath: str, filenames, specs: list) -> None:
    """Append ``dirpath``'s own `.gitignore` to ``specs``, as both walks do."""
    if ".gitignore" not in filenames:
        return
    try:
        content = (Path(dirpath) / ".gitignore").read_text(encoding="utf-8", errors="replace")
        spec = ignore_lines.from_lines(content.splitlines())
        specs.append((_dir_prefix(str(Path(dirpath).resolve())), spec))
    except Exception:
        logger.debug("unreadable .gitignore in %s", dirpath, exc_info=True)


def _framework_ignore_patterns(profile) -> list[str]:
    """``profile``'s ignore patterns, which the walk merges into
    ``extra_ignore_patterns``; empty for no profile. The walk detects the
    profile at the index root (the git root after the v1.96 retarget) and
    applies the patterns relative to the walk root; `index_file` does the same.
    """
    if not profile:
        return []
    logger.info(
        "Framework profile '%s' active — adding %d ignore patterns",
        profile.name,
        len(profile.ignore_patterns),
    )
    return list(profile.ignore_patterns)


def profile_ignore_patterns_for(root: Path) -> list[str]:
    """The ignore patterns of the framework profile detected at ``root``.

    The watcher's fast path, `refresh`'s discovery and `index_file` read this;
    the full walk detects the same profile itself, because it also stores it.
    A directory entry of `paths=` is handed the full walk's patterns rather
    than calling this at its own walk root, which after a git-root retarget is
    a subdirectory where no profile is found. A route that skipped the profile
    put files back into an index the full walk had kept them out of. A FILE
    named in `paths=` is the caller's own choice and, like the skip-directory
    rules, the profile does not refuse it.
    """
    return _framework_ignore_patterns(detect_framework(Path(root)))


def _gitignore_specs_on_path(
    root: Path, file_path: Path, memo: Optional[dict] = None
) -> list[tuple[str, "pathspec.PathSpec"]]:
    """The ``.gitignore`` specs the walk from ``root`` holds when it reaches ``file_path``.

    The walk reads the ``.gitignore`` of every directory it descends through,
    root first; for one file that is ``root`` and each directory down to the
    file's parent. ``file_path`` must be under ``root``; both resolved.
    ``memo`` keeps each directory's own spec for a caller asking about many files.
    """
    specs: list[tuple[str, "pathspec.PathSpec"]] = []
    directory = root
    for part in ("",) + file_path.parent.relative_to(root).parts:
        if part:
            directory = directory / part
        if memo is not None and directory in memo:
            own = memo[directory]
        else:
            spec = _load_gitignore(directory)
            own = None if spec is None else (_dir_prefix(str(directory.resolve())), spec)
            if memo is not None:
                memo[directory] = own
        if own is not None:
            specs.append(own)
    return specs


def _should_index_file(
    file_path: Path,
    cfg: _IndexFilters,
    gitignore_specs: Optional[list] = None,
) -> tuple[bool, str, str, Optional[str]]:
    """Single source of truth for per-file index-eligibility checks.

    Used by both ``discover_local_files`` (full walk) and the watcher
    fast path in ``index_folder``. Any new filter added to indexing
    MUST land here so both paths apply it. This invariant is the fix
    for #306 (filter-on-one-path-but-not-the-other, third occurrence
    after v1.95.1 collision guards and v1.96 incremental save merge).

    Returns ``(ok, reason, rel_path, warning)``:
      - ``ok=True``: caller may index. ``rel_path`` is the posix
        relative path; ``warning`` is None.
      - ``ok=False``: caller must skip. ``reason`` is one of the
        ``skip_counts`` keys (``skip_file``, ``symlink``,
        ``symlink_escape``, ``path_traversal``, ``skip_dir``,
        ``nested_worktree``, ``cache_dir``, ``msbuild_output``,
        ``nuget_packages``, ``virtualenv``, ``generated_migrations``, ``gitignore``, ``extra_ignore``, ``secret``,
        ``wrong_extension``, ``too_large``, ``unreadable``, ``binary``).
        ``rel_path`` may
        be empty if rejection happened before path resolution.
        ``warning`` is a user-facing one-liner the caller should
        append to its warnings list for the user-visible rejections
        (``symlink_escape``, ``path_traversal``, ``secret``, ``binary``);
        None otherwise.

    Args:
        file_path: Absolute path to the file (not necessarily resolved).
        cfg: Pre-computed filter configuration.
        gitignore_specs: List of ``(dir_prefix, spec)`` tuples for the
            ``.gitignore`` files in scope. The full walk grows this list
            as it descends; the fast path pre-loads root-level entries.
            Pass None / empty to skip gitignore matching.
    """
    # 1. Filename filter (SKIP_FILES regex — lockfiles, *.pyc, etc.)
    if cfg.check_filename and SKIP_FILES_REGEX.search(file_path.name):
        return False, "skip_file", "", None

    # 2. Symlink protection
    is_symlink = file_path.is_symlink()
    if is_symlink and not cfg.follow_symlinks:
        return False, "symlink", "", None

    # 3. Symlink escape (only relevant when follow_symlinks=True)
    if is_symlink and is_symlink_escape(cfg.root, file_path):
        return False, "symlink_escape", "", f"Skipped symlink escape: {file_path}"

    # 4. Resolve once
    try:
        resolved = file_path.resolve()
    except OSError:
        return False, "unreadable", "", None
    resolved_str = str(resolved)
    resolved_norm = os.path.normcase(resolved_str)

    # 5. Path traversal — resolved path must be under root
    # 6. Relative path (posix-style)
    if resolved_norm == cfg.root_str_norm:
        rel_path = ""
    elif resolved_norm.startswith(cfg.root_prefix_norm):
        rel_path = resolved_str[len(cfg.root_prefix):].replace("\\", "/")
    else:
        rel_path = path_prefix.below_on_disk(resolved_str, str(cfg.root))
        if rel_path is None:
            return False, "path_traversal", "", f"Skipped path traversal: {file_path}"
    if not rel_path:
        # The file resolved to the root itself — degenerate case.
        return False, "unreadable", "", None

    # 7. Skipped-directory check. The full-walk caller prunes these
    # via ``os.walk``'s ``dirnames`` mutation so files there never
    # reach the helper; passing ``skip_dirs_regex=None`` keeps that
    # path's behaviour identical. The fast-path caller relies on
    # this check because watchfiles can emit events for files under
    # build / cache directories.
    #
    # A subfolder's walk starts at that subfolder, so the rules here and in 9
    # are asked of the path below it: `index_folder(<repo>/build/app)` indexes
    # its files, and an edit to one must not be refused for `build`.
    below = rel_path
    if cfg.walked_from and os.path.normcase(rel_path).startswith(os.path.normcase(cfg.walked_from)):
        below = rel_path[len(cfg.walked_from):]
    if cfg.skip_dirs_regex is not None:
        ancestor = cfg.root / cfg.walked_from
        for part in below.split("/")[:-1]:  # exclude the filename itself
            if cfg.skip_dirs_regex.match(part):
                return False, "skip_dir", rel_path, None
            # Mirror the full walk's nested-worktree pruning (#372) so a
            # watchfiles event for a file inside `.claude/worktrees/<x>`
            # never lands in the parent index via the fast path.
            ancestor = ancestor / part
            if is_linked_worktree(ancestor):
                return False, "nested_worktree", rel_path, None
            # CACHEDIR.TAG on the fast path. The full walk prunes these in
            # `os.walk`'s dirnames and never reaches here, exactly like the two
            # checks above; this branch exists so a watchfiles event for a file
            # that appeared inside a tagged cache does not enter the index by
            # the back door. Third entry point, same rule as #429.
            if cfg.respect_cachedir_tag and is_cache_directory(ancestor):
                return False, "cache_dir", rel_path, None
            # MSBuild output and NuGet restore trees, same third-entry-point rule.
            # Both are name-gated inside the predicate, so a component that is not
            # called `obj`/`bin`/`packages` costs one string compare and no IO.
            if cfg.skip_msbuild_output and is_msbuild_output_path(ancestor):
                return False, "msbuild_output", rel_path, None
            # A Python virtualenv's installed packages (`site-packages` under a root
            # whose `pyvenv.cfg` proves it, L-206); name-gated, so other components
            # cost one string compare. Same order as the walk.
            if cfg.skip_virtualenvs and is_virtualenv_site_packages_directory(
                ancestor.name, ancestor.parent
            ):
                return False, "virtualenv", rel_path, None
            if cfg.skip_nuget_packages and is_nuget_packages_directory(
                ancestor.name, ancestor
            ):
                return False, "nuget_packages", rel_path, None
            if cfg.skip_generated_migrations and is_generated_migrations_directory(
                ancestor.name, ancestor
            ):
                return False, "generated_migrations", rel_path, None

    # 8. Gitignore (string-prefix specs, walk-order)
    if gitignore_specs and _is_gitignored_fast(resolved_str, gitignore_specs):
        return False, "gitignore", rel_path, None

    # 9. Extra ignore patterns
    if cfg.extra_spec is not None and cfg.extra_spec.match_file(below):
        return False, "extra_ignore", rel_path, None

    # 10. Secret-file detection
    if is_secret_file(rel_path, repo=str(cfg.root)):
        return False, "secret", rel_path, f"Skipped secret file: {rel_path}"

    # 11. Extension filter
    ext = file_path.suffix
    if ext not in LANGUAGE_EXTENSIONS and get_language_for_path(str(file_path)) is None:
        return False, "wrong_extension", rel_path, None

    # 12. Size cap (with package.json forced-path exemption)
    try:
        size = file_path.stat().st_size
    except OSError:
        return False, "unreadable", rel_path, None
    # ⚠ normcase, not the raw string: on Windows the SAME file resolves to
    # strings that differ by drive-letter case or 8.3 short form, and a raw
    # `in` test silently voids the #25 size-cap exemption. The gitignore check
    # a few lines up already normalises for exactly this reason; this one did
    # not, and CI on windows-latest caught it where a local Windows run did not.
    if size > cfg.max_size and resolved_norm not in cfg.forced_paths:
        return False, "too_large", rel_path, None

    # 13. Binary detection (opt-out for callers that read the file separately)
    try:
        if cfg.check_binary and is_binary_file(file_path, raise_on_error=True):
            return False, "binary", rel_path, f"Skipped binary file: {rel_path}"
    except OSError:
        return False, "unreadable", rel_path, None

    return True, "", rel_path, None


class _CarriedSymbol:
    """Attribute-access wrapper around a serialized symbol dict.

    The save path expects ``Symbol``-like attribute access (`.id`, `.file`,
    `.line`, etc.); carried-over symbols arrive as dicts pulled from a
    loaded ``CodeIndex``.  This wrapper preserves the dict's values
    without re-parsing source.
    """

    __slots__ = ("_d",)

    def __init__(self, d: dict) -> None:
        self._d = d

    def __getattr__(self, name: str):
        try:
            return self._d[name]
        except KeyError:
            # Defaults that match Symbol dataclass field types.
            if name in ("decorators", "keywords", "call_references"):
                return []
            if name in ("line", "end_line", "byte_offset", "byte_length",
                         "cyclomatic", "max_nesting", "param_count"):
                return 0
            return ""


def _file_outside_walk_prefix(file_path: str, walk_prefix: str) -> bool:
    """Return True when ``file_path`` is *not* under ``walk_prefix``.

    ``walk_prefix`` is git-root-relative (e.g. ``"packages"``).  An empty
    prefix means the walk covered the entire git root, in which case
    nothing is outside it.
    """
    if not walk_prefix:
        return False
    if file_path == walk_prefix:
        return False
    return not file_path.startswith(walk_prefix + "/")


def _stored_outside_walk(existing_index, walk_prefix: str) -> set[str]:
    """Stored files outside a subfolder walk, which keeps them as they are.

    A coverage write builds its ``present`` set from what this walk saw, so a
    parse failure recorded for a sibling subfolder of a git-identity index
    was dropped there, and a later walk recorded ``complete: True`` over a
    file nobody had parsed again (Codex review on #1567).
    """
    if not walk_prefix:
        return set()
    stored = getattr(existing_index, "source_files", None) or []
    return {fp for fp in stored if _file_outside_walk_prefix(fp, walk_prefix)}


def _merge_subdir_into_existing(
    existing,  # CodeIndex
    walk_prefix: str,
    new_source_files: list[str],
    new_symbols,  # list[Symbol]
    new_file_hashes: dict,
    new_file_summaries: dict,
    new_file_languages: dict,
    new_file_mtimes: dict,
    new_file_imports: dict,
    new_context_metadata: dict,
    new_pkg_names: list[str],
    keep: Optional[set] = None,
    carry_outside_prefix: bool = True,
) -> dict:
    """Merge a fresh subdir walk into an existing v1.96 index.

    Files in ``existing`` outside ``walk_prefix`` carry over unchanged;
    everything else is replaced by the fresh walk.  Returns a dict with
    the merged state, suitable for splat into ``save_index`` keyword args.

    ``keep`` names stored files that also carry over although they are inside
    the walk: the files this walk's file cap cut. ``carry_outside_prefix=False``
    carries only those, for a full save that is not a subdir merge.
    """
    _keep = set(keep or ())
    carry_files = [
        f for f in existing.source_files
        if (carry_outside_prefix and _file_outside_walk_prefix(f, walk_prefix))
        or f in _keep
    ]
    carry_set = set(carry_files)

    merged_source_files = sorted(set(carry_files) | set(new_source_files))

    new_file_set = set(s.file for s in new_symbols)
    carried_symbols = [
        _CarriedSymbol(s) for s in existing.symbols
        if s.get("file") in carry_set and s.get("file") not in new_file_set
    ]

    def _carry_dict(d: dict) -> dict:
        return {k: v for k, v in (d or {}).items() if k in carry_set}

    merged_file_hashes = {**_carry_dict(existing.file_hashes), **new_file_hashes}
    merged_file_summaries = {**_carry_dict(existing.file_summaries), **new_file_summaries}
    merged_file_languages = {**_carry_dict(existing.file_languages), **new_file_languages}
    merged_file_mtimes = {**_carry_dict(existing.file_mtimes), **new_file_mtimes}
    merged_imports = {**_carry_dict(existing.imports or {}), **(new_file_imports or {})}

    # Recompute language counts from the merged file_languages map.
    merged_languages: dict[str, int] = {}
    for lang in merged_file_languages.values():
        merged_languages[lang] = merged_languages.get(lang, 0) + 1

    # Context metadata: shallow overlay (new keys win).  Provider-specific
    # data that's per-file inside walk_prefix may be lost on overlap; an
    # acceptable trade for v1.96 MVP.  Revisit if specific providers
    # surface bugs.
    merged_context_metadata = {**(existing.context_metadata or {}), **(new_context_metadata or {})}

    # Package names: union (manifest files in either subdir contribute).
    merged_pkg_names = sorted(set((existing.package_names or []) + (new_pkg_names or [])))

    # source_roots: a full-root walk (walk_prefix == "") supersedes every
    # earlier subdir slice — the new walk covers everything, so subdir
    # markers are no longer meaningful.  Any other prefix is appended to
    # the existing list, deduped, sorted.
    if walk_prefix == "":
        merged_source_roots: list[str] = [""]
    else:
        # An index without markers is a whole one, as every reader takes it.
        existing_roots = list(existing.source_roots or [""])
        if walk_prefix not in existing_roots:
            existing_roots.append(walk_prefix)
        merged_source_roots = sorted(set(existing_roots))

    return {
        "source_files": merged_source_files,
        "symbols": carried_symbols,  # caller appends new symbols to this
        "file_hashes": merged_file_hashes,
        "file_summaries": merged_file_summaries,
        "file_languages": merged_file_languages,
        "file_mtimes": merged_file_mtimes,
        # ⚠⚠ The checks refuse while a file is marked as GitHub's; a run that
        # did not read that file must not take the mark away.
        "file_blob_shas": {
            f: sha for f, sha in (existing.file_blob_shas or {}).items() if f in carry_set and f not in new_file_hashes
        },
        "imports": merged_imports,
        "languages": merged_languages,
        "context_metadata": merged_context_metadata,
        "package_names": merged_pkg_names,
        "source_roots": merged_source_roots,
    }


def _resolve_repo_identity(
    folder_path: Path,
    mode: str = "config",
    store: Optional[IndexStore] = None,
) -> tuple[str, str, str]:
    """Resolve the storage identity for an indexing run.

    Returns ``(owner, repo_name, git_root)``.  ``git_root`` is the
    absolute path of the enclosing git working tree when one was detected
    and used for the identity, else the empty string.

    v1.95.0 (#288): when the path resolves into a git working tree and
    the ``git_root_identity`` config knob is on (default), the identity
    comes from ``git remote get-url origin`` so a clone of
    ``elastic/kibana`` indexes as ``elastic/kibana`` regardless of the
    local folder name — matching what ``index_repo elastic/kibana``
    would produce.  Falls back to ``("local", git-root-basename)`` for
    git roots with no configured remote, and to today's
    basename-plus-hash form when no ``.git`` is found anywhere up the
    tree or when the knob is off.
    """
    decision = resolve_index_identity(str(folder_path), mode=mode, store=store)
    return decision.owner, decision.name, decision.git_root


from ._indexing_pipeline import (
    file_languages_for_paths as _file_languages_for_paths,
    language_counts as _language_counts,
    complete_file_summaries as _complete_file_summaries,
    parse_and_prepare_incremental,
    parse_immediate,
    stored_summary_map as _stored_summary_map,
    summarize_with_kept as _summarize_with_kept,
    summary_report_fields as _summary_report_fields,
)
from ._utils import (
    PARSER_UPGRADE_WARNING,
    describe_unloadable_index,
    needs_parser_upgrade as _needs_parser_upgrade,
    racket_reparse_reason as _racket_reparse_reason,
    size_cap_warning as _size_cap_warning,
    stamp_incremental_outcome as _stamp_incremental_outcome,
)
from .package_registry import extract_package_names as _extract_package_names


# Watcher fast-path enrichment (audit W1). Discovering context providers runs
# each provider's detect()/load() — a `git log` or a tree walk, ~hundreds of ms.
# Per-symbol enrich_symbols() is cheap dict lookups. Providers don't change
# between file edits, so the discovered set from the initial full index is cached
# per folder and reused on subsequent watched edits, letting changed symbols keep
# their ecosystem_context / provider keywords without re-running discovery.
_PROVIDER_CACHE: dict[str, list] = {}


# Providers skipped on the most recent discovery, per folder. Discovery happens
# deep inside the index run, far from the response builder, and a provider that
# blew its budget is a KNOWN gap in the context this index carries — reporting
# it is the difference between "indexed" and "indexed, minus express".
_PROVIDER_SKIPS: dict[str, list] = {}


def _resolve_active_providers(folder_path: Path, context_providers: bool) -> list:
    """Discover the active, config-gated context providers for a folder."""
    enabled = context_providers and _config.get(
        "context_providers", True, repo=str(folder_path)
    )
    skipped: list = []
    active = discover_providers(folder_path, skipped=skipped) if enabled else []
    _PROVIDER_SKIPS[str(folder_path)] = skipped
    # Gate the SQL-dependent dbt provider when SQL is disabled for this repo.
    if active and not _config.is_language_enabled("sql", repo=str(folder_path)):
        active = [p for p in active if p.name != "dbt"]
    return active


# L-190: a provider the budget cut leaves its context off the stored symbols.
# The index records it under PROVIDERS_CUT_KEY, and the next full pass over the
# whole tree re-parses every file to run it again. A pass that re-reads only
# part of the tree (`paths=`, a watched edit, `index_file`, a subdir walk, a
# branch delta) keeps the record; `incremental_save` carries it for every
# delta writer.


def _provider_cut_names(folder_path: Path) -> list[str]:
    """Providers the budget cut on this process's latest discovery for the folder."""
    skips = _PROVIDER_SKIPS.get(str(folder_path)) or []
    return sorted({
        str(s["provider"]) for s in skips
        if s.get("reason") == "budget_exceeded" and s.get("provider")
    })


def _with_detected_profile(meta: Optional[dict], profile) -> Optional[dict]:
    """Add the framework profile this pass detected to its context metadata.

    ``incremental_save`` merges the dict over the stored metadata (L-442), so
    a key left out keeps its stored value; this adds the profile so a framework
    detected since the last full pass is stored too. A ``None`` profile adds
    nothing and so keeps the stored one: ``detect_framework`` also answers
    ``None`` when it could not read a manifest, so ``None`` is not proof the
    framework left, and removing the profile would make its routes and pages
    read dead.
    """
    if not profile:
        return meta
    return {**(meta or {}), **profile_to_meta(profile)}


def _stored_provider_cut(index) -> list[str]:
    """Providers an index records as cut; [] for none or an unreadable value."""
    meta = getattr(index, "context_metadata", None) or {}
    value = meta.get(PROVIDERS_CUT_KEY) if isinstance(meta, dict) else None
    return sorted({str(v) for v in value}) if isinstance(value, list) else []


def _stamp_provider_cut(
    meta: Optional[dict], cut: list[str], existing, *, carry_existing: bool
) -> Optional[dict]:
    """Return context metadata that records `cut`, clearing a stored cut it ends.

    An incremental save REPLACES `context_metadata` when given a dict and keeps
    the stored one when given None, so a pass with no provider metadata of its
    own starts from the stored dict (`carry_existing`) rather than wiping it. A
    full save starts from nothing, as it always has.
    """
    if not cut and not _stored_provider_cut(existing):
        return meta
    if meta is not None:
        out = dict(meta)
    elif carry_existing:
        out = dict(getattr(existing, "context_metadata", None) or {})
    else:
        out = {}
    if cut:
        out[PROVIDERS_CUT_KEY] = sorted(cut)
        return out
    # A healed record leaves no empty key behind; a full save starting from
    # nothing goes back to None, as it was before any cut.
    out.pop(PROVIDERS_CUT_KEY, None)
    return out if (out or meta is not None or carry_existing) else None


def _attach_provider_skips(result: dict, folder_path: Path) -> None:
    """Surface budget-skipped / failed context providers on an index result."""
    skips = _PROVIDER_SKIPS.get(str(folder_path)) or []
    if not isinstance(result, dict) or not skips:
        return
    result["providers_skipped"] = skips
    for skip in skips:
        if skip.get("reason") == "budget_exceeded":
            result.setdefault("warnings", []).append(
                f"Context provider '{skip['provider']}' exceeded its "
                f"{skip.get('budget_seconds')}s budget after "
                f"{skip.get('seconds')}s and was skipped. Symbols are indexed but "
                f"carry no {skip['provider']} context, and its import edges "
                f"(route mounts, template renders) are missing from the graph. "
                f"The index records the cut, and the next index_folder re-parses "
                f"every file so the provider runs again. "
                f"Raise JCODEMUNCH_PROVIDER_BUDGET_SECONDS to let it finish, or "
                f"set context_providers=false to stop paying for it."
            )
        else:
            result.setdefault("warnings", []).append(
                f"Context provider '{skip['provider']}' failed: "
                f"{skip.get('error')}. Symbols are indexed but carry no "
                f"{skip['provider']} context."
            )


def _cache_active_providers(folder_path: Path, providers: list) -> None:
    """Remember a folder's providers for the watcher fast path (audit W1)."""
    _PROVIDER_CACHE[str(folder_path)] = providers


def _fast_path_providers(folder_path: Path, context_providers: bool) -> list:
    """Providers for a watched edit: reuse the initial full-index detection,
    discovering once on a cache miss (e.g. first fast cycle after a restart)."""
    cached = _PROVIDER_CACHE.get(str(folder_path))
    if cached is not None:
        return cached
    providers = _resolve_active_providers(folder_path, context_providers)
    _cache_active_providers(folder_path, providers)
    return providers


def _attach_hash_delta(
    result: dict,
    changed_paths: Optional[list],
    subset_hashes: dict,
    deleted_files,
) -> None:
    """Publish the hashes this run actually STORED, for a watcher-driven call.

    ⚠⚠ The watcher used to answer "what is the new hash?" by loading the WHOLE
    index after every single-file edit, hydrating every symbol to read a dict
    of strings. **In the steady state that is nearly free and the first version
    of this docstring was WRONG to claim otherwise**: `incremental_save` keeps
    the LRU entry coherent, so the reload measures 0.001 s, not the 0.36 s a
    cold load costs. Measured, after asserting the opposite (#557).

    ⚠⚠ What it removes is a CLIFF, not a per-event cost, and the cliff is
    reachable by a setting we ship. `JCODEMUNCH_INDEX_CACHE_TTL` evicts an
    index that has sat unused -- and a watcher is idle between edits BY
    DEFINITION, so with the TTL set every edit pays a cold hydration. Measured
    at TTL=1 with a 1.5 s gap between edits: **0.001 s -> 0.19 s per event on
    15,075 symbols**, and #370 measured cold hydration of a 665k-symbol index
    at 7.5-11.4 MINUTES. The same happens whenever anything else moves the .db
    mtime between the save and the read (a second server instance, the
    embedding store, `refresh`). Reading what we already computed depends on
    none of that.

    ⚠ It cannot be answered by re-reading the file either, and that is why the
    full reload was there: between our read and the watcher's the file can
    change again, so the cache records a hash for content nobody indexed and
    the NEXT edit is skipped as unchanged (T6). Returning what we stored has
    neither problem -- there is no second read to race with.

    ⚠⚠ Emitted ONLY when `changed_paths` was supplied. `index_folder` is an MCP
    tool and this dict is unbounded in the size of the change set; a full walk
    would put every hash in the repository on the wire, against a response cap
    that refuses rather than truncates (JCODEMUNCH_RESPONSE_MAX_BYTES). The
    watcher is the only caller that passes `changed_paths`, so the tool's
    response is unchanged byte for byte.

    ⚠ ABSENT and EMPTY mean different things and the consumer must keep them
    apart: absent is "this run cannot tell you" (fall back to a full reload),
    empty is "nothing moved". Same UNKNOWN-is-not-False rule as `has_any()`.
    """
    if changed_paths is None:
        return
    result["file_hashes_delta"] = dict(subset_hashes)
    result["file_hashes_removed"] = sorted(deleted_files or [])


def _watcher_change_parts(item) -> tuple[str, str, str]:
    """``(change_type, absolute_path, old_hash)`` of one watcher change.

    Accepts a ``WatcherChange`` and the documented legacy tuples
    ``(change_type, path)`` and ``(change_type, path, old_hash)``.
    """
    if isinstance(item, WatcherChange):
        return item.change_type, item.path, item.old_hash
    return item[0], item[1], (item[2] if len(item) > 2 else "")


def _rel_to_root(abs_path: Path, root: Path) -> Optional[str]:
    """Root-relative posix path for a watcher change, or None if genuinely outside.

    ⚠ The naive `abs_path.relative_to(root)` raises ValueError whenever the two
    spell the same location differently, and the call sites answered that with a
    bare `continue` — so the change was **silently dropped, with no warning and
    no skip counter**. On Windows that is not hypothetical: a path can arrive in
    8.3 short form (`C:\\Users\\RUNNER~1\\...`) while the root is the long form
    (`C:\\Users\\runneradmin\\...`), or differ only by drive-letter case. A
    watcher emitting either would stop reindexing and say nothing.

    Tries the literal comparison first (cheap, and the overwhelmingly common
    case), then falls back to resolved + normcased forms before concluding the
    path is actually outside the root.
    """
    try:
        return abs_path.relative_to(root).as_posix()
    except ValueError:
        pass
    try:
        resolved = abs_path.resolve()
        root_resolved = root.resolve()
        try:
            return resolved.relative_to(root_resolved).as_posix()
        except ValueError:
            pass
        # Last resort: normcase both (Windows drive-letter/short-name casing).
        r_norm = os.path.normcase(str(root_resolved))
        p_norm = os.path.normcase(str(resolved))
        prefix = _dir_prefix(r_norm)
        if p_norm.startswith(prefix):
            return str(resolved)[len(prefix):].replace("\\", "/")
        return path_prefix.below_on_disk(str(resolved), str(root_resolved))
    except OSError:
        pass
    return None


def _resolvable(p: Path) -> bool:
    try:
        p.resolve()
    except (OSError, RuntimeError):
        return False
    return True


def _unreadable_files(
    unreadable_paths, unreadable_dirs, root: Path, changed_paths, listed: bool,
) -> tuple[set[str], tuple[str, ...], list[str]]:
    """What discovery could not read, as ``(files, dirs, named)``.

    ``files`` are root-relative keys and ``dirs`` are ``dir/`` keys: their
    stored rows stay, and both go in the unreadable record
    (`UNREADABLE_FILES_KEY`). ``named`` are the absolute paths of the files
    the caller asked about, for ``unread_files``: the watcher keeps its retry
    for them and ``refresh`` does not stamp. A ``paths=`` call names every
    unreadable file and directory; otherwise each watcher change that is
    unreadable, or under an unreadable directory, is named, except a deletion
    that a stat proves (`_confirmed_gone`). A file
    that cannot resolve (a symlink loop) is recorded but not named, because
    no retry repairs it.
    """
    by_rel: dict[str, Path] = {}
    for p in unreadable_paths:
        rel = _rel_to_root(p, root)
        if rel is not None:
            by_rel[rel] = p
    dir_paths: dict[str, Path] = {}
    for d in unreadable_dirs:
        rel = _rel_to_root(d, root)
        if rel not in (None, "", "."):
            dir_paths[rel.rstrip("/") + "/"] = d
    dirs = tuple(sorted(dir_paths))
    retry = {rel: p for rel, p in by_rel.items() if _resolvable(p)}
    if listed:
        named = {str(p) for p in retry.values()} | {str(d) for d in dir_paths.values()}
    else:
        named = set()
        for change in changed_paths or ():
            ctype, cpath, _ = _watcher_change_parts(change)
            # A deletion is pending only while no stat can prove it.
            gone = ctype == "deleted" and _confirmed_gone(Path(cpath))
            rel = None if gone else _rel_to_root(Path(cpath), root)
            if rel in retry:
                named.add(str(retry[rel]))
            elif rel and dirs and (rel + "/").startswith(dirs):
                named.add(str(cpath))
            if rel not in (None, "", "."):
                # A changed directory (a moved-in tree sends 1 event) names
                # what under it could not be read. The root event (a rescan,
                # or a full retry) names nothing by itself: the watcher names
                # the files of its failed batches (`_retry_files`) beside it,
                # so a file that stays locked with no edit pending keeps its
                # record but does not hold the watcher in a retry.
                below = rel + "/"
                named.update(str(p) for r, p in retry.items() if r.startswith(below))
                named.update(str(d) for k, d in dir_paths.items() if k.startswith(below))
    return set(by_rel), dirs, sorted(named)


def _root_unlisted(unreadable_dirs, root: Path) -> bool:
    """Could discovery not list the index root itself?

    The record cannot scope the root (`_unreadable_files` drops it), so a
    call that went on would read every stored file as gone: a `paths=["."]`
    call deleted them all (Codex review on #1567). The caller refuses.
    """
    return any(_rel_to_root(d, root) in ("", ".") for d in unreadable_dirs or ())


def _listed_dir_scopes(requested_rels, walk_prefix: str, root: Path, failed_dirs) -> tuple[str, ...]:
    """The directories a ``paths=`` call listed and read, as record scopes.

    Each is a ``dir/`` key ("" for the root): the call enumerated it, so the
    unreadable entries inside it are replaced by what the call could not read
    (`_store_parse_failures`). A listed directory that could not be listed
    itself, or that sits under one, is not a scope: nothing inside it was
    verified.
    """
    failed = tuple(failed_dirs or ())
    scopes = []
    for rel in _listed_in_index_terms(requested_rels, walk_prefix):
        key = f"{rel.rstrip('/')}/" if rel else ""
        if (root / rel).is_dir() and not (key and failed and key.startswith(failed)):
            scopes.append(key)
    return tuple(scopes)


def _moved_mtimes(file_mtimes: dict) -> dict:
    """``file_mtimes`` with every mtime marked as moved.

    Change detection then hashes every file, so a row kept unread under an
    unreadable count with no names (`UNREADABLE_UNNAMED_KEY`) is compared
    with the disk even when a replacement kept its mtime. The real mtimes are
    stored afterwards.
    """
    return {fp: -1 for fp in file_mtimes}


def _hash_uncached(rel_path_map: dict):
    """A hash function for change detection that keeps no content.

    Used when every file is hashed (`_moved_mtimes`): caching the content of
    every file of a large repository would hold the whole tree in memory. A
    changed file is read again for its parse. A file that cannot be read
    hashes to "", so it reads as changed and its read failure is recorded.
    """
    def _hash(rel_path: str) -> str:
        try:
            with open(rel_path_map[rel_path], "r", encoding="utf-8", errors="replace", newline="") as f:
                return _file_hash(f.read())
        except OSError:
            return ""

    return _hash


def _unreadable_event(reason: str, rel_path: str, abs_path: Path) -> list[str]:
    """The watcher fast path's ``unread_files`` entry for a refused event.

    A stat or binary sniff that failed is not a verdict on the file. An
    ``unreadable`` with no ``rel_path`` failed to resolve (a symlink loop),
    which no retry can repair, so it names nothing.
    """
    return [str(abs_path)] if reason == "unreadable" and rel_path else []


#: Most ``unread_files`` entries an MCP ``index_folder`` response carries.
#: A root walk or a ``paths=`` call can name every unreadable file in scope.
UNREAD_FILES_CAP = 20


def bound_unread_files(result: dict, cap: int = UNREAD_FILES_CAP) -> dict:
    """Cap ``unread_files`` for the MCP response, in place, and return ``result``.

    Applied at the tool boundary only: the watcher and ``refresh`` call
    `index_folder` directly and need every name to keep their retry. A
    response that names any file also carries ``unread_files_total`` and
    ``unread_files_truncated``, so a shortened list is never read as whole.
    """
    unread = result.get("unread_files") if isinstance(result, dict) else None
    if unread:
        result["unread_files_total"] = len(unread)
        result["unread_files_truncated"] = len(unread) > cap
        result["unread_files"] = list(unread[:cap])
    return result


def _scan_package_json_forced_paths(folder_path: Path) -> set[str]:
    """Pre-scan ``package.json`` files under ``folder_path`` to collect the
    absolute paths of files referenced by ``main``/``module``/``exports``/
    ``bin``. These paths are exempted from the per-file size cap during
    indexing so a JS library's own entry point can never be silently
    skipped for being too large (issue #25 / lodash 4.x: ``lodash.js`` is
    548 KB and was excluded by the 500 KB default cap, leaving the package
    invisible to dead-code analysis).
    """
    import json as _json
    forced: set[str] = set()
    try:
        # Pruned walk, not rglob: rglob descends into node_modules and can only
        # discard it afterwards, so the "skip nested node_modules" filter this
        # replaces still paid to enumerate the whole dependency tree.
        # Skip set is exactly node_modules, matching the filter this replaces —
        # a manifest under dist/ or build/ still counts, as it always has.
        for pkg, _rel in iter_source_files(
            folder_path, {".json"}, skip_dirs=frozenset({"node_modules"})
        ):
            if pkg.name != "package.json":
                continue
            try:
                content = pkg.read_text(encoding="utf-8", errors="replace")
                data = _json.loads(content)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            candidates: list[str] = []
            for key in ("main", "module", "browser"):
                v = data.get(key)
                if isinstance(v, str):
                    candidates.append(v)
            exports = data.get("exports")
            if isinstance(exports, str):
                candidates.append(exports)
            elif isinstance(exports, dict):
                def _walk_exports(node):
                    if isinstance(node, str):
                        candidates.append(node)
                    elif isinstance(node, dict):
                        for v in node.values():
                            _walk_exports(v)
                _walk_exports(exports)
            bins = data.get("bin")
            if isinstance(bins, str):
                candidates.append(bins)
            elif isinstance(bins, dict):
                candidates.extend(v for v in bins.values()
                                  if isinstance(v, str))
            pkg_dir = pkg.parent
            for cand in candidates:
                cand = cand.lstrip("./")
                target = join_local(pkg_dir, cand)
                if target is None:
                    continue
                target = target.resolve()
                # If extension-less, try common JS/TS extensions and index
                # variants so we resolve to a concrete file on disk.
                if target.is_file():
                    forced.add(os.path.normcase(str(target)))
                    continue
                for ext in (".js", ".ts", ".mjs", ".cjs", ".mts", ".cts",
                            ".jsx", ".tsx"):
                    trial = pkg_dir / f"{cand}{ext}"
                    if trial.is_file():
                        forced.add(os.path.normcase(str(trial.resolve())))
                        break
                else:
                    for sub in ("/index.js", "/index.ts", "/index.mjs",
                                "/index.cjs"):
                        trial = pkg_dir / f"{cand}{sub}"
                        if trial.is_file():
                            forced.add(os.path.normcase(str(trial.resolve())))
                            break
    except OSError:
        pass
    return forced


def _refresh_git_head_if_advanced(store, owner, name, folder_path, stored_head):
    """On a no-change incremental run, advance the index's stored ``git_head``
    if live HEAD has moved (#330).

    ``FreshnessProbe`` flags every result ``stale_index`` when the stored index
    SHA differs from live HEAD. A commit that changes only non-indexed files (or
    otherwise leaves indexed content unchanged) advances HEAD while the
    no-change return paths in ``index_folder`` never updated the stored SHA, so
    retrieval kept reporting otherwise-current symbols as stale even right after
    a successful "No changes detected" run.

    Writes a metadata-only delta (empty changed/new/deleted) that just refreshes
    ``git_head`` + ``indexed_at``. Best-effort: any failure is swallowed so a
    no-change run never hard-fails on the freshness-metadata refresh. Returns the
    new head when written, else ``""``.
    """
    try:
        current_head = _get_git_head(folder_path) or ""
    except Exception:
        logger.debug("git_head probe failed for %s/%s", owner, name, exc_info=True)
        return ""
    if not current_head or current_head == (stored_head or ""):
        return ""
    try:
        store.incremental_save(
            owner=owner, name=name,
            changed_files=[], new_files=[], deleted_files=[],
            new_symbols=[], raw_files={},
            git_head=current_head,
        )
        return current_head
    except Exception:
        logger.debug("git_head metadata refresh failed for %s/%s", owner, name, exc_info=True)
        return ""


def _explicit_path_is_gitignored(walk_root: Path, file_path: Path, cache: Optional[dict] = None) -> bool:
    """Is ``file_path`` excluded by a .gitignore between ``walk_root`` and it?

    ``cache`` maps a directory to its chain, so a long list of files in a few
    directories reads each .gitignore once.
    """
    parent = file_path.parent
    if cache is not None and parent in cache:
        specs = cache[parent]
    else:
        try:
            specs = _gitignore_specs_on_path(walk_root, file_path)
        except ValueError:
            return False
        if cache is not None:
            cache[parent] = specs
    return bool(specs) and _is_gitignored_fast(str(file_path), specs)


def ignored_event_predicate(folder_path: str, extra_ignore_patterns: Optional[list] = None):
    """(#1581) A predicate for watch events this folder's walk is sure to skip.

    Returns ``is_ignored(path) -> bool`` for an added or modified path
    spelled under ``folder_path``. The watcher drops such events before it
    starts a pass; before this every one ran a pass that then skipped them.
    Build one per batch: it reads the rules as they are now, so an edit to a
    .gitignore or to the project's ignore patterns holds from the next batch.

    True only where every way this folder can be walked skips the path. A
    wrong True leaves an edit unindexed and a wrong False costs one pass, so
    each rule is the narrower of what the walk might apply:

    - The .gitignore chain starts at the watched folder. A walk in git
      identity starts it at the git root above (#1563), which can only add
      rules, so the files from here down are applied by every walk.
    - The ignore patterns come from `_walk_filter_config`, the walk's own
      assembly (env, global, project, per-call), without a framework profile,
      whose detection root depends on the identity the walk resolves. They
      are matched relative to the watched folder, so they are applied only
      when no git root sits above it, where every walk is rooted here.
    - Never true for the root, a `.gitignore` file (it decides what is
      ignored) or a path outside ``folder_path``. Deletions are not asked:
      a file indexed before its rule existed must still leave the index.
    """
    root_spelling = Path(folder_path)
    root = root_spelling.resolve()
    extra_spec = None
    try:
        from ..storage.git_root import _find_git_root

        git_root = _find_git_root(root)
        rooted_here = git_root is None or git_root.resolve() == root
    except (OSError, ValueError):
        logger.debug("git root above %s not read", root, exc_info=True)
        rooted_here = False
    if rooted_here:
        # The project file as it is now, as `index_folder` reads it per call
        # (hash-guarded, so an unchanged file costs one read).
        _config.load_project_config(str(root))
        extra_spec = _walk_filter_config(root, extra_ignore_patterns=extra_ignore_patterns).extra_spec
    chain_cache: dict = {}

    def is_ignored(path: str) -> bool:
        try:
            rel = Path(path).relative_to(root_spelling)
        except ValueError:
            return False
        if rel == Path(".") or rel.name == ".gitignore":
            return False
        is_dir = os.path.isdir(path)
        if extra_spec is not None and extra_spec.match_file(rel.as_posix() + ("/" if is_dir else "")):
            return True
        resolved = root / rel
        specs = chain_cache.get(resolved.parent)
        if specs is None:
            try:
                specs = _gitignore_specs_on_path(root, resolved)
            except (OSError, ValueError):
                logger.debug("gitignore chain for %s not read", resolved, exc_info=True)
                specs = []
            chain_cache[resolved.parent] = specs
        return bool(specs) and _is_gitignored_fast(str(resolved) + (os.sep if is_dir else ""), specs)

    return is_ignored


def _listed_in_index_terms(requested_rels, walk_prefix: str) -> list:
    """Listed `paths=` entries as stored (git-root-relative) paths (#1397).

    ``requested_rels`` are relative to the walked folder and the index keys
    files from the git root, so a subdir walk's entries need its prefix. The
    walked root (``""`` or ``"."``) maps to the prefix itself, and at the git
    root to ``""``, which covers every stored file.

    THE one mapping: the #333 deletion rescope and the full save's keep set
    both read it, because two copies disagreed and a deleted listed file
    stayed in the index on a subdir walk.
    """
    out = []
    for r in requested_rels or []:
        r = "" if r in ("", ".") else r
        out.append(f"{walk_prefix}/{r}" if (walk_prefix and r) else (walk_prefix or r))
    return out


def _covered_by_listed(fp: str, listed: list) -> bool:
    """True when stored path ``fp`` is a listed file or under a listed directory."""
    return any(req == "" or fp == req or fp.startswith(req + "/") for req in listed)


def _paths_kept_warning(kept: int) -> str:
    """The warning for a `paths=` run that kept the unlisted files (#1397)."""
    return (
        f"This call named paths=, so only the listed files were re-parsed; the "
        f"other {kept} indexed file(s) were kept as stored. Run index_folder "
        "without paths= to re-parse the whole repository."
    )


def _paths_kept_due_warning(reason: str) -> str:
    """The warning for a full re-parse that a `paths=` run cannot do (#1397)."""
    return (
        f"A full re-parse is due ({reason}), but this call named paths=, so only "
        "the listed files were re-parsed and every other indexed file was kept. "
        "Run index_folder without paths= to re-parse the rest."
    )


def _root_profile_spec(
    walk_root: Path,
    profile_patterns: Optional[list[str]],
    extra_ignore_patterns: Optional[list[str]],
) -> "Optional[pathspec.PathSpec]":
    """The profile's ignore patterns merged below the config's and the call's
    (#1398's order), as one spec matched against paths relative to
    ``walk_root``; None when there is no profile."""
    if not profile_patterns:
        return None
    try:
        return ignore_lines.from_lines(
            get_extra_ignore_patterns(
                extra_ignore_patterns,
                repo=str(walk_root),
                profile_patterns=profile_patterns,
            ),
        )
    except Exception:
        logger.debug("unusable profile ignore spec for %s", walk_root, exc_info=True)
        return None


def _profile_excludes(spec: "pathspec.PathSpec", walk_root: Path, file_path: Path) -> bool:
    try:
        rel = file_path.relative_to(walk_root.resolve()).as_posix()
    except ValueError:
        return False
    return spec.match_file(rel)


def resolve_explicit_paths(
    walk_root: Path,
    paths: list,
    max_files: Optional[int],
    max_size: Optional[int] = None,
    follow_symlinks: bool = False,
    honor_gitignore: bool = True,
    cap_dropped: Optional[list] = None,
    profile_patterns: Optional[list[str]] = None,
    extra_ignore_patterns: Optional[list[str]] = None,
    gitignore_root: Optional[Path] = None,
    unreadable_out: Optional[list] = None,
    unreadable_dirs_out: Optional[list] = None,
) -> tuple[list[Path], list[str], dict[str, int], list[str]]:
    """Materialise a caller-supplied list of paths into the (files, warnings,
    skip_counts, requested_rels) shape that the standard indexing pipeline
    expects.

    ``requested_rels`` is the list of root-relative entries the caller asked
    for — including directories and entries that no longer exist on disk. The
    incremental path uses it to scope deletions to exactly the listed subset so
    a subset refresh never prunes unlisted indexed files, while still removing a
    listed file that was deleted on disk (#333).

    Each entry can be absolute or relative to ``walk_root``. Files are added
    when they live under ``walk_root`` and have a known language. Directories
    are recursed via ``discover_local_files`` against that subtree; then
    ``profile_patterns`` (the profile the caller detected, at the same root
    the full walk detects it, which after a git-root retarget is not
    ``walk_root``), merged below the config and ``extra_ignore_patterns``, are
    matched against ``walk_root``, as the full walk matches them. With no
    profile that second match is skipped and the subtree walk's own
    config matching, relative to the listed directory, is all there is. Entries outside the root,
    non-existent paths, symlink escapes, oversize files, secret/credential
    files, and binary files are rejected with per-entry warnings. The
    security-relevant filters (symlink, secret, binary, size) mirror the full
    walk, and so does .gitignore: a listed file that a .gitignore between
    ``walk_root`` and the file excludes is skipped, because a gitignored file
    can hold credentials the secret patterns do not name. Skip-directory rules
    still do not apply, so a caller can name a generated source file.
    ``honor_gitignore=False`` is for ``index_dependency`` alone, which indexes
    its own filtered snapshot of a package whose .gitignore often lists
    ``dist/``. ``gitignore_root``, when it is above ``walk_root`` (the git
    root of a subdirectory walk), is where that .gitignore chain starts, so
    the listed route and the walk agree with the root walk (#1563).

    Used by ``index_folder(paths=...)`` so agents can re-index exactly the
    files they already know about (git-diff list, edited-files list,
    rg-matched list) without paying the cost of a full directory walk.

    ``cap_dropped``, like ``discover_local_files``'s, receives the files the
    listed entries resolved to and the cap then cut. A capped call must not
    delete those from an index built under a higher cap, so they are recorded,
    never silently left out by stopping early; ``skip_counts["file_limit"]``
    counts them.

    ``unreadable_out`` and ``unreadable_dirs_out``, like
    ``discover_local_files``'s, receive each listed file that could not be
    stat'ed or read and each directory under a listed one that could not be
    listed, after the ancestor filters. They are on disk, so they are not deleted.
    """
    # Same resolve-on-entry rule as discover_local_files: the explicit-paths
    # route is a second walk entry point, and a cap that applies to one and not
    # the other is the defect v1.108.194 exists to close. `repo=` is what makes
    # the walked root, not the ambient process, decide the cap (#390).
    max_size = get_max_file_size(max_size, repo=str(Path(walk_root).resolve()))
    files: list[Path] = []
    warnings: list[str] = []
    skip_counts: dict[str, int] = {}
    requested_rels: list[str] = []
    seen: set = set()
    profile_spec = (
        _root_profile_spec(walk_root, profile_patterns, extra_ignore_patterns)
        if honor_gitignore
        else None
    )

    cap = max_files if max_files is not None else 10_000_000
    gitignore_cache: dict = {}
    # Where the .gitignore chain starts: the git root above a subdirectory
    # walk, else ``walk_root`` (#1563).
    gi_root = Path(walk_root).resolve()
    if gitignore_root is not None:
        try:
            _gr = Path(gitignore_root).resolve()
            if gi_root.is_relative_to(_gr):
                gi_root = _gr
        except (OSError, ValueError):
            logger.debug("gitignore root %s not usable", gitignore_root, exc_info=True)
    # Files accepted after the cap filled: cut, not absent (see cap_dropped).
    overflow: list[Path] = []

    def _place(f: Path) -> None:
        if len(files) < cap:
            files.append(f)
        else:
            overflow.append(f)

    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            warnings.append(f"Skipped empty/non-string path: {raw!r}")
            continue
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (walk_root / p)
        if on_another_host(p, walk_root):
            warnings.append(f"Skipped path outside walk root: {raw!r}")
            continue
        try:
            p = p.resolve()
        except OSError as e:
            warnings.append(f"Skipped unresolvable path {raw!r}: {e}")
            continue

        try:
            _rel = p.relative_to(walk_root).as_posix()
        except ValueError:
            warnings.append(f"Skipped path outside walk root: {raw!r}")
            continue
        # Record the requested root-relative entry (even when it no longer
        # exists on disk) so the incremental path can scope deletions to exactly
        # the listed subset and still prune a listed file that was deleted (#333).
        requested_rels.append(_rel)

        if not p.exists():
            warnings.append(f"Skipped non-existent path: {raw!r}")
            continue

        if p.is_dir():
            # The subtree walk keeps its own cut list, so nothing past the cap
            # is lost; _place decides what this call keeps. (A max_files of 0
            # is refused by the resolver, hence the floor of 1.)
            sub_dropped: list[Path] = []
            sub_unreadable: list[Path] = []
            sub_unreadable_dirs: list[Path] = []
            sub_files, sub_warnings, sub_skip = discover_local_files(
                p,
                max_files=max(1, cap - len(files)),
                max_size=max_size,
                follow_symlinks=follow_symlinks,
                cap_dropped=sub_dropped,
                unreadable_out=sub_unreadable,
                unreadable_dirs_out=sub_unreadable_dirs,
            )
            warnings.extend(sub_warnings)
            for k, v in sub_skip.items():
                if k == "file_limit":
                    continue  # recounted below from what this call cut
                skip_counts[k] = skip_counts.get(k, 0) + v
            # The subtree walk reads the .gitignore files inside ``p``; the
            # ones above it, from ``gi_root`` (the git root, #1563), are
            # applied here.
            above = _gitignore_specs_on_path(gi_root, p) if honor_gitignore and p != gi_root else []
            # The profile's patterns are root-relative (spring-boot's
            # `src/test/`), so they are matched here against ``walk_root``,
            # not passed to the subtree walk rooted at ``p``.
            def _excluded_above(fr: Path, is_dir: bool = False) -> Optional[str]:
                # A directory is matched as `dir/`, as the walk's prune does.
                if above and _is_gitignored_fast(str(fr) + ("/" if is_dir else ""), above):
                    return "gitignore"
                if profile_spec is not None and _profile_excludes(profile_spec, walk_root, fr):
                    return "extra_ignore"
                return None

            for f in list(sub_files) + sub_dropped:
                fr = f.resolve()
                why = _excluded_above(fr)
                if why is not None:
                    skip_counts[why] = skip_counts.get(why, 0) + 1
                    continue
                if fr not in seen:
                    seen.add(fr)
                    _place(f)
            # An unreadable file passes the same ancestor filters before it is
            # kept: one the root .gitignore now excludes is not retained or
            # reported as pending (Codex review on #1567). The subtree walk
            # already counted it as `unreadable`.
            if unreadable_out is not None:
                unreadable_out.extend(f for f in sub_unreadable if _excluded_above(f.absolute()) is None)
            if unreadable_dirs_out is not None:
                unreadable_dirs_out.extend(
                    d for d in sub_unreadable_dirs if _excluded_above(d.absolute(), True) is None
                )
            continue

        if not p.is_file():
            warnings.append(f"Skipped non-file/non-dir entry: {raw!r}")
            continue

        # File-level security mirrors discover_local_files
        if not follow_symlinks and p.is_symlink():
            warnings.append(f"Skipped symlink (follow_symlinks=False): {raw!r}")
            skip_counts["symlink"] = skip_counts.get("symlink", 0) + 1
            continue

        # Secret-file detection — mirrors _should_index_file step 10. Without
        # this, an explicitly-listed credential file (.env, *.pem,
        # secrets/*.yaml, credentials.json) was indexed and later served
        # unredacted by the source-dump tools, while the full walk refused it.
        # The explicit-paths branch must apply the same secret filter the walk
        # does; .gitignore is applied below, and skip-dir rules are not, so a
        # caller can name a generated source file on purpose.
        if is_secret_file(_rel, repo=str(walk_root)):
            warnings.append(f"Skipped secret file: {_rel}")
            skip_counts["secret"] = skip_counts.get("secret", 0) + 1
            continue

        if honor_gitignore and _explicit_path_is_gitignored(gi_root, p, gitignore_cache):
            warnings.append(f"Skipped gitignored file: {_rel}")
            skip_counts["gitignore"] = skip_counts.get("gitignore", 0) + 1
            continue

        if get_language_for_path(str(p)) is None and p.suffix not in LANGUAGE_EXTENSIONS:
            warnings.append(f"Skipped unsupported extension: {raw!r}")
            skip_counts["unknown_extension"] = skip_counts.get("unknown_extension", 0) + 1
            continue

        try:
            if p.stat().st_size > max_size:
                warnings.append(f"Skipped oversize file (>{max_size} bytes): {raw!r}")
                skip_counts["too_large"] = skip_counts.get("too_large", 0) + 1
                continue
        except OSError as e:
            warnings.append(f"Skipped stat-error path {raw!r}: {e}")
            skip_counts["unreadable"] = skip_counts.get("unreadable", 0) + 1
            if unreadable_out is not None:
                unreadable_out.append(p)
            continue

        # Binary detection — mirrors _should_index_file step 13, which also
        # tells a read error apart from binary content: a file locked by
        # another process is not binary, and is not deleted.
        try:
            _binary = is_binary_file(p, raise_on_error=True)
        except OSError as e:
            warnings.append(f"Skipped unreadable file {_rel}: {e}")
            skip_counts["unreadable"] = skip_counts.get("unreadable", 0) + 1
            if unreadable_out is not None:
                unreadable_out.append(p)
            continue
        if _binary:
            warnings.append(f"Skipped binary file: {_rel}")
            skip_counts["binary"] = skip_counts.get("binary", 0) + 1
            continue

        pr = p.resolve()
        if pr not in seen:
            seen.add(pr)
            _place(p)

    if overflow:
        skip_counts["file_limit"] = len(overflow)
        if cap_dropped is not None:
            cap_dropped.extend(overflow)
    return files, warnings, skip_counts, requested_rels


def discover_local_files(
    folder_path: Path,
    max_files: Optional[int] = None,
    max_size: Optional[int] = None,
    extra_ignore_patterns: Optional[list[str]] = None,
    follow_symlinks: bool = False,
    cap_dropped: Optional[list] = None,
    oversize_out: Optional[list] = None,
    profile_ignore_patterns: Optional[list[str]] = None,
    gitignore_root: Optional[Path] = None,
    unreadable_out: Optional[list] = None,
    unreadable_dirs_out: Optional[list] = None,
) -> tuple[list[Path], list[str], dict[str, int]]:
    """Discover source files in a local folder with security filtering.

    ``unreadable_out``, when given, receives each file the filters could not
    stat or read, and ``unreadable_dirs_out`` each directory below the root
    the walk could not list. They are on disk, so a caller must not delete
    what they hold (`UNREADABLE_FILES_KEY`).

    ``profile_ignore_patterns`` are a detected framework profile's defaults;
    they rank below every pattern the user wrote (#1398).

    ``gitignore_root``, when given and above ``folder_path``, is where the
    .gitignore chain starts: the git root of a subdirectory walk (#1563).

    ``oversize_out``, when given, receives ``(path, size, max_size)`` for each
    file refused for size, so the coverage record can name them (#1396).

    Args:
        folder_path: Root folder to scan (must be resolved).
        max_files: Maximum number of files to index.
        max_size: Maximum file size in bytes.
        extra_ignore_patterns: Additional gitignore-style patterns to exclude.
        follow_symlinks: Whether to include symlinked files in indexing.
            Symlinked directories are never followed to prevent infinite
            loops from circular symlinks. Default False for safety.
        cap_dropped: When given, receives the files the walk accepted and the
            file cap then cut, so a caller can tell a skipped file from a gone one.

    Returns:
        Tuple of (list of Path objects for source files, list of warning strings).
    """
    # ⚠ v1.108.194: resolve the size cap HERE, not at each call site. v1.108.193
    # gave the cap a config key and an env var, but `index_folder` called this
    # function without `max_size=`, so the walk kept the hardcoded default and
    # the new route reached only the watcher fast path. Resolving on entry makes
    # every caller correct by default, including ones not yet written — the
    # same shape as `max_files` on the line above (@dkiaulakis, #375).
    #
    # ⚠ v1.108.197: pass `repo=` too. Resolving on entry fixed WHERE the cap is
    # read; it did not fix WHICH config is read. Without a repo the resolver sees
    # global config only, so a cap set in the project's own `.jcodemunch.jsonc`
    # was parsed, cached, and then never consulted (#390 / #391 @amarakramali). The key
    # is the walked root because that is what `load_project_config` was called
    # with, before the git-root retarget moves `folder_path` (line ~1319).
    root = folder_path.resolve()
    _repo_key = str(root)
    max_size = get_max_file_size(max_size, repo=_repo_key)
    max_files = get_max_folder_files(max_files, repo=_repo_key)
    # The skip switches ride on `filter_cfg` below (`_config_skip_flags`), and
    # the directory rule reads them there (`_directory_prune_reason`).
    files = []
    warnings = []
    oversize: list[str] = []

    skip_counts: dict[str, int] = {
        "skip_dir": 0,
        "nested_worktree": 0,
        "msbuild_output": 0,
        "nuget_packages": 0,
        "virtualenv": 0,
        "generated_migrations": 0,
        "gitignored_dir": 0,
        "extra_ignore_dir": 0,
        "skip_file": 0,
        "symlink": 0,
        "symlink_escape": 0,
        "path_traversal": 0,
        "gitignore": 0,
        "extra_ignore": 0,
        "secret": 0,
        "wrong_extension": 0,
        "too_large": 0,
        "unreadable": 0,
        "binary": 0,
        "file_limit": 0,
        "cache_dir": 0,
    }

    # Pre-compute string-based gitignore specs — built incrementally during
    # the walk below (P8: single os.walk pass instead of two).
    gitignore_str_specs: list[tuple[str, pathspec.PathSpec]] = []
    # ⚠ #1563: a walk of `<repo>/sub` starts at `sub`, so the walk alone reads
    # only the .gitignore files from `sub` down. The index is keyed from the git
    # root, and the next root walk applies the root's .gitignore, so a file this
    # walk added was dropped there with no message. The chain from
    # `gitignore_root` down to the walked folder's parent is read first; the
    # walk adds the folder's own .gitignore at its first step, as before.
    if gitignore_root is not None:
        try:
            _gr = Path(gitignore_root).resolve()
            if _gr != root and root.is_relative_to(_gr):
                gitignore_str_specs.extend(_gitignore_specs_on_path(_gr, root))
        except (OSError, ValueError):
            logger.debug("gitignore chain above %s not read", root, exc_info=True)

    root_str = str(root)  # root is already resolved above

    # Build per-file filter config once (#306). ``per_file=False`` leaves
    # ``skip_dirs_regex`` None because ``os.walk`` below prunes those
    # directories before any of their files reach the helper. `index_file`
    # builds the same config with ``per_file=True`` (L-142).
    filter_cfg = _walk_filter_config(
        root,
        max_size=max_size,
        extra_ignore_patterns=extra_ignore_patterns,
        follow_symlinks=follow_symlinks,
        profile_patterns=profile_ignore_patterns,
    )
    # Pre-scan package.json files; their `main`/`module`/`exports`/`bin`
    # targets get the size-cap exemption. Built once before the walk.
    filter_cfg.forced_paths = _scan_package_json_forced_paths(root)

    skip_dirs_regex = _build_skip_dirs_regex(repo=str(root))

    def _count_walk_error(error: OSError) -> None:
        skip_counts["unreadable"] += 1
        failed = os.path.relpath(error.filename or root_str, root_str)
        warnings.append(f"Could not read directory {failed}: {error.strerror or error}")
        # The walked root goes in too: under a `paths=` directory entry it is
        # a subfolder whose stored rows must stay. `_unreadable_files` drops
        # the index root, which no record can scope.
        if unreadable_dirs_out is not None and error.filename:
            unreadable_dirs_out.append(Path(error.filename))

    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False, onerror=_count_walk_error):
        dpath = Path(dirpath)
        # This directory's own .gitignore first: it applies to the files below
        # AND prunes the child directories it names (#1163).
        _load_dir_gitignore(dirpath, filenames, gitignore_str_specs)
        # Prune before descending, by the one directory rule the watcher's
        # census also asks (`_directory_prune_reason`). Nested linked worktrees
        # (#372), MSBuild output, CACHEDIR-tagged caches, virtualenv
        # site-packages (L-206), NuGet restore trees, generated migrations, and
        # directories a .gitignore or the extra ignore patterns name.
        kept = []
        rel_dir = None
        # `filenames` is this directory's entries, already walked, so the .NET
        # marker costs no IO, and is read once for all its children.
        dotnet_here = is_dotnet_project_dir(filenames)
        for d in dirnames:
            why = _directory_prune_reason(
                d, dirpath, filenames, filter_cfg, skip_dirs_regex,
                gitignore_str_specs, root_str, dotnet_here,
            )
            if why is None:
                kept.append(d)
                continue
            skip_counts[why] = skip_counts.get(why, 0) + 1
            if rel_dir is None:
                rel_dir = os.path.relpath(dirpath, root_str)
            logger.debug("SKIP %s: %s", why, os.path.join(rel_dir, d))
        dirnames[:] = kept

        for filename in filenames:
            file_path = dpath / filename
            ok, reason, rel_path, warning = _should_index_file(
                file_path, filter_cfg, gitignore_str_specs
            )
            if not ok:
                skip_counts[reason] = skip_counts.get(reason, 0) + 1
                if reason == "too_large" and rel_path:
                    # Collected, not warned per file: the aggregate lands once
                    # after the walk (#429). `_should_index_file` deliberately
                    # returns no warning here because the watcher fast path
                    # shares it and fires per event.
                    oversize.append(rel_path)
                    if oversize_out is not None:
                        try:
                            oversize_out.append((file_path, file_path.stat().st_size, max_size))
                        except OSError:
                            logger.debug("oversize stat failed: %s", file_path, exc_info=True)
                elif reason == "unreadable" and unreadable_out is not None:
                    unreadable_out.append(file_path)
                if warning is not None:
                    warnings.append(warning)
                logger.debug(
                    "SKIP %s: %s", reason,
                    rel_path or os.path.join(os.path.relpath(dirpath, root_str), filename),
                )
                continue

            logger.debug("ACCEPT: %s", rel_path)
            files.append(file_path)

    logger.info(
        "Discovery complete — accepted: %d, skipped by reason: %s",
        len(files),
        skip_counts,
    )

    _size_warning = _size_cap_warning(oversize, max_size)
    if _size_warning is not None:
        warnings.append(_size_warning)

    # File count limit with prioritization
    if len(files) > max_files:
        skip_counts["file_limit"] = len(files) - max_files
        # Prioritize: src/, lib/, pkg/, cmd/, internal/ first
        priority_dirs = ["src/", "lib/", "pkg/", "cmd/", "internal/"]

        def priority_key(file_path: Path) -> tuple:
            try:
                rel_path = file_path.relative_to(root).as_posix()
            except ValueError:
                return (999, 999, str(file_path))

            # Check if in priority dir
            for i, prefix in enumerate(priority_dirs):
                if rel_path.startswith(prefix):
                    return (i, rel_path.count("/"), rel_path)
            # Not in priority dir - sort after
            return (len(priority_dirs), rel_path.count("/"), rel_path)

        files.sort(key=priority_key)
        if cap_dropped is not None:
            cap_dropped.extend(files[max_files:])
        files = files[:max_files]

    return files, warnings, skip_counts


def _tsconfig_touched(candidate_paths) -> bool:
    """True when any path names a tsconfig/jsconfig JSON.

    ⚠ Matches the discovery rule in `_walk_tsconfigs` -- basename starts with
    `tsconfig` or `jsconfig` and ends `.json` -- rather than approximating it.
    A second spelling of the same rule is how the two drift apart.
    """
    for raw in candidate_paths or ():
        try:
            name = str(raw).replace("\\", "/").rsplit("/", 1)[-1]
        except Exception:  # noqa: BLE001 - a caller-supplied path shape
            continue
        if name.endswith(".json") and (
            name.startswith("tsconfig") or name.startswith("jsconfig")
        ):
            return True
    return False


def index_folder(
    path: str,
    use_ai_summaries: bool = True,
    storage_path: Optional[str] = None,
    extra_ignore_patterns: Optional[list[str]] = None,
    follow_symlinks: bool = False,
    incremental: bool = True,
    context_providers: bool = True,
    changed_paths: Optional[list[WatcherChange]] = None,
    paths: Optional[list[str]] = None,
    progress_cb: "Optional[Callable[[int, int, str], None]]" = None,
    identity_mode: str = "config",
    force_reparse: bool = False,
    max_size: Optional[int] = None,
    paths_honor_gitignore: bool = True,
    max_folder_files: Optional[int] = None,
    cap_key: Optional[str] = None,
    discover: bool = False,
    record_head: bool = True,
    replace_newer: Optional[bool] = None,
) -> dict:
    """Index a local folder containing source code.

    Args:
        path: Path to local folder (absolute or relative).
        use_ai_summaries: Whether to use AI for symbol summaries.
        storage_path: Custom storage path (default: ~/.code-index/).
        extra_ignore_patterns: Additional gitignore-style patterns to exclude.
        follow_symlinks: Whether to include symlinked files. Symlinked directories
            are never followed (prevents infinite loops). Default False.
        context_providers: Whether to run context providers (default True).
            Set to False or set JCODEMUNCH_CONTEXT_PROVIDERS=0 to disable.
        incremental: When True and an existing index exists, only re-index changed files.
        changed_paths: Optional pre-known change set from the watcher, as a list of
            (change_type, absolute_path) tuples where change_type is one of
            "added", "modified", "deleted".  When provided with incremental=True
            and an existing index, skips full directory discovery (~3s → ~50ms).
        discover: Walk the whole tree even when ``changed_paths`` is given
            (the watcher: a batch with a folder event, or a full retry). The
            walk's own filters still decide which files are indexed. Each
            named file that the walk keeps is parsed again, even when its
            mtime did not move, and a named file past ``max_folder_files`` is
            promoted into the walk, so the cap status follows it. Not part
            of the MCP tool schema.
        record_head: False when ``changed_paths`` is known not to name every
            change since the stored commit (refresh on read stopped at its
            limit). The stored commit is then kept, so the next comparison
            still starts before the files nobody named. A run that walks the
            whole tree records HEAD regardless. Not part of the MCP tool schema.
        replace_newer: May this run replace an index that a newer version made?
            None: yes for a walk, no with ``paths`` or ``changed_paths``. False
            for a run nobody asked for (the watcher). True for a caller whose
            ``paths`` name everything (`index_dependency`). Not part of the MCP
            tool schema.
        identity_mode: "config" (default), "local", or "git". Local mode keeps
            v1.90 path-hash identity; git mode opts in to git-root identity.
        force_reparse: Re-parse the files listed in `paths` even when their
            content is unchanged (v1.108.259, #395). Requires `paths` and
            `incremental`; ignored otherwise.

            ⚠ Without this, a subset refresh over unchanged files is a no-op by
            design: `detect_changes_with_mtimes` compares hashes and correctly
            reports "No changes detected". That is right for an edit and wrong
            for a PARSER_GENERATION upgrade, where the file content is identical
            and the stored SYMBOLS are the thing that is wrong. It is the whole
            reason `index_folder(paths=[...])` could not be used to slice up a
            generation upgrade before this existed.
        max_size: Per-file byte cap for this run, overriding config and the
            default (#429). ``get_max_file_size`` has accepted this override
            since v1.108.193, but no caller passed one and it reached no tool
            schema, so over MCP — the transport every actual user is on — the
            only route to the cap was editing a config file. Left None the
            resolution order is unchanged: project ``.jcodemunch.jsonc``, then
            global config / ``JCODEMUNCH_MAX_FILE_SIZE``, then the default.

            ⚠ Per-call, so it does NOT persist. A repo with a permanently
            oversize file wants the config key; this is for one run.

    Returns:
        Dict with indexing results.
    """
    _publication_stats: dict[str, int] = {"embeddings_reclaimed": 0}
    # Resolve folder path
    folder_path = Path(path).expanduser().resolve()

    if not folder_path.exists():
        return {"success": False, "error": f"Folder not found: {path}"}

    if not folder_path.is_dir():
        return {"success": False, "error": f"Path is not a directory: {path}"}

    # Evict the tsconfig alias map so re-indexing picks up an edited
    # tsconfig.json (C6-A) -- but ONLY when this run could have changed it.
    #
    # ⚠⚠ This was unconditional (#557, @Ticki84), so every watcher-driven
    # single-file re-index threw the map away and paid the full discovery walk
    # again. `_load_tsconfig_aliases` has a module-level cache whose entire
    # purpose is to make that walk once, and this line defeated it on the exact
    # path that runs most often. **A cache invalidated on every write is not a
    # cache**, and it hid behind the walk's cost rather than showing up as one.
    #
    # ⚠ A targeted run (`paths=` or the watcher's `changed_paths=`) knows
    # exactly which files it touched, so it can answer the question. A full run
    # cannot and still evicts, which is the pre-existing behaviour untouched.
    # ⚠ A `discover=True` walk names files but can find others (a moved-in
    # folder with its own tsconfig), so it cannot answer and still evicts.
    _targeted = paths if paths else (
        [c[1] for c in changed_paths] if changed_paths and not discover else None
    )
    if _targeted is None or _tsconfig_touched(_targeted):
        _imap_cache.pop(str(folder_path), None)

    # Load and cache project-level config (.jcodemunch.jsonc) so subsequent
    # config.get() calls within this indexing run use project overrides.
    # This handles both first-time indexing and re-indexing of existing projects.
    _config.load_project_config(str(folder_path))

    warnings = []
    # What the caller ASKED for, pinned before anything downstream can flip
    # `incremental` (#413). Every non-error return stamps requested vs
    # performed, so a caller never has to grep `warnings[]` for a sentence to
    # learn that the operation it requested was substituted for another one.
    _requested_incremental = incremental
    _caller_force_reparse = force_reparse
    # #1397 (@dkiaulakis): with `paths=`, discovery returns the listed files
    # and nothing else, so a FULL re-parse saved them as the whole index and
    # dropped every unlisted file under `success: true`. #333 settled what a
    # subset means (refresh a subset, never replace the corpus) and only the
    # incremental path honoured it. `incremental=False` here asks for the
    # listed files to be re-read from scratch, which is `force_reparse`; the
    # run then goes down the incremental path that keeps the rest.
    _paths_forced = paths is not None and not incremental
    if _paths_forced:
        incremental = True
        force_reparse = True
    rebuild_reason: Optional[str] = None
    # Set by the one rebuild that must stay a rebuild under the cap (see below).
    _rebuild_for_root_marker = False
    is_trusted, _refusal = trust_of(folder_path)
    if _refusal:
        return {"success": False, "error": _refusal}

    # Guard against dangerously broad roots.  A relative path like "." resolves
    # against the MCP server's CWD (not the caller's project directory), which
    # can be "/" or "~" when the server is launched by a system launcher.
    # Reject paths with fewer than 3 parts (e.g. "/", "/home", "C:\Users") and
    # warn whenever the caller supplied a relative path so the resolved value is
    # always visible in the tool response.
    #
    # In container environments (Docker, devcontainers, Codespaces, Podman),
    # projects are commonly mounted at shallow paths like /workspace or /app.
    # These have only 2 path parts and would be blocked by the default minimum
    # of 3.  When a container is detected, the minimum is lowered to 2 so that
    # /workspace works out of the box while bare "/" is still rejected.
    container = _is_container()
    _MIN_PATH_PARTS = 2 if container else 3
    path_part_count = _path_safety_part_count(folder_path)
    if path_part_count < _MIN_PATH_PARTS:
        shallow_windows_git_root = _is_shallow_windows_git_root(folder_path)
        if not is_trusted and not shallow_windows_git_root:
            error_msg = (
                f"Resolved path '{folder_path}' is too broad to index safely "
                f"(fewer than {_MIN_PATH_PARTS} path components). "
                "Pass an absolute path to the specific project directory instead of a "
                "relative path like '.' — relative paths resolve against the MCP "
                "server's working directory, which may not be your project root."
            )
            logger.error(error_msg)
            return {"success": False, "error": error_msg}

        if is_trusted:
            warning_msg = (
                f"Resolved path '{folder_path}' would normally be rejected as too broad, "
                "but it matched trusted_folders and was allowed."
            )
        else:
            warning_msg = (
                f"Resolved path '{folder_path}' is a Git working-tree root directly "
                "below a Windows drive root and was allowed."
            )
        logger.warning(warning_msg)
        warnings.append(warning_msg)

    if container and path_part_count < 3:
        warning_msg = (
            f"Container environment detected — allowing shallow path '{folder_path}'. "
            "The minimum path depth has been relaxed from 3 to 2 components."
        )
        logger.info(warning_msg)
        warnings.append(warning_msg)

    # Warn when a relative path was given so callers can see what it resolved to.
    if not Path(path).expanduser().is_absolute():
        warning_msg = (
            f"Relative path '{path}' resolved to '{folder_path}' (MCP server CWD). "
            "Prefer passing an absolute path to avoid unexpected behaviour."
        )
        logger.warning(warning_msg)
        warnings.append(warning_msg)

    # Redact absolute path from responses when redact_source_root is enabled.
    # Project-overridable (#301): per-repo privacy preferences are valid.
    _redact = _config.get("redact_source_root", False, repo=str(folder_path))
    _folder_display = folder_path.name if _redact else str(folder_path)
    store = IndexStore(base_path=storage_path)
    _pairs_for_identity = parse_path_map()
    _identity_path = Path(remap(str(folder_path), _pairs_for_identity, reverse=True))
    try:
        _identity_decision = resolve_index_identity(
            str(_identity_path),
            mode=identity_mode,
            store=store,
        )
    except (IdentityModeAmbiguous, IdentityModeConflict) as exc:
        return {"success": False, "error": str(exc)}
    owner = _identity_decision.owner
    repo_name = _identity_decision.name
    _git_root = _identity_decision.git_root

    # ── v1.96 git-root retarget ──
    # If git_root_identity is on (default) and `folder_path` resolves into a
    # git working tree, anchor path resolution at the git root and walk
    # only the user-requested subdir.  All file paths in the resulting
    # index are git-root-relative, so multiple `index <subdir>` calls
    # against the same clone coalesce into a single repo index.
    walk_root = folder_path
    _git_root_for_walk = ""
    _gr = None
    if _identity_decision.mode == "git" and _identity_decision.git_root:
        try:
            from ..storage.git_root import GitRootIdentity
            _gr = GitRootIdentity(
                git_root=_identity_decision.git_root,
                owner=_identity_decision.owner,
                name=_identity_decision.name,
            )
        except Exception:
            logger.debug("git-root detection failed during retarget", exc_info=True)
            _gr = None
    if _gr is not None:
        _gr_path = Path(_gr.git_root).resolve()
        try:
            _is_subdir = folder_path != _gr_path and folder_path.is_relative_to(_gr_path)
        except AttributeError:
            # Python < 3.9 fallback (shouldn't trigger; project requires 3.10+)
            try:
                folder_path.relative_to(_gr_path)
                _is_subdir = folder_path != _gr_path
            except ValueError:
                _is_subdir = False
        if folder_path == _gr_path or _is_subdir:
            walk_root = folder_path
            _git_root_for_walk = str(_gr_path)
            folder_path = _gr_path

    # walk_prefix is what `walk_root` looks like relative to `folder_path`
    # (= the git root when we retargeted, else folder_path itself so the
    # prefix is "").  Used by the merge logic to decide which existing
    # files to carry over.
    if walk_root == folder_path:
        walk_prefix = ""
    else:
        walk_prefix = walk_root.relative_to(folder_path).as_posix()

    # ⚠ v1.108.247: pass `repo=`. Resolving here WITHOUT a repo key was not a
    # missing route — it was a route that OVERRODE the correct one. `max_files`
    # is handed to `discover_local_files`/`resolve_explicit_paths` below, and
    # `_discover_source_files` treats a non-None `max_files` as an explicit
    # caller override, short-circuiting its own repo-aware resolution (line
    # ~1134). So the global value resolved here silently won on EVERY path, full
    # walk included — `.jcodemunch.jsonc` was parsed, reported by
    # `config --check`, and then never consulted (#416 @domis86). The key is
    # `walk_root`, matching both `load_project_config` above and the key
    # `_discover_source_files` builds, and it is read BEFORE the git-root
    # retarget moves `folder_path`.
    # A command-line caller passes its own, higher cap
    # (`security.get_cli_max_folder_files`); an agent's call never does.
    max_files = get_max_folder_files(max_folder_files, repo=str(walk_root.resolve()))
    _call_options = _walk_options(
        extra_ignore_patterns, max_size, follow_symlinks, max_folder_files
    )

    try:
        t0 = time.monotonic()
        _walk_started_ns = time.time_ns()

        # ── Deferred summarization helper (defined before fast path so it is in scope) ──

        def _run_deferred_summarize(
            gen: int,
            repo_full: str,
            symbols: list,
            file_contents: dict,
            store: "IndexStore",
            owner: str,
            repo_name: str,
        ) -> None:
            """Fill in AI summaries and update the store. Checks generation counter to abandon stale work."""
            from ..reindex_state import _get_state, get_deferred_save_lock
            from ._indexing_pipeline import deferred_summarize

            # Check 1: has a newer reindex started while we were parsing?
            if _get_state(repo_full).deferred_generation != gen:
                logger.debug(
                    "Deferred summarize gen=%d abandoned for %s (generation advanced before summarize)",
                    gen, repo_full,
                )
                return

            summarized = deferred_summarize(symbols, file_contents, use_ai_summaries=True, repo=repo_full)
            if not summarized:
                return

            # Check 2 + save are held under the deferred-save lock (T7).
            # mark_reindex_start also acquires this lock before bumping the generation,
            # so the check and the write are atomic with respect to new reindexes:
            # either we write before the new gen is bumped, or we see the new gen and abort.
            save_lock = get_deferred_save_lock(repo_full)
            with save_lock:
                if _get_state(repo_full).deferred_generation != gen:
                    logger.debug(
                        "Deferred summarize gen=%d abandoned for %s (generation advanced before save)",
                        gen, repo_full,
                    )
                    return

                # Write the summaries and nothing else (L-227). A whole-row
                # `incremental_save(new_symbols=...)` wrote back every field of
                # the objects it was handed, so a summarizer returning rebuilt
                # symbols stored zeros over complexity and call references, the
                # #1161 shape. The UPDATE is guarded by `content_hash`, so a body
                # changed meanwhile keeps its row.
                try:
                    written = store.update_summaries_from_symbols(owner, repo_name, summarized)
                    logger.info(
                        "Deferred AI summarization gen=%d saved %d of %d summaries for %s",
                        gen, written, len(summarized), repo_full,
                    )
                except Exception as e:
                    logger.warning("Deferred summarization failed for %s: %s", repo_full, e)

        # An index a newer version made: a whole walk that somebody asked for
        # replaces it, as it always has. A listed-files run would save those
        # files as the whole index, and the watcher was not asked.
        _may_replace = replace_newer if replace_newer is not None else paths is None and not changed_paths
        _newer = store.newer_format_error(owner, repo_name)
        if _newer and not _may_replace:
            return {"success": False, "error": _newer, "skipped": NEWER_FORMAT}

        # `index_repo` names its index `owner/repo` too, and that index is of no
        # folder. ⚠⚠ Record this one before anything else can stop: without it
        # nothing compares the index with the disk, an incremental save keeps it
        # that way, and an uncommitted use read as no use. The index still holds
        # GitHub's text, and the checks refuse until a run has read those files
        # from the folder; its empty `source_roots` makes the next whole walk rebuild it.
        _took_over: list[str] = []
        _github_writes = store.github_writes(owner, repo_name)
        if _git_root and not _newer and store.record_folder(owner, repo_name, str(folder_path), _git_root):
            rebuild_reason = "no_folder_recorded" if not (walk_prefix or paths or changed_paths) else None
            _took_over.append(
                f"The index of {owner}/{repo_name} was not made from a folder (index_repo makes one from "
                "GitHub); it is now the index of this clone."
            )
            warnings += _took_over

        # ── Fast path: watcher-driven incremental reindex ──
        # When the watcher provides the exact change set, skip full directory
        # discovery (~3s on Windows) and only process the affected files.
        if changed_paths and incremental and not _paths_forced and not discover:
            # ── Per-phase timings (#557) ──
            # `duration_seconds` alone cannot say WHERE a slow event went, and
            # a maintainer who cannot reproduce it has nothing to work from but
            # the reporter's patience. These are wall-clock deltas between
            # fixed points on this path, reported on the result and logged at
            # DEBUG. Cost is one `monotonic()` per phase.
            #
            # ⚠ They describe the fast path only. The full walk below does not
            # emit them, so their ABSENCE on a result says the fast path was
            # not taken -- which is itself the first thing worth knowing.
            _fast_phase_times: dict[str, float] = {}
            _fast_phase_last = time.monotonic()

            def _fast_phase(name: str) -> None:
                nonlocal _fast_phase_last
                _now = time.monotonic()
                _fast_phase_times[name] = round(_now - _fast_phase_last, 3)
                _fast_phase_last = _now

            # Build the same filter bundle the full walk uses (#306). The
            # fast path previously applied only the extension check (and as
            # of v1.108.19 extra_ignore_patterns) but skipped every other
            # filter from ``discover_local_files`` — gitignore, size cap,
            # symlink protection, skip-dirs, secrets, binary. A modify
            # event on an oversize/ignored/symlinked file would silently
            # re-index it. ``_should_index_file`` is the shared helper.
            #
            # Tradeoffs accepted on this path for ~50ms per-event latency:
            #   - package.json forced-path exemption from the size cap is
            #     skipped (would require an rglob). Initial full walk
            #     handles the exemption; subsequent fast-path edits to a
            #     forced file may hit the size cap.
            #   - is_binary_file disabled — the fast path reads file bytes
            #     immediately after; a second open for binary sniffing is
            #     wasteful. Extension check already rejects most binaries.
            # The profile's defaults hold here as on the full walk, below the
            # project's own patterns: without them a watcher event re-indexed a
            # file the walk had kept out (an express `coverage/` report).
            _fast_effective_extra = get_extra_ignore_patterns(
                extra_ignore_patterns,
                repo=str(folder_path),
                profile_patterns=profile_ignore_patterns_for(folder_path) or None,
            )
            _fast_extra_spec = None
            if _fast_effective_extra:
                try:
                    _fast_extra_spec = ignore_lines.from_lines(_fast_effective_extra)
                except Exception:
                    _fast_extra_spec = None

            # The .gitignore chain of each changed file, from the root down
            # to its folder: the specs the walk holds when it reaches that file
            # (`_gitignore_specs_on_path`, the rule `index_file` and the
            # explicit-paths route read too). This path read the root's file
            # only (#306), so an event indexed a file a nested .gitignore
            # excludes, and a watcher batch that skips the walk during a
            # retry did the same (Codex review on #1567). Cached per folder:
            # one stat for each folder on the chain, once per call.
            _fast_root_resolved = folder_path.resolve()
            _fast_gitignore_chains: dict[str, list[tuple[str, "pathspec.PathSpec"]]] = {}

            def _fast_gitignore_specs_for(abs_path: Path) -> list[tuple[str, "pathspec.PathSpec"]]:
                # The chain belongs to the folder that holds the file, as on the
                # walk, so only the folder is resolved. Resolving the file ran
                # before `_should_index_file` could refuse a symlink, and on
                # Python 3.10-3.12 a cyclic symlink raises RuntimeError there,
                # which failed the whole batch (Codex review on #1567).
                try:
                    _parent = abs_path.parent.resolve()
                    _key = str(_parent)
                    if _key not in _fast_gitignore_chains:
                        _fast_gitignore_chains[_key] = _gitignore_specs_on_path(
                            _fast_root_resolved, _parent / abs_path.name
                        )
                    return _fast_gitignore_chains[_key]
                except (OSError, ValueError, RuntimeError):
                    # Outside the root (a symlink escape) or a folder symlink
                    # loop: `_should_index_file` refuses the path itself, so
                    # the root's file is enough.
                    logger.debug("gitignore chain for %s not read", abs_path, exc_info=True)
                    _root_key = str(_fast_root_resolved)
                    if _root_key not in _fast_gitignore_chains:
                        _spec = _load_gitignore(_fast_root_resolved)
                        _fast_gitignore_chains[_root_key] = (
                            [(_dir_prefix(_root_key), _spec)] if _spec is not None else []
                        )
                    return _fast_gitignore_chains[_root_key]

            # ── forced_paths on the fast path (@dkiaulakis, 2026-07-27) ──
            # The full walk exempts package.json entry points from the size cap
            # (#25). This path passed an EMPTY set, so the same oversize file was
            # indexed by a full walk and dropped as `too_large` by an incremental
            # one — it appeared, then silently vanished on the next edit.
            #
            # Scanning is NOT unconditional: _scan_package_json_forced_paths
            # walks the tree, and this path exists to avoid exactly that per
            # event. The exemption can only change an outcome for a file that is
            # actually over the cap, so the scan is paid only when the change set
            # contains one — the common case still walks nothing.
            # `repo=` for the same reason the two walks below take it: this is a
            # third discovery entry point, and a cap the project sets must reach
            # all three or the file appears on one route and vanishes on another.
            # `max_size` first for the same reason `repo=` is passed: this is
            # the third discovery entry point, and a cap that reaches only two
            # of them makes a file appear on one route and vanish on another
            # (#429 follows the same rule the comment above states for repo).
            _fast_max_size = get_max_file_size(
                max_size, repo=str(Path(walk_root).resolve())
            )

            def _fast_forced_paths() -> set:
                for _c in changed_paths:
                    _p = _c[1] if isinstance(_c, (tuple, WatcherChange)) else _c
                    try:
                        if Path(_p).stat().st_size > _fast_max_size:
                            return _scan_package_json_forced_paths(
                                folder_path.resolve()
                            )
                    except OSError:
                        continue
                return set()

            _fast_filter_cfg = _build_index_filters(
                root=folder_path.resolve(),
                follow_symlinks=follow_symlinks,
                max_size=_fast_max_size,
                extra_spec=_fast_extra_spec,
                forced_paths=_fast_forced_paths(),
                skip_dirs_regex=_build_skip_dirs_regex(
                    repo=str(Path(walk_root).resolve())
                ),
                check_binary=False,
                check_filename=True,
                walked_from=walk_prefix + "/" if walk_prefix else "",
                **_config_skip_flags(str(Path(walk_root).resolve())),
            )

            # Branch detection for watcher fast-path
            _fast_branch = _get_git_branch(folder_path)
            _fast_is_branch_delta = False
            # Base index for the branch check and the two re-parse predicates.
            #
            # ⚠⚠ This used to be `store.load_index(...)` unconditionally, on
            # EVERY watcher event, inside the path whose entire purpose is to
            # avoid loading the index (#557, @Ticki84). Three lines below,
            # `use_memory_hash_cache` exists so the watcher's own hashes stand
            # in for the store's -- and this load ran first regardless, so the
            # saving was never realised on a cold read.
            #
            # ⚠ Everything the fast path asks of it is METADATA: `branch`,
            # `git_head`, `file_hashes`, `has_source_file`, and the two
            # re-parse stamps. A selective view answers all of them exactly and
            # reads ZERO symbol rows; `open_selective` returns the cached full
            # index untouched when one is already warm, so the warm case is
            # byte-for-byte what it was.
            #
            # ⚠ `open_selective` returning None means "take the ordinary path",
            # never "no such repo" -- a JSON-only legacy index has no rows to
            # select from and must migrate through `load_index`.
            _fast_base_index = store.open_selective(owner, repo_name)
            if _fast_base_index is None:
                _fast_base_index = store.load_index(owner, repo_name)
            _fast_phase("base_index")
            if _fast_base_index is not None and _fast_branch:
                _fast_base_branch = getattr(_fast_base_index, "branch", "") or ""
                if not _fast_base_branch:
                    _fast_base_branch = _fast_branch
                if _fast_branch != _fast_base_branch:
                    _fast_is_branch_delta = True

            # Determine if watcher provided old_hash via WatcherChange objects.
            # If so, we can skip loading the index and use the memory-cached hashes.
            watcher_changes_with_hashes = [
                c for c in changed_paths
                if isinstance(c, WatcherChange) and c.old_hash
            ]
            use_memory_hash_cache = bool(watcher_changes_with_hashes)

            if _fast_is_branch_delta:
                # For branch delta mode, load the composed branch index for comparison
                existing_index = store.load_index(owner, repo_name, branch=_fast_branch)
            elif not use_memory_hash_cache:
                existing_index = _fast_base_index
            else:
                existing_index = None

            # Build memory hash map from WatcherChange objects (from watcher memory cache)
            _old_hash_map: dict[str, str] = {}
            if use_memory_hash_cache:
                for wc in watcher_changes_with_hashes:
                    # Use index access for both WatcherChange and legacy tuple compat
                    change_type = wc[0]
                    abs_path_str = wc[1]
                    old_hash = wc[2]
                    abs_path = Path(abs_path_str)
                    rel_path = _rel_to_root(abs_path, folder_path)
                    if rel_path is None:
                        continue
                    _old_hash_map[rel_path] = old_hash

            # An index whose symbols predate the current extraction semantics
            # cannot be repaired by a delta: the files carrying the bad symbols
            # are UNCHANGED, so a change-set-driven pass never re-parses them
            # (#414). Disarm the fast path and let the full walk below take the
            # upgrade branch, which is the only thing that rewrites every row.
            if _needs_parser_upgrade(_fast_base_index) or _racket_reparse_reason(_fast_base_index):
                existing_index = None
                use_memory_hash_cache = False

            if existing_index is not None or use_memory_hash_cache:
                # Reuse the providers discovered by the initial full index so a
                # watched edit re-enriches its changed symbols (ecosystem_context
                # / keywords) rather than dropping enrichment until the next full
                # reindex (audit W1). Discovery is the ~hundreds-of-ms cost and
                # providers don't change between edits, so the cached set is
                # reused; enrichment itself is cheap dict lookups. Discovered once
                # on a cache miss (first fast cycle after a process restart).
                active_providers = _fast_path_providers(folder_path, context_providers)

                # Classify watcher events into changed/new/deleted rel_paths
                changed_files: list[str] = []
                new_files: list[str] = []
                deleted_files: list[str] = []
                rel_path_map_fast: dict[str, Path] = {}
                # Named files this call could not read: the stored rows stay,
                # and `unread_files` tells the watcher that the edit is not
                # indexed yet.
                _fast_unread: list[str] = []
                # The same files as root-relative keys, for the unreadable
                # record, and the named files this call did read.
                _fast_unread_rels: set[str] = set()
                _fast_read_ok: set[str] = set()

                for wc_item in changed_paths:
                    # WatcherChange or a legacy (change_type, path[, old_hash]) tuple.
                    change_type, abs_path_str, old_hash = _watcher_change_parts(wc_item)

                    abs_path = Path(abs_path_str)
                    rel_path = _rel_to_root(abs_path, folder_path)
                    if rel_path is None:
                        continue

                    # Apply the shared filter bundle (#306). Deletions bypass
                    # filters — a file that was indexed before its ignore
                    # rule existed should still be removed from the index
                    # when deleted, and the file may already be gone (so
                    # filter checks that stat the path would fail anyway).
                    if change_type != "deleted":
                        _ok, _reason, _hl_rel_path, _warning = _should_index_file(
                            abs_path, _fast_filter_cfg, _fast_gitignore_specs_for(abs_path)
                        )
                        if not _ok:
                            logger.debug(
                                "SKIP %s (watcher fast path): %s",
                                _reason, _hl_rel_path or rel_path,
                            )
                            # A stat or binary sniff that failed is not a
                            # statement about the file (Codex review on #1567).
                            _fast_unread.extend(_unreadable_event(_reason, _hl_rel_path, abs_path))
                            _fast_unread_rels.update([rel_path] if _reason == "unreadable" else [])
                            continue

                    if change_type == "deleted":
                        if use_memory_hash_cache:
                            # Memory cache path: the watcher confirmed this file was
                            # in the index (it was in the hash cache), so trust it.
                            deleted_files.append(rel_path)
                        elif existing_index is not None and existing_index.has_source_file(rel_path):
                            deleted_files.append(rel_path)
                    elif change_type == "added":
                        if existing_index is None or not existing_index.has_source_file(rel_path):
                            new_files.append(rel_path)
                            rel_path_map_fast[rel_path] = abs_path
                        else:
                            # File exists in index but watcher says "added" (e.g. recreated)
                            changed_files.append(rel_path)
                            rel_path_map_fast[rel_path] = abs_path
                    else:  # modified
                        changed_files.append(rel_path)
                        rel_path_map_fast[rel_path] = abs_path

                _stored_head = (existing_index.git_head if existing_index else "") or ""
                if not changed_files and not new_files and not deleted_files:
                    if record_head:
                        _refresh_git_head_if_advanced(
                            store, owner, repo_name, folder_path, _stored_head or None,
                        )
                    _fast_no_change = {
                        "success": True,
                        "embeddings_reclaimed": _publication_stats["embeddings_reclaimed"],
                        "message": "No changes detected",
                        "repo": f"{owner}/{repo_name}",
                        "folder_path": _folder_display,
                        "changed": 0, "new": 0, "deleted": 0,
                        "duration_seconds": round(time.monotonic() - t0, 2),
                    }
                    _stamp_incremental_outcome(
                        _fast_no_change, _requested_incremental, True
                    )
                    if _fast_unread:
                        _fast_no_change["unread_files"] = sorted(_fast_unread)
                    if _fast_unread_rels:
                        _store_parse_failures(store, owner, repo_name, (), (), unread=_fast_unread_rels)
                    return _fast_no_change

                # Read and hash only the changed/new files.
                # For "modified" files, compare hash against stored hash —
                # if content is identical (e.g. touch, save-without-change),
                # skip re-parsing and just update the mtime.
                # Use memory cache (_old_hash_map) if available, otherwise fall back to
                # the index's stored hashes.
                old_hashes: dict[str, str]
                if use_memory_hash_cache:
                    old_hashes = _old_hash_map
                else:
                    _idx = existing_index  # type: ignore[assignment]
                    old_hashes = _idx.file_hashes or {}
                actually_changed: list[str] = []
                raw_files_subset: dict[str, str] = {}
                subset_hashes: dict[str, str] = {}
                fast_mtimes: dict[str, int] = {}
                fast_warnings: list[str] = list(_took_over)
                mtime_only_updates: dict[str, int] = {}

                _fast_phase("classify")
                # An unchanged file whose stored text is gone is parsed again.
                _fast_lost = set(store.missing_cached_copies(owner, repo_name, sorted(set(changed_files))))
                for rel_path in set(changed_files) | set(new_files):
                    abs_path = rel_path_map_fast[rel_path]
                    try:
                        with open(abs_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                            content = f.read()
                    except Exception as e:
                        fast_warnings.append(f"Failed to read {abs_path}: {e}")
                        # The stored rows stay; `unread_files` tells the
                        # watcher that this edit is not indexed yet.
                        _fast_unread.append(str(abs_path))
                        _fast_unread_rels.add(rel_path)
                        continue
                    _fast_read_ok.add(rel_path)
                    new_hash = _file_hash(content)
                    try:
                        cur_mtime = os.stat(abs_path).st_mtime_ns
                    except OSError:
                        cur_mtime = None

                    # Content unchanged — skip parse, just record new mtime
                    if (
                        rel_path in changed_files and rel_path not in _fast_lost
                        and new_hash == old_hashes.get(rel_path, "")
                    ):
                        if cur_mtime is not None:
                            mtime_only_updates[rel_path] = cur_mtime
                        continue

                    raw_files_subset[rel_path] = content
                    subset_hashes[rel_path] = new_hash
                    if cur_mtime is not None:
                        fast_mtimes[rel_path] = cur_mtime
                    if rel_path in changed_files:
                        actually_changed.append(rel_path)

                # Replace changed_files with only the truly changed ones
                changed_files = actually_changed

                # If only mtimes changed (no content changes, no new, no deleted),
                # update mtimes in DB and return early — no parsing needed.
                if not changed_files and not new_files and not deleted_files:
                    _new_head = (_get_git_head(folder_path) or "") if record_head else ""
                    _head_advanced = bool(_new_head) and _new_head != (
                        existing_index.git_head if existing_index else ""
                    )
                    if mtime_only_updates or _head_advanced:
                        # Update mtimes directly via incremental_save with empty
                        # deltas; also refresh git_head when it advanced so
                        # FreshnessProbe does not keep flagging unchanged symbols
                        # stale_index after a no-op source-index run (#330).
                        store.incremental_save(
                            owner=owner, name=repo_name,
                            changed_files=[], new_files=[], deleted_files=[],
                            new_symbols=[], raw_files={},
                            file_mtimes=mtime_only_updates,
                            git_head=_new_head if _head_advanced else "",
                            publication_stats=_publication_stats,
                        )
                    _fast_mtime_only = {
                        "success": True,
                        "embeddings_reclaimed": _publication_stats["embeddings_reclaimed"],
                        "message": "No changes detected",
                        "repo": f"{owner}/{repo_name}",
                        "folder_path": _folder_display,
                        "fast_path": True,
                        "changed": 0, "new": 0, "deleted": 0,
                        "duration_seconds": round(time.monotonic() - t0, 2),
                    }
                    # Nothing was re-parsed, so no stored hash moved. An EMPTY
                    # delta is the authoritative answer here, not a missing one.
                    _attach_hash_delta(_fast_mtime_only, changed_paths, {}, [])
                    if _fast_unread:
                        _fast_mtime_only["unread_files"] = sorted(_fast_unread)
                    if fast_warnings:
                        _fast_mtime_only["warnings"] = fast_warnings
                    # A file read here matches its stored hash: it is verified.
                    _store_parse_failures(
                        store, owner, repo_name, (), (),
                        unread=_fast_unread_rels, verified=_fast_read_ok,
                    )
                    _stamp_incremental_outcome(
                        _fast_mtime_only, _requested_incremental, True
                    )
                    return _fast_mtime_only

                _fast_phase("read_hash")
                files_to_parse = set(changed_files) | set(new_files)
                # Split pipeline: parse immediately (no AI), fire summarization thread.
                _fast_parse_failed: list[str] = []
                new_symbols, incr_file_summaries, incr_file_languages, incr_file_imports, incremental_no_symbols = (
                    parse_immediate(
                        files_to_parse=files_to_parse,
                        file_contents=raw_files_subset,
                        active_providers=active_providers,
                        warnings=fast_warnings,
                        repo=str(folder_path),
                        parse_failures=_fast_parse_failed,
                    )
                )

                _fast_phase("parse")
                git_head = (_get_git_head(folder_path) or "") if record_head else _stored_head
                incr_context_metadata = collect_metadata(active_providers) if active_providers else None
                # A delta keeps the stored cut; a discovery run on a cache miss
                # may add one of its own (L-190).
                incr_context_metadata = _stamp_provider_cut(
                    incr_context_metadata,
                    sorted(set(_stored_provider_cut(existing_index)) | set(_provider_cut_names(folder_path))),
                    existing_index, carry_existing=True,
                )
                _fast_phase("git_head")

                # Merge mtime-only updates so they're persisted alongside real changes
                all_mtimes = {**mtime_only_updates, **fast_mtimes}

                # Capture deferred generation BEFORE incremental_save to avoid a race:
                # if mark_reindex_start fires between save and read, the deferred thread
                # would incorrectly think it belongs to the newer generation.
                _repo_full = f"{owner}/{repo_name}"
                from ..reindex_state import _get_state
                _deferred_gen = _get_state(_repo_full).deferred_generation

                if _fast_is_branch_delta:
                    store.save_branch_delta(
                        owner=owner, name=repo_name, branch=_fast_branch,
                        changed_files=changed_files, new_files=new_files,
                        deleted_files=deleted_files,
                        new_symbols=new_symbols,
                        raw_files=raw_files_subset,
                        git_head=git_head,
                        base_head=_fast_base_index.git_head if _fast_base_index else "",
                        file_hashes=subset_hashes,
                        file_mtimes=all_mtimes,
                        file_languages=incr_file_languages,
                        file_summaries=incr_file_summaries,
                        file_imports=incr_file_imports,
                    )
                    updated = store.load_index(owner, repo_name, branch=_fast_branch)
                else:
                    updated = store.incremental_save(
                        owner=owner, name=repo_name,
                        changed_files=changed_files, new_files=new_files, deleted_files=deleted_files,
                        new_symbols=new_symbols,
                        raw_files=raw_files_subset,
                        git_head=git_head,
                        file_summaries=incr_file_summaries,
                        file_languages=incr_file_languages,
                        imports=incr_file_imports,
                        context_metadata=incr_context_metadata,
                        file_hashes=subset_hashes,
                        file_mtimes=all_mtimes,
                        # Refresh the package registry so a manifest add/rename on
                        # the incremental path isn't stale until a full reindex (W7).
                        package_names=_extract_package_names(str(folder_path)),
                        publication_stats=_publication_stats,
                        github_writes=_github_writes,
                    )
                    _store_parse_failures(
                        store, owner, repo_name, files_to_parse, _fast_parse_failed, deleted_files,
                        unread=_fast_unread_rels, verified=_fast_read_ok,
                    )

                # Fire daemon thread for deferred summarization — index is already saved
                # with empty summaries; this fills them in without blocking the response.
                _summarization_deferred = False
                if new_symbols and use_ai_summaries:
                    _summaries_copy = list(new_symbols)
                    _contents_copy = dict(raw_files_subset)
                    _daemon = threading.Thread(
                        target=lambda _g=_deferred_gen, _s=_summaries_copy, _c=_contents_copy: _run_deferred_summarize(
                            _g, _repo_full, _s, _c, store, owner, repo_name,
                        ),
                        daemon=True,
                        name="deferred-summarizer",
                    )
                    _daemon.start()
                    _summarization_deferred = True
                    logger.info(
                        "Deferred AI summarization started for %s/%s (%d symbols)",
                        owner, repo_name, len(new_symbols),
                    )

                result = {
                    "success": True,
                    "embeddings_reclaimed": _publication_stats["embeddings_reclaimed"],
                    "repo": f"{owner}/{repo_name}",
                    "folder_path": _folder_display,
                    "incremental": True,
                    "fast_path": True,
                    "changed": len(changed_files), "new": len(new_files), "deleted": len(deleted_files),
                    "symbol_count": len(updated.symbols) if updated else 0,
                    "indexed_at": updated.indexed_at if updated else "",
                    "duration_seconds": round(time.monotonic() - t0, 2),
                }
                _fast_phase("save")
                result["phase_seconds"] = dict(_fast_phase_times)
                logger.debug(
                    "index_folder fast path %s/%s: %s (total %.3fs)",
                    owner, repo_name,
                    " ".join(f"{k}={v}s" for k, v in _fast_phase_times.items()),
                    time.monotonic() - t0,
                )
                _attach_hash_delta(result, changed_paths, subset_hashes, deleted_files)
                if _fast_is_branch_delta:
                    result["branch"] = _fast_branch
                    result["branch_delta"] = True
                if _summarization_deferred:
                    result["summarization_deferred"] = True
                    result["summarization_note"] = (
                        "AI summarization is running in the background. "
                        "Call summarize_repo to run it synchronously if summaries are missing."
                    )
                if fast_warnings:
                    result["warnings"] = fast_warnings
                if _fast_unread:
                    result["unread_files"] = sorted(_fast_unread)
                _stamp_incremental_outcome(result, _requested_incremental, True)
                _maybe_apply_adaptive(folder_path, result)
                return result

        # ── Standard path: full directory discovery ──
        # Detect framework profile and merge its ignore patterns before discovery
        _framework_profile = detect_framework(folder_path)
        _profile_ignore = _framework_ignore_patterns(_framework_profile)

        # Kept SEPARATE from extra_ignore_patterns: appended after them, a
        # profile default beat the project's own negation (#1398).

        # Discover source files (with security filtering).  When v1.96 has
        # retargeted folder_path to the git root and walk_root is a strict
        # subdir, we walk only the subdir but resolve paths relative to
        # folder_path (= git root) downstream so file_paths are
        # git-root-relative.
        #
        # v1.108: when the caller supplied `paths=[...]`, skip the directory
        # walk entirely and materialise the file list from those explicit
        # entries. Validation matches the walk path (outside-root, traversal,
        # symlink-escape, oversize, unsupported-extension all warn-and-skip).
        requested_rels: Optional[list[str]] = None
        _oversize_found: list = []
        _cap_dropped_paths: list[Path] = []
        _unreadable_paths: list[Path] = []
        _unreadable_dir_paths: list[Path] = []
        if paths is not None:
            source_files, discover_warnings, skip_counts, requested_rels = resolve_explicit_paths(
                walk_root,
                list(paths),
                max_files=max_files,
                max_size=max_size,
                follow_symlinks=follow_symlinks,
                honor_gitignore=paths_honor_gitignore,
                cap_dropped=_cap_dropped_paths,
                unreadable_out=_unreadable_paths,
                unreadable_dirs_out=_unreadable_dir_paths,
                profile_patterns=_profile_ignore or None,
                extra_ignore_patterns=extra_ignore_patterns or None,
                gitignore_root=Path(_git_root_for_walk) if _git_root_for_walk else None,
            )
        else:
            source_files, discover_warnings, skip_counts = discover_local_files(
                walk_root,
                max_files=max_files,
                max_size=max_size,
                extra_ignore_patterns=extra_ignore_patterns or None,
                follow_symlinks=follow_symlinks,
                cap_dropped=_cap_dropped_paths,
                oversize_out=_oversize_found,
                profile_ignore_patterns=_profile_ignore or None,
                gitignore_root=Path(_git_root_for_walk) if _git_root_for_walk else None,
                unreadable_out=_unreadable_paths,
                unreadable_dirs_out=_unreadable_dir_paths,
            )
        warnings.extend(discover_warnings)
        # What discovery could not read: the stored rows it holds stay, it goes
        # in the unreadable record, and the named files go to `unread_files`
        # (`_unreadable_files`, `UNREADABLE_FILES_KEY`).
        _unreadable_rels, _unreadable_dir_keys, _unreadable_named = _unreadable_files(
            _unreadable_paths, _unreadable_dir_paths, folder_path, changed_paths, paths is not None
        )
        if _root_unlisted(_unreadable_dir_paths, folder_path):
            # Nothing under the root was seen: refuse, so the index is kept.
            return {"success": False, "error": f"Could not list {folder_path}", "warnings": warnings}
        _unreadable_now = _unreadable_rels | set(_unreadable_dir_keys)
        # The listed directories this call read in full: a `paths=` route
        # replaces the record inside them (`_listed_dir_scopes`).
        _listed_scopes = _listed_dir_scopes(requested_rels, walk_prefix, folder_path, _unreadable_dir_keys) if paths is not None else ()
        logger.info("Discovery skip counts: %s", skip_counts)

        # Truncation status for this walk (#366). Persisted on every save path so a
        # silently-capped index is loud in the index result, in resolve_repo, and
        # in query _meta. Always a dict (self-heals when a raised cap clears it).
        _cap_status = _file_cap_report(skip_counts, max_files, cap_key)
        # Files this walk found (before the cap), for the kept-files advice.
        _cap_walk_discovered = int(_cap_status.get("files_discovered") or len(source_files))
        # Files the walk accepted and the cap then cut, in the stored key form.
        # They exist and are wanted, so a capped call must not delete them from
        # an index that already holds them (built under a higher cap: the CLI's).
        _cap_dropped_rels: set[str] = set()
        for _p in _cap_dropped_paths:
            try:
                _cap_dropped_rels.add(_p.relative_to(folder_path).as_posix())
            except ValueError:
                continue
        # A watcher event names the files it saw change. One past the cap is
        # re-read like the rest: when this call reaches the full walk (a parser
        # upgrade is due) the cap would otherwise keep the old copy and drop
        # the edit until the next command-line index.
        if _cap_dropped_rels and changed_paths:
            _by_rel = {}
            for _p in _cap_dropped_paths:
                try:
                    _by_rel[_p.relative_to(folder_path).as_posix()] = _p
                except ValueError:
                    continue
            _promoted = 0
            for _ch in changed_paths:
                _ctype, _cpath, _ = _watcher_change_parts(_ch)
                if _ctype == "deleted":
                    continue
                _rel = _rel_to_root(Path(_cpath), folder_path)
                if _rel is not None and _rel in _cap_dropped_rels and _rel in _by_rel:
                    _cap_dropped_rels.discard(_rel)
                    source_files.append(_by_rel[_rel])
                    _promoted += 1
            if _promoted:
                # The promoted files are parsed now, so they are neither cut
                # nor missing: the cap status follows the new count.
                skip_counts = dict(skip_counts)
                skip_counts["file_limit"] = max(0, int(skip_counts.get("file_limit", 0) or 0) - _promoted)
                _cap_status = _cap_status_after_promotion(_cap_status, _promoted)

        # Warn when no root .gitignore is present and the file count is large —
        # a common cause of bloated indexes that then overflow get_file_tree.
        # Project-overridable (#301): big monorepos vs small repos want different thresholds.
        gitignore_warn_threshold = _config.get(
            "gitignore_warn_threshold", 500, repo=str(folder_path)
        )
        if (
            gitignore_warn_threshold > 0
            and not (folder_path / ".gitignore").exists()
            and len(source_files) >= gitignore_warn_threshold
        ):
            gitignore_warning = (
                f"No .gitignore found in {folder_path}. "
                f"{len(source_files)} files were indexed — this may include unintended files "
                f"(build artifacts, vendored dependencies, etc.). "
                f"Add a .gitignore and re-run index_folder to exclude them."
            )
            logger.warning(gitignore_warning)
            warnings.append(gitignore_warning)

        _empty_discovery = not source_files
        if _empty_discovery:
            _deletion_only = (
                incremental
                and store.has_index(owner, repo_name)
                and (
                    bool(requested_rels)
                    or (
                        paths is None
                        and not any(skip_counts.get(reason) for reason in WITHHELD_SKIP_REASONS)
                    )
                )
            )
            if not _deletion_only:
                result = {"success": False, "error": "No source files found"}
                if warnings:
                    result["warnings"] = warnings
                return result

        # Discover context providers (dbt, terraform, etc.).
        # Project-overridable (#301): per-repo feature toggle for context providers.
        active_providers = _resolve_active_providers(folder_path, context_providers)
        # Cache for the watcher fast path (audit W1): subsequent watched edits
        # reuse this detection instead of re-running the discovery walk each edit.
        _cache_active_providers(folder_path, active_providers)
        if active_providers:
            names = ", ".join(p.name for p in active_providers)
            logger.info("Active context providers: %s", names)

        # v1.95.0/1.96: collision guard + subdir-merge resolution.
        #
        # The guard only operates when the new identity came from git-root
        # detection (`_git_root` is non-empty) and an existing index at the
        # same identity also recorded a `git_root`.
        #
        # Three cases:
        #
        # 1. Different working trees of the same repo (`_git_root` mismatch):
        #    refuse rather than silently overwriting.  Two clones of
        #    `elastic/kibana` at different paths would otherwise collapse.
        #
        # 2. Same git_root, existing source_root == git_root (v1.96+ format,
        #    file paths git-root-relative): set `_merge_with_existing` so
        #    the save path carries over files outside `walk_prefix` from
        #    the existing index and unions them with the fresh walk.
        #
        # 3. Same git_root, existing source_root != git_root (v1.95-style
        #    where source_root was the user's subdir and file paths were
        #    subdir-relative): not safely mergeable into the new
        #    git-root-relative scheme.  Discard the v1.95 index and rebuild
        #    fresh from the current walk.  Logged as a warning so users
        #    upgrading see what happened.
        _merge_with_existing: Optional["CodeIndex"] = None  # noqa: F821
        _v195_legacy_rebuild = False
        # Metadata only (`git_root`, `source_root`), so a selective view: it
        # reads no symbol rows and promotes itself to a full load on the first
        # corpus-wide read, so a later use loses speed, never correctness.
        # A full load here hydrated every symbol of a large repository to
        # read two fields. None means a legacy JSON index.
        _existing_for_collision = store.open_selective(owner, repo_name)
        if _existing_for_collision is None:
            _existing_for_collision = store.load_index(owner, repo_name)
        if (
            _git_root
            and _existing_for_collision is not None
            and getattr(_existing_for_collision, "git_root", "")
        ):
            _existing_git_root = _existing_for_collision.git_root
            _existing_source_root = getattr(_existing_for_collision, "source_root", "") or ""
            if _existing_git_root != _git_root:
                return {
                    "success": False,
                    "error": (
                        f"Index '{owner}/{repo_name}' already exists at "
                        f"'{_existing_git_root}'. Indexing a second working "
                        f"tree at '{_git_root}' would overwrite it. Set "
                        "`git_root_identity: false` in config (or "
                        "JCODEMUNCH_GIT_ROOT_IDENTITY=0) to keep per-path "
                        "indexes, or delete the existing index first."
                    ),
                }
            # Same git_root.  Decide between merge (v1.96 format) and
            # rebuild (v1.95 legacy format).
            #
            # ⚠⚠ The merge is for a SUBDIR walk only (#504). It exists to carry
            # over files outside `walk_prefix`, and a full-root walk has nothing
            # outside it — every indexed file is in this walk. Assigning
            # `_merge_with_existing` there is not merely redundant: the
            # incremental branch below is gated on `_merge_with_existing is
            # None`, so a full-root RE-walk could never reach it and every
            # repeat index rebuilt the whole corpus. That is invisible from the
            # outside because the rebuild is correct — just unboundedly more
            # expensive than the no-change return it replaced, on exactly the
            # path a scheduled freshness check takes.
            if _existing_source_root == _git_root and walk_prefix:
                _merge_with_existing = _existing_for_collision
            elif paths is None and _existing_source_root == _git_root and set(
                getattr(_existing_for_collision, "source_roots", []) or []
            ) != {""}:
                # A full-root walk over an index whose `source_roots` is still a
                # PARTIAL subdir marker cannot use the full-corpus incremental
                # diff: that diff is computed against the entire stored file
                # set, and layering it onto a partial marker would leave the
                # marker claiming less coverage than the index now has. Rebuild
                # once to establish `source_roots == [""]`; every later root
                # walk then takes the no-change path.
                #
                # ⚠ DISCLOSED MIGRATION: the first full-root index after
                # upgrading is a rebuild for anyone whose index was last written
                # by a subdir walk. It happens once per index, not per run.
                incremental = False
                _rebuild_for_root_marker = True
                logger.info(
                    "index_folder: full-root walk supersedes partial source_roots "
                    "for %s/%s; rebuilding once to establish the full-root marker",
                    owner,
                    repo_name,
                )
            elif _existing_source_root == _git_root:
                # Full-root re-walk of an index already marked full-root: leave
                # `_merge_with_existing` unset so the incremental diff runs.
                # #1397: also a `paths=` run over a PARTIAL marker. The
                # migration above is a full rebuild and a `paths=` run holds
                # the listed files only; the incremental save keeps the stored
                # marker, which claims less coverage than the index has, never
                # more.
                pass
            elif _existing_source_root and paths is not None:
                # #1397: this rebuild deletes the stored index and saves the
                # walk, and a `paths=` walk holds the listed files only.
                result = {
                    "success": False,
                    "error": (
                        "This index was built by v1.95 with subdir-relative paths and must "
                        "be rebuilt once by a run without paths=; nothing was changed."
                    ),
                }
                if warnings:
                    result["warnings"] = warnings
                return result
            elif _existing_source_root:
                _v195_legacy_rebuild = True
                # Drop the legacy index so the full-save path below
                # creates a clean v1.96-format replacement.  Without this,
                # `incremental_save` would try to layer the new walk on
                # top of the legacy file set, leaving subdir-relative
                # paths from v1.95 mixed with git-root-relative paths
                # from v1.96.
                try:
                    store.delete_index(owner, repo_name)
                except Exception:
                    logger.debug("legacy v1.95 index delete failed", exc_info=True)
                logger.warning(
                    "Existing index for %s/%s was created by v1.95 with "
                    "subdir-relative paths (source_root=%s); rebuilding "
                    "fresh under v1.96 git-root-relative format.",
                    owner, repo_name, _existing_source_root,
                )
                warnings.append(
                    "Existing v1.95 index detected with subdir-relative file "
                    "paths; rebuilding under the v1.96 git-root-relative "
                    "scheme.  Re-run any prior subdir indexes against the "
                    "same clone so they re-merge into this index."
                )

        # ── Branch-aware indexing ──
        # Detect current git branch. If a base index exists and we're on a
        # different branch, save as a branch delta instead of overwriting the base.
        # ⚠⚠ DORMANT (L-196, jjg 2026-10-15): no full save records the base's
        # branch, so `_base_branch` falls back to the current one and delta mode
        # never starts; and no reader composes a branch view. The index follows
        # the checked-out tree, which is what every reader assumes
        # (tests/test_index_follows_the_checked_out_tree.py). Enabling the
        # writer without the read path would serve a stale base on a branch.
        _current_branch = _get_git_branch(folder_path)
        _is_branch_delta = False
        _base_branch: str = ""

        # Always load the base index (branch="") to check if it exists. A
        # selective view, for the reason given at `_existing_for_collision`.
        existing_index = store.open_selective(owner, repo_name)
        if existing_index is None:
            existing_index = store.load_index(owner, repo_name)

        if existing_index is not None and _current_branch:
            # Read stored base_branch from meta — defaults to "" (first indexed branch)
            _base_branch = getattr(existing_index, "branch", "") or ""
            if not _base_branch:
                # First time: the existing index becomes the base; record its branch
                _base_branch = _current_branch  # base IS this branch

            if _current_branch != _base_branch:
                # We're on a non-base branch — use branch delta mode.
                # Load the branch-composed index for incremental comparison.
                _is_branch_delta = True
                existing_index = store.load_index(owner, repo_name, branch=_current_branch)
                logger.info(
                    "Branch-aware indexing: current='%s', base='%s' → delta mode",
                    _current_branch, _base_branch,
                )

        if existing_index is None and store.has_index(owner, repo_name):
            rebuild_reason, _rebuild_message = describe_unloadable_index(
                store, owner, repo_name
            )
            logger.warning(
                "index_folder unloadable_index — %s/%s: %s; full re-index required",
                owner, repo_name, rebuild_reason,
            )
            warnings.append(_rebuild_message)
        elif paths is not None and (
            _due := (
                "parser_generation_upgrade" if _needs_parser_upgrade(existing_index)
                else _racket_reparse_reason(existing_index)
            )
        ):
            # #1397: a full re-parse is due (generation bump or Racket change),
            # but under `paths=` a "full" run re-parses the listed files only
            # and saves them as the whole index. Re-read the listed files with
            # the current parser, keep the rest, and leave the generation where
            # it is (an incremental save does not stamp it), so the next run
            # without `paths=` does the full re-parse. A slice campaign
            # (`force_reparse=True`, #395) is this case too and owns the stamp
            # itself (tools/refresh.py). One branch for both reasons: each
            # `elif` here is a nesting level to Python's parser
            # (tests/test_nesting_depth_channels.py).
            force_reparse = True
            if not _caller_force_reparse:
                warnings.append(_paths_kept_due_warning(_due))
        elif _needs_parser_upgrade(existing_index):
            # One-off full re-parse after an extraction-semantics bump (#414).
            # Reported through the same fields a caller already reads for an
            # unreadable index, so a substituted rebuild always has a reason.
            #
            # ⚠⚠ Exempted for a forced subset refresh (v1.108.259, #395). A
            # caller passing `paths=` AND `force_reparse=True` is running the
            # upgrade in bounded SLICES on purpose. Escalating to a full
            # reindex here would run the entire unbounded maintenance event
            # inside every slice — measured on an 8-file fixture as four full
            # re-parses where four bounded ones were requested, which on the
            # fleet this was written for is worse than doing nothing.
            #
            # The campaign owns coverage and the generation stamp instead; see
            # tools/refresh.py. Since #1397 every `paths=` run skips it (the
            # branch above), because under `paths=` the escalation saved the
            # listed files as the whole index; a run without `paths=` still
            # escalates, so the upgrade is never skipped, only deferred.
            incremental = False
            rebuild_reason = "parser_generation_upgrade"
            logger.warning(
                "index_folder parser_generation_upgrade — %s/%s: stored=%s current=%s; "
                "re-parsing every file once",
                owner, repo_name,
                getattr(existing_index, "parser_generation", 0), PARSER_GENERATION,
            )
            warnings.append(PARSER_UPGRADE_WARNING)
        elif (_racket_reason := _racket_reparse_reason(existing_index)):
            # Two Racket-only escalations, same shape as the generation bump
            # above and the same exemption for a bounded slice campaign, each
            # with its own reason so a caller can tell them apart:
            # `racket_index_predates_gate` -- the index carries no config
            # stamp, so it was built before the Racket extraction changes of
            # 2026-08-27 and may hold symbols the `#lang` gate now refuses;
            # `racket_reader_changed` -- the index's `.rkt` files were parsed
            # by an earlier reader generation (or by tree-sitter, which stamped
            # nothing); `racket_config_changed` -- `racket_definition_forms` /
            # `racket_langs` differ from the stamp, and they change what the
            # parser emits for UNCHANGED content, which the incremental path
            # never re-reads.
            incremental = False
            rebuild_reason = _racket_reason
            if _racket_reason == "racket_index_predates_gate":
                logger.warning(
                    "index_folder racket_index_predates_gate — %s/%s: this index holds "
                    "Racket files and predates the Racket #lang gate; re-parsing every file once",
                    owner, repo_name,
                )
                warnings.append(
                    "This index holds Racket files and was built before the Racket #lang gate; "
                    "every file was re-parsed once so its Racket symbols match the current parser."
                )
            elif _racket_reason == "racket_reader_changed":
                logger.warning(
                    "index_folder racket_reader_changed — %s/%s: this index's Racket files "
                    "were parsed by an earlier reader; re-parsing every file once",
                    owner, repo_name,
                )
                warnings.append(
                    "This index's Racket files were parsed by an earlier Racket reader; "
                    "every file was re-parsed once so its Racket symbols match the current one."
                )
            else:
                logger.warning(
                    "index_folder racket_config_changed — %s/%s: racket_definition_forms "
                    "or racket_langs differ from the index's stamp; re-parsing every file once",
                    owner, repo_name,
                )
                warnings.append(
                    "Racket config (racket_definition_forms / racket_langs) changed since this "
                    "index was built; every file was re-parsed once so the declarations apply."
                )
        elif (
            (_cut_before := _stored_provider_cut(existing_index))
            and paths is None
            and not _is_branch_delta
            and _merge_with_existing is None
        ):
            # L-190: a provider the budget cut on an earlier pass left its
            # context off every file, and an incremental pass re-reads only the
            # changed ones, so the gap would outlive the slow moment that made
            # it. Re-parse everything once so the provider runs again. Only a
            # pass over the whole tree can clear the record, so a targeted pass
            # (`paths=`), a subdir walk and a branch delta (whose index inherits
            # the base's metadata and cannot save its own) keep it instead.
            incremental = False
            rebuild_reason = "context_provider_cut"
            logger.warning(
                "index_folder context_provider_cut — %s/%s: %s cut by the provider "
                "budget on the last pass; re-parsing every file so it runs again",
                owner, repo_name, ", ".join(_cut_before),
            )
            warnings.append(
                f"Context provider(s) {', '.join(_cut_before)} ran out of time on the last "
                f"index pass, so their context was missing from this index; every file was "
                f"re-parsed so they run again. A provider that runs out of time on every pass "
                f"makes every index_folder a full re-parse: raise "
                f"JCODEMUNCH_PROVIDER_BUDGET_SECONDS or set context_providers=false."
            )

        # Discovery pass — resolve rel_paths and collect mtimes without
        # reading file contents (P2-5: avoids 200MB-1GB allocation
        # for large projects). Content is read on-demand later.
        file_mtimes: dict[str, int] = {}
        rel_path_map: dict[str, Path] = {}  # rel_path -> absolute Path
        # Files discovery ACCEPTED that this pass still drops. Every `continue`
        # below used to be silent, so the corpus could end up smaller than the
        # walk reported with nothing anywhere recording the difference — the
        # index then answered `fresh` while whole files were missing (#375
        # sub-problem C: "learned 7,659 of 9,634 files, still reports itself up
        # to date"). A drop we cannot name is the one that must be counted.
        post_discovery_drops: dict[str, int] = {}

        def _drop(reason: str) -> None:
            post_discovery_drops[reason] = post_discovery_drops.get(reason, 0) + 1

        # The root resolved once for the whole loop. `validate_path` resolved
        # it again per file, one system call per file. Each file is still
        # resolved and checked. Discovery (`security._should_index_file`)
        # still resolves the root per file; that check is not cached here.
        _folder_resolved = str(folder_path.resolve())
        for file_path in source_files:
            if not validate_path(folder_path, file_path, root_resolved=_folder_resolved):
                _drop("outside_root")
                continue
            try:
                rel_path = file_path.relative_to(folder_path).as_posix()
            except ValueError:
                _drop("outside_root")
                continue
            ext = file_path.suffix
            if ext not in LANGUAGE_EXTENSIONS and get_language_for_path(str(file_path)) is None:
                # Discovery's `_should_index_file` applies CONFIG-driven language
                # gating; this applies the LANGUAGE_EXTENSIONS registry. When the
                # two disagree a file passes the walk and dies here, so the
                # divergence has to be visible rather than inferred.
                _drop("no_language")
                continue
            try:
                file_mtimes[rel_path] = os.stat(file_path).st_mtime_ns
            except OSError as e:
                warnings.append(f"Failed to stat {file_path}: {e}")
                _drop("stat_failed")
                continue
            rel_path_map[rel_path] = file_path

        if post_discovery_drops:
            logger.info(
                "Post-discovery drops (accepted by the walk, not indexed): %s",
                post_discovery_drops,
            )

        def _read_file(rel_path: str) -> str | None:
            """Re-read a file by its rel_path. Returns content or None on error."""
            abs_path = rel_path_map[rel_path]
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                    return f.read()
            except Exception as e:
                warnings.append(f"Failed to read {abs_path}: {e}")
                return None

        _hash_file_cache: dict[str, str] = {}  # rel_path -> content

        def _hash_file(rel_path: str) -> str:
            """Read and hash a single file on demand; cache content for parse step.

            A file that cannot be read hashes to "", as `_hash_uncached` does:
            it reads as changed, the parse step's read fails too, and the file
            goes to the unreadable record and `unread_files` with its rows
            kept. The error once escaped change detection and failed the whole
            walk, so one locked file left every other edit unindexed (L-350).
            """
            abs_path = rel_path_map[rel_path]
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                    content = f.read()
            except OSError:
                logger.debug("Change detection could not read %s", abs_path, exc_info=True)
                return ""
            _hash_file_cache[rel_path] = content
            return _file_hash(content)

        # Force full reindex if invalidate_cache was called for this repo.
        # Handles cases where the DB deletion failed (e.g. Windows WAL
        # file-locking) and load_index still returns the old index.
        _repo_full = f"{owner}/{repo_name}"
        try:
            from .invalidate_cache import _force_full_reindex
            # #1397: under `paths=` a full rebuild covers the listed files
            # only, so leave the request pending for a run without `paths=`.
            if _repo_full in _force_full_reindex and paths is None:
                _force_full_reindex.discard(_repo_full)
                incremental = False
                logger.info(
                    "index_folder: forcing full reindex for %s (post-invalidation)",
                    _repo_full,
                )
        except ImportError:
            pass

        # Incremental path: detect changes using mtime fast-path.  Disabled
        # when v1.96 subdir-merge mode is active (`_merge_with_existing`)
        # because the new walk only covers `walk_prefix` while the existing
        # index covers other subdirs — incremental's "changed/new/deleted"
        # accounting against the full existing file set would mis-attribute
        # carryover files as deleted.
        #
        # Exception: a RE-walk of a subdir already recorded in `source_roots`.
        # Scoping `deleted` to `walk_prefix` removes the mis-attribution, and
        # `incremental_save` leaves every unlisted (carried) file untouched, so
        # a scheduled `index <subdir>` no longer re-parses the whole subdir.
        _subdir_incremental = (
            _merge_with_existing is not None
            and not _is_branch_delta
            and walk_prefix in (getattr(_merge_with_existing, "source_roots", None) or [])
        )
        _cap_rebuild_warning: Optional[str] = None
        _cap_fallback_reason: Optional[str] = None
        _cap_stale: set = set()
        # A full re-parse replaces the whole stored index with what this walk
        # found. Under the cap, that would drop every file the cap cut from an
        # index built past it (by the CLI). Update the changed files instead and
        # say what is still due; the CLI re-parses everything.
        if (
            not incremental
            and existing_index is not None
            and _cap_dropped_rels
            and paths is None
            and _merge_with_existing is None
            and not _rebuild_for_root_marker
            and _cap_dropped_rels & set(getattr(existing_index, "source_files", None) or [])
        ):
            incremental = True
            if PARSER_UPGRADE_WARNING in warnings:
                warnings.remove(PARSER_UPGRADE_WARNING)
            _cap_rebuild_warning = _cap_kept_warning(
                rebuild_reason, max_files, folder_path, _cap_walk_discovered,
                cap_key=cap_key,
            )
            _cap_fallback_reason = rebuild_reason
            warnings.append(_cap_rebuild_warning)
            rebuild_reason = None

        if incremental and existing_index is not None and (
            _merge_with_existing is None or _subdir_incremental
        ):
            if _paths_forced:
                # #1397: said here, where an index exists to keep.
                warnings.append(
                    "incremental=False with paths= re-parsed the listed files only and "
                    "kept every other indexed file. To re-parse the whole repository, "
                    "call index_folder without paths="
                )
            # A walk of the root clears an unreadable count with no names, so
            # it first hashes every file: the rows that count covers may hold
            # a replacement that kept its mtime (Codex review on #1567).
            # A capped walk keeps files unread, so it keeps the count instead.
            _verify_all = paths is None and walk_prefix == "" and not _cap_dropped_rels and _unnamed_unreadable(getattr(existing_index, "coverage", None)) > 0
            changed, new, deleted, computed_hashes, updated_mtimes = (
                store.detect_changes_with_mtimes(
                    owner, repo_name,
                    _moved_mtimes(file_mtimes) if _verify_all else file_mtimes,
                    _hash_uncached(rel_path_map) if _verify_all else _hash_file,
                )
            )
            if _verify_all:
                updated_mtimes = {fp: file_mtimes[fp] for fp in updated_mtimes}
                # The parse reads each changed file again: its stored hash
                # must be the hash of the bytes parsed, not of the first read.
                computed_hashes = {}
            if _subdir_incremental:
                deleted = [
                    fp for fp in deleted
                    if not _file_outside_walk_prefix(fp, walk_prefix)
                ]

            # The cap cut these files from THIS walk; they are still on disk and
            # still wanted, so they are not deleted. A file gone from disk or
            # newly excluded is not in the set and still leaves.
            if _cap_dropped_rels:
                deleted = [fp for fp in deleted if fp not in _cap_dropped_rels]
                _inc_stored = set(getattr(existing_index, "source_files", None) or [])
                _inc_kept = _cap_dropped_rels & _inc_stored
                # A kept file this call did not re-read is present only if it
                # has not changed since it was parsed: the rest count as cut.
                _cap_stale = _stale_kept(
                    _cap_dropped_paths, folder_path, existing_index, _inc_kept
                )
                _cap_status = _cap_status_for_kept(
                    _cap_status, _cap_dropped_rels, _inc_stored - _cap_stale,
                )
                if _inc_kept:
                    _cap_status = _with_cli_remedy(_cap_status, folder_path)
                if _inc_kept and _cap_rebuild_warning is None:
                    _cap_rebuild_warning = _cap_kept_warning(
                        None, max_files, folder_path, _cap_walk_discovered,
                        len(_cap_stale), cap_key=cap_key,
                    )
                    warnings.append(_cap_rebuild_warning)
                elif _cap_rebuild_warning is not None and _cap_stale:
                    _updated = _cap_kept_warning(
                        _cap_fallback_reason, max_files, folder_path,
                        _cap_walk_discovered, len(_cap_stale), cap_key=cap_key,
                    )
                    warnings[warnings.index(_cap_rebuild_warning)] = _updated
                    _cap_rebuild_warning = _updated

            # A file discovery could not read is on disk: its stored rows stay.
            if _unreadable_now:
                deleted = [fp for fp in deleted if not _kept_as_unread(fp, folder_path, _unreadable_rels, _unreadable_dir_keys)]
            # A subfolder walk keeps the stored files outside it: so do the
            # parse failures recorded for them.
            _outside_walk = _stored_outside_walk(existing_index, walk_prefix)
            _prior_cov = getattr(existing_index, "coverage", None)
            _stored_files = set(getattr(existing_index, "source_files", None) or [])
            # The stored files this call keeps without a read: their recorded
            # parse failures stay with their rows.
            _kept_unread = {
                fp for fp in _stored_files
                if _kept_as_unread(fp, folder_path, _unreadable_rels, _unreadable_dir_keys)
            } if _unreadable_now else set()

            # A walk with a watcher change set (discover=True, or a fast path
            # that fell through) knows which files changed. The mtime check can
            # miss a named edit (a replacement that keeps the mtime, or a save
            # that failed after it wrote), so each named file the walk kept is
            # parsed again. Only files this walk accepted: its filters stand.
            if changed_paths:
                _settled_named = set(changed) | set(new) | set(deleted)
                _named = set()
                for _ch in changed_paths:
                    _ctype, _cpath, _ = _watcher_change_parts(_ch)
                    if _ctype == "deleted":
                        continue
                    _rel = _rel_to_root(Path(_cpath), folder_path)
                    if _rel is not None and _rel in file_mtimes and _rel not in _settled_named:
                        _named.add(_rel)
                if _named:
                    changed = sorted(set(changed) | _named)

            # Subset refresh (paths=[...]): detect_changes_with_mtimes diffs the
            # supplied subset against the ENTIRE stored index, so every unlisted
            # indexed file lands in `deleted`. Rescope `deleted` to only the files
            # the caller actually listed — a subset refresh must never prune
            # unlisted files, while still removing a listed file that was deleted
            # on disk. Listing the root ('.' / '') preserves full-corpus diff
            # semantics. Applies to both the normal and branch-delta saves below
            # (they share `deleted`). (#333)
            if requested_rels is not None:
                old_files = (
                    set((existing_index.file_hashes or {}).keys())
                    if existing_index is not None else set()
                )
                _listed_rels = _listed_in_index_terms(requested_rels, walk_prefix)
                covered = {fp for fp in old_files if _covered_by_listed(fp, _listed_rels)}
                # Files this call's cap cut are not deleted here either: the
                # rescope recomputes `deleted`, so the cap exclusion above has
                # to be applied again, and so does the unreadable one.
                deleted = sorted(
                    fp for fp in covered - set(file_mtimes) - _cap_dropped_rels
                    if not _kept_as_unread(fp, folder_path, _unreadable_rels, _unreadable_dir_keys)
                )

                # v1.108.259 (#395): re-parse the listed files even when their
                # content is unchanged. `detect_changes_with_mtimes` compares
                # hashes, so a subset refresh over untouched files is otherwise
                # a correct no-op — right for an edit, wrong for a parser
                # generation upgrade, where the bytes are identical and the
                # stored symbols are what is wrong.
                #
                # ⚠ Scoped to `requested_rels` deliberately. Forcing without an
                # explicit list would mean re-parsing the whole corpus in one
                # call, i.e. exactly the unbounded maintenance event #395 exists
                # to avoid.
                if force_reparse:
                    _already = set(changed) | set(new) | set(deleted)
                    _known = set((existing_index.file_hashes or {}).keys())
                    _forced = [
                        fp for fp in sorted(file_mtimes)
                        if fp not in _already and fp in _known
                    ]
                    if _forced:
                        changed = sorted(set(changed) | set(_forced))
                        logger.info(
                            "index_folder: force_reparse promoted %d unchanged file(s)",
                            len(_forced),
                        )

            # A file whose cached copy is gone is re-parsed even when unchanged:
            # nothing that reads its text sees what it uses.
            _settled = set(changed) | set(new) | set(deleted)
            _restore = store.missing_cached_copies(
                owner, repo_name,
                [
                    fp for fp in sorted(file_mtimes)
                    if fp not in _settled
                    and existing_index is not None
                    and fp in (existing_index.file_hashes or {})
                ],
            )
            if _restore:
                changed = sorted(set(changed) | set(_restore))
                logger.info("index_folder: %d file(s) had no cached copy; re-parsed", len(_restore))

            # A file the unreadable record names, and readable now, is read
            # again whatever its mtime (`_unverified_to_recheck`).
            _recheck = _unverified_to_recheck(
                _prior_cov, file_mtimes, _stored_files, set(changed) | set(new) | set(deleted),
            )
            if _recheck:
                changed = sorted(set(changed) | _recheck)

            if not changed and not new and not deleted:
                _refresh_git_head_if_advanced(
                    store, owner, repo_name, folder_path,
                    existing_index.git_head if existing_index else None,
                )
                _no_change_result = {
                    "success": True,
                    "embeddings_reclaimed": _publication_stats["embeddings_reclaimed"],
                    "message": "No changes detected",
                    "repo": f"{owner}/{repo_name}",
                    "folder_path": _folder_display,
                    "changed": 0, "new": 0, "deleted": 0,
                    "duration_seconds": round(time.monotonic() - t0, 2),
                }
                _stamp_incremental_outcome(
                    _no_change_result, _requested_incremental, True
                )
                if _cap_rebuild_warning:
                    # The re-parse that was due did not run: say so even here.
                    _no_change_result["warnings"] = [_cap_rebuild_warning]
                elif _paths_forced or (paths is not None and warnings):
                    # #1397: a substituted mode or a deferred re-parse is said
                    # on a no-change run too.
                    _no_change_result["warnings"] = list(warnings)
                if _unreadable_named:
                    # Nothing changed that could be read: a named file that
                    # could not be is still pending.
                    _no_change_result["unread_files"] = _unreadable_named
                if _unreadable_now:
                    # The kept rows make this a no-change walk, so it says
                    # what it could not read, as a walk that saved does.
                    _no_change_result["discovery_skip_counts"] = skip_counts
                    _no_change_result["warnings"] = list(dict.fromkeys(_no_change_result.get("warnings", []) + warnings))
                # Nothing changed, but this walk may still see files the index
                # lacks: new files past the cap. Record what it saw, so the
                # stored cap status and coverage stay true to the index.
                _stored_cap = getattr(existing_index, "file_cap_status", None) or {}
                _cap_to_save = _cap_status_to_save(_cap_status, paths, existing_index)
                _nc_unreadable = _carried_unreadable(
                    _prior_cov, walk_prefix, _unreadable_now, _cap_dropped_rels,
                )
                _nc_withheld = _withheld_files_for(
                    _prior_cov, _oversize_found, folder_path, walk_prefix, paths is not None,
                )
                _coverage_moved = paths is None and (
                    _nc_unreadable != _stored_record(_prior_cov)
                    or _nc_withheld != _withheld_files_for(_prior_cov, (), folder_path, walk_prefix, True)
                    or _record_is_older(
                        [*_nc_withheld, *_nc_unreadable[0]], folder_path, _prior_cov, walk_prefix
                    )
                )
                if paths is not None:
                    # A listed route writes no coverage: it amends the record.
                    _store_parse_failures(store, owner, repo_name, (), (), unread=_unreadable_now, scopes=_listed_scopes, kept_inside=_cap_dropped_rels)
                _options_moved = paths is None and (
                    ((_prior_cov or {}).get(WALK_OPTIONS_KEY) or {}).get(walk_prefix) != _call_options
                )
                if _cap_to_save != _stored_cap or _coverage_moved or _options_moved:
                    store._sqlite.set_file_cap_status(owner, repo_name, _cap_to_save)
                    _nc_kept_files = (
                        (_cap_dropped_rels & set(getattr(existing_index, "source_files", None) or []))
                        - set(updated_mtimes)
                        - _cap_stale
                    )
                    _nc_kept = len(_nc_kept_files)
                    _nc_skips, _nc_accepted = _coverage_counts_with_kept(
                        skip_counts, len(source_files), _nc_kept
                    )
                    _nc_report = _build_coverage(
                        _nc_skips, len(updated_mtimes) + _nc_kept,
                        int((getattr(existing_index, "coverage", None) or {}).get("no_symbols_count", 0) or 0),
                        files_accepted=_nc_accepted,
                        post_discovery_drops=post_discovery_drops,
                        parse_failed=_carried_parse_failures(
                            getattr(existing_index, "coverage", None), (), (),
                            present=set(updated_mtimes) | _nc_kept_files | _kept_unread | _outside_walk,
                        ),
                        withheld_files=_nc_withheld,
                        unreadable_files=_nc_unreadable if paths is None else None,
                        prior_coverage=_prior_cov,
                        unparsed_files=set(updated_mtimes) | _nc_kept_files | _kept_unread | _outside_walk,
                        full_root=paths is None and not walk_prefix,
                    )
                    if paths is None:
                        _nc_report = _with_walk_options(_nc_report, _prior_cov, walk_prefix, _call_options, _walk_started_ns)
                    _record_coverage(store, owner, repo_name, _nc_report)
                # This ran a full discovery walk, so a still-truncated index
                # stays loud even when nothing changed (#366).
                _attach_cap_report(_no_change_result, _cap_status)
                _attach_provider_skips(_no_change_result, folder_path)
                return _no_change_result

            # Read changed + new files into memory
            files_to_parse = set(changed) | set(new)
            raw_files_subset: dict[str, str] = {}
            subset_hashes: dict[str, str] = {}
            _unread_changed: set[str] = set()
            _incr_total = len(files_to_parse)
            for _incr_idx, rel_path in enumerate(sorted(files_to_parse)):
                if progress_cb:
                    progress_cb(_incr_idx, _incr_total, rel_path)
                # Use content cached by _hash_file if available (avoids second read)
                content = _hash_file_cache.pop(rel_path, None) or _read_file(rel_path)
                if content is None:
                    _unread_changed.add(rel_path)
                    continue
                raw_files_subset[rel_path] = content
                subset_hashes[rel_path] = computed_hashes.get(rel_path, _file_hash(content))
            if progress_cb and _incr_total > 0:
                progress_cb(_incr_total, _incr_total, "Parsing complete")
            # A file discovery accepted and this read then failed (a named
            # file whose mtime did not move is read only here). A stored one
            # keeps its rows and stored mtime; a new one is not stored. As
            # `changed` with no content, `incremental_save` deleted its symbols
            # and the walk still reported success, so the watcher cleared its
            # retry (Codex review on #1567). Each goes in the unreadable
            # record, so a later read re-checks it whatever its mtime, and in
            # `unread_files`, so the watcher keeps the retry.
            if _unread_changed:
                changed = [c for c in changed if c not in _unread_changed]
                new = [n for n in new if n not in _unread_changed]
                files_to_parse -= _unread_changed
                _stored_mtimes = getattr(existing_index, "file_mtimes", None) or {}
                for _rel in _unread_changed:
                    if _rel in _stored_mtimes:
                        updated_mtimes[_rel] = _stored_mtimes[_rel]
                    else:
                        updated_mtimes.pop(_rel, None)
                _kept_unread |= _unread_changed & _stored_files

            # Shared pipeline: parse, enrich, summarize, extract metadata
            _incr_parse_failed: list[str] = []
            # (L-323) A re-parsed file's stored summaries, so a provider that
            # cannot answer does not leave its signature fallbacks over them.
            # Read for the changed files only, and only when an AI provider is
            # asked: the selective view's `.symbols` would load the whole corpus.
            _incr_summary_report: dict = {}
            _incr_stored: dict = {}
            if use_ai_summaries and changed:
                _incr_rows = store.read_file_symbols(owner, repo_name, sorted(set(changed)))
                if _incr_rows:
                    _incr_stored = _stored_summary_map(_incr_rows[2])
            new_symbols, incr_file_summaries, incr_file_languages, incr_file_imports, incremental_no_symbols = (
                parse_and_prepare_incremental(
                    files_to_parse=files_to_parse,
                    file_contents=raw_files_subset,
                    active_providers=active_providers,
                    use_ai_summaries=use_ai_summaries,
                    warnings=warnings,
                    repo=str(folder_path),
                    parse_failures=_incr_parse_failed,
                    stored_summaries=_incr_stored,
                    summary_report=_incr_summary_report,
                )
            )

            git_head = _get_git_head(folder_path) or ""
            incr_context_metadata = collect_metadata(active_providers) if active_providers else None
            # An incremental pass re-reads only changed files, so a stored cut
            # stays until a full pass clears it; a new cut joins it (L-190).
            incr_context_metadata = _stamp_provider_cut(
                incr_context_metadata,
                sorted(set(_stored_provider_cut(existing_index)) | set(_provider_cut_names(folder_path))),
                existing_index, carry_existing=True,
            )
            incr_context_metadata = _with_detected_profile(incr_context_metadata, _framework_profile)

            # ── Optional LSP enrichment (incremental path) ──
            try:
                from ..enrichment.lsp_bridge import is_lsp_enabled, enrich_call_graph_with_lsp, enrich_dispatch_edges
                if is_lsp_enabled(repo=str(folder_path)):
                    lsp_edges = enrich_call_graph_with_lsp(
                        root_path=str(folder_path),
                        symbols=new_symbols,
                        file_contents=raw_files_subset,
                        file_languages=incr_file_languages,
                        repo=str(folder_path),
                    )
                    if lsp_edges:
                        if incr_context_metadata is None:
                            incr_context_metadata = {}
                        incr_context_metadata["lsp_edges"] = lsp_edges
                        logger.info("LSP enrichment added %d edges (incremental)", len(lsp_edges))

                    dispatch_edges = enrich_dispatch_edges(
                        root_path=str(folder_path),
                        symbols=new_symbols,
                        file_contents=raw_files_subset,
                        file_languages=incr_file_languages,
                        repo=str(folder_path),
                    )
                    if dispatch_edges:
                        if incr_context_metadata is None:
                            incr_context_metadata = {}
                        incr_context_metadata["dispatch_edges"] = dispatch_edges
                        logger.info("LSP dispatch enrichment added %d edges (incremental)", len(dispatch_edges))
            except Exception:
                logger.debug("LSP enrichment skipped (incremental)", exc_info=True)

            # Use current and carried coverage before publication. A successful
            # save alone cannot establish that all present files were parsed.
            _publication_coverage = None
            if paths is None:
                # The files the cap cut and the index kept: `updated_mtimes` is
                # built from this walk, so it never holds them.
                _cov_kept_files = (
                    (_cap_dropped_rels & set(getattr(existing_index, "source_files", None) or []))
                    - set(updated_mtimes)
                    - _cap_stale
                )
                _cov_kept = len(_cov_kept_files)
                _cov_skips, _cov_accepted = _coverage_counts_with_kept(
                    skip_counts, len(source_files), _cov_kept,
                )
                # A new file whose read failed is stored nowhere and is in the
                # unreadable record, a withheld reason. Withheld files never
                # reach `files_accepted`; counted there too, it also read as
                # `unaccounted`, which no later repair cleared: `index_file`
                # stored the file and left the record, and the no-change
                # walks after it rewrote no coverage (Codex review on #1567).
                _cov_accepted -= len(_unread_changed - set(updated_mtimes))
                _publication_coverage = _build_coverage(
                    _cov_skips,
                    # The COMPOSED file set (carried + changed + new - deleted),
                    # not the walk's accepted list: on this path they are only
                    # equal if nothing was dropped, which is the thing being
                    # measured.
                    len(updated_mtimes) + _cov_kept,
                    len(incremental_no_symbols),
                    files_accepted=_cov_accepted,
                    post_discovery_drops=post_discovery_drops,
                    # The kept files are in the index, as last parsed: a failure
                    # recorded for one of them still holds.
                    parse_failed=_carried_parse_failures(
                        getattr(existing_index, "coverage", None),
                        files_to_parse, _incr_parse_failed,
                        present=set(updated_mtimes) | _cov_kept_files | _kept_unread | _outside_walk,
                    ),
                    withheld_files=_withheld_files_for(
                        getattr(existing_index, "coverage", None), _oversize_found,
                        folder_path, walk_prefix, paths is not None,
                    ),
                    unreadable_files=_carried_unreadable(
                        _prior_cov, walk_prefix, _unreadable_now | _unread_changed, _cap_dropped_rels,
                    ),
                    prior_coverage=_prior_cov,
                    unparsed_files=(
                        set(updated_mtimes) | _cov_kept_files | _kept_unread | _outside_walk
                    ) - files_to_parse,
                    full_root=paths is None and not walk_prefix,
                )
                _publication_coverage = _with_walk_options(
                    _publication_coverage, _prior_cov, walk_prefix, _call_options, _walk_started_ns
                )

            _full_deletion = not source_files and bool(deleted)
            if _is_branch_delta:
                # Save as branch delta instead of overwriting the base index
                base_index = store.load_index(owner, repo_name)  # base (no branch)
                store.save_branch_delta(
                    owner=owner, name=repo_name, branch=_current_branch,
                    changed_files=changed, new_files=new, deleted_files=deleted,
                    new_symbols=new_symbols,
                    raw_files=raw_files_subset,
                    git_head=git_head,
                    base_head=base_index.git_head if base_index else "",
                    file_hashes=subset_hashes,
                    file_mtimes=updated_mtimes,
                    file_languages=incr_file_languages,
                    file_summaries=incr_file_summaries,
                    file_imports=incr_file_imports,
                )
                # Load composed index for reporting
                updated = store.load_index(owner, repo_name, branch=_current_branch)
            else:
                updated = store.incremental_save(
                    owner=owner, name=repo_name,
                    changed_files=changed, new_files=new, deleted_files=deleted,
                    new_symbols=new_symbols,
                    raw_files=raw_files_subset,
                    git_head=git_head,
                    file_summaries=incr_file_summaries,
                    file_languages=incr_file_languages,
                    imports=incr_file_imports,
                    context_metadata=incr_context_metadata,
                    file_hashes=subset_hashes,
                    file_mtimes=updated_mtimes,
                    # Refresh the package registry so a manifest add/rename on
                    # the incremental path isn't stale until a full reindex (W7).
                    package_names=_extract_package_names(str(folder_path)),
                    # A whole-tree walk refreshes the cap status (self-heals
                    # when a raised cap now clears it) (#366); a path list
                    # keeps the stored one.
                    file_cap_status=_cap_status_to_save(_cap_status, paths, existing_index),
                    github_writes=_github_writes,
                    prune_embeddings=(
                        paths is None and not walk_prefix and not _empty_discovery
                        and _publication_coverage is not None
                        and _publication_coverage.get("complete") is True
                    ),
                    publication_stats=_publication_stats,
                )

            if paths is None:
                _record_coverage(store, owner, repo_name, _publication_coverage)
            elif not _is_branch_delta:
                # A listed route amends the unreadable record: what it read
                # leaves it, what it could not read joins it.
                _store_parse_failures(
                    store, owner, repo_name, files_to_parse, _incr_parse_failed, deleted,
                    unread=_unreadable_now | _unread_changed, verified=files_to_parse,
                    scopes=_listed_scopes, kept_inside=_cap_dropped_rels,
                )

            # An empty discovery over an existing index removed every indexed
            # file (#641). The deletion stands, because a moved-out tree is the
            # case it exists for and the next scan over a repopulated root
            # repairs the index in full (unlike `refresh`'s generation stamp,
            # which cannot be repaired and therefore refuses). It is DISCLOSED,
            # because the same shape is a bare mount point, a checkout switch
            # or a tree mid-restore, and the watcher's root reconciliation
            # reaches here unattended. Repair restores symbols, not provider
            # vectors. Keep them through this ambiguous empty publication.
            if _full_deletion:
                warnings.append(
                    f"full_deletion: discovery found no source files under {folder_path} "
                    f"and every indexed file ({len(deleted)}) was removed from the index. "
                    "If the tree is a mount point, a checkout mid-switch or a restore in "
                    "progress, the next index_folder over the repopulated root rebuilds it."
                )
            result = {
                "success": True,
                "embeddings_reclaimed": _publication_stats["embeddings_reclaimed"],
                "repo": f"{owner}/{repo_name}",
                "folder_path": _folder_display,
                "incremental": True,
                "changed": len(changed), "new": len(new), "deleted": len(deleted),
                "symbol_count": len(updated.symbols) if updated else 0,
                "indexed_at": updated.indexed_at if updated else "",
                "duration_seconds": round(time.monotonic() - t0, 2),
                "discovery_skip_counts": skip_counts,
                "no_symbols_count": len(incremental_no_symbols),
                "no_symbols_files": incremental_no_symbols[:50],
            }
            result.update(_summary_report_fields(_incr_summary_report))
            if _full_deletion:
                result["full_deletion"] = True
            if _unread_changed or _unreadable_named:
                # Absolute paths, the form the watcher keeps in its retry set.
                _read_failed = {str(rel_path_map[r]) for r in _unread_changed}
                result["unread_files"] = sorted(_read_failed | set(_unreadable_named))
            if _is_branch_delta:
                result["branch"] = _current_branch
                result["branch_delta"] = True
            if warnings:
                result["warnings"] = warnings
            _stamp_incremental_outcome(result, _requested_incremental, True)
            _attach_cap_report(result, _cap_status)
            grammar_pack.attach(result)
            _attach_provider_skips(result, folder_path)
            _maybe_apply_adaptive(folder_path, result)
            return result

        # Full index path — stream through files one at a time to avoid
        # loading all contents into memory simultaneously.
        # Compute hashes and collect mtimes during the per-file loop.
        file_hashes: dict[str, str] = {}
        all_symbols = []
        symbols_by_file: dict[str, list] = defaultdict(list)
        source_file_list = sorted(file_mtimes)
        file_imports: dict[str, list[dict]] = {}
        content_dir = store._content_dir(owner, repo_name)
        content_dir.mkdir(parents=True, exist_ok=True)

        no_symbols_files: list[str] = []
        _languages_with_symbols: set[str] = set()
        _total_files = len(source_file_list)
        from ..storage import text_filter as _text_filter

        _filter_rows: list = []
        _full_parse_failed: list[str] = []
        # Files this rebuild could not read: it stores no row for them, so
        # each goes in the unreadable record and in `unread_files`, and the
        # watcher keeps its retry (Codex review on #1567).
        _full_unread: set[str] = set()
        for _file_idx, rel_path in enumerate(source_file_list):
            if progress_cb:
                progress_cb(_file_idx, _total_files, rel_path)
            content = _read_file(rel_path)
            if content is None:
                _full_unread.add(rel_path)
                continue

            # Encode once — reused for both hashing and tree-sitter parsing
            content_bytes = content.encode("utf-8")
            file_hashes[rel_path] = _file_hash_bytes(content_bytes)

            # Write raw content to cache immediately, then process
            file_dest = store._safe_content_path(content_dir, rel_path)
            if file_dest:
                file_dest.parent.mkdir(parents=True, exist_ok=True)
                store._write_cached_text(file_dest, content)
                _filter_row = _text_filter.row_for(content_dir, rel_path, content)
                if _filter_row is not None:
                    _filter_rows.append(_filter_row)

            language = get_language_for_path(rel_path)
            if not language:
                no_symbols_files.append(rel_path)
                # content eligible for GC after this iteration
                continue
            try:
                # `parse_file` enforces the per-file budget itself, on this thread
                # (L-114 the parse, L-116 the Python side).
                symbols = parse_file(content, rel_path, language, source_bytes=content_bytes, repo=str(folder_path))
                if symbols:
                    all_symbols.extend(symbols)
                    symbols_by_file[rel_path].extend(symbols)
                    _languages_with_symbols.add(language)
                else:
                    no_symbols_files.append(rel_path)
                    logger.debug("NO SYMBOLS: %s", rel_path)
            except Exception as e:
                warnings.append(f"Failed to parse {rel_path}: {e}")
                logger.debug("PARSE ERROR: %s — %s", rel_path, e)
                _full_parse_failed.append(rel_path)

            # Extract imports while content is in scope
            imps = extract_imports(content, rel_path, language, repo=str(folder_path))
            if imps:
                file_imports[rel_path] = imps
            # content is discarded at end of iteration

        # One write for the whole walk: each row's stamp is its cached file's
        # stat after the write above, so a later rewrite makes it stale.
        _text_filter.store_rows(content_dir, _filter_rows)

        if progress_cb:
            progress_cb(_total_files, _total_files, "Parsing complete")

        logger.info(
            "Parsing complete — with symbols: %d, no symbols: %d",
            len(symbols_by_file),
            len(no_symbols_files),
        )

        # Enrich with context providers before summarization
        if active_providers and all_symbols:
            enrich_symbols(all_symbols, active_providers)

        # Merge extra imports from context providers (Blade refs, facades, etc.)
        if active_providers:
            collect_extra_imports(active_providers, file_imports)

        # Generate summaries — preserve existing summaries for unchanged files
        _folder_summary_report: dict = {}
        if all_symbols:
            _folder_existing_summaries: dict[tuple[str, str, str], str] | None = None
            _folder_unchanged_files: set[str] | None = None
            if (
                existing_index is not None
                and existing_index.file_hashes
                and existing_index.symbols
            ):
                _folder_unchanged_files = {
                    f for f, h in file_hashes.items()
                    if existing_index.file_hashes.get(f) == h
                }
                if _folder_unchanged_files:
                    from . import _indexing_pipeline
                    _folder_existing_summaries = _indexing_pipeline.preservable_summaries(
                        existing_index.symbols, _folder_unchanged_files
                    )
                    logger.info(
                        "index_folder full — %d/%d files unchanged, %d summaries preserved",
                        len(_folder_unchanged_files), len(file_hashes),
                        len(_folder_existing_summaries) if _folder_existing_summaries else 0,
                    )

            # summarizer_body_chars sends the text just parsed.
            def _cached_source(rel: str) -> Optional[str]:
                return store.text_as_indexed(
                    owner, repo_name, rel, file_hashes.get(rel), str(folder_path)
                )

            # (L-323) Stored summaries for the files this run re-summarizes, so
            # a provider that cannot answer leaves them in place.
            _folder_stored = (
                _stored_summary_map(existing_index.symbols)
                if use_ai_summaries and existing_index is not None and existing_index.symbols
                else {}
            )
            if _folder_existing_summaries and _folder_unchanged_files:
                from ._indexing_pipeline import _split_for_summarization
                _needs_summary, _already_summarized = _split_for_summarization(
                    all_symbols, _folder_existing_summaries, _folder_unchanged_files
                )
                _summarized = _summarize_with_kept(
                    _needs_summary, use_ai_summaries, str(folder_path), _cached_source,
                    _folder_stored, _folder_summary_report,
                ) if _needs_summary else []
                all_symbols = _summarized + _already_summarized
            else:
                all_symbols = _summarize_with_kept(
                    all_symbols, use_ai_summaries, str(folder_path), _cached_source,
                    _folder_stored, _folder_summary_report,
                )

        # Generate file-level summaries (single-pass grouping) using shared helpers
        file_symbols_map = defaultdict(list)
        for s in all_symbols:
            file_symbols_map[s.file].append(s)
        file_languages = _file_languages_for_paths(source_file_list, file_symbols_map)
        languages = _language_counts(file_languages)
        file_summaries = _complete_file_summaries(source_file_list, file_symbols_map, context_providers=active_providers)

        # Collect structured metadata from providers
        full_context_metadata = collect_metadata(active_providers) if active_providers else None

        # Merge framework profile metadata into context_metadata
        if _framework_profile:
            profile_meta = profile_to_meta(_framework_profile)
            if full_context_metadata:
                full_context_metadata.update(profile_meta)
            else:
                full_context_metadata = profile_meta

        # A full pass over the whole tree re-ran every provider over every
        # file, so its cuts replace the stored record. A subdir walk carries
        # files it never re-read and a branch delta saves no metadata of its
        # own, so those keep the record and add to it (L-190).
        _cut_now = set(_provider_cut_names(folder_path))
        if _merge_with_existing is not None or _is_branch_delta:
            _cut_now |= set(_stored_provider_cut(existing_index))
        _cap_keep: set = set()
        # The files the full save below writes. A capped walk or a subdir merge
        # also keeps files it did not re-parse; their recorded parse failures
        # carry (L-316).
        _pf_saved_files: list = list(source_file_list)
        full_context_metadata = _stamp_provider_cut(
            full_context_metadata, sorted(_cut_now),
            existing_index, carry_existing=False,
        )

        # Extract package names from manifest files
        _pkg_names: list[str] = []
        try:
            _pkg_names = _extract_package_names(str(folder_path))
        except Exception:
            logger.debug("extract_package_names failed for %s", folder_path, exc_info=True)

        # ── Optional LSP enrichment ──
        # When enabled, resolve unqualified call sites via language servers.
        # Results are stored in context_metadata["lsp_edges"] for the call graph.
        try:
            from ..enrichment.lsp_bridge import is_lsp_enabled, enrich_call_graph_with_lsp, enrich_dispatch_edges
            if is_lsp_enabled(repo=str(folder_path)):
                lsp_edges = enrich_call_graph_with_lsp(
                    root_path=str(folder_path),
                    symbols=all_symbols,
                    file_contents={},  # full path: LSP bridge reads from disk
                    file_languages=file_languages,
                    repo=str(folder_path),
                )
                if lsp_edges:
                    if full_context_metadata is None:
                        full_context_metadata = {}
                    full_context_metadata["lsp_edges"] = lsp_edges
                    logger.info("LSP enrichment added %d edges", len(lsp_edges))

                dispatch_edges = enrich_dispatch_edges(
                    root_path=str(folder_path),
                    symbols=all_symbols,
                    file_contents={},
                    file_languages=file_languages,
                    repo=str(folder_path),
                )
                if dispatch_edges:
                    if full_context_metadata is None:
                        full_context_metadata = {}
                    full_context_metadata["dispatch_edges"] = dispatch_edges
                    logger.info("LSP dispatch enrichment added %d edges", len(dispatch_edges))
        except Exception:
            logger.debug("LSP enrichment skipped", exc_info=True)

        # Save index — raw files already written to content dir above,
        # pass empty dict to skip duplicate writes.
        git_head = _get_git_head(folder_path) or ""

        if _is_branch_delta:
            # Full index on a non-base branch — diff against base and save as delta.
            base_index = store.load_index(owner, repo_name)  # base (no branch)
            if base_index is not None:
                base_files = set(base_index.source_files)
                current_files_set = set(source_file_list)

                delta_new = sorted(current_files_set - base_files)
                # #1397: under `paths=` the walk holds the listed files only;
                # an unlisted base file is not deleted (the save path is
                # dormant, L-196, but must not wake up with this defect).
                delta_deleted = sorted(
                    f for f in base_files - current_files_set
                    if paths is None
                    or _covered_by_listed(f, _listed_in_index_terms(requested_rels, walk_prefix))
                )
                delta_changed = sorted(
                    f for f in (current_files_set & base_files)
                    if file_hashes.get(f, "") != base_index.file_hashes.get(f, "")
                )

                # Gather symbols for changed/new files
                delta_files = set(delta_changed) | set(delta_new)
                delta_symbols = [s for s in all_symbols if s.file in delta_files]

                store.save_branch_delta(
                    owner=owner, name=repo_name, branch=_current_branch,
                    changed_files=delta_changed, new_files=delta_new,
                    deleted_files=delta_deleted,
                    new_symbols=delta_symbols,
                    raw_files={},  # already written to content dir
                    git_head=git_head,
                    base_head=base_index.git_head,
                    file_hashes={f: file_hashes[f] for f in delta_files if f in file_hashes},
                    file_mtimes={f: file_mtimes[f] for f in delta_files if f in file_mtimes},
                    file_languages={f: file_languages[f] for f in delta_files if f in file_languages},
                    file_summaries={f: file_summaries[f] for f in delta_files if f in file_summaries},
                    file_imports={f: file_imports[f] for f in delta_files if f in file_imports},
                )
                index = store.load_index(owner, repo_name, branch=_current_branch)
                if index is None:
                    index = base_index  # fallback
            else:
                # No base index — save as full (becomes the base)
                index = store.save_index(
                    owner=owner, name=repo_name,
                    source_files=source_file_list, symbols=all_symbols,
                    raw_files={}, languages=languages, file_hashes=file_hashes,
                    file_summaries=file_summaries, git_head=git_head,
                    source_root=str(folder_path), file_languages=file_languages,
                    display_name=folder_path.name, imports=file_imports,
                    context_metadata=full_context_metadata, file_mtimes=file_mtimes,
                    package_names=_pkg_names, git_root=_git_root,
                    file_cap_status=_cap_status_to_save(_cap_status, paths, base_index),
                    publication_stats=_publication_stats,
                    github_writes=_github_writes,
                )
        else:
            # v1.96: when an existing v1.96-format index covers the same
            # git_root, carry over files outside `walk_prefix` and union
            # them with the freshly walked subdir.  The collision-guard
            # block above sets `_merge_with_existing` only in this case.
            _save_source_files = source_file_list
            _save_symbols = all_symbols
            _save_file_hashes = file_hashes
            _save_file_summaries = file_summaries
            _save_file_languages = file_languages
            _save_file_mtimes = file_mtimes
            _save_file_blob_shas: dict = {}
            _save_imports = file_imports
            _save_languages = languages
            _save_context_metadata = full_context_metadata
            _save_pkg_names = _pkg_names
            _save_source_roots = [walk_prefix] if walk_prefix else [""]
            _save_parser_generation: Optional[int] = None

            # Every full save replaces the stored files inside this walk with
            # what the walk parsed, so a file the cap cut would leave the index.
            # Keep the stored copy of each one, whichever route led here: a
            # subdir merge, the root-marker rebuild, a forced rebuild the
            # incremental fallback above did not take. A file gone from disk or
            # newly excluded is not in the cut set and still leaves.
            _cap_base = _merge_with_existing if _merge_with_existing is not None else existing_index
            _cap_keep = (
                _cap_dropped_rels & set(getattr(_cap_base, "source_files", None) or [])
                # A v1.95 index keys its files from a subdir, not the git root,
                # so its names cannot be matched to this walk's: it is rebuilt.
                if _cap_base is not None and paths is None and not _v195_legacy_rebuild
                else set()
            )

            # #1397: under `paths=` this walk holds the listed files only, so
            # whichever route led to a full save (a subdir merge, a forced
            # rebuild, a caller's `incremental=False` with no prior index to
            # diff), every stored file the caller did not list is kept. Listed
            # entries are relative to the walked folder and stored files to the
            # git root, hence `walk_prefix`. A listed file gone from disk is
            # not kept. Listing the walked root keeps nothing, which is the
            # full-walk meaning of that call.
            _paths_keep: set = set()
            if paths is not None and _cap_base is not None and not _v195_legacy_rebuild:
                _listed = _listed_in_index_terms(requested_rels, walk_prefix)
                _paths_keep = {
                    fp for fp in (getattr(_cap_base, "source_files", None) or [])
                    if not _covered_by_listed(fp, _listed)
                }
            if _paths_keep:
                _cap_keep = set(_cap_keep) | _paths_keep

            if _merge_with_existing is not None or _cap_keep:
                merged = _merge_subdir_into_existing(
                    existing=_cap_base,
                    walk_prefix=walk_prefix,
                    new_source_files=source_file_list,
                    new_symbols=all_symbols,
                    new_file_hashes=file_hashes,
                    new_file_summaries=file_summaries,
                    new_file_languages=file_languages,
                    new_file_mtimes=file_mtimes,
                    new_file_imports=file_imports,
                    new_context_metadata=full_context_metadata or {},
                    new_pkg_names=_pkg_names or [],
                    keep=_cap_keep,
                    carry_outside_prefix=_merge_with_existing is not None,
                )
                _save_source_files = merged["source_files"]
                _pf_saved_files = list(_save_source_files)
                # Carried symbols (dicts) + freshly parsed Symbols.
                # save_index serializes Symbols itself; we pre-serialize
                # the carryover dicts by leaving them as dicts (save_index
                # path tolerates pre-serialized via _symbol_to_dict no-op).
                _save_symbols = merged["symbols"] + list(all_symbols)
                _save_file_hashes = merged["file_hashes"]
                _save_file_summaries = merged["file_summaries"]
                _save_file_languages = merged["file_languages"]
                _save_file_mtimes = merged["file_mtimes"]
                _save_file_blob_shas = merged["file_blob_shas"]
                _save_imports = merged["imports"]
                _save_languages = merged["languages"]
                if _merge_with_existing is not None:
                    # Only a subdir merge overlays the old metadata: a full walk
                    # re-ran every provider, so its record replaces the stored one.
                    _save_context_metadata = merged["context_metadata"]
                    _save_pkg_names = merged["package_names"]
                    _save_source_roots = merged["source_roots"]
                if _paths_keep and not (_cap_keep - _paths_keep):
                    # #1397: same rule as the cap keep below, without its cap
                    # status and warning, which describe a cap that did not cut.
                    _save_parser_generation = min(
                        int(getattr(_cap_base, "parser_generation", 0) or 0),
                        PARSER_GENERATION,
                    )
                    warnings.append(_paths_kept_warning(len(_paths_keep)))
                elif _cap_keep:
                    # The kept files were parsed by an older run: record the
                    # older generation, so an upgrade still due stays due.
                    _save_parser_generation = min(
                        int(getattr(_cap_base, "parser_generation", 0) or 0),
                        PARSER_GENERATION,
                    )
                    # Kept, but present only if unchanged since that parse.
                    _cap_stale = _stale_kept(
                        _cap_dropped_paths, folder_path, _cap_base, _cap_keep
                    )
                    _cap_status = _with_cli_remedy(
                        _cap_status_for_kept(
                            _cap_status, _cap_dropped_rels,
                            set(_save_source_files) - _cap_stale,
                        ),
                        folder_path,
                    )
                    if PARSER_UPGRADE_WARNING in warnings:
                        warnings.remove(PARSER_UPGRADE_WARNING)
                    warnings.append(
                        _cap_kept_warning(
                            rebuild_reason, max_files, folder_path,
                            _cap_walk_discovered, len(_cap_stale), cap_key=cap_key,
                        )
                    )
                logger.info(
                    "v1.96 subdir merge: %d carried + %d new = %d files "
                    "(%d source_roots: %s)",
                    len(_save_source_files) - len(source_file_list),
                    len(source_file_list),
                    len(_save_source_files),
                    len(_save_source_roots),
                    _save_source_roots,
                )

        # A complete full-root publication may reclaim vectors. Prepare this
        # from the current walk and carried records, never stored coverage alone.
        _publication_coverage = None
        if paths is None:
            _cov_kept_n = len(_cap_keep - _cap_stale)
            _cov_skips, _cov_accepted = _coverage_counts_with_kept(
                skip_counts, len(source_files), _cov_kept_n
            )
            _publication_coverage = _build_coverage(
                _cov_skips, len(source_file_list) + _cov_kept_n, len(no_symbols_files),
                files_accepted=_cov_accepted,
                post_discovery_drops=post_discovery_drops,
                parse_failed=_carried_parse_failures(
                    getattr(
                        _merge_with_existing if _merge_with_existing is not None else existing_index,
                        "coverage", None,
                    ),
                    source_file_list, _full_parse_failed, present=_pf_saved_files,
                ),
                withheld_files=_withheld_files_for(
                    getattr(
                        _merge_with_existing if _merge_with_existing is not None else existing_index,
                        "coverage", None,
                    ),
                    _oversize_found, folder_path, walk_prefix, False,
                ),
                # A rebuild stores no row it could not read, so the record is
                # this walk's, plus a merged index's entries outside it.
                unreadable_files=_carried_unreadable(
                    getattr(
                        _merge_with_existing if _merge_with_existing is not None else existing_index,
                        "coverage", None,
                    ),
                    walk_prefix, _unreadable_now | _full_unread, _cap_keep - _cap_stale,
                ),
                prior_coverage=getattr(
                    _merge_with_existing if _merge_with_existing is not None else existing_index,
                    "coverage", None,
                ),
                unparsed_files=set(_pf_saved_files) - set(source_file_list),
                full_root=paths is None and not walk_prefix,
            )
            _publication_coverage = _with_walk_options(
                _publication_coverage,
                getattr(
                    _merge_with_existing if _merge_with_existing is not None else existing_index,
                    "coverage", None,
                ),
                walk_prefix, _call_options, _walk_started_ns,
            )

        if not _is_branch_delta:
            index = store.save_index(
                owner=owner,
                name=repo_name,
                source_files=_save_source_files,
                symbols=_save_symbols,
                raw_files={},
                languages=_save_languages,
                file_hashes=_save_file_hashes,
                file_summaries=_save_file_summaries,
                git_head=git_head,
                source_root=str(folder_path),
                file_languages=_save_file_languages,
                display_name=folder_path.name,
                imports=_save_imports,
                context_metadata=_save_context_metadata,
                file_mtimes=_save_file_mtimes,
                package_names=_save_pkg_names,
                git_root=_git_root,
                source_roots=_save_source_roots,
                file_cap_status=_cap_status_to_save(_cap_status, paths, existing_index),
                parser_generation=_save_parser_generation,
                prune_embeddings=(
                    paths is None and not walk_prefix and not _empty_discovery
                    and _publication_coverage is not None
                    and _publication_coverage.get("complete") is True
                ),
                publication_stats=_publication_stats,
                file_blob_shas=_save_file_blob_shas,
                github_writes=_github_writes,
                replace_newer=_may_replace,
            )

        if paths is None:
            _record_coverage(store, owner, repo_name, _publication_coverage)
        else:
            _store_parse_failures(
                store, owner, repo_name, source_file_list, _full_parse_failed,
                unread=_unreadable_now | _full_unread, verified=source_file_list,
                scopes=_listed_scopes, kept_inside=_cap_dropped_rels,
            )

        # Identify languages that were indexed (symbols found) but have no import extractor
        _missing_import_extractors = sorted(
            lang for lang in _languages_with_symbols
            if lang not in _IMPORT_EXTRACTORS
        )

        result = {
            "success": True,
            "embeddings_reclaimed": _publication_stats["embeddings_reclaimed"],
            "repo": index.repo,
            "folder_path": _folder_display,
            "indexed_at": index.indexed_at,
            "file_count": len(source_file_list),
            "symbol_count": len(all_symbols),
            "file_summary_count": sum(1 for v in file_summaries.values() if v),
            "languages": languages,
            "files": source_file_list[:20],  # Limit files in response
            "duration_seconds": round(time.monotonic() - t0, 2),
            "discovery_skip_counts": skip_counts,
            "no_symbols_count": len(no_symbols_files),
            "no_symbols_files": no_symbols_files[:50],  # Show up to 50 for inspection
        }
        result.update(_summary_report_fields(_folder_summary_report))
        if _full_unread or _unreadable_named:
            # Absolute paths, the form the watcher keeps in its retry set.
            result["unread_files"] = sorted({str(rel_path_map[r]) for r in _full_unread} | set(_unreadable_named))
        if _is_branch_delta:
            result["branch"] = _current_branch
            result["branch_delta"] = True
        if _missing_import_extractors:
            result["missing_extractors"] = _missing_import_extractors
            result.setdefault("parse_warnings", []).append(
                f"Import graph incomplete for: {', '.join(_missing_import_extractors)}. "
                "Dead code and dependency analysis may be less accurate for these languages."
            )

        # Report context enrichment stats from all active providers
        if active_providers:
            enrichment = {}
            for provider in active_providers:
                enrichment[provider.name] = provider.stats()
            result["context_enrichment"] = enrichment

        if _framework_profile:
            result["framework_profile"] = _framework_profile.name

        if warnings:
            result["warnings"] = warnings

        # This path rebuilt the whole corpus. When the caller asked for an
        # incremental, that substitution is now a field, not a sentence (#413).
        _stamp_incremental_outcome(
            result, _requested_incremental, False, rebuild_reason
        )
        _attach_cap_report(result, _cap_status)
        grammar_pack.attach(result)
        _attach_provider_skips(result, folder_path)

        _maybe_apply_adaptive(folder_path, result)
        return result

    except NewerIndexFormat as e:  # a newer version rebuilt the index during this run
        return {"success": False, "error": str(e), "skipped": NEWER_FORMAT}
    except Exception as e:
        return {"success": False, "error": f"Indexing failed: {str(e)}"}
