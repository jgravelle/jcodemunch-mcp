"""L-398: a churn lookup that could not measure is not a churn of zero.

`get_group_contracts` scored stability from `get_churn_rate`'s `commits`.
Every refusal that tool returns (`git_history_unavailable`, not a git
repository, git missing, an `index_repo` snapshot with no working tree) carries
no `commits`, and `int(out.get("commits", 0) or 0)` read each one as zero
commits, so the contract was published with `stability_score: 1.0`: the
strongest stability claim, made from an admission that nothing was measured
(Standing lessons 08-28, "a refusal is not a zero").
"""

from pathlib import Path

import pytest

from jcodemunch_mcp.tools import get_churn_rate as churn_mod
from jcodemunch_mcp.tools.get_group_contracts import get_group_contracts
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.package_registry import invalidate_registry_cache

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _index(folder: Path, store: Path) -> str:
    result = index_folder(str(folder), use_ai_summaries=False, storage_path=str(store))
    assert result["success"] is True, result
    return result["repo"]


def _group(tmp_path: Path):
    provider = tmp_path / "provider"
    consumer = tmp_path / "consumer"
    store = tmp_path / "store"
    for d in (provider, consumer, store):
        d.mkdir()
    _write(provider / "pyproject.toml", '[project]\nname = "mylib"\n')
    _write(provider / "__init__.py", "def validate_token(t):\n    return bool(t)\n")
    _write(consumer / "pyproject.toml", '[project]\nname = "consumer-a"\n')
    _write(
        consumer / "app.py",
        "from mylib import validate_token\n\n"
        "def login(t):\n    return validate_token(t)\n",
    )
    ids = [_index(provider, store), _index(consumer, store)]
    invalidate_registry_cache()
    return ids, str(store)


def _contract(tmp_path, monkeypatch, churn_answer):
    ids, store = _group(tmp_path)
    if churn_answer is not None:
        def fake(*_args, **_kwargs):
            if isinstance(churn_answer, BaseException):
                raise churn_answer
            return dict(churn_answer)
        monkeypatch.setattr(churn_mod, "get_churn_rate", fake)
    result = get_group_contracts(repos=ids, min_importers=1, storage_path=store)
    assert "error" not in result, result
    rows = [c for c in result["contracts"] if c["name"] == "validate_token"]
    assert len(rows) == 1, result["contracts"]
    return result, rows[0]


REFUSALS = [
    pytest.param(
        {"error": "Git history unavailable: git log exited 128.",
         "error_code": "git_history_unavailable"},
        "git_history_unavailable",
        id="history-unavailable",
    ),
    pytest.param({"error": "git not found on PATH."}, "churn_unavailable", id="error-no-code"),
    pytest.param(RuntimeError("boom"), "churn_lookup_failed", id="lookup-raised"),
    pytest.param(
        {"commits": 0, "git_history": {"complete": False, "shallow": True}},
        "history_incomplete",
        id="truncated-history",
    ),
    pytest.param(
        {"commits": 2, "git_history": {"complete": None, "shallow": None}},
        "history_incomplete",
        id="unknown-history",
    ),
]


@pytest.mark.parametrize("answer,reason", REFUSALS)
def test_an_unmeasured_churn_withholds_stability(tmp_path, monkeypatch, answer, reason):
    result, row = _contract(tmp_path, monkeypatch, answer)
    assert row["churn_commits_window"] is None
    assert row["stability_score"] is None
    assert row["churn_unmeasured"] == reason
    assert result["churn_unmeasured_count"] >= 1


def test_a_non_git_provider_is_not_read_as_stable(tmp_path, monkeypatch):
    """The real tool, no mock: the fixture's provider is not a git repository."""
    result, row = _contract(tmp_path, monkeypatch, None)
    assert row["stability_score"] is None
    assert row["churn_commits_window"] is None
    assert row["churn_unmeasured"] == "churn_unavailable"
    assert result["churn_unmeasured_count"] == len(result["contracts"])


@pytest.mark.parametrize("commits,score", [(0, 1.0), (1, 0.792)])
def test_a_measured_churn_still_scores(tmp_path, monkeypatch, commits, score):
    result, row = _contract(tmp_path, monkeypatch, {"commits": commits})
    assert row["churn_commits_window"] == commits
    assert row["stability_score"] == score
    assert "churn_unmeasured" not in row
    assert "churn_unmeasured_count" not in result


def test_the_unmeasured_count_covers_contracts_past_the_page(tmp_path, monkeypatch):
    """#559's shape: the count describes the whole set, like `verdict_counts`."""
    ids, store = _group(tmp_path)
    monkeypatch.setattr(churn_mod, "get_churn_rate", lambda *a, **k: {"error": "x"})
    whole = get_group_contracts(repos=ids, min_importers=1, storage_path=store,
                                include_dead_contracts=True)
    total = sum(whole["verdict_counts"].values())
    assert total >= 2, whole
    assert whole["churn_unmeasured_count"] == total
    page = get_group_contracts(repos=ids, min_importers=1, storage_path=store,
                               include_dead_contracts=True, max_contracts=1)
    assert page["contracts_returned"] == 1
    assert page["churn_unmeasured_count"] == total


@pytest.mark.usefixtures("the_disk_confirms")
def test_an_unmeasured_churn_sorts_after_a_measured_one(tmp_path, monkeypatch):
    ids, store = _group(tmp_path)
    _write(tmp_path / "provider" / "extra.py", "def unused_export():\n    return 42\n")
    from jcodemunch_mcp.tools.index_folder import index_folder as _idx
    _idx(str(tmp_path / "provider"), use_ai_summaries=False, storage_path=store)
    invalidate_registry_cache()

    def fake(repo, target, **_k):
        if target.endswith("extra.py"):
            return {"error": "x"}
        return {"commits": 50}
    monkeypatch.setattr(churn_mod, "get_churn_rate", fake)
    result = get_group_contracts(repos=ids, min_importers=1, storage_path=store,
                                 include_dead_contracts=True, classify=False)
    dead = [c for c in result["contracts"] if c["verdict"] == "dead_contract"]
    measured = [c["churn_commits_window"] is not None for c in dead]
    assert True in measured and False in measured, dead
    assert measured == sorted(measured, reverse=True), dead
