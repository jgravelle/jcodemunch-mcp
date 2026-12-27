"""Tests for winnow_symbols — multi-axis constraint-chain query."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from jcodemunch_mcp.tools.winnow_symbols import winnow_symbols
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")


def _build_repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    store.mkdir()
    (src / "a.py").write_text(
        "def simple():\n"
        "    return 1\n"
        "\n"
        "def validate_input(x):\n"
        "    if x > 0:\n"
        "        if x < 10:\n"
        "            return True\n"
        "        else:\n"
        "            return False\n"
        "    elif x < 0:\n"
        "        return False\n"
        "    return None\n"
        "\n"
        "def run_query(sql):\n"
        "    db.Exec(sql)\n"
        "    return None\n"
    )
    (src / "b.py").write_text(
        "from functools import wraps\n"
        "\n"
        "def deprecated(fn):\n"
        "    @wraps(fn)\n"
        "    def _w(*a, **k):\n"
        "        return fn(*a, **k)\n"
        "    return _w\n"
        "\n"
        "@deprecated\n"
        "def old_api():\n"
        "    return 42\n"
    )
    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"] is True
    return r["repo"], str(store)


@pytest.fixture
def churn_history(tmp_path, monkeypatch):
    """Seven-day counts: old_only=0, recent=1; 90-day counts: 1 and 3."""
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    now = datetime.now(timezone.utc)

    def git(*args, days_ago=None):
        env = os.environ.copy()
        if days_ago is not None:
            timestamp = (now - timedelta(days=days_ago)).isoformat()
            env["GIT_AUTHOR_DATE"] = timestamp
            env["GIT_COMMITTER_DATE"] = timestamp
        subprocess.run(
            [
                "git", "-c", "user.name=Winnow Test",
                "-c", "user.email=winnow@example.invalid",
                "-c", f"core.hooksPath={hooks}", "-c", "commit.gpgsign=false",
                *args,
            ],
            cwd=src, env=env, check=True, capture_output=True, text=True,
        )

    git("init")
    (src / "old_only.py").write_text("def old_only():\n    return 1\n")
    (src / "recent.py").write_text("def recent():\n    return 1\n")
    git("add", ".")
    git("commit", "-m", "Add both files", days_ago=40)
    (src / "recent.py").write_text("def recent():\n    return 2\n")
    git("add", ".")
    git("commit", "-m", "Update recent file", days_ago=20)
    (src / "recent.py").write_text("def recent():\n    return 3\n")
    git("add", ".")
    git("commit", "-m", "Update recent file again", days_ago=1)
    indexed = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert indexed["success"] is True
    return indexed["repo"], str(store)


class TestWinnowChurnWindows:
    def test_default_query_leaves_churn_unmeasured(self, churn_history):
        repo, store = churn_history
        out = winnow_symbols(repo=repo, criteria=[], storage_path=store)
        assert {r["file"]: r["churn"] for r in out["results"]} == {
            "old_only.py": 0, "recent.py": 0,
        }

    def test_explicit_window_filters_and_displays_recent_churn(self, churn_history):
        repo, store = churn_history
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "churn", "op": ">", "value": 0, "window_days": 7}],
            rank_by="churn",
            storage_path=store,
        )
        assert [(r["file"], r["churn"]) for r in out["results"]] == [("recent.py", 1)]

    def test_mixed_windows_filter_independently_and_display_widest_churn(self, churn_history):
        repo, store = churn_history
        out = winnow_symbols(
            repo=repo,
            criteria=[
                {"axis": "churn", "op": ">", "value": 0, "window_days": 90},
                {"axis": "churn", "op": "==", "value": 0, "window_days": 7},
            ],
            rank_by="churn",
            storage_path=store,
        )
        assert [(r["file"], r["churn"]) for r in out["results"]] == [("old_only.py", 1)]

    @pytest.mark.parametrize(
        "criteria",
        [[], [{"axis": "churn", "op": ">", "value": 0}]],
        ids=["no-churn-criteria", "omitted-churn-window"],
    )
    def test_churn_ranking_defaults_to_90_days(self, churn_history, criteria):
        repo, store = churn_history
        out = winnow_symbols(
            repo=repo,
            criteria=criteria,
            rank_by="churn",
            storage_path=store,
        )
        assert [(r["file"], r["churn"]) for r in out["results"]] == [
            ("recent.py", 3), ("old_only.py", 1),
        ]


class TestWinnowValidation:
    def test_rejects_bad_axis(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "bogus", "op": "eq", "value": 1}],
            storage_path=store,
        )
        assert "error" in out
        assert "bogus" in out["error"]

    def test_rejects_bad_op(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "kind", "op": "!=", "value": "function"}],
            storage_path=store,
        )
        assert "error" in out

    def test_rejects_missing_value(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "kind", "op": "eq"}],
            storage_path=store,
        )
        assert "error" in out

    def test_rejects_bad_rank_by(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(repo=repo, criteria=[], rank_by="zzz", storage_path=store)
        assert "error" in out

    def test_unknown_repo_errors(self):
        out = winnow_symbols(repo="nope/nope", criteria=[])
        assert "error" in out


class TestWinnowFiltering:
    def test_kind_filter_functions_only(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "kind", "op": "eq", "value": "function"}],
            storage_path=store,
        )
        assert "results" in out
        assert out["matched"] >= 1
        assert all(r["kind"] == "function" for r in out["results"])

    def test_name_regex(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "name", "op": "matches", "value": "^validate_"}],
            storage_path=store,
        )
        names = [r["name"] for r in out["results"]]
        assert "validate_input" in names
        assert "simple" not in names

    def test_complexity_threshold(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[
                {"axis": "kind", "op": "eq", "value": "function"},
                {"axis": "complexity", "op": ">", "value": 2},
            ],
            storage_path=store,
        )
        for r in out["results"]:
            assert r["cyclomatic"] > 2

    def test_file_glob(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "file", "op": "matches", "value": "*b.py"}],
            storage_path=store,
        )
        for r in out["results"]:
            assert r["file"].replace("\\", "/").endswith("b.py")

    def test_calls_contains(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "calls", "op": "contains", "value": "Exec"}],
            storage_path=store,
        )
        names = [r["name"] for r in out["results"]]
        assert "run_query" in names

    def test_and_semantics(self, tmp_path):
        """kind=function AND name matches ^validate → only validate_input."""
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[
                {"axis": "kind", "op": "eq", "value": "function"},
                {"axis": "name", "op": "matches", "value": "^validate"},
            ],
            storage_path=store,
        )
        names = [r["name"] for r in out["results"]]
        assert names == ["validate_input"]


class TestWinnowRanking:
    def test_rank_by_name_asc(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "kind", "op": "eq", "value": "function"}],
            rank_by="name",
            order="asc",
            storage_path=store,
        )
        names = [r["name"] for r in out["results"]]
        assert names == sorted(names)

    def test_rank_by_complexity_desc(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "kind", "op": "eq", "value": "function"}],
            rank_by="complexity",
            order="desc",
            storage_path=store,
        )
        scores = [r["cyclomatic"] for r in out["results"]]
        assert scores == sorted(scores, reverse=True)

    def test_max_results_respected(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "kind", "op": "eq", "value": "function"}],
            max_results=1,
            storage_path=store,
        )
        assert len(out["results"]) <= 1


class TestWinnowMeta:
    def test_meta_reports_scan_count_and_axes(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        out = winnow_symbols(
            repo=repo,
            criteria=[{"axis": "kind", "op": "eq", "value": "function"}],
            storage_path=store,
        )
        assert out["total_scanned"] >= out["matched"]
        assert "supported_axes" in out["_meta"]
        assert "kind" in out["_meta"]["supported_axes"]
