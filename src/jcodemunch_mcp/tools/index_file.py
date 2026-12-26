"""Index a single file within an existing index."""

import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from .. import config as _config
from ..parser import get_language_for_path
from ..parser.context import discover_providers, collect_metadata
from ..security import validate_path
from ..storage import IndexStore
from ..storage.generation import NEWER_FORMAT
from ..storage.index_store import _file_hash, _get_git_head, _get_git_branch
from ._indexing_pipeline import (
    parse_and_prepare_incremental,
    stored_summary_map,
    summary_report_fields,
)
from .index_folder import (
    WALK_OPTIONS_KEY,
    _directory_prune_reason,
    _gitignore_specs_on_path,
    _is_gitignored_fast,
    _scan_package_json_forced_paths,
    _should_index_file,
    _walk_filter_config,
    profile_ignore_patterns_for,
    trust_of,
)
from .resolve_repo import _independent_repo_between
from ..git_read import git_env, git_read

logger = logging.getLogger(__name__)


def _sibling_checkout_error(file_path: Path, store: IndexStore) -> Optional[str]:
    """Different-working-tree detection (v1.108.160, bench-observed dead-end):
    the file's checkout shares git identity with an ALREADY-INDEXED sibling
    checkout, so "run index_folder on the parent" is the wrong remedy — agents
    followed it and re-indexed thousands of files in-run. Returns an actionable
    error naming both checkouts, or None when this isn't that situation."""
    try:
        from ..storage.git_root import _find_git_root  # noqa: PLC0415
        from .resolve_repo import _compute_repo_id  # noqa: PLC0415

        root = _find_git_root(file_path.parent)
        if root is None:
            return None
        repo_id = _compute_repo_id(root, store)
        if not repo_id or "/" not in repo_id:
            return None
        owner, name = repo_id.split("/", 1)
        status = store.inspect_index(owner, name)
        if not status.index_present:
            return None
        indexed_root = status.source_root or ""
        if not indexed_root:
            # `index_repo` made it. ⚠⚠ Record the clone, as `index_folder` does:
            # the file asked about can hold a use GitHub's text does not.
            # Not one `index_folder` may not read: no check could pass again.
            why = trust_of(Path(root).resolve())[1]
            if why:
                return f"{repo_id} was not indexed from a folder, and this clone may not be indexed: {why}"
            store.record_folder(owner, name, str(root), str(root))
            return (
                f"{repo_id} was not indexed from a folder (index_repo makes an index from GitHub), so this "
                f"file was not indexed. The index is now the index of this clone ({root}). Run "
                f"index_folder(path='{root}') to bring it up to date."
            )
        if Path(indexed_root).expanduser().resolve() == Path(root).resolve():
            return None  # same checkout — the ordinary not-contained case
        return (
            f"Different working tree detected: {file_path} is in a separate "
            f"checkout ({root}) of already-indexed {repo_id} (indexed from "
            f"{indexed_root}). For read-only lookups, query repo '{repo_id}' — "
            f"it reflects the indexed checkout. To index THIS checkout as its "
            f"own repo, run index_folder(path='{root}', identity_mode='local'); "
            "do NOT re-index the whole tree under the existing identity."
        )
    except Exception:
        logger.debug("Sibling-checkout probe failed", exc_info=True)
        return None


def _paths_changed_between(source_root: Path, old_head: str, new_head: str) -> Optional[set[str]]:
    """Repo-relative posix paths that differ between two commits, or None.

    ``None`` means the question could not be answered — a git failure, a missing
    commit, a tree that is not a repository. It is NEVER an empty set: callers
    must treat unknown as "cannot prove", not as "nothing changed".

    ``--relative`` scopes the answer to ``source_root``, so a monorepo subtree
    index is not held back by a commit that touched a sibling it never indexed.

    ``-z`` keeps the paths verbatim. Without it ``core.quotePath`` (on by
    default) C-quotes a non-ASCII name (``"caf\\303\\251.py"``), which matches no
    indexed path and no source extension, so a changed file the index carries
    would read as one it does not and the head would advance over it.

    ``--no-renames`` lists both sides of a rename. With rename detection on
    (git's default ``diff.renames``) only the NEW path is listed, so an indexed
    ``settings.py`` renamed to ``settings.py.example`` dropped out of the answer
    and the head advanced over an index that still holds it (L-407).
    """
    try:
        result = subprocess.run(
            git_read(str(source_root), "diff", "--name-only", "--no-renames", "-z", "--relative", old_head, new_head), env=git_env(),
            cwd=str(source_root),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, stdin=subprocess.DEVNULL,
        )
    except Exception:
        logger.debug("git diff failed for %s", source_root, exc_info=True)
        return None
    if result.returncode != 0:
        logger.debug(
            "git diff %s..%s returned %s for %s",
            old_head[:12], new_head[:12], result.returncode, source_root,
        )
        return None
    return {path for path in result.stdout.split("\0") if path}


def _head_may_advance(
    index, source_root: Path, stored_head: str, live_head: str, refreshed_rel: str,
) -> bool:
    """May this single-file refresh record ``live_head`` as the corpus's head?

    Only when refreshing this one file is what brought the corpus into line with
    ``live_head``: every other path that moved between the two commits must be
    one the index does not carry and would not index.

    ⚠⚠ **The write is not the defect; what has been proven before it is.**
    ``index_folder``'s ``_refresh_git_head_if_advanced`` performs the identical
    write on a no-change run (#330), and it is correct there because that run
    walked the corpus and established that nothing indexed had changed.
    ``index_file`` establishes something far weaker — that ONE requested file now
    matches — and then advanced the repository-level head anyway, clearing
    ``repo_is_stale`` for every file that moved in the same commit and was never
    refreshed (#493). Nothing errored: the served content was simply the old
    commit's, reported ``fresh``.

    ⚠ Unknown resolves to False. A head left behind reads ``stale`` for a
    repository that may in fact match, which costs a re-index; a head advanced
    without proof reads ``fresh`` for one that does not, which costs a wrong
    answer with no signal attached. Same asymmetry as v1.108.209's rule that
    ``classify()`` must never answer ``fresh`` for a comparison it could not
    make.
    """
    if not live_head:
        return False
    if not stored_head:
        # No baseline to diff against, so nothing can be proven. The index keeps
        # its empty head and `repo_is_stale` keeps reporting False for want of a
        # SHA, exactly as before this call; a full `index_folder` sets it.
        return False
    if stored_head == live_head:
        return True  # nothing moved; the write is a no-op

    changed = _paths_changed_between(source_root, stored_head, live_head)
    if changed is None:
        return False

    indexed_paths = set(getattr(index, "source_files", None) or ())
    for path in changed:
        if path == refreshed_rel:
            continue
        if path in indexed_paths:
            return False  # a file we carry moved and we did not re-read it
        if get_language_for_path(path) is not None:
            # Not in the corpus but the indexer would take it: an added source
            # file. Advancing here would report a complete index over a corpus
            # that is missing a file, which is an absence claim we cannot back.
            return False
    return True


# The setting that re-admits each kind of exclusion, for the walk and for this
# route alike. A reason absent here has none, and the refusal says so (L-142).
_OVERRIDE = {
    "skip_dir": '`exclude_skip_directories: ["<directory name>"]`',
    "generated_migrations": '`exclude_skip_directories: ["migrations"]`',
    "cache_dir": "`respect_cachedir_tag: false`",
    "msbuild_output": "`skip_msbuild_output: false`",
    "nuget_packages": "`skip_nuget_packages: false`",
    "virtualenv": "`skip_virtualenvs: false`",
    "extra_ignore": (
        "`extra_ignore_patterns` without the matching entry, or with a "
        "`!<pattern>` negation that matches the file (a framework profile's "
        "pattern is overridden that way, #1398)"
    ),
    "too_large": "a larger `max_file_size`",
    "secret": "`exclude_secret_patterns` with a glob that matches the file",
}


_REFUSAL_TEXT = {
    "skip_file": "its file name is on the skip list (lockfiles, compiled files)",
    "skip_dir": "it is under a skipped directory (dependencies, build output, caches)",
    "nested_worktree": "it is inside a nested git worktree, which is indexed on its own",
    "cache_dir": "it is under a directory tagged as a cache by CACHEDIR.TAG",
    "msbuild_output": "it is MSBuild output beside a .NET project file",
    "nuget_packages": "it is under a NuGet packages restore directory",
    "virtualenv": "it is under a Python virtualenv's site-packages",
    "generated_migrations": "it is under a generated migrations directory",
    "gitignore": "it is matched by a .gitignore",
    "extra_ignore": "it is matched by extra_ignore_patterns",
    "too_large": "it is over the max_file_size cap",
    "binary": "it is a binary file",
    "path_traversal": "it resolves outside the indexed folder",
}


def _walk_root_for(index, source_root: Path, rel_path: str) -> Path:
    """The root the full walk that covers ``rel_path`` starts from.

    A git-root index built by `index_folder(<repo>/sub)` walks only ``sub``
    (v1.96) and records it in ``source_roots``; that walk reads project config
    from ``sub``, and since #1563 its `.gitignore` chain from the git root. The
    longest recorded prefix holding the file is its walk; a file under none of
    them (or an index that predates ``source_roots``) is judged as a full walk
    from ``source_root`` would judge it.
    """
    best = _walk_prefix_for(index, rel_path)
    return (source_root / best).resolve() if best else source_root


def _walk_prefix_for(index, rel_path: str) -> str:
    """That root as the index spells it, relative to ``source_root``; "" is the root.

    Never derive it from the resolved root: a folder renamed in case alone
    resolves to its new spelling, and nothing is recorded under that.
    """
    best = ""
    for prefix in getattr(index, "source_roots", None) or ():
        if prefix and (rel_path == prefix or rel_path.startswith(prefix + "/")):
            if len(prefix) > len(best):
                best = prefix
    return best


def _folder_on_disk(source_root: Path, folder: str) -> Path:
    """``folder`` (posix, relative) under the letter case it has on disk now."""
    here = source_root
    for part in folder.split("/") if folder else ():
        try:
            names = os.listdir(here)
        except OSError:
            names = [part]
        if part not in names:
            part = next((n for n in names if n.lower() == part.lower()), part)
        here = here / part
    return here


class WalkRule:
    """The walk's rule for ONE index, for a caller asking about many files.

    The same inputs `_walk_refusal` reads for one file, each read once: the
    filter config of each walk root and each directory's `.gitignore`. Plus
    what only the index knows: the options its walks were CALLED with
    (`WALK_OPTIONS_KEY`), so a file the caller left out is refused here as that
    walk refused it.
    """

    def __init__(self, index, source_root: Path):
        self.index = index
        self.source_root = Path(source_root).resolve()
        # `config.get(key, repo=...)` reads an overlay only this call fills
        # (#508), here and for each walk root in `cfg`: without it a file only
        # the project's config takes was missed, and the check said current.
        _config.load_project_config(str(self.source_root))
        coverage = getattr(index, "coverage", None) or {}
        self._options = coverage.get(WALK_OPTIONS_KEY)
        self._skips = coverage.get("skip_counts")
        self._cfgs: dict = {}
        self._specs: dict = {}
        self._dirs: dict = {}  # directory -> (a full walk covers it, its specs, its path)
        self._tops: dict = {}  # indexed folder -> its path as the disk spells it
        self._at: Optional[tuple] = None  # the directory `prunes` was last asked about
        self._profile: Optional[list] = None
        #: The walk stopped at its file cap, so files it lacks are expected.
        self.capped = bool((getattr(index, "file_cap_status", None) or {}).get("truncated"))

    def walk_of(self, rel_path: str) -> str:
        """The indexed folder whose walk covers ``rel_path``; "" is the root."""
        return _walk_prefix_for(self.index, rel_path)

    def top(self, folder: str) -> Path:
        """An indexed folder's path, spelled as on disk.

        ⚠⚠ An ignore rule above the folder is matched by letter case. A folder
        renamed in case alone keeps its old name in the index, and under that
        name `src/one.py` was still ignored after `src` became `SRC`: the
        indexer took the file, and the check called its use absent.
        """
        if folder not in self._tops:
            self._tops[folder] = _folder_on_disk(self.source_root, folder)
        return self._tops[folder]

    def on_disk(self, rel_path: str) -> Path:
        """``rel_path``, as the index spells it, where the disk has it."""
        folder = self.walk_of(rel_path)
        return self.top(folder) / (rel_path[len(folder) + 1:] if folder else rel_path)

    def knows_what_was_left_out(self, rel_path: str) -> bool:
        """False when a missing ``rel_path`` may be the caller's own choice.

        An index built before the options were recorded says nothing about
        them, unless its walk counted no file any option could have refused.
        One built from a file list (`paths=`) never walked the rest.
        """
        if self.walk_of(rel_path) in (self._options or {}):
            return True
        if not isinstance(self._skips, dict):
            return False
        return not any(
            self._skips.get(k) for k in ("extra_ignore", "extra_ignore_dir", "too_large", "symlink")
        )

    def cfg(self, rel_path: str):
        root = _walk_root_for(self.index, self.source_root, rel_path)
        if root not in self._cfgs:
            if self._profile is None:
                self._profile = profile_ignore_patterns_for(self.source_root)
            if root != self.source_root:
                _config.load_project_config(str(root))
            given = (self._options or {}).get(self.walk_of(rel_path)) or {}
            self._cfgs[root] = _walk_filter_config(
                root,
                max_size=given.get("max_size"),
                extra_ignore_patterns=given.get("extra_ignore_patterns"),
                follow_symlinks=bool(given.get("follow_symlinks")),
                profile_patterns=self._profile or None,
                per_file=True,
            )
        return self._cfgs[root]

    def specs(self, path: Path) -> list:
        return _gitignore_specs_on_path(self.source_root, path, self._specs)

    def left_out(self, rel_path: str) -> bool:
        """An ignore pattern names the file: answered with no file read."""
        path = self.on_disk(rel_path)
        if _is_gitignored_fast(str(path), self.specs(path)):
            return True
        cfg = self.cfg(rel_path)
        if cfg.extra_spec is None:
            return False
        try:
            below = (self.source_root / rel_path).relative_to(cfg.root).as_posix()
            return cfg.extra_spec.match_file(below)
        except ValueError:
            return False

    def ignored_since(self, rel_path: str) -> bool:
        """A `.gitignore` now names a file a recorded full walk took.

        The next full walk would drop it. An index of listed files or of a
        dependency snapshot never applied these files, so it records no walk
        and nothing is dropped from it here.
        """
        # Asked of every indexed file, so the lookup is per directory and the
        # path is a string: path objects were half the check on a large tree.
        folder, _, name = rel_path.rpartition("/")
        if folder not in self._dirs:
            path = self.on_disk(rel_path)
            self._dirs[folder] = (
                self.walk_of(rel_path) in (self._options or {}), self.specs(path), str(path.parent),
            )
        walked, specs, parent = self._dirs[folder]
        return bool(walked and specs) and _is_gitignored_fast(os.path.join(parent, name), specs)

    def prunes(self, here: Path, prefix: str, name: str, filenames) -> bool:
        """The walk would not descend into ``here/name``.

        ``here`` is resolved. ``prefix`` is the same folder ("" or ``dir/``) as
        the index spells it: a folder renamed in case alone keeps its config.
        """
        if self._at is None or self._at[0] is not here:
            self._at = (here, self.specs(here / "x"))
        specs = self._at[1]
        cfg = self.cfg(f"{prefix}{name}/x")
        return _directory_prune_reason(
            name, str(here), filenames, cfg, cfg.skip_dirs_regex, specs, str(cfg.root),
        ) is not None


def _walk_refusal(
    file_path: Path, source_root: Path, walk_root: Path, rel_path: str,
    forced_paths_for=None, rule: Optional[WalkRule] = None,
) -> Optional[dict]:
    """The refusal for a file the full walk would not index, or None.

    ``forced_paths_for(walk_root)`` replaces the package.json pre-scan a caller
    asking about MANY files wants to pay once: the scan walks the whole tree,
    and it runs for every file over the size cap.
    It must return what `_scan_package_json_forced_paths` returns; refresh on
    read passes a per-check memo of exactly that function.

    ⚠⚠ L-142: this used to apply ONE rule of the walk's filter (`is_secret_file`),
    so a file under `node_modules/`, `.next/`, a `CACHEDIR.TAG` directory or a
    gitignored path answered `success: True` and the next full walk deleted it.
    Every input now comes from the walk's own assembly in `index_folder`:
    `_walk_filter_config` (size cap, ignore patterns, skip switches, skip-dir
    regex), `profile_ignore_patterns_for` (passed as the walk's lowest-precedence
    profile patterns, #1398), `_gitignore_specs_on_path`, and the predicate `_should_index_file`.
    Never copy a rule or an input into this function.

    ⚠ ``file_path`` is already resolved, so the symlink rule never fires (the
    index's own walk options are not read here), and the configured values
    apply. ``rule`` is a caller's :class:`WalkRule`, which holds the same
    inputs read once and the options the index was built with.
    """
    cfg = rule.cfg(rel_path) if rule is not None else _walk_filter_config(
        walk_root,
        profile_patterns=profile_ignore_patterns_for(source_root) or None,
        per_file=True,
    )
    # The walk exempts package.json entry points from the size cap (#25). Scan
    # only when the exemption could change the answer, as the watcher does.
    try:
        if file_path.stat().st_size > cfg.max_size:
            cfg.forced_paths = (forced_paths_for or _scan_package_json_forced_paths)(walk_root)
    except OSError:
        pass
    # ⚠ The .gitignore chain starts at ``source_root`` (the git root), not at
    # ``walk_root``: a subdirectory walk reads the git root's .gitignore files
    # too since #1563, so a file under a root-ignored folder is refused here as
    # the walk refuses it. Project config still comes from ``walk_root``.
    ok, reason, _rel, _warning = _should_index_file(
        file_path, cfg,
        rule.specs(file_path) if rule is not None else _gitignore_specs_on_path(source_root, file_path),
    )
    if ok:
        return None
    if reason == "secret":
        error = f"Skipped secret/credential file: {rel_path}."
    elif reason == "wrong_extension":
        error = (
            f"Unsupported file type: {file_path.suffix}. "
            "File not recognized as a supported language."
        )
    elif reason == "unreadable":
        error = f"Failed to read file: {rel_path}."
    else:
        why = _REFUSAL_TEXT.get(reason, f"the discovery filter refused it ({reason})")
        error = f"Skipped {rel_path}: {why}."
    if reason not in ("wrong_extension", "unreadable"):
        error += (
            " Folder indexing skips this file too, so indexing it here would "
            "not survive the next full index."
        )
        override = _OVERRIDE.get(reason)
        if override:
            error += (
                f" To index it anyway, set {override} in the project's "
                ".jcodemunch.jsonc (or config.jsonc); the full index then keeps it too."
            )
        else:
            error += " No setting re-admits a file excluded this way."
    return {"success": False, "error": error, "skipped": reason}


def index_file(
    path: str,
    use_ai_summaries: bool = True,
    storage_path: Optional[str] = None,
    context_providers: bool = True,
    progress_cb: "Optional[Callable[[int, int, str], None]]" = None,
) -> dict:
    """Index a single file within an existing index.

    Finds the matching index by checking which indexed folder's source_root
    is a parent of the given file path, then surgically updates that index.
    Can also add new files not yet in the index (as long as they're under
    an indexed folder's source_root).

    Args:
        path: Absolute path to the file to index.
        use_ai_summaries: Whether to use AI for symbol summaries.
        storage_path: Custom storage path (default: ~/.code-index/).
        context_providers: Whether to run context providers.

    Returns:
        Dict with indexing results.
    """
    t0 = time.monotonic()

    # Resolve and validate file path
    file_path = Path(path).expanduser().resolve()
    if not file_path.exists():
        return {"success": False, "error": f"File not found: {path}"}
    if not file_path.is_file():
        return {"success": False, "error": f"Path is not a file: {path}"}

    store = IndexStore(base_path=storage_path)

    # Find matching index by scanning all indexed repos for one whose
    # source_root is a parent of this file. Pick the most specific match.
    repos = store.list_repos()
    best_match: Optional[dict] = None
    best_root_len = -1
    # Candidates rejected for belonging to a different repository, kept so the
    # refusal can say WHICH repository rather than "no index contains this".
    _blocked_by_boundary: list[tuple[str, Path]] = []

    for repo_entry in repos:
        source_root = repo_entry.get("source_root", "")
        if not source_root:
            continue
        try:
            root_path = Path(source_root).resolve()
            if not file_path.is_relative_to(root_path):
                continue
        except (ValueError, OSError):
            continue
        # #509: containment is a FILESYSTEM fact; attribution needs a REPOSITORY
        # one. `resolve_repo` stopped matching on containment alone in #492 and
        # this path still did — where the consequence is a WRITE into an index
        # built from a different repository, not merely a wrong read.
        #
        # ⚠ Imported, not reimplemented. Copying the check is exactly how these
        # two call sites diverged in the first place.
        _boundary = _independent_repo_between(file_path, root_path)
        if _boundary is not None:
            _blocked_by_boundary.append((repo_entry.get("repo", ""), _boundary))
            continue
        if len(str(root_path)) > best_root_len:
            best_match = repo_entry
            best_root_len = len(str(root_path))

    if best_match is None:
        sibling_error = _sibling_checkout_error(file_path, store)
        if sibling_error:
            return {
                "success": False,
                "error": sibling_error,
                "skipped": "different_working_tree",
            }
        if _blocked_by_boundary:
            _enclosing, _repo_root = _blocked_by_boundary[0]
            return {
                "success": False,
                "error": (
                    f"{path} belongs to the git repository at {_repo_root}, which "
                    f"has no index of its own. It is inside the indexed folder "
                    f"for '{_enclosing}', but that is a different repository with "
                    f"a different history — writing this file into it would "
                    f"attribute one repository's source to another. Run "
                    f"index_folder on {_repo_root} first."
                ),
                "skipped": "different_repository",
            }
        return {
            "success": False,
            "error": (
                f"No indexed folder found that contains {path}. "
                "Run index_folder on the parent directory first."
            ),
        }

    owner, name = best_match["repo"].split("/", 1)
    source_root = Path(best_match["source_root"]).resolve()

    # #508: `config.get(key, repo=...)` reads an overlay that only
    # `load_project_config` populates, and nothing on this path called it — so
    # every `repo=` below (is_secret_file, context_providers, language gating)
    # silently resolved to GLOBAL config and the project's settings were inert.
    # `index_folder` loads it for the same reason at its own walk root.
    #
    # ⚠ A parameter that is present and does nothing is indistinguishable from
    # the defect it was added to fix (#491 threaded the keyword; this is the
    # path where it never reached anything).
    _config.load_project_config(str(source_root))

    # Security validation
    if not validate_path(source_root, file_path):
        return {"success": False, "error": f"File path failed security validation: {path}"}

    # Compute rel_path, hash, and mtime
    rel_path = file_path.relative_to(source_root).as_posix()

    # Eligibility: the walk's own per-file filter, so a manual call or the
    # PostToolUse hook cannot add a file the next full index prunes (#351 for
    # secrets, L-142 for everything else). See _walk_refusal.
    github_writes = store.github_writes(owner, name)  # before the index and the file are read
    base_index = store.load_index(owner, name)  # always load base
    if base_index is None:
        newer = store.newer_format_error(owner, name)
        if newer:
            return {"success": False, "error": newer, "skipped": NEWER_FORMAT}
        return {"success": False, "error": f"Failed to load index for {owner}/{name}"}
    walk_root = _walk_root_for(base_index, source_root, rel_path)
    if walk_root != source_root:
        # The walk that covers this file read its project config here (#508).
        _config.load_project_config(str(walk_root))
    refusal = _walk_refusal(file_path, source_root, walk_root, rel_path)
    if refusal is not None:
        return refusal

    try:
        # The mtime is taken BEFORE the read: taken after, an edit landing
        # between the two stores the old content under the new edit's mtime,
        # and refresh_on_read (which compares mtimes) never repairs it.
        file_mtime = os.stat(file_path).st_mtime_ns
        with open(file_path, "r", encoding="utf-8", errors="replace", newline="") as f:
            content = f.read()
    except Exception as e:
        return {"success": False, "error": f"Failed to read file: {e}"}

    file_hash = _file_hash(content)

    # Load existing index to check if file has changed
    # Detect branch for branch-aware indexing
    _current_branch = _get_git_branch(source_root)
    _is_branch_delta = False

    if _current_branch:
        _base_branch = getattr(base_index, "branch", "") or ""
        if not _base_branch:
            _base_branch = _current_branch
        if _current_branch != _base_branch:
            _is_branch_delta = True
            # Load branch-composed index for comparison
            index = store.load_index(owner, name, branch=_current_branch) or base_index
        else:
            index = base_index
    else:
        index = base_index

    stored_hash = index.file_hashes.get(rel_path)
    is_new = rel_path not in index.file_hashes

    # A file whose cached copy is gone is re-parsed even when its hash
    # matches, which is what makes `index_file` the one-file repair.
    _copy_missing = (
        not is_new
        and stored_hash == file_hash
        and bool(store.missing_cached_copies(owner, name, [rel_path]))
    )
    if not is_new and stored_hash == file_hash and not _copy_missing:
        # File unchanged — update mtime only if needed, then early exit
        if index.file_mtimes.get(rel_path) != file_mtime:
            store.incremental_save(
                owner=owner, name=name,
                changed_files=[], new_files=[], deleted_files=[],
                new_symbols=[], raw_files={},
                file_mtimes={rel_path: file_mtime},
            )
        from .index_folder import _store_parse_failures

        # The bytes were read and match the stored hash, so the file leaves
        # the unreadable record; its recorded parse failure stays, because
        # it was not parsed again (Codex review on #1567).
        _store_parse_failures(store, owner, name, (), (), verified={rel_path})
        return {
            "success": True,
            "message": "File unchanged",
            "repo": f"{owner}/{name}",
            "file": rel_path,
            "duration_seconds": round(time.monotonic() - t0, 2),
        }

    # Discover context providers (same env var check as index_folder).
    # Project-overridable (#301): per-repo feature toggle.
    _providers_enabled = context_providers and _config.get(
        "context_providers", True, repo=str(source_root)
    )
    active_providers = discover_providers(source_root) if _providers_enabled else []
    # Gate SQL-dependent providers: when SQL is removed from languages config,
    # filter out the dbt provider to avoid unnecessary detection overhead.
    # Project-overridable (#301): per-project language gating.
    if active_providers and not _config.is_language_enabled("sql", repo=str(source_root)):
        active_providers = [p for p in active_providers if p.name != "dbt"]

    # Shared pipeline: parse, enrich, summarize, extract metadata
    if progress_cb:
        progress_cb(0, 1, rel_path)
    warnings: list[str] = []
    parse_failed: list[str] = []
    # (L-323) The file's stored summaries, so a provider that cannot answer
    # does not leave signature fallbacks over the bodies this edit did not touch.
    summary_report: dict = {}
    stored_summaries: dict = {}
    if use_ai_summaries and not is_new:
        _rows = store.read_file_symbols(owner, name, [rel_path])
        if _rows:
            stored_summaries = stored_summary_map(_rows[2])
    new_symbols, file_summaries, file_languages, file_imports, _no_symbols = (
        parse_and_prepare_incremental(
            files_to_parse={rel_path},
            file_contents={rel_path: content},
            active_providers=active_providers,
            use_ai_summaries=use_ai_summaries,
            warnings=warnings,
            repo=str(source_root),
            parse_failures=parse_failed,
            stored_summaries=stored_summaries,
            summary_report=summary_report,
        )
    )

    live_head = _get_git_head(source_root) or ""
    stored_head = (getattr(base_index, "git_head", "") or "") if base_index else ""
    # #493: advance the repository-level head only when refreshing this one file
    # is what brought the corpus into line with it. See _head_may_advance.
    head_advanced = _head_may_advance(
        index, source_root, stored_head, live_head, rel_path,
    )
    git_head = live_head if head_advanced else stored_head
    ctx_metadata = collect_metadata(active_providers) if active_providers else None

    # Determine changed vs new
    changed_files = [rel_path] if not is_new else []
    new_files = [rel_path] if is_new else []

    if _is_branch_delta:
        store.save_branch_delta(
            owner=owner, name=name, branch=_current_branch,
            changed_files=changed_files, new_files=new_files, deleted_files=[],
            new_symbols=new_symbols,
            raw_files={rel_path: content},
            # ⚠ The branch-delta path writes `branch_meta`, not the
            # repository-level `meta` row #493 is about, and carries its own
            # `base_head`. Left on the live head deliberately; see CHANGELOG.
            git_head=live_head,
            base_head=base_index.git_head if base_index else "",
            file_hashes={rel_path: file_hash},
            file_mtimes={rel_path: file_mtime},
            file_languages=file_languages,
            file_summaries=file_summaries,
            file_imports=file_imports,
        )
        updated = store.load_index(owner, name, branch=_current_branch)
    else:
        updated = store.incremental_save(
            owner=owner, name=name,
            changed_files=changed_files,
            new_files=new_files,
            deleted_files=[],
            new_symbols=new_symbols,
            raw_files={rel_path: content},
            git_head=git_head,
            file_summaries=file_summaries,
            file_languages=file_languages,
            imports=file_imports,
            context_metadata=ctx_metadata,
            file_hashes={rel_path: file_hash},
            file_mtimes={rel_path: file_mtime},
            github_writes=github_writes,
        )
        from .index_folder import _store_parse_failures

        # The file was read, so it leaves the unreadable record too.
        _store_parse_failures(store, owner, name, {rel_path}, parse_failed, verified={rel_path})
    if progress_cb:
        progress_cb(1, 1, rel_path)

    result: dict = {
        "success": True,
        "repo": f"{owner}/{name}",
        "file": rel_path,
        "is_new": is_new,
        "symbol_count": len(new_symbols),
        "indexed_at": updated.indexed_at if updated else "",
        "duration_seconds": round(time.monotonic() - t0, 2),
    }
    result.update(summary_report_fields(summary_report))
    if _is_branch_delta:
        result["branch"] = _current_branch
        result["branch_delta"] = True
    if warnings:
        result["warnings"] = warnings
    return result
