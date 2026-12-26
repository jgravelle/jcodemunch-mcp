"""Re-index the files that changed since the index was built, before a read answers.

After a rebase, a branch switch or an edit made outside the agent, the index
still holds the old code and a search serves it; only the agent's own edits
reach the index without the watcher. With the ``refresh_on_read`` config key
on, the dispatcher calls :func:`refresh_before_read` before a read tool runs.

- **What changed** is asked of git, once per repository per cooldown: the
  indexed commit against the working tree (``git diff --name-status``) plus
  untracked files. A modified file whose mtime is not newer than the index's
  record is skipped, since the index already holds it (the edit hook ran).
- **Few changes** (at most :data:`REFRESH_MAX_FILES`) are re-indexed inline,
  through the watcher's change-set path.
- **Otherwise** the read answers from the index as it is, and the block says
  why (``too_many_files``, ``locked``, ``failed``) and names the MCP call that
  fixes it; a re-index that outlives the budget says ``in_progress``. The
  block is a body key every encoder carries, never ``_meta``, which a default
  install strips.
- **One budget**, :data:`REFRESH_BUDGET_SECONDS`, bounds the whole call on the
  caller's thread: every git call gets what is left of it as its timeout, the
  per-path walk rule stops at it, and the re-index is waited on for the rest.
  A budget that bounded only the wait left the git calls and the walk rule
  unbounded ahead of it (review). When git runs out of budget the answer is
  ``undetermined`` with ``unchecked: "budget"``, never "nothing stale".

Git repositories only: a non-git folder keeps today's per-row freshness flag.
It never waits on another writer, and never raises: any failure is a None.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Optional
from .git_read import git_env, git_read
from .path_names import leaves_its_folder

logger = logging.getLogger(__name__)

# Seeded, not calibrated. A check costs up to four git calls, so it runs at
# most once per repository per cooldown, in each server process.
REFRESH_COOLDOWN_SECONDS = 30.0
REFRESH_MAX_FILES = 50
# The caller's wall-clock bound for the WHOLE check: git, the walk rule and the
# wait on the re-index share it.
REFRESH_BUDGET_SECONDS = 2.0
# The same bound for the live-tree check. Longer: a refusal there is the whole
# answer, never a slightly older one, and 50,000 files take about two seconds
# to compare before anything is re-indexed.
LIVE_TREE_BUDGET_SECONDS = 5.0


class _BudgetExpired(Exception):
    """The check ran out of its budget before it had an answer."""


# The read tools that check first: each takes `repo` and answers from the
# index's symbols or file bodies. Index-writing and session tools never do.
READ_TOOLS = frozenset(
    {
        "search_symbols",
        "search_text",
        "get_symbol_source",
        "get_file_outline",
        "get_file_content",
        "get_ranked_context",
        "get_context_bundle",
        "find_references",
        "check_references",
        "find_importers",
        "get_call_hierarchy",
        "get_blast_radius",
    }
)

# Changed or untracked paths that are not indexed are asked of the walk's own
# rule one at a time. Past this many refusals the check stops asking, so a tree
# of files nobody indexes (an un-ignored `node_modules/`) costs a bounded scan;
# the answer then says the rest went unchecked, never that nothing is stale.
_MAX_REFUSALS_CHECKED = 200

_last_check: dict[str, float] = {}
# Repositories with a re-index running that outlived its answer's budget. A
# check skips them until it finishes, so writers never pile up per repository.
_in_flight: set[str] = set()
_lock = threading.Lock()


def reset_cooldowns() -> None:
    """Forget every cooldown (tests, and a deliberate re-index)."""
    with _lock:
        _last_check.clear()
        _in_flight.clear()


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _git(source_root: str, deadline: float, *args: str) -> Optional[bytes]:
    """stdout of a git command, None when it failed; raises when the budget is gone."""
    left = _remaining(deadline)
    if left <= 0:
        raise _BudgetExpired(args[0])
    try:
        out = subprocess.run(
            git_read(source_root, *args), env=git_env(),
            cwd=source_root,
            capture_output=True,
            timeout=left,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise _BudgetExpired(args[0]) from None
    except (OSError, subprocess.SubprocessError):
        logger.debug(
            "refresh_on_read: git %s failed in %s", args[:2], source_root, exc_info=True
        )
        return None
    return out.stdout if out.returncode == 0 else None


def _is_git_worktree(source_root: str, deadline: float) -> bool:
    out = _git(source_root, deadline, "rev-parse", "--is-inside-work-tree")
    return out is not None and out.strip() == b"true"


def _paths(out: bytes) -> list[str]:
    names = [p.replace("\\", "/") for p in out.decode("utf-8", errors="replace").split("\0") if p]
    return [name for name in names if not leaves_its_folder(name)]


def _in_indexed_folders(index, rel: str) -> bool:
    """False for a file outside the subfolders an index of only some of them covers."""
    roots = getattr(index, "source_roots", None) or []
    return not roots or "" in roots or any(rel == r or rel.startswith(r + "/") for r in roots)


def _spelled_on_disk(root: Path, rel: str, listed: dict) -> bool:
    """``rel`` exists under exactly this spelling, letter case included."""
    here = root
    for part in rel.split("/"):
        if here not in listed:
            try:
                listed[here] = set(os.listdir(here))
            except OSError:
                listed[here] = set()
        if part not in listed[here]:
            return False
        here = here / part
    return True


def _drop_recased(root: Path, indexed: set, on_disk: list, found: dict) -> None:
    """Mark the old name of a file renamed only in letter case as deleted.

    On Windows and macOS the old name still opens, so a stat calls it present.
    """
    recased = {rel.lower() for rel in on_disk}
    listed: dict = {}
    for rel in indexed.difference(on_disk):
        if rel.lower() in recased and not _spelled_on_disk(root, rel, listed):
            found[rel] = "deleted"


def _walk_files(
    root: Path, tops: list[str], deadline: float, rule,
    exclude: Optional[Path] = None, indexed: frozenset | set = frozenset(),
    unlisted: Optional[list] = None,
) -> list[str]:
    """Files the walk could take, relative to ``root``.

    ``tops`` are the folders the indexer walked ("" is the root). Each is
    started from as it was then: one below a skipped name (`build/app`) is
    never reached from the root, and its own config decides what it skips.
    ``rule`` (:class:`index_file.WalkRule`) prunes the directories the walk
    prunes, so an ignored tree costs one question and not one per file. A name
    in ``indexed`` needs no file-type question. ``exclude`` counts only inside
    the root: a project kept inside the index store is still a project.
    ``unlisted`` collects the folders (``dir/``) that could not be listed.
    """
    from .parser.languages import get_language_for_path

    out: list[str] = []
    base = root.resolve()
    if exclude is not None and base not in exclude.parents:
        exclude = None
    seen: set[Path] = set()

    def cannot_list(error: OSError) -> None:
        # `os.walk` passes over such a folder in silence, and what is in it
        # may use anything.
        if unlisted is not None and not isinstance(error, (FileNotFoundError, NotADirectoryError)):
            unlisted.append(Path(error.filename).relative_to(base).as_posix() + "/")

    # Each folder is walked under the name it has on disk, which is what an
    # ignore rule is matched against, and reported under the index's name.
    walks = (
        ((top, rule.top(top)), entry)
        for top in tops for entry in os.walk(rule.top(top), onerror=cannot_list)
    )
    for (top, start), (dirpath, dirnames, filenames) in walks:
        if _remaining(deadline) <= 0:
            raise _BudgetExpired("walk")
        # One resolve and one path object per directory, not per entry.
        here = Path(dirpath).resolve()
        if here == exclude or not _under(here, base):
            # The store, or a Windows junction out of the tree, which Python
            # before 3.12 walks into and the indexer refuses file by file.
            dirnames[:] = []
            continue
        below = Path(dirpath).relative_to(start).as_posix()
        folder = "/".join(p for p in (top, "" if below == "." else below) if p)
        prefix = folder + "/" if folder else ""
        dirnames[:] = [d for d in dirnames if not rule.prunes(here, prefix, d, filenames)]
        if here in seen:
            continue  # one indexed folder inside another
        seen.add(here)
        out += [
            rel for rel in (prefix + fn for fn in filenames)
            if rel in indexed or get_language_for_path(rel)
        ]
    return out


def _changes(
    source_root: str, indexed_head: Optional[str], index, deadline: float
) -> Optional[tuple[list[tuple[str, str]], bool]]:
    """((change_type, absolute path) list, every candidate checked), or None when git cannot say.

    What git names, for the refresh before an ordinary read. Git can only
    compare with a commit it still has: without one the folder is read from
    disk, as a folder without git is (:func:`_disk_changes`).
    """
    from .tools.index_file import WalkRule

    diff = _git(
        source_root, deadline,
        "diff", "--name-status", "--no-renames", "-z", "--relative", indexed_head, "--", ".",
    ) if indexed_head else None
    if diff is None:
        return _disk_changes(source_root, index, deadline)
    untracked = _git(
        source_root, deadline, "ls-files", "--others", "--exclude-standard", "-z", "--", "."
    )
    if untracked is None:
        return None
    indexed = set(getattr(index, "source_files", None) or ())
    mtimes = getattr(index, "file_mtimes", None) or {}
    root = Path(source_root)
    rule = WalkRule(index, root)
    found: dict[str, str] = {}
    candidates: list[str] = []
    parts = diff.decode("utf-8", errors="replace").split("\0")
    for status, rel in zip(parts[0::2], parts[1::2]):
        rel = rel.replace("\\", "/")
        if not status or not rel or leaves_its_folder(rel):
            continue
        if rel not in indexed:
            if not status.startswith("D"):
                candidates.append(rel)
            continue
        # ⚠⚠ Git's "deleted" is about the commit: `git reset` or `git rm
        # --cached` leaves the file on disk, and dropping it hid its uses.
        try:
            disk_ns = (root / rel).stat().st_mtime_ns
        except (FileNotFoundError, NotADirectoryError):
            found[rel] = "deleted"
            continue
        except OSError:
            found[rel] = "modified"  # cannot tell: git says it changed
            continue
        stored = mtimes.get(rel)
        if isinstance(stored, (int, float)) and disk_ns <= int(stored):
            continue  # the index already holds this edit
        found[rel] = "modified"
    candidates += [rel for rel in _paths(untracked) if rel not in indexed]
    # An indexed subfolder renamed in case alone is outside the recorded folders
    # as git spells it: its files stay under the name the index has.
    _drop_recased(root, indexed, [c for c in candidates if _in_indexed_folders(index, c)], found)
    _moved_over(root, index, found, deadline)
    added, complete = _indexable(root, rule, dict.fromkeys(candidates), deadline)
    for rel in added:
        found.setdefault(rel, "added")
    return [(kind, str(root / rel)) for rel, kind in sorted(found.items())], complete


def _disk_hash(path: Path) -> Optional[str]:
    """The hash ``index_folder`` stores for a file: sha256 of its text, read as
    the indexer reads it (UTF-8 with replacement, newlines as written)."""
    import hashlib

    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
            return hashlib.sha256(fh.read().encode("utf-8")).hexdigest()
    except OSError:
        return None


def _same_content(path: Path, index, rel: str) -> bool:
    """True only when the file on disk hashes to what the index stored."""
    stored = (getattr(index, "file_hashes", None) or {}).get(rel)
    return bool(stored) and _disk_hash(path) == stored


def _moved_over(root: Path, index, found: dict, deadline: float) -> None:
    """Add to ``found`` each file another one was moved over.

    A file moved over another of the same size and time leaves the replaced one
    looking untouched: files a checkout writes in one clock tick share a time.
    The file the content came from is the evidence, gone or no longer what was
    indexed, so every file recorded with ITS size and time is hashed. ⚠⚠ Every
    route that drops the gone file must ask this in the same pass, or the
    evidence goes with it (`sqlite_store.detect_changes_with_mtimes` does).
    """
    mtimes = getattr(index, "file_mtimes", None) or {}
    sizes = getattr(index, "file_sizes", None) or {}
    moved = {(mtimes.get(rel), sizes.get(rel)) for rel in found if mtimes.get(rel)}
    for rel in set(index.source_files or ()).difference(found) if moved else ():
        if (mtimes.get(rel), sizes.get(rel)) in moved:
            if _remaining(deadline) <= 0:
                raise _BudgetExpired("hash")
            if not _same_content(root / rel, index, rel):
                found[rel] = "modified"


def _under(path: Path, directory: Path) -> bool:
    """Both already resolved."""
    return path == directory or directory in path.parents


def _disk_changes(
    source_root: str, index, deadline: float, exclude: Optional[Path] = None,
    withheld_out: Optional[list] = None,
) -> tuple[list[tuple[str, str]], bool]:
    """What differs between the index and the disk, git or not.

    ⚠⚠ The live-tree check asks this and never git. Git leaves out files the
    indexer takes: tracked ones that were off the disk at index time, a
    submodule's or nested repository's, those a personal exclude list hides or
    an ignore pattern matches in another letter case; and it calls a file
    deleted that is on disk. Each was a "safe" over an unread caller, so the
    index's own walk is the only list of its files.

    This stats every indexed file against the mtime the index recorded, and
    walks the tree for files the index lacks. A file is dropped only when the
    disk shows it gone or a `.gitignore` names it now. The
    walk prunes the walk's own skip directories, and each candidate is asked
    of the walk's own rule (:func:`_indexable`). Raises :class:`_BudgetExpired`
    at the deadline, so a tree too large to check reads as unchecked, never as
    unchanged.
    """
    from .tools.index_file import WalkRule

    root = Path(source_root)
    rule = WalkRule(index, root)
    indexed = set(getattr(index, "source_files", None) or ())
    mtimes = getattr(index, "file_mtimes", None) or {}
    sizes = getattr(index, "file_sizes", None) or {}
    found: dict[str, str] = {}
    for rel in sorted(indexed):
        if _remaining(deadline) <= 0:
            raise _BudgetExpired("stat")
        try:
            st = os.stat(f"{source_root}/{rel}")
        except (FileNotFoundError, NotADirectoryError):
            found[rel] = "deleted"
            continue
        except OSError:
            found[rel] = "modified"  # cannot tell: re-index it
            continue
        if not stat.S_ISREG(st.st_mode):
            found[rel] = "deleted"  # a directory has the name now
            continue
        # DIFFERENT, not newer: a restored or copied file can carry an older
        # mtime. Any mtime or size difference is a candidate, and the hash
        # decides: the stored size is of the DECODED text, so a file that is
        # not valid UTF-8 never matches it and would re-index on every call.
        stored = mtimes.get(rel)
        size = sizes.get(rel) if hasattr(sizes, "get") else None
        if (
            not isinstance(stored, (int, float))
            or st.st_mtime_ns != int(stored)
            or (isinstance(size, int) and st.st_size != size)
        ) and not _same_content(root / rel, index, rel):
            found[rel] = "modified"
    unlisted: list[str] = []
    tops = list(getattr(index, "source_roots", None) or [""])
    walked = _walk_files(root, tops, deadline, rule, exclude, indexed, unlisted)
    _drop_recased(root, indexed, walked, found)
    candidates = [] if rule.capped else [rel for rel in walked if rel not in indexed]
    for rel in indexed:
        if _remaining(deadline) <= 0:
            raise _BudgetExpired("ignore rules")
        if rule.ignored_since(rel):
            found[rel] = "deleted"  # edited too, perhaps: a re-index refuses it
    _moved_over(root, index, found, deadline)
    added, complete = _indexable(
        root, rule, dict.fromkeys(candidates), deadline, withheld_out, by_disk=True
    )
    for rel in added:
        found.setdefault(rel, "added")
    if unlisted:
        if withheld_out is None:
            complete = False
        else:
            withheld_out += [(rel, "unreadable") for rel in unlisted]
    return [(kind, str(root / rel)) for rel, kind in sorted(found.items())], complete


def _indexable(
    root: Path, rule, candidates, deadline: float, withheld_out: Optional[list] = None,
    by_disk: bool = False,
) -> tuple[list[str], bool]:
    """(the not-yet-indexed paths a full walk would index, whether every candidate was asked).

    Asked of `index_file`'s `_walk_refusal`, the walk's own rule for one path,
    so a binary, a log or an un-ignored dependency tree is never counted as a
    stale file: re-indexing it changes nothing, and the walk would drop it.
    Stops once more than :data:`REFRESH_MAX_FILES` are found, since the answer
    is then "too many" whatever the rest are, and after
    :data:`_MAX_REFUSALS_CHECKED` refusals or at the deadline, reporting the
    rest as unchecked. The live-tree check (``withheld_out`` given) has only
    the deadline: files the walk refuses would otherwise block it for good.
    :meth:`WalkRule.left_out` answers for most of them without a file read.

    ⚠⚠ A file the walk's rule accepts may still be missing by CHOICE: left out
    by an option of the call that built the index. ``rule`` refuses it when
    the index recorded the option; an index that recorded none cannot say, so
    a file found on disk (``by_disk``) and not named new by git is withheld
    as ``not_indexed`` until `index_folder` runs, never added.
    """
    from .tools.index_file import _walk_refusal, _walk_root_for
    from .tools.index_folder import _scan_package_json_forced_paths

    # The walk rule pre-scans the tree for package.json files for every
    # candidate over the size cap (#25); once per check is enough, and that
    # one scan is the longest step the budget cannot cut short.
    memo: dict[Path, set[str]] = {}

    def forced_paths_for(walk_root: Path) -> set[str]:
        if walk_root not in memo:
            memo[walk_root] = _scan_package_json_forced_paths(walk_root)
        return memo[walk_root]

    source_root = root.resolve()
    out: list[str] = []
    refused = 0
    for rel in candidates:
        if _remaining(deadline) <= 0:
            return out, False
        if rule.left_out(rel):
            refused += 1
            if withheld_out is None and refused >= _MAX_REFUSALS_CHECKED:
                return out, False
            continue
        path = rule.on_disk(rel)
        if not path.is_file():
            continue
        try:
            refusal = _walk_refusal(
                path,
                source_root,
                _walk_root_for(rule.index, source_root, rel),
                rel,
                forced_paths_for=forced_paths_for,
                rule=rule,
            )
        except Exception:
            logger.debug("refresh_on_read: walk rule failed for %s", rel, exc_info=True)
            refusal = {"error": "unknown"}
        if refusal is None:
            if by_disk and not rule.knows_what_was_left_out(rel):
                if withheld_out is not None:
                    withheld_out.append((rel, "not_indexed"))
                continue
            out.append(rel)
            if len(out) > REFRESH_MAX_FILES:
                return out, True
        else:
            if withheld_out is not None:
                from .tools.index_folder import WITHHELD_SKIP_REASONS

                reason = refusal.get("skipped") or (
                    "unreadable" if refusal.get("error") == "unknown" else None
                )
                if reason in WITHHELD_SKIP_REASONS:
                    withheld_out.append((rel, reason))
            refused += 1
            if withheld_out is None and refused >= _MAX_REFUSALS_CHECKED:
                return out, False
    return out, True


def _index_write_locked(owner: str, name: str, storage_root: str) -> bool:
    from .storage import process_locks

    try:
        return (
            process_locks.inspect("indexwrite", f"{owner}/{name}", storage_root)
            is not None
        )
    except Exception:
        logger.debug("refresh_on_read: lock inspect failed", exc_info=True)
        return True  # cannot tell: do not write


def _by_walk(index, source_root: str, changes: list) -> dict:
    """``changes`` by the indexed folder that holds each ("" is the root)."""
    from .tools.index_file import WalkRule

    root = Path(source_root)
    rule = WalkRule(index, root)
    out: dict = {}
    for kind, path in changes:
        folder = rule.walk_of(Path(path).relative_to(root).as_posix())
        if folder and not (root / folder).is_dir():
            folder = ""  # deleted: a run must start at a folder that is there
        out.setdefault(folder, []).append((kind, path))
    return out


def _reindex(
    source_root: str, changes: list, storage_path: Optional[str], record_head: bool = True,
    index=None,
) -> dict:
    """Re-index ``changes`` as the walks that indexed them would.

    Each indexed folder is asked for on its own, with the options its walk was
    called with (:data:`WALK_OPTIONS_KEY`): its config is read from that folder
    and its ignore patterns are relative to it, so one call for the project
    root refused a file only the folder's own config takes, and refused one
    over the default size limit the first time it changed. Only the last call
    records HEAD.
    """
    from .tools.index_folder import WALK_OPTIONS_KEY, index_folder

    given = (getattr(index, "coverage", None) or {}).get(WALK_OPTIONS_KEY) or {}
    groups = list(_by_walk(index, source_root, changes).items())
    result: dict = {}
    for n, (prefix, group) in enumerate(groups, 1):
        result = index_folder(
            str(Path(source_root) / prefix) if prefix else source_root,
            use_ai_summaries=False,
            storage_path=storage_path,
            incremental=True,
            changed_paths=group,
            record_head=record_head and n == len(groups),
            **{k: v for k, v in (given.get(prefix) or {}).items() if v},
        )
        if not result.get("success"):
            break
    return result


def _repair(
    key: str, source_root: str, changes: list, storage_path: Optional[str],
    deadline: float, repo: str, complete: bool, index=None,
) -> str:
    """Re-index ``changes`` on a worker the caller waits on until ``deadline``.

    ``done``, ``failed``, ``in_progress`` (the worker outlived the deadline
    and finishes on its own) or ``raced`` (another check started a re-index of
    this repository first). Never more than one writer per repository.
    ⚠⚠ ``complete`` is False when some path went unasked. The stored commit
    then stays where it was: recording HEAD would drop the unasked files out
    of every later diff, and the index would read as current without them.
    """
    with _lock:
        if key in _in_flight:
            return "raced"
        _in_flight.add(key)
    result: dict = {}

    def _run() -> None:
        try:
            result.update(
                _reindex(source_root, changes, storage_path, complete, index)
            )
        except Exception:
            logger.debug(
                "refresh_on_read: re-index failed for %s", repo, exc_info=True
            )
        finally:
            with _lock:
                _in_flight.discard(key)

    worker = threading.Thread(target=_run, name="jcm-refresh-on-read", daemon=True)
    worker.start()
    worker.join(max(_remaining(deadline), 0.0))
    if worker.is_alive():
        return "in_progress"
    return "done" if result.get("success", False) else "failed"


def _unrepaired(n: int, reason: str, source_root: str) -> dict:
    block = {
        "stale_files": n,
        # `failed`: index_folder may have committed part of the set before it
        # raised, so the count written is unknown, never a verified zero.
        "refreshed": None if reason == "failed" else 0,
        "reason": reason,
        "call": "index_folder",
        "args": {"path": source_root, "incremental": True},
    }
    if reason == "too_many_files":
        # `_indexable` stops counting once the answer is "too many".
        block["stale_files_basis"] = "at_least"
    return block


def _undetermined(unchecked: str = "not_indexed_paths") -> dict:
    """The check could not ask every path, so it cannot say the index is current.

    ``not_indexed_paths``: more not-indexed paths than it asks about;
    ``budget``: git did not answer inside :data:`REFRESH_BUDGET_SECONDS`.
    """
    block = {"reason": "undetermined", "refreshed": None, "unchecked": unchecked}
    if unchecked == "not_indexed_paths":
        # `index_folder` cannot clear this: the paths are ones it refuses.
        block["hint"] = _HINTS["not_indexed_paths"]
    return block


def _in_progress(n: Optional[int]) -> dict:
    """A re-index is still running: its outcome is unknown, so no count and no call."""
    block: dict = {"reason": "in_progress", "refreshed": None}
    if n is not None:
        block["stale_files"] = n
    return block


def refresh_before_read(
    repo: str, storage_path: Optional[str] = None
) -> Optional[dict]:
    """Re-index what changed since the index of ``repo`` was built.

    Returns None when nothing was stale, the cooldown has not passed, or the
    question could not be asked. Returns ``{"refreshed": n}`` after a repair,
    ``in_progress`` while an earlier re-index of this repository is still
    running, or an unrepaired block naming the reason and the call that fixes it.
    The caller's thread is held for at most :data:`REFRESH_BUDGET_SECONDS`
    plus the return of one git process that was told to stop at the deadline.
    """
    deadline = time.monotonic() + REFRESH_BUDGET_SECONDS
    try:
        from .storage import IndexStore
        from .tools._utils import resolve_repo

        owner, name = resolve_repo(repo, storage_path)
        store = IndexStore(base_path=storage_path)
        key = (
            f"{os.path.normcase(os.path.abspath(str(store.base_path)))}::{owner}/{name}"
        )
        now = time.monotonic()
        with _lock:
            if key in _in_flight:
                return _in_progress(None)
            last = _last_check.get(key)
            if last is not None and now - last < REFRESH_COOLDOWN_SECONDS:
                return None
            _last_check[key] = now
        # Metadata only: a selective view, so this never hydrates the symbols
        # ahead of a tool that avoids loading them (#557, #398).
        index = store.open_selective(owner, name, symbol_ids=())
        if index is None:
            index = store.load_index(owner, name)
        if not index:
            return None
        source_root = getattr(index, "source_root", "") or ""
        if not source_root or not os.path.isdir(source_root):
            return None
        if not _is_git_worktree(source_root, deadline):
            return None
        asked = _changes(
            source_root, getattr(index, "git_head", None) or None, index, deadline
        )
        if asked is None:
            return None
        changes, complete = asked
        if not changes:
            # A check that could not ask every path must not read as "nothing stale".
            return None if complete else _undetermined()
        if len(changes) > REFRESH_MAX_FILES:
            return _unrepaired(len(changes), "too_many_files", source_root)
        if _index_write_locked(owner, name, str(store.base_path)):
            return _unrepaired(len(changes), "locked", source_root)
        outcome = _repair(key, source_root, changes, storage_path, deadline, repo, complete, index)
        if outcome == "raced":
            # Another read started the re-index between the lock check and
            # here: its outcome is unknown, so no count (the docs' promise).
            return _in_progress(None)
        if outcome == "in_progress":
            # The re-index keeps running and finishes on its own; this answer
            # is served from the index as it was, and its outcome is unknown.
            return _in_progress(len(changes))
        if outcome == "failed":
            return _unrepaired(len(changes), "failed", source_root)
        done: dict = {"refreshed": len(changes)}
        if not complete:
            done["unchecked"] = "not_indexed_paths"
        return done
    except _BudgetExpired as exc:
        logger.debug("refresh_on_read: git %s ran out of budget for %s", exc, repo)
        return _undetermined("budget")
    except Exception:
        logger.debug("refresh_on_read failed for %s", repo, exc_info=True)
        return None



# ── The check the absence answers make ────────────────────────────────────
#
# ⚠⚠ A delete, rename or dead-code answer is a claim about the TREE. The
# read-side refresh above is not enough for it: it skips a repository inside
# its cooldown, so an edit made just after another read was never seen, and it
# answers None both for "nothing changed" and for "could not ask". Each tool
# that says "unused", "safe" or "no callers" calls :func:`live_tree_check`
# first instead: no cooldown, git or not, and a result that says whether the
# index was SHOWN current. Anything short of that is ``current: False`` with
# the reason, and the tool answers with its existing not-certified verdict.

_SCOPE: ContextVar[Optional[dict]] = ContextVar("jcm_live_tree_scope", default=None)


#: The scope inside :func:`without_live_tree_check`.
_NOT_ASKED: dict = {}


@contextmanager
def without_live_tree_check():
    """Answer from the index as it is, as every tool but the six does.

    For a caller that reports ON the index (a health score, a digest, the
    task-end hook) and certifies no change: it neither reads the source tree
    nor writes the index, and its other figures came from the same index.
    """
    token = _SCOPE.set(_NOT_ASKED)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def live_tree_scoped(fn):
    """One live-tree check per top-level call, shared by the tools it calls.

    ``check_delete_safe`` asks ``find_dead_code``, which asks again; without
    the scope each would run git and walk the tree.
    """

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if _SCOPE.get() is not None:
            return fn(*args, **kwargs)
        token = _SCOPE.set({})
        try:
            return fn(*args, **kwargs)
        finally:
            _SCOPE.reset(token)

    return wrapper


#: What clears an answer that `index_folder` alone does not, by its reason
#: (``unchecked`` or a file's reason where that says more).
_HINTS = {
    "budget": (
        "The folder is too large to compare in the time allowed. Index a narrower folder, or add "
        "directories you never index to .gitignore, then ask again."
    ),
    "in_progress": "The index is being updated now. Ask again when that has finished.",
    "github_text": (
        "index_repo wrote files of this index from GitHub, so it is not shown to match the folder. "
        "Run index_folder on the folder, then ask again."
    ),
    "file_limit": "The folder has more files than max_folder_files, and that run reads no more: raise it first.",
    "clone_not_recorded": (
        "This index was made from GitHub and then updated by index_folder on a clone, by a version that did not "
        "record where the clone is, so nothing can be compared. Run index_folder on the clone, then ask again. "
        "If the clone is gone, clone the repository again first."
    ),
    "source_root_missing": "Put the folder back, or run index_folder where the code is now.",
    "then": "After that call, run each call under `then`, in order: they bring back indexed folders it drops.",
    "folder_gone": "An indexed folder is gone. Put it back, or run index_folder on its project's root folder.",
    "not_indexed_paths": "Add the directory of files you never index (a dependency or build tree) to .gitignore.",
    "too_large": "Raise max_file_size and run index_folder, or add the file to .gitignore.",
    "unreadable": "Make the file readable, or add it to .gitignore.",
    "text_missing": (
        "The index has no copy of the file's text. Run index_folder with incremental: false. With no folder (an index "
        "made from GitHub, a starter pack), clone the repository and run index_folder on the clone. Two files whose names differ only by letter "
        "case share one copy on a disk that ignores case, so only one of them can be answered for there."
    ),
    "parse_failed": "Fix the file's syntax, or add it to .gitignore.",
    "not_downloaded": (
        "Some files could not be downloaded from GitHub, so this index lacks them or holds an older text. "
        "Run index_repo again: it asks only for those. Without a token GitHub allows few requests an hour; "
        "set GITHUB_TOKEN."
    ),
    "tree_cut_short": (
        "GitHub cut this repository's file list short, so files are missing. "
        "Clone it and run index_folder on the clone."
    ),
    "downloads": (
        "This GitHub index does not record whether every file was downloaded: an older version built it, or "
        "its last run was stopped. Run index_repo once. If that run reports files it could not download, set "
        "GITHUB_TOKEN and run it again. If you work in a clone, run index_folder on the clone instead."
    ),
}


def _not_current(reason: str, source_root: Optional[str] = None, **extra) -> dict:
    then = extra.pop("then", None)
    out: dict = {"current": False, "reason": reason, **extra}
    hint = _HINTS.get(extra.get("unchecked") or reason)
    if hint:
        out["hint"] = hint
    if source_root and reason not in ("in_progress", "undetermined"):
        out["call"] = "index_folder"
        out["args"] = {"path": source_root, "incremental": True}
        if then:
            out["then"] = then
            out["hint"] = f"{hint or extra.get('hint', '')} {_HINTS['then']}".strip()
    return out


#: Files named in a ``withheld`` answer; the total rides beside a cut list.
WITHHELD_LISTED = 20


def _to_index(index, source_root: str, rels) -> dict:
    """The folder whose `index_folder` run clears ``rels``: `_not_current`'s arguments.

    An index can hold several folders of one project. The answer named the
    project's root for those, and that run indexes all of the project; the
    folder that holds the file is enough. With files in more than one, the
    next answer names the next. Only the root's run clears a folder that is gone.
    ⚠⚠ A folder's run replaces everything below it, and an indexed folder its
    walk skips (`build/app`) went with it, callers and all: ``then`` names the
    runs that bring those back, in order.
    """
    from .tools.index_file import WalkRule

    rule = WalkRule(index, Path(source_root))
    out: dict = {"source_root": source_root, "hint": _HINTS["folder_gone"]}
    for folder in dict.fromkeys(rule.walk_of(rel) for rel in sorted(rels)):
        if rule.top(folder).is_dir():
            out = {"source_root": str(rule.top(folder)) if folder else source_root}
            break
    else:
        folder = ""
    then = [
        {"call": "index_folder", "args": {"path": str(rule.top(other)), "incremental": True}}
        for other in getattr(index, "source_roots", None) or ()
        if other != folder and other.startswith(folder + "/" if folder else "") and rule.top(other).is_dir()
    ]
    return {**out, "then": then} if then else out


def _withheld(files: list, index, source_root: str) -> dict:
    """``not_current`` for files the index cannot hold as they are on disk."""
    files = sorted(files)
    hints = [_HINTS[why] for why in dict.fromkeys(why for _rel, why in files) if why in _HINTS]
    return _not_current(
        "withheld",
        **{**_to_index(index, source_root, [rel for rel, _why in files]), **({"hint": " ".join(hints)} if hints else {})},
        **_listed(files),
    )


def _listed(files: list) -> dict:
    return {
        "files": [{"file": rel, "reason": why} for rel, why in files[:WITHHELD_LISTED]],
        "files_total": len(files),
    }


def _github_gap(index) -> Optional[dict]:
    """Why an index with no local tree is not all of its repository, or None.

    ⚠⚠ There is nothing on disk to compare, so the record `index_repo` writes is
    the only sign of a file it could not download. An index with GitHub's blob
    SHAs and no record is from a version that lost such files without a word, or
    from a run stopped inside its save: unknown, and one `index_repo` run settles it.
    """
    from .tools.index_repo import NOT_DOWNLOADED_FILES_KEY, TREE_CUT_SHORT_KEY

    cov = getattr(index, "coverage", None) or {}
    missing = int((cov.get("withheld") or {}).get("not_downloaded") or 0)
    if missing:
        listed = _listed([(rel, "not_downloaded") for rel in cov.get(NOT_DOWNLOADED_FILES_KEY) or ()])
        return _not_current(
            "withheld", hint=_HINTS["not_downloaded"], **{**listed, "files_total": missing}
        )
    if cov.get(TREE_CUT_SHORT_KEY):
        return _not_current("withheld", hint=_HINTS["tree_cut_short"])
    if not cov and getattr(index, "file_blob_shas", None):
        return _not_current("undetermined", unchecked="downloads")
    return None


def _coverage_reason(index, rel: str) -> Optional[str]:
    """The coverage record that names ``rel``, if any: why the index lacks it."""
    from .retrieval.verdict import WITHHELD_FILES_KEY
    from .tools.index_folder import PARSE_FAILED_FILES_KEY, UNREADABLE_FILES_KEY

    cov = getattr(index, "coverage", None) or {}
    if rel in (cov.get(WITHHELD_FILES_KEY) or {}):
        return "too_large"
    if rel in set(cov.get(PARSE_FAILED_FILES_KEY) or ()):
        return "parse_failed"
    if rel in set(cov.get(UNREADABLE_FILES_KEY) or ()):
        return "unreadable"
    return None


def _indexed_at_ns(index) -> Optional[int]:
    from datetime import datetime, timezone

    raw = str(getattr(index, "indexed_at", "") or "")
    if not raw:
        return None
    try:
        # `fromisoformat` reads no `Z` before 3.11.
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc) if raw.endswith("Z") else when.astimezone()
    return int(when.timestamp() * 1_000_000_000)


def _recorded_unchanged(index, rel: str, path: Path) -> bool:
    """True when the index recorded ``rel`` as withheld and it has not changed since.

    A too-large file must keep the size the record names; any recorded file
    must not be newer than the index or the walk that recorded it. Anything
    unproven is a change.
    """
    from .retrieval.verdict import WITHHELD_FILES_KEY
    from .tools.index_file import WalkRule
    from .tools.index_folder import WALKED_AT_KEY

    why = _coverage_reason(index, rel)
    if why is None:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if why == "too_large":
        entry = ((getattr(index, "coverage", None) or {}).get(WITHHELD_FILES_KEY) or {}).get(rel)
        if not isinstance(entry, dict) or int(entry.get("size") or -1) != st.st_size:
            return False
    times = (getattr(index, "coverage", None) or {}).get(WALKED_AT_KEY) or {}
    walked = times.get(WalkRule(index, Path(index.source_root)).walk_of(rel)) or 0
    return st.st_mtime_ns <= max(_indexed_at_ns(index) or 0, walked)


def _not_taken(index, changes: list, root: Path) -> list:
    """The changes the index does not hold as they are on disk, with why."""
    if not index:
        return [(Path(p).relative_to(root).as_posix(), "not_indexed") for _k, p in changes]
    indexed = set(getattr(index, "source_files", None) or ())
    out = []
    for kind, abspath in changes:
        try:
            rel = Path(abspath).relative_to(root).as_posix()
        except ValueError:
            rel = Path(abspath).as_posix()
        if kind == "deleted":
            if rel in indexed:
                out.append((rel, "not_removed"))
            continue
        if rel not in indexed or not _same_content(Path(abspath), index, rel):
            out.append((rel, _coverage_reason(index, rel) or "not_indexed"))
    return out


def live_tree_check(repo: str, storage_path: Optional[str] = None) -> dict:
    """Is the index of ``repo`` shown to match the source tree right now?

    ``{"current": True}`` when nothing changed since it was built, or when
    every change was re-indexed inside :data:`LIVE_TREE_BUDGET_SECONDS`
    (``refreshed`` says how many), or when there is no local tree to compare
    (``basis: "no_source_root"``, an ``index_repo`` snapshot, which never had
    one; a recorded folder that is gone is ``source_root_missing``). Otherwise
    ``{"current": False, "reason": ...}``: ``too_many_files``, ``locked``,
    ``failed``, ``in_progress``, ``undetermined`` (the budget ran out, or not
    every path could be asked; ``unchecked`` says which),
    ``refresh_off`` (something changed and ``refresh_on_read`` is off, so
    nothing re-indexes it), ``github_text`` (``index_repo`` wrote
    ``stale_files`` of the files, so none is compared), or ``withheld`` (a changed or new source file the
    index does not hold as it is on disk: ``files`` names each with its
    reason, ``too_large``, ``unreadable``, ``parse_failed``, ``not_indexed``
    ``text_missing``, the index's own copy of its text being gone, or
    ``not_downloaded``, a GitHub file `index_repo` asked for in vain). ``hint`` says what clears a reason that re-indexing alone
    does not. Never raises.
    """
    scope = _SCOPE.get()
    if scope is _NOT_ASKED:
        return {"current": True, "basis": "not_asked"}
    memo_key = (repo, storage_path)
    if scope is not None and memo_key in scope:
        return scope[memo_key]
    out = _live_tree_check(repo, storage_path)
    if scope is not None:
        scope[memo_key] = out
    return out


def _live_tree_check(repo: str, storage_path: Optional[str]) -> dict:
    deadline = time.monotonic() + LIVE_TREE_BUDGET_SECONDS
    source_root: Optional[str] = None
    try:
        from . import config as config_module
        from .storage import IndexStore
        from .tools._utils import resolve_repo

        owner, name = resolve_repo(repo, storage_path)
        store = IndexStore(base_path=storage_path)
        key = (
            f"{os.path.normcase(os.path.abspath(str(store.base_path)))}::{owner}/{name}"
        )
        with _lock:
            if key in _in_flight:
                return _not_current("in_progress")
        index = store.open_selective(owner, name, symbol_ids=())
        if index is None:
            index = store.load_index(owner, name)
        if not index:
            # The tool reports the missing index itself.
            return {"current": True, "basis": "no_index"}
        source_root = getattr(index, "source_root", "") or ""
        if not source_root:
            lost = store.files_without_their_text(owner, name, index)
            if lost:
                return _not_current(
                    "withheld", hint=_HINTS["text_missing"], **_listed([(rel, "text_missing") for rel in lost])
                )
            # ⚠⚠ Judged by content: `index_repo` stores no file time, and an empty
            # coverage record or one marked as its own; `index_folder` stores both. Before
            # 1.108.563 it left the folder out, so this is a clone's index that
            # reads as GitHub's own. After the text: a starter pack looks the same,
            # has no text, and its user has no clone.
            from .tools.index_repo import left_by_a_clone

            if left_by_a_clone(index):
                return _not_current("github_text", unchecked="clone_not_recorded")
            return _github_gap(index) or {"current": True, "basis": "no_source_root"}
        if not os.path.isdir(source_root):
            # Moved, deleted or not mounted: the code is somewhere, and nobody
            # looked at it. No call either: there is no folder to index.
            return _not_current("source_root_missing")
        # ⚠⚠ Before any comparison: a file `index_repo` wrote may have the size
        # and time of the folder's, or symbols the text no longer has, and the
        # two tools can run at once. One rule, not a repair for each: refuse
        # until `index_folder` has read every such file from the folder.
        github = getattr(index, "file_blob_shas", None)
        if github:
            # The project's root, whose one run reads them all, and `then` the
            # folders that run drops.
            out = _not_current("github_text", **_to_index(index, source_root, ()), stale_files=len(github))
            if (getattr(index, "file_cap_status", None) or {}).get("truncated"):
                out["hint"] += " " + _HINTS["file_limit"]
            return out
        # The store's own files (a content mirror of the tree) are never "added".
        store_dir = Path(str(store.base_path)).resolve()
        withheld: list = []
        changes, complete = _disk_changes(
            source_root, index, deadline, exclude=store_dir, withheld_out=withheld
        )
        # A changed or new source file the indexer will not read (too large,
        # unreadable) is a change the index cannot take, so the tree is not
        # current. One the index already recorded that way, unchanged since,
        # is left to the coverage record (`assess_corpus`'s `withheld_files`),
        # or one such file would block every answer for good.
        root = Path(source_root)
        # ⚠⚠ A row whose stored text is gone names no use at all, and every
        # reader took that for "not used". Whatever lost it, the file is read
        # again, and the answer is current only once the text is there.
        differ = {path for _kind, path in changes}
        changes += [
            ("modified", str(root / rel))
            for rel in store.files_without_their_text(owner, name, index)
            if str(root / rel) not in differ
        ]
        refused = [
            (rel, why) for rel, why in withheld
            if not _recorded_unchanged(index, rel, root / rel)
        ]
        if refused:
            return _withheld(refused, index, source_root)
        if not changes:
            if complete:
                return {"current": True}
            return _not_current("undetermined", unchecked="not_indexed_paths")
        folder = _to_index(index, source_root, [Path(p).relative_to(root).as_posix() for _k, p in changes])
        if not config_module.get("refresh_on_read", True, repo=repo):
            return _not_current("refresh_off", **folder, stale_files=len(changes))
        if len(changes) > REFRESH_MAX_FILES:
            return _not_current("too_many_files", **folder, stale_files=len(changes))
        if _index_write_locked(owner, name, str(store.base_path)):
            return _not_current("locked", **folder, stale_files=len(changes))
        outcome = _repair(key, source_root, changes, storage_path, deadline, repo, complete, index)
        if outcome in ("raced", "in_progress"):
            return _not_current("in_progress")
        if outcome == "failed":
            return _not_current("failed", **folder, stale_files=len(changes))
        # "Re-indexed" must mean the index now holds each file as it is on
        # disk: a file the re-index skipped, withheld or failed to parse is
        # not current, whatever `success` said.
        after = store.open_selective(owner, name, symbol_ids=())
        if after is None:
            after = store.load_index(owner, name)
        # A save can take the text of a file it was not asked about: one it
        # dropped shared it, or one it wrote now fills it. That row is blank.
        hashes, times = getattr(after, "file_hashes", None) or {}, getattr(after, "file_mtimes", None) or {}
        lost = [
            rel for rel in getattr(after, "source_files", None) or () if not hashes.get(rel) and not times.get(rel)
        ]
        named = {Path(p).relative_to(root).as_posix() for _k, p in changes}
        if lost or any(kind == "deleted" for kind, _path in changes):
            lost += store.files_without_their_text(owner, name, after)
        elif after is not None:
            lost = store.missing_cached_copies(owner, name, sorted(named.intersection(after.source_files)))
        missed = _not_taken(after, changes, root) or [(rel, "text_missing") for rel in sorted(set(lost))]
        if missed:
            return _withheld(missed, index, source_root)
        if not complete:
            return _not_current("undetermined", unchecked="not_indexed_paths")
        return {"current": True, "refreshed": len(changes)}
    except _BudgetExpired as exc:
        logger.debug("live_tree_check: %s ran out of budget for %s", exc, repo)
        return _not_current("undetermined", unchecked="budget")
    except Exception:
        logger.debug("live_tree_check failed for %s", repo, exc_info=True)
        return _not_current("failed", source_root)
