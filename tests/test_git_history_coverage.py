"""A truncated git history is UNMEASURABLE, never quiet.

⚠⚠ Nine tools run ``git log --since=<N> days``; before this, none could tell a
shallow clone from a calm repository. git answers exit 0 with a short log, so
``churn_surface`` ranked nothing but complexity and the grade came out
flattering. Fixed twice before in the CLONERS (Practice 6; the observatory,
81.3 B vs 75.6 C at one identical commit) and never once in a READER --
``actions/checkout`` defaults to ``fetch-depth: 1``, so every user kept it.

⚠⚠ **The first attempt at this fix MADE THE NUMBER WORSE and that is what
`test_dropping_an_unmeasurable_axis_is_not_a_fix` pins.** Omitting
``churn_surface`` the way ``runtime_coverage`` is omitted took the shallow tree
from **84.0 B to 88.8 B** while full-clone truth was **77.3 C**: dropping a
low-scoring axis RAISES a mean. NOT APPLICABLE and COULD NOT MEASURE are
different states and only the first may be dropped silently.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from jcodemunch_mcp.tools import _git_history as gh
from jcodemunch_mcp.tools.health_radar import compute_radar, diff_radar
from jcodemunch_mcp.tools.index_folder import index_folder


def _git(args, cwd):
    return subprocess.run(
        ["git"] + args, cwd=str(cwd), capture_output=True, text=True,
        stdin=subprocess.DEVNULL,
    )


def _repo(path, commits, span_days):
    """A repo whose commits are spread back `span_days` from today."""
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.email", "t@example.invalid"], path)
    _git(["config", "user.name", "t"], path)
    for i in range(commits):
        (path / "f.txt").write_text(f"v{i}\n", encoding="utf-8")
        when = datetime.now(timezone.utc) - timedelta(
            days=span_days - (span_days * i / max(commits - 1, 1))
        )
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        _git(["add", "f.txt"], path)
        env_args = ["-c", f"user.name=t", "commit", "-q", "-m", f"c{i}",
                    "--date", stamp]
        subprocess.run(
            ["git"] + env_args, cwd=str(path), capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
            env={**_env(), "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp},
        )
    return path


def _env():
    import os
    return dict(os.environ)


@pytest.fixture
def merge_histories(tmp_path, monkeypatch):
    """Two heads share an old cut; only one hides a recent ancestor."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    full = tmp_path / "full"
    full.mkdir()

    def git(*args, cwd=full, when=None):
        env = _env()
        if when is not None:
            env.update(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=cwd, env=env, check=True, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    now = datetime.now(timezone.utc)

    def commit(value, days, parents):
        (full / "plain.py").write_text(
            f"def work():\n    value = {value}\n    return value\n", encoding="utf-8",
        )
        git("add", "plain.py")
        args = ["commit-tree", git("write-tree")]
        for parent in parents:
            args.extend(["-p", parent])
        return git(
            *args, "-m", f"change {value}",
            when=(now - timedelta(days=days)).isoformat(),
        )

    root = commit(0, 200, [])
    old = commit(1, 120, [root])
    hidden = commit(2, 40, [root])
    recent = commit(3, 10, [hidden])
    mixed = commit(4, 1, [old, recent])
    genuine_root = commit(5, 10, [])
    sufficient = commit(6, 1, [old, genuine_root])
    git("update-ref", "refs/heads/mixed", mixed)
    git("update-ref", "refs/heads/sufficient", sufficient)
    git("checkout", "-qf", "mixed")
    shallow = tmp_path / "shallow"
    git(
        "clone", "-q", "--depth=2", "--no-single-branch", "--branch=sufficient",
        full.as_uri(), str(shallow), cwd=tmp_path,
    )
    return full, shallow, git, {"hidden": hidden, "genuine_root": genuine_root}


def _index_for_churn(path, storage):
    result = index_folder(
        str(path), identity_mode="local", use_ai_summaries=False,
        context_providers=False, storage_path=str(storage),
    )
    assert result["success"] is True, result
    return result["repo"]


async def _churn_response(repo):
    from jcodemunch_mcp.server import call_tool

    response = await call_tool(
        "get_churn_rate",
        {"repo": repo, "target": "plain.py", "days": 90},
    )
    assert not getattr(response, "isError", False), response
    return json.loads(response[0].text)


@pytest.mark.asyncio
async def test_mixed_shallow_merge_discloses_incomplete_churn_in_default_output(
    merge_histories, tmp_path,
):
    from jcodemunch_mcp.server import call_tool

    full, shallow, git, commits = merge_histories
    git("checkout", "-q", "mixed", cwd=shallow)
    full_window = set(git("log", "--since=90 days ago", "--format=%H").splitlines())
    visible_window = set(git("log", "--since=90 days ago", "--format=%H", cwd=shallow).splitlines())
    assert full_window - visible_window == {commits["hidden"]}
    storage = tmp_path / "store"
    full_repo = _index_for_churn(full, storage)
    full_result = await _churn_response(full_repo)
    shallow_repo = _index_for_churn(shallow, storage)
    result = await _churn_response(shallow_repo)
    assert full_result["commits"] == 2, full_result
    assert "git_history" not in full_result, full_result
    assert result["commits"] == 1, result
    assert result.get("git_history", {}).get("complete") is False, result

    full_response = await call_tool("get_hotspots", {"repo": full_repo, "days": 90})
    assert not getattr(full_response, "isError", False), full_response
    full_hotspots = json.loads(full_response[0].text)
    assert full_hotspots["churn_measurable"] is True, full_hotspots
    assert "git_history" not in full_hotspots, full_hotspots

    shallow_response = await call_tool("get_hotspots", {"repo": shallow_repo, "days": 90})
    assert not getattr(shallow_response, "isError", False), shallow_response
    shallow_hotspots = json.loads(shallow_response[0].text)
    assert shallow_hotspots["churn_measurable"] is False, shallow_hotspots
    assert shallow_hotspots["git_history"]["complete"] is False, shallow_hotspots


@pytest.mark.asyncio
async def test_recent_genuine_root_does_not_withhold_complete_churn(
    merge_histories, tmp_path,
):
    _, shallow, git, commits = merge_histories
    marker = shallow / git("rev-parse", "--git-path", "shallow", cwd=shallow)
    assert commits["genuine_root"] in marker.read_text().splitlines()
    headers = git("cat-file", "-p", commits["genuine_root"], cwd=shallow).split("\n\n", 1)[0]
    assert not any(line.startswith("parent ") for line in headers.splitlines())
    storage = tmp_path / "store"
    result = await _churn_response(_index_for_churn(shallow, storage))
    assert result["commits"] > 0, result
    assert "git_history" not in result, result


@pytest.mark.asyncio
async def test_head_change_recomputes_coverage_without_a_shallow_metadata_change(
    merge_histories, tmp_path,
):
    _, shallow, git, _ = merge_histories
    marker = shallow / git("rev-parse", "--git-path", "shallow", cwd=shallow)
    before = (marker.read_bytes(), marker.stat().st_size, marker.stat().st_mtime_ns)
    repo = _index_for_churn(shallow, tmp_path / "store")
    sufficient = await _churn_response(repo)
    assert "git_history" not in sufficient, sufficient
    git("checkout", "-q", "mixed", cwd=shallow)
    assert (marker.read_bytes(), marker.stat().st_size, marker.stat().st_mtime_ns) == before
    mixed = await _churn_response(repo)
    assert mixed.get("git_history", {}).get("complete") is False, mixed


def test_a_full_clone_covers_its_window(tmp_path):
    r = _repo(tmp_path / "full", commits=4, span_days=200)
    cov = gh.history_coverage(str(r), 90)
    assert cov["complete"] is True
    assert cov["shallow"] is False
    assert cov["reason"] == "full_history"
    assert "remedy" not in cov, "a healthy result must not carry a remedy"


def test_a_shallow_clone_that_truncates_the_window_is_incomplete(tmp_path):
    src = _repo(tmp_path / "src", commits=6, span_days=300)
    dst = tmp_path / "shallow"
    _git(["clone", "-q", "--depth=1", f"file://{src.as_posix()}", str(dst)], tmp_path)
    if _git(["rev-parse", "--is-shallow-repository"], dst).stdout.strip() != "true":
        pytest.skip("git did not produce a shallow clone here")
    cov = gh.history_coverage(str(dst), 90)
    assert cov["complete"] is False
    assert cov["shallow"] is True
    assert cov["reason"] == "shallow_truncates_window"
    assert cov["remedy"], "an actionable failure must say how to fix it"


def test_shallow_but_covering_is_not_flagged(tmp_path):
    """⚠⚠ The question is COVERAGE, not shallowness.

    `--is-shallow-repository` is the mechanism; "the history reaches past the
    window" is the property. A deep-but-bounded clone that covers the window is
    fine, and flagging it would teach people to ignore the flag.
    """
    src = _repo(tmp_path / "src", commits=8, span_days=400)
    dst = tmp_path / "deep"
    _git(["clone", "-q", "--depth=6", f"file://{src.as_posix()}", str(dst)], tmp_path)
    if _git(["rev-parse", "--is-shallow-repository"], dst).stdout.strip() != "true":
        pytest.skip("git did not produce a shallow clone here")
    cov = gh.history_coverage(str(dst), 30)
    assert cov["shallow"] is True
    assert cov["complete"] is True, cov
    assert cov["reason"] == "shallow_but_covers_window"


def test_a_young_repository_is_complete_not_truncated(tmp_path):
    """A three-week-old repo is YOUNG, not truncated. Its churn is real."""
    r = _repo(tmp_path / "young", commits=3, span_days=5)
    cov = gh.history_coverage(str(r), 90)
    assert cov["complete"] is True
    assert cov["shallow"] is False


def test_unknown_is_never_false(tmp_path):
    """⚠ No repo, no git, unreadable boundary: all UNKNOWN, never 'fine'."""
    empty = tmp_path / "not_a_repo"
    empty.mkdir()
    cov = gh.history_coverage(str(empty), 90)
    assert cov["complete"] is None, "a repo we cannot read is not a healthy repo"
    assert cov["reason"] == "shallow_state_unknown"
    assert "remedy" not in cov


def test_disclosure_is_silent_only_when_the_window_is_covered(tmp_path):
    r = _repo(tmp_path / "full", commits=4, span_days=200)
    ok: dict = {}
    gh.attach_history_coverage(ok, gh.history_coverage(str(r), 90))
    assert "_meta" not in ok, "a block on every response is one nobody reads"

    unknown: dict = {}
    empty = tmp_path / "nope"
    empty.mkdir()
    gh.attach_history_coverage(unknown, gh.history_coverage(str(empty), 90))
    assert unknown["git_history"]["complete"] is None
    assert unknown["_meta"]["git_history"]["complete"] is None, (
        "an UNKNOWN must be disclosed too; it is not a clean bill of health"
    )


# --------------------------------------------------------------------------- #
# The radar half — where the flattering grade actually reached a user.
# --------------------------------------------------------------------------- #

_BASE = dict(
    avg_complexity=4.02, dead_code_pct=0.0, cycle_count=2,
    unstable_modules=66, total_files=329, untested_pct=0.0,
)


def test_dropping_an_unmeasurable_axis_is_not_a_fix():
    """⚠⚠ The regression test for my own first attempt.

    Omitting `churn_surface` the way `runtime_coverage` is omitted RAISES the
    composite, because a low-scoring axis is being removed from a mean. The
    shallow tree went 84.0 -> 88.8 while the truth was 77.3. This asserts the
    direction, so nobody re-applies the omission as a fix.
    """
    scored = compute_radar(**_BASE, top_hotspot_score=348.0)
    dropped = compute_radar(**_BASE, top_hotspot_score=None)
    assert dropped["composite"] > scored["composite"], (
        "if this ever reverses, the premise of the withhold changed and the "
        "reasoning below must be re-derived, not the assertion relaxed"
    )
    # ...and therefore the honest answer is to publish neither.
    withheld = compute_radar(
        **_BASE, top_hotspot_score=None, unmeasurable_axes=["churn_surface"]
    )
    assert withheld["composite"] is None
    assert withheld["grade"] is None
    assert withheld["unmeasurable_axes"] == ["churn_surface"]


def test_a_withheld_grade_keeps_the_axes_it_did_measure():
    """Refusing a composite is not refusing to report. The measured axes stand."""
    w = compute_radar(
        **_BASE, top_hotspot_score=None, unmeasurable_axes=["churn_surface"]
    )
    assert set(w["axes"]) >= {"complexity", "dead_code", "cycles", "coupling"}
    assert all(a["score"] is not None for a in w["axes"].values())
    assert w["partial_composite"] is not None
    assert w["grade_withheld"]


def test_the_default_path_is_byte_for_byte_unchanged():
    """⚠ No caller passing `unmeasurable_axes` may see any difference."""
    r = compute_radar(**_BASE, top_hotspot_score=348.0)
    assert r["composite"] == 84.0
    assert r["grade"] == "B"
    assert "unmeasurable_axes" not in r
    assert "partial_composite" not in r
    assert compute_radar(**_BASE, top_hotspot_score=348.0, unmeasurable_axes=None) == r
    assert compute_radar(**_BASE, top_hotspot_score=348.0, unmeasurable_axes=[]) == r


def test_diff_radar_survives_a_withheld_composite():
    """⚠⚠ `.get(k, 0.0)` does NOT protect against this.

    The key is PRESENT with value None, so the default never fires. Before the
    guard this raised; defaulting to 0.0 would have been worse, reporting a
    ~77-point regression against a side that was never measured.
    """
    graded = compute_radar(**_BASE, top_hotspot_score=348.0)
    withheld = compute_radar(
        **_BASE, top_hotspot_score=None, unmeasurable_axes=["churn_surface"]
    )
    d = diff_radar(graded, withheld)
    assert d["composite_delta"] is None
    assert "not comparable" in d["grade_change"]
    assert "current" in d["grade_change"], "name WHICH side could not be graded"
    d2 = diff_radar(withheld, graded)
    assert "baseline" in d2["grade_change"]


# --------------------------------------------------------------------------- #
# ⚠⚠ The 3.10 guard. THIS is the test the integration cases could not be.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("spelling", [
    "2026-04-01T00:00:00Z",        # git's rendering when the offset is UTC
    "2026-04-01T00:00:00z",        # lowercase, tolerated by the same rule
    "2026-04-01T00:00:00+00:00",   # git's rendering on a non-zero-offset host
    "2026-04-01T00:00:00-05:00",
])
def test_parse_iso_accepts_both_offset_spellings(spelling):
    """⚠⚠ `datetime.fromisoformat` could not parse a `Z` suffix until 3.11.

    git renders a UTC offset as `Z`, so on 3.10 the shallow boundary came back
    unparseable and coverage degraded to `complete: None` -- but ONLY on a host
    whose git chose that spelling, which means a host in UTC.

    ⚠⚠ **Every CI runner is UTC; this developer box is CDT.** The integration
    tests above were green locally and red on 3.10 in CI, because *the machine's
    timezone selected the input format*. An integration test can only observe
    whichever spelling its host happens to produce -- it is structurally
    incapable of guarding this. A unit test over both spellings is.
    """
    parsed = gh._parse_iso(spelling)
    assert parsed is not None, f"{spelling!r} must parse on every supported Python"
    assert parsed.tzinfo is not None, "a git timestamp is never naive"


def test_parse_iso_returns_none_rather_than_guessing():
    """⚠ Unparseable is UNKNOWN, which is what makes the tri-state hold.

    The 3.10 defect degraded to `complete: None` instead of asserting a
    coverage answer off an unread date. That is the design working under a real
    fault, and it is worth a test of its own.
    """
    for junk in ("", "not-a-date", "2026-13-45T99:99:99Z"):
        assert gh._parse_iso(junk) is None


def test_an_undated_cut_keeps_its_graph_coverage_and_nullable_date(monkeypatch, tmp_path):
    """An unreadable informational date does not certify or erase a real cut."""
    src = _repo(tmp_path / "src", commits=4, span_days=300)
    dst = tmp_path / "shallow"
    _git(["clone", "-q", "--depth=1", f"file://{src.as_posix()}", str(dst)], tmp_path)
    if _git(["rev-parse", "--is-shallow-repository"], dst).stdout.strip() != "true":
        pytest.skip("git did not produce a shallow clone here")
    monkeypatch.setattr(gh, "_parse_iso", lambda _s: None)
    cov = gh.history_coverage(str(dst), 90)
    assert cov["complete"] is False
    assert cov["oldest_commit"] is None
    assert cov["reason"] == "shallow_truncates_window"
