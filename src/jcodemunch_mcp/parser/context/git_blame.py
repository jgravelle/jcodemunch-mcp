"""Git blame context provider — attaches last_author and last_modified to files.

History bound:
    The naive ``git log --name-only`` walks the entire commit history, which is
    fine on a fresh repo but pathological on a long-lived one — 25-30 s on a
    monorepo with hundreds of thousands of commits, easily blowing past the
    MCP client's request-timeout budget. We bound the work two ways:

      * ``-n GIT_BLAME_COMMIT_LIMIT`` caps the commit count
      * ``--since`` bounds the time window to ``GIT_BLAME_WINDOW_DAYS`` before HEAD

    Together these mean blame data covers recent activity (where it matters
    for `last_author` / `last_modified` queries) without paying for ancient
    history. Files untouched in the window simply won't appear in the blame
    map, and ``get_file_context`` will return ``None`` for them — the same
    behaviour as files outside a git working tree.

Opt-in (L-189):
    Off unless ``git_blame_enabled = true`` in the project or global config;
    ``detect()`` returns False
    otherwise, so no ``git log`` runs. Since L-188 its output reaches neither
    search ranking nor file summaries, only an AI summarizer's prompt, so the
    walk is not worth running unasked.
"""

import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from ... import config as _config
from .base import ContextProvider, FileContext, register_provider
from ...git_read import git_env, git_read


def _find_git_root(folder_path: Path) -> Optional[Path]:
    """Ask the one git-root rule (`storage.git_root`), a walk that spawns nothing.

    L-209: this provider used to run `git rev-parse` with a hard-coded 5 s
    timeout inside a bare `except`, so on a loaded machine a real repository
    read as none and an opted-in blame silently did not run. Imported lazily:
    `storage`'s package init loads the index store, which a parser module has
    no reason to pull in at import time.
    """
    from ...storage.git_root import _find_git_root as authority  # noqa: PLC0415

    return authority(folder_path)

logger = logging.getLogger(__name__)


# Walk at most this many commits when building the blame map. Combined with
# ``GIT_BLAME_SINCE``, this keeps the load() pass bounded on legacy repos
# with deep history. 20_000 covers ~5 years of active development for a
# team committing a couple dozen times a day.
GIT_BLAME_COMMIT_LIMIT = 20_000

# Time window for the blame walk, measured back from the corpus's HEAD commit
# (L-188): measured from today, a pinned corpus lost files from the map as the
# calendar moved, so two indexes of the same commit disagreed. Two years catches
# the overwhelming majority of files an agent will ask about; older files fall
# off the map and report no blame.
GIT_BLAME_WINDOW_DAYS = 730

# The window when HEAD's commit time cannot be read (`git log --since` accepts
# approximate strings).
GIT_BLAME_SINCE = "2.years.ago"

# Hard wall-clock bound on the subprocess. Tight enough that we don't blow
# past a 30-s MCP request timeout even when both bounds above fail to fire
# (e.g. a 20 k-commit window all within the last 2 years).
GIT_BLAME_TIMEOUT_S = 10.0


@register_provider
class GitBlameProvider(ContextProvider):
    """Context provider that reads per-file last-commit metadata from git.

    Detected automatically when a ``.git`` directory is present in the indexed
    folder and ``git_blame_enabled`` config is true (default false, L-189). Runs a single
    bounded ``git log`` command during ``load()`` to build a
    {relative_path: (author, iso_date)} map; subsequent ``get_file_context``
    calls are O(1) dict lookups.

    Adds to each file's ``FileContext.properties``:
      - ``last_author``: display name of the most recent committer
      - ``last_modified``: ISO-8601 date of the most recent commit
    """

    # Blame annotates a file; it is not vocabulary. Its coverage depends on a
    # timed `git log`, so its property names must not reach BM25 (L-188), nor
    # a file summary as a bare "2 properties" (L-189).
    properties_are_search_terms = False

    def __init__(self) -> None:
        self._blame: dict[str, tuple[str, str]] = {}  # path -> (author, date)
        self._folder: Optional[Path] = None

    def _since(self, folder_path: Path) -> str:
        """The `--since` bound: ``GIT_BLAME_WINDOW_DAYS`` before HEAD's commit time."""
        try:
            result = subprocess.run(
                git_read(str(folder_path), "log", "-1", "--format=%ct"), env=git_env(),
                cwd=str(folder_path),
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=5,
                stdin=subprocess.DEVNULL,
            )
            head = int(result.stdout.strip()) if result.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError, ValueError):
            logger.debug("GitBlameProvider: could not read HEAD's commit time", exc_info=True)
            head = None
        if head is None:
            return GIT_BLAME_SINCE
        start = datetime.fromtimestamp(head, tz=timezone.utc) - timedelta(days=GIT_BLAME_WINDOW_DAYS)
        return start.strftime("%Y-%m-%d %H:%M:%S +0000")

    @property
    def name(self) -> str:
        return "git_blame"

    def detect(self, folder_path: Path) -> bool:
        """Return True if the folder is inside a git repository and blame is enabled."""
        if not _config.get("git_blame_enabled", False, repo=str(folder_path)):
            return False
        return (folder_path / ".git").exists() or _find_git_root(folder_path) is not None

    def load(self, folder_path: Path) -> None:
        """Run one bounded ``git log`` to populate the blame map.

        The walk is capped by ``GIT_BLAME_COMMIT_LIMIT`` (commit count) and
        ``GIT_BLAME_SINCE`` (time window). On a fresh repo both bounds are
        no-ops; on a legacy 100k-commit history they keep load() under a
        second. Output beyond ``GIT_BLAME_TIMEOUT_S`` is dropped (with a
        warning) rather than blowing past the indexing budget.
        """
        self._folder = folder_path
        # Imported here: `tools/__init__` imports tool modules, and a module-level
        # import from the parser package would put them on the parser's import path.
        from ...tools._git_log_paths import git_log_meta_format, parse_commits_with_meta

        try:
            result = subprocess.run(
                git_read(
                    str(folder_path), "log",
                    # (#685) keyed by index path: `--name-only` alone prints
                    # top-level paths, which miss an index rooted below it.
                    "--relative",
                    # (L-393) `-z`: without it git C-quotes a non-ASCII path
                    # (`"\316\273.py"`), which never matches the index path.
                    "--name-only",
                    "-z",
                    "--no-show-signature",
                    git_log_meta_format("%an|%aI"),
                    "--diff-filter=AM",
                    "--no-merges",
                    "-n", str(GIT_BLAME_COMMIT_LIMIT),
                    f"--since={self._since(folder_path)}",
                    "--",
                    # `.` spends `-n` on commits under the index root, not on
                    # the whole monorepo (#685).
                    ".",
                ), env=git_env(),
                cwd=str(folder_path),
                capture_output=True,
                timeout=GIT_BLAME_TIMEOUT_S,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "GitBlameProvider: git log exceeded %.0fs budget — "
                "blame data will be partial or empty. Set "
                "`git_blame_enabled: false` in config to skip the probe "
                "entirely on repos with very deep history.",
                GIT_BLAME_TIMEOUT_S,
            )
            return
        except Exception as exc:
            logger.warning("GitBlameProvider: git log failed: %s", exc)
            return
        if result.returncode != 0:
            # The walk can find a `.git` git itself refuses (a broken `.git` file,
            # safe.directory, GIT_CEILING_DIRECTORIES); git log then fails and the
            # blame map stays empty. Say so (review of L-209).
            logger.debug(
                "GitBlameProvider: git log exited %d in %s: %s",
                result.returncode, folder_path, (result.stderr or b"").decode("utf-8", errors="replace").strip()[:200],
            )

        for meta, paths in parse_commits_with_meta(result.stdout or b""):
            parts = meta.split("|", 1)
            author = parts[0].strip()
            date = parts[1][:10] if len(parts) > 1 else ""
            if not author:
                continue
            for path in paths:
                # Only record the first (most recent) entry per file
                if path not in self._blame:
                    self._blame[path] = (author, date)

        logger.debug("GitBlameProvider: loaded blame for %d files", len(self._blame))

    def get_file_context(self, file_path: str) -> Optional[FileContext]:
        if not self._blame:
            return None
        # Try exact path, then basename fallback
        entry = self._blame.get(file_path) or self._blame.get(Path(file_path).name)
        if not entry:
            return None
        author, date = entry
        return FileContext(properties={"last_author": author, "last_modified": date})

    def stats(self) -> dict:
        return {"files_with_blame": len(self._blame)}

    def get_metadata(self) -> dict:
        """Expose blame data in index for structured access."""
        return {"git_blame": {path: {"author": a, "date": d} for path, (a, d) in self._blame.items()}}
