"""Unreadable Git history is an error, never a successful churn measurement."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

import pytest

from jcodemunch_mcp.tools.get_churn_rate import get_churn_rate
from jcodemunch_mcp.tools.get_hotspots import get_hotspots
from jcodemunch_mcp.tools.get_pr_risk_profile import get_pr_risk_profile
from jcodemunch_mcp.tools.get_repo_health import get_repo_health
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.winnow_symbols import winnow_symbols


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", *args,
        ],
        cwd=root, check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


def _commit(root: Path, revision: int) -> str:
    (root / "plain.py").write_text(
        f"def work(value):\n    if value:\n        return {revision}\n    return 0\n"
    )
    _git(root, "add", "--", "plain.py")
    _git(root, "commit", "-q", "-m", f"revision {revision}")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repository(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repository"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / ".jcodemunch.jsonc").write_text(json.dumps({
        "use_ai_summaries": False, "context_providers": False, "share_savings": False,
    }))
    return root


def _index(root: Path, store: Path) -> str:
    result = index_folder(
        path=str(root), identity_mode="local", use_ai_summaries=False,
        storage_path=str(store),
    )
    assert result["success"], result
    return result["repo"]


def _consume(case: str, repo: str, store: Path) -> dict:
    if case == "hotspots":
        return get_hotspots(repo, min_complexity=1, storage_path=str(store))
    if case == "churn":
        return get_churn_rate(repo, "plain.py", storage_path=str(store))
    if case == "winnow-filter":
        return winnow_symbols(
            repo, criteria=[{"axis": "churn", "op": ">", "value": 0}],
            rank_by="name", storage_path=str(store),
        )
    return winnow_symbols(repo, criteria=[], rank_by="churn", storage_path=str(store))


def _assert_measured(case: str, result: dict) -> None:
    assert "error" not in result, result
    if case == "churn":
        assert result["commits"] == 1
    elif case == "hotspots":
        assert [(row["name"], row["churn"]) for row in result["hotspots"]] == [("work", 1)]
    else:
        assert [(row["name"], row["churn"]) for row in result["results"]] == [("work", 1)]


def _assert_history_error(result: dict) -> None:
    assert result.get("error_code") == "git_history_unavailable", result
    assert isinstance(result.get("error"), str) and result["error"]
    assert not {
        "commits", "assessment", "hotspots", "matched", "results",
        "risk_score", "risk_level", "signal_breakdown",
    }.intersection(result)


@contextmanager
def _missing_head_object(root: Path):
    ref = root / ".git" / "refs" / "heads" / "main"
    original = ref.read_bytes()
    ref.write_text("f" * 40 + "\n")
    try:
        yield
    finally:
        ref.write_bytes(original)


@pytest.mark.parametrize("case", ["hotspots", "churn", "winnow-filter", "winnow-rank"])
def test_failed_history_is_not_measured_and_recovers(repository, tmp_path, case):
    _commit(repository, 1)
    store = tmp_path / "index"
    repo = _index(repository, store)
    _assert_measured(case, _consume(case, repo, store))

    with _missing_head_object(repository):
        failed = _consume(case, repo, store)
        if case.startswith("winnow"):
            independent = winnow_symbols(
                repo, criteria=[], rank_by="name", storage_path=str(store),
            )
            assert "error" not in independent, independent
            assert [row["name"] for row in independent["results"]] == ["work"]

    recovered = _consume(case, repo, store)
    _assert_history_error(failed)
    _assert_measured(case, recovered)


def test_pr_risk_refuses_partial_history_and_recovers(repository, tmp_path):
    ancestor = _commit(repository, 1)
    base = _commit(repository, 2)
    head = _commit(repository, 3)
    store = tmp_path / "index"
    repo = _index(repository, store)

    def risk():
        return get_pr_risk_profile(
            repo, base_ref=base, head_ref=head, storage_path=str(store),
        )

    baseline = risk()
    assert "error" not in baseline, baseline
    assert baseline["changed_files_count"] == 1

    trees = [_git(repository, "rev-parse", f"{commit}^{{tree}}") for commit in (ancestor, base, head)]
    assert len(set(trees)) == 3
    missing_tree = repository / ".git" / "objects" / trees[0][:2] / trees[0][2:]
    original = missing_tree.read_bytes()
    original_hash = sha256(original).hexdigest()
    quarantined_tree = missing_tree.with_name(f"{missing_tree.name}.quarantined")
    missing_tree.rename(quarantined_tree)
    try:
        assert _git(repository, "rev-parse", "--git-dir") == ".git"
        assert _git(repository, "rev-parse", "--verify", base) == base
        assert _git(repository, "rev-parse", "--verify", "HEAD") == head
        assert _git(repository, "rev-list", "--count", f"{base}..{head}") == "1"
        assert _git(
            repository, "diff", "--relative", "--name-status", "-z", "-M",
            "--diff-filter=ACDMRT", base, head,
        ) == "M\0plain.py\0"
        assert "return 2" in _git(repository, "show", f"{base}:./plain.py")
        assert "return 3" in _git(repository, "show", f"{head}:./plain.py")
        failed = risk()
    finally:
        quarantined_tree.rename(missing_tree)

    assert sha256(missing_tree.read_bytes()).hexdigest() == original_hash
    recovered = risk()
    _assert_history_error(failed)
    assert "error" not in recovered, recovered
    assert recovered["changed_files_count"] == 1
    assert recovered["risk_score"] == baseline["risk_score"]


def test_health_marks_failed_history_unmeasurable_and_recovers(repository, tmp_path):
    _commit(repository, 1)
    store = tmp_path / "index"
    repo = _index(repository, store)
    baseline = get_repo_health(repo, storage_path=str(store))
    assert "error" not in baseline, baseline
    assert "churn_surface" not in baseline["radar"].get("unmeasurable_axes", [])

    with _missing_head_object(repository):
        failed = get_repo_health(repo, storage_path=str(store))
    recovered = get_repo_health(repo, storage_path=str(store))

    assert "churn_surface" in failed["radar"].get("unmeasurable_axes", []), failed
    assert failed["radar"]["composite"] is None
    assert failed["radar"]["grade"] is None
    for axis in ("complexity", "cycles", "coupling"):
        assert failed["radar"]["axes"][axis] == baseline["radar"]["axes"][axis]
    assert "churn_surface" not in recovered["radar"].get("unmeasurable_axes", [])
    assert recovered["radar"]["axes"]["churn_surface"] == baseline["radar"]["axes"]["churn_surface"]
