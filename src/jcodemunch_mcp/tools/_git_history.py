"""Does this repository's history actually cover the window we are about to score?

⚠⚠ Nine tools run ``git log --since=<N> days`` and, before this module, not one
of them could tell a TRUNCATED history from a QUIET one. A shallow clone answers
every churn question with a small number and exit status 0, so the failure has
no symptom: the axis ranks nothing, the grade looks plausible, and it is wrong
in the flattering direction.

⚠⚠ **This is the third time this defect has been fixed here and the first time
the READER has been touched.** Practice 6 records ``git fetch --depth=1``
shortening an already-complete clone in the health-radar Action;
``tests/test_observatory_clone_depth.py`` records the same thing in the
observatory's cloner, measured at **81.3 (B) shallow versus 75.6 (C) full on one
identical commit**, with ``churn_surface`` the only axis that moved. Both fixes
made OUR clones deep. Neither taught a consumer that a shallow history is
UNMEASURABLE rather than calm -- so every user running the Action or
``jcodemunch-mcp health`` in their own CI kept the defect, and
``actions/checkout`` defaults to ``fetch-depth: 1``.

⚠⚠ **The question asked here is COVERAGE, not shallowness, and the difference
is not pedantic.** ``--is-shallow-repository`` is the mechanism; "the history
reaches past the window" is the property. A ``--depth=500`` clone is shallow and
may still cover 90 days completely -- flagging it would be a false alarm that
teaches people to ignore the flag. A repository whose first commit is three
weeks old is NOT truncated; it is young, and its churn is real.

Coverage is tri-state. Unreadable required Git, shallow metadata or commit
headers return ``complete=None``, which consumers must treat as "cannot
establish". Author dates are nullable information, independent of that decision.
"""

from __future__ import annotations

import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from ..git_read import git_env, git_read, why_not_read

logger = logging.getLogger(__name__)

REMEDY = (
    "deepen the clone past the window "
    "(actions/checkout with fetch-depth: 0, or git fetch --unshallow)"
)


def _git(args: list[str], cwd: str, timeout: int = 10) -> tuple[int, str]:
    """Run git, returning (returncode, stdout). Never raises."""
    try:
        r = subprocess.run(
            git_read(cwd, *args), env=git_env(), cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return r.returncode, r.stdout.strip()
    except FileNotFoundError:
        return -1, ""
    except subprocess.TimeoutExpired:
        return -2, ""
    except Exception:
        logger.debug("git probe failed in %s", cwd, exc_info=True)
        return -3, ""



class GitHistoryQueryError(RuntimeError):
    """A required history query failed rather than measuring an empty history."""

    def __init__(self, returncode: int, stderr: str = "", why: str = ""):
        self.returncode = returncode
        message = f"Git history unavailable: git log exited {returncode}."
        if stderr.strip():
            message += f" {stderr.strip()[:500]}"
        message = f"{message} {why}".rstrip()
        super().__init__(message)

    def to_result(self) -> dict:
        """Use the existing public body-error contract for every history reader."""
        return {"error": str(self), "error_code": "git_history_unavailable"}


def history_query_succeeded(cwd: str, returncode: int, stderr: str = "") -> bool:
    """Allow output only on success; False means independently proven unborn.

    All failed-query output must be discarded, including partial stdout. A
    repository probe or failed HEAD lookup cannot establish an unborn branch.
    """
    if returncode == 0:
        return True
    if returncode == 128:
        rc, branch = _git(["symbolic-ref", "--quiet", "HEAD"], cwd)
        if rc == 0 and branch.startswith("refs/heads/"):
            ref_rc, _ = _git(["show-ref", "--verify", "--quiet", "--", branch], cwd)
            if ref_rc == 1:  # Exact ref is missing; another error is not absence.
                return False
    logger.warning(
        "churn unavailable: git log exited %s in %s: %s",
        returncode, cwd, stderr.strip()[:500],
    )
    raise GitHistoryQueryError(returncode, stderr, why_not_read(cwd))


def _parent_hiding_cuts(cwd: str, commits: list[str]) -> Optional[set[str]]:
    """Read relevant shallow entries once; Git can mark a genuine root shallow."""
    if not commits:
        return set()
    try:
        result = subprocess.run(
            git_read(cwd, "cat-file", "--batch"), env=git_env(), cwd=cwd,
            input=("\n".join(commits) + "\n").encode("ascii"),
            capture_output=True, timeout=20,
        )
        if result.returncode != 0:
            return None
        offset = 0
        cuts = set()
        for commit in commits:
            end = result.stdout.find(b"\n", offset)
            if end < 0:
                return None
            header = result.stdout[offset:end].split()
            if len(header) != 3 or header[:2] != [commit.encode("ascii"), b"commit"]:
                return None
            size = int(header[2])
            start = end + 1
            end = start + size
            if size < 0 or result.stdout[end:end + 1] != b"\n":
                return None
            headers = result.stdout[start:end].split(b"\n\n", 1)[0].splitlines()
            if any(line.startswith(b"parent ") for line in headers):
                cuts.add(commit)
            offset = end + 1
        return cuts if offset == len(result.stdout) else None
    except Exception:
        logger.debug("shallow commit headers unreadable in %s", cwd, exc_info=True)
        return None


def history_coverage(cwd: str, window_days: int) -> dict:
    """Can a ``--since=<window_days> days`` log see the whole window here?

    Returns ``{complete, shallow, oldest_commit, window_days, reason}`` where
    ``complete`` is True / False / **None (could not establish)**, plus
    ``remedy`` only when it is False.

    ``reason`` always names the finding, never the consequence.
    ``oldest_commit`` is the oldest parseable author date among relevant
    parent-hiding cuts, or None; it does not certify coverage.
    """
    if window_days <= 0:
        return _result(True, False, None, window_days, "window_is_not_positive")

    rc, out = _git(["rev-parse", "--is-shallow-repository"], cwd)
    if rc != 0:
        # Not a repo, no git, or a git predating the flag (added in 2.15).
        return _result(None, None, None, window_days, "shallow_state_unknown")

    shallow = out.strip().lower() == "true"
    if not shallow:
        return _result(True, False, None, window_days, "full_history")

    # Only cuts encountered by the existing HEAD/--since walk can hide its
    # history. Shallow metadata may also list genuine roots, which hide no edge.
    rc2, marker = _git(["rev-parse", "--git-path", "shallow"], cwd)
    if rc2 != 0 or not marker:
        return _result(None, True, None, window_days, "shallow_boundary_unreadable")
    path = Path(marker)
    if not path.is_absolute():
        path = Path(cwd) / path
    try:
        shallow_commits = set(path.read_text(encoding="ascii").splitlines())
    except (OSError, UnicodeError):
        return _result(None, True, None, window_days, "shallow_boundary_unreadable")
    rc3, entries = _git(
        ["log", "--no-show-signature", f"--since={window_days} days ago", "--format=%H|%aI", "HEAD"],
        cwd, timeout=20,
    )
    if rc3 != 0 or not shallow_commits:
        return _result(None, True, None, window_days, "shallow_boundary_unreadable")
    dates = {}
    for line in entries.splitlines():
        commit, sep, date = line.partition("|")
        if not sep or not commit:
            return _result(None, True, None, window_days, "shallow_boundary_unreadable")
        if commit in shallow_commits:
            dates[commit] = date
    cuts = _parent_hiding_cuts(cwd, sorted(dates))
    if cuts is None:
        return _result(None, True, None, window_days, "shallow_boundary_unreadable")
    parsed_dates = [date for commit in cuts if (date := _parse_iso(dates[commit])) is not None]
    oldest = min(parsed_dates).isoformat() if parsed_dates else None
    covers = not cuts
    return _result(
        covers, True, oldest, window_days,
        "shallow_but_covers_window" if covers else "shallow_truncates_window",
    )


def _parse_iso(s: str) -> Optional[datetime]:
    """Parse informational ``%aI`` dates, including UTC's Z on Python 3.10.

    Unreadable dates remain None without deciding whether parent edges are cut.
    """
    if not s:
        return None
    # 3.11+ handles "Z" natively; normalising first is correct on every version.
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def history_coverage_is_complete(coverage: dict) -> bool:
    """Accept only an explicitly complete per-request coverage result."""
    return coverage.get("complete") is True


def _result(
    complete: Optional[bool], shallow: Optional[bool],
    oldest: Optional[str], window_days: int, reason: str,
) -> dict:
    out = {
        "complete": complete,
        "shallow": shallow,
        "oldest_commit": oldest,
        "window_days": window_days,
        "reason": reason,
    }
    # ⚠ The remedy rides ONLY where it applies. Attaching it to an unknown or a
    # healthy result would train readers to skip the block.
    if complete is False:
        out["remedy"] = REMEDY
    return out


def attach_history_coverage(result: dict, coverage: dict) -> dict:
    """Expose a request's incomplete/unknown fact in the body and optional metadata.

    Complete history stays silent. The body survives default meta_fields: [].
    """
    if not isinstance(result, dict):
        return result
    if history_coverage_is_complete(coverage):
        return result
    result["git_history"] = coverage
    meta = result.setdefault("_meta", {})
    if isinstance(meta, dict):
        meta["git_history"] = coverage
    return result
