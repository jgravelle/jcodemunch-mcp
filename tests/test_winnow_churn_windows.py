"""(#1660, @mmashwani) Each churn criterion in `winnow_symbols` reads its own window.

The tool built ONE churn map, for the largest window requested and never less
than 90 days, and every criterion read it. A 7-day criterion therefore counted
90 days of history, and `== 0 in 7 days AND >= 1 in 90 days` could match
nothing, because both criteria read the same count. The fixture is a real git
history with two commits 30 days and 1 day old, as in the report.
"""

import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.winnow_symbols import winnow_symbols

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(root, *args, env=None):
    subprocess.run(
        ["git", *args], cwd=root, env=env, check=True, capture_output=True, text=True
    )


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "sample"
    root.mkdir()
    _git(root, "init", "--quiet")
    now = datetime.now(timezone.utc)
    for filename, age in (("older.py", 30), ("recent.py", 1)):
        (root / filename).write_text(
            f"def {filename[:-3]}():\n    return 1\n", encoding="utf-8"
        )
        _git(root, "add", filename)
        date = (now - timedelta(days=age)).isoformat()
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Fixture",
            GIT_COMMITTER_NAME="Fixture",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_EMAIL="fixture@example.invalid",
            GIT_AUTHOR_DATE=date,
            GIT_COMMITTER_DATE=date,
        )
        _git(
            root,
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--no-verify",
            "-m",
            "fixture",
            env=env,
        )
    store = str(tmp_path / "store")
    r = index_folder(
        str(root), use_ai_summaries=False, storage_path=store, identity_mode="local"
    )
    assert r.get("success"), r
    return r["repo"], store


def _files(repo, store, criteria):
    r = winnow_symbols(
        repo, criteria=criteria, rank_by="name", max_results=10, storage_path=store
    )
    assert "error" not in r, r
    assert r["git_available"] is True
    return sorted(x["file"] for x in r["results"])


def test_the_ninety_day_control(repo):
    assert _files(
        *repo, [{"axis": "churn", "op": ">=", "value": 1, "window_days": 90}]
    ) == [
        "older.py",
        "recent.py",
    ]


def test_a_short_window_counts_only_its_own_days(repo):
    assert _files(
        *repo, [{"axis": "churn", "op": ">=", "value": 1, "window_days": 7}]
    ) == ["recent.py"]


def test_two_criteria_with_different_windows_are_read_apart(repo):
    criteria = [
        {"axis": "churn", "op": "==", "value": 0, "window_days": 7},
        {"axis": "churn", "op": ">=", "value": 1, "window_days": 90},
    ]
    assert _files(*repo, criteria) == ["older.py"]


def test_a_criterion_without_a_window_reads_ninety_days(repo):
    # The schema's stated default, beside a short-window criterion that must
    # not pull it down.
    criteria = [
        {"axis": "churn", "op": ">=", "value": 1},
        {"axis": "churn", "op": "==", "value": 0, "window_days": 7},
    ]
    assert _files(*repo, criteria) == ["older.py"]
