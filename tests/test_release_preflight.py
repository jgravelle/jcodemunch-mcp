"""`scripts/release_preflight.py` refuses on the cases it exists for.

ENFORCEMENT-PLAN item 3: four releases shipped on a RED build because the
release step trusted a local run. The pre-flight reads CI. These tests cover
its pure verdicts with data, never `gh`, and each one has a red arm: a check
that only passes against a good input can be deleted (Standing lessons).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "release_preflight.py"


def _load():
    spec = importlib.util.spec_from_file_location("_release_preflight", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


pf = _load()


def _runs(**conclusions):
    return [{"name": n, "conclusion": c} for n, c in conclusions.items()]


WITNESSES_OK = {
    "main: harness full (ubuntu, 3.12)": "success",
    "main: harness bench (online)": "success",
    "codeql (python)": "success",
}


def test_ci_passes_when_the_main_witnesses_succeeded():
    ok, pending, msg = pf.main_witness_verdict(_runs(**WITNESSES_OK))
    assert ok and pending is None, msg


def test_ci_ignores_the_release_workflows_own_running_jobs():
    runs = _runs(**WITNESSES_OK) + [
        {"name": "release: pre-flight", "conclusion": None, "status": "in_progress"}
    ]
    ok, pending, msg = pf.main_witness_verdict(runs)
    assert ok, msg


def test_ci_fails_on_a_failed_run_of_any_name():
    ok, pending, msg = pf.main_witness_verdict(
        _runs(**{**WITNESSES_OK, "codeql (python)": "failure"})
    )
    assert not ok and pending is None and "codeql (python): failure" in msg


def test_ci_fails_when_a_witness_is_absent():
    """A renamed main.yml job silently stops being a witness; this is the only place that notices."""
    ok, pending, msg = pf.main_witness_verdict(
        _runs(**{k: v for k, v in WITNESSES_OK.items() if "bench" not in k})
    )
    assert not ok and "witness absent" in msg and "main: harness bench (online)" in msg


def test_ci_reports_a_running_witness_as_pending_not_pass():
    runs = _runs(**{k: v for k, v in WITNESSES_OK.items() if "bench" not in k}) + [
        {
            "name": "main: harness bench (online)",
            "conclusion": None,
            "status": "in_progress",
        }
    ]
    ok, pending, msg = pf.main_witness_verdict(runs)
    assert (
        not ok and pending == "main: harness bench (online)" and "still running" in msg
    )


NIGHTLY_RUNNING = {
    "name": "nightly: full tier (windows-latest, 3.12)",
    "conclusion": None,
    "status": "in_progress",
}


def test_at_the_deadline_a_running_nightly_is_named_not_a_failure():
    """1.108.400 (2026-10-28, C-28): Nightly started its matrix on the release
    commit and a windows leg was still running when the pre-flight job's own
    time limit cancelled the release with no verdict."""
    runs = _runs(**WITNESSES_OK) + [NIGHTLY_RUNNING]
    ok, pending, msg = pf.main_witness_verdict(runs)
    assert not ok and pending == NIGHTLY_RUNNING["name"]  # still waited for
    ok, pending, msg = pf.main_witness_verdict(runs, final=True)
    assert ok and pending is None, msg
    assert NIGHTLY_RUNNING["name"] in msg and "not waited for" in msg


def test_at_the_deadline_a_running_witness_still_fails():
    runs = _runs(**{k: v for k, v in WITNESSES_OK.items() if "bench" not in k}) + [
        {
            "name": "main: harness bench (online)",
            "conclusion": None,
            "status": "in_progress",
        },
        NIGHTLY_RUNNING,
    ]
    ok, pending, msg = pf.main_witness_verdict(runs, final=True)
    assert not ok and "main: harness bench (online)" in msg


def test_at_the_deadline_a_running_codeql_still_fails():
    """Only Nightly files its own issue after the release; CodeQL has no gate."""
    runs = _runs(**{k: v for k, v in WITNESSES_OK.items() if "codeql" not in k}) + [
        {"name": "codeql (python)", "conclusion": None, "status": "in_progress"}
    ]
    ok, pending, msg = pf.main_witness_verdict(runs, final=True)
    assert not ok and "codeql (python)" in msg


def test_at_the_deadline_a_nightly_in_an_unknown_state_still_fails():
    runs = _runs(**WITNESSES_OK) + [{"name": NIGHTLY_RUNNING["name"]}]
    ok, pending, msg = pf.main_witness_verdict(runs, final=True)
    assert not ok and NIGHTLY_RUNNING["name"] in msg


def test_at_the_deadline_a_failed_run_still_fails():
    runs = _runs(**{**WITNESSES_OK, "codeql (python)": "failure"}) + [
        NIGHTLY_RUNNING
    ]
    ok, pending, msg = pf.main_witness_verdict(runs, final=True)
    assert not ok and "codeql (python): failure" in msg


class _Clock:
    """A stand-in for the module's `time`: each read advances 30 s."""

    def __init__(self):
        self.now = 0
        self.sleeps = 0

    def monotonic(self):
        self.now += 30
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1


def test_check_ci_ends_at_the_deadline_and_names_what_it_left(monkeypatch):
    runs = _runs(**WITNESSES_OK) + [NIGHTLY_RUNNING]
    monkeypatch.setattr(pf, "_head_runs", lambda: runs)
    clock = _Clock()
    monkeypatch.setattr(pf, "time", clock)
    ok, msg = pf.check_ci(90)
    assert ok and NIGHTLY_RUNNING["name"] in msg
    assert clock.sleeps <= 90 // 30  # one poll per 30 s, never past the deadline


def test_a_local_pre_flight_reads_once_and_never_sleeps(monkeypatch):
    """Locally there is no wait (check_ci(0)): the first read is final."""
    runs = _runs(**WITNESSES_OK) + [NIGHTLY_RUNNING]
    monkeypatch.setattr(pf, "_head_runs", lambda: runs)
    clock = _Clock()
    monkeypatch.setattr(pf, "time", clock)
    ok, msg = pf.check_ci(0)
    assert ok and clock.sleeps == 0 and "not waited for" in msg


def test_the_ci_wait_fits_inside_the_pre_flight_job_limit():
    """A wait longer than the job may run ends in a cancel, never a verdict.
    The steps around the wait took 15 s on the last green release (C-28); three
    minutes are left for them."""
    import yaml

    wf = yaml.safe_load(
        (REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    limit = wf["jobs"]["preflight"].get("timeout-minutes")
    assert isinstance(limit, int), "the pre-flight job must set its own timeout-minutes"
    assert pf.CI_WAIT_SECONDS + 180 <= limit * 60, (pf.CI_WAIT_SECONDS, limit)


def test_ci_fails_with_no_runs_at_all():
    ok, pending, msg = pf.main_witness_verdict([])
    assert not ok and pending is None and "no check-runs" in msg
    ok, pending, msg = pf.main_witness_verdict(
        [{"name": "release: build", "conclusion": None, "status": "queued"}]
    )
    assert not ok and "no check-runs" in msg


def test_live_pin_sites_all_agree():
    pins = pf.read_pins(REPO)
    assert len(pins) == 9, sorted(pins)  # the README's What's new block is the 9th
    ok, msg = pf.pins_verdict(pins, None)
    assert ok, msg


def test_pins_fail_when_one_site_lags(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "jcodemunch-mcp"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    (tmp_path / "server.json").write_text(
        json.dumps({"version": "9.9.9", "packages": [{"version": "9.9.8"}]}),
        encoding="utf-8",
    )
    manifest_dir = tmp_path / "plugin" / "jcodemunch" / ".claude-plugin"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "plugin.json").write_text(
        json.dumps(
            {
                "version": "9.9.9",
                "mcpServers": {"jcodemunch": {"command": "uvx", "args": ["jcodemunch-mcp==9.9.9"]}},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "whatsnew.json").write_text(
        json.dumps({"current": "9.9.9", "entries": [{"version": "9.9.9"}]}),
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "jcodemunch-mcp"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    (tmp_path / "README.md").write_text(_readme_block("9.9.9"), encoding="utf-8")
    ok, msg = pf.pins_verdict(pf.read_pins(tmp_path), None)
    assert not ok and "packages[0].version=9.9.8" in msg


def _readme_block(version: str) -> str:
    return (
        "head\n<!-- WHATSNEW:START -->\n#### What's new\n\n"
        f"- **[v{version}](https://github.com/j/r/releases/tag/v{version})** (2026-01-01) - t\n"
        "- **[v0.0.1](https://github.com/j/r/releases/tag/v0.0.1)** (2025-01-01) - older\n"
        "<!-- WHATSNEW:END -->\ntail\n"
    )


def test_the_readme_block_is_a_pin_site(tmp_path):
    """Every release from 1.108.401 to 1.108.529 bumped whatsnew.json and left the
    README block at v1.108.400, because no check read the block (2026-12-05)."""
    (tmp_path / "README.md").write_text(_readme_block("1.2.3"), encoding="utf-8")
    assert pf.read_pins(tmp_path)["README.md:whatsnew[0]"] == "1.2.3"
    (tmp_path / "README.md").write_text("no block here\n", encoding="utf-8")
    assert pf.read_pins(tmp_path)["README.md:whatsnew[0]"] is None


def test_pins_fail_when_a_site_is_unreadable(tmp_path):
    ok, msg = pf.pins_verdict(pf.read_pins(tmp_path), None)
    assert not ok and "unreadable" in msg


def test_pins_must_equal_the_requested_version():
    pins = pf.read_pins(REPO)
    ok, msg = pf.pins_verdict(pins, "0.0.0")
    assert not ok and "--version says 0.0.0" in msg


def test_changelog_heading_detection():
    text = "## [Unreleased]\n\n## [1.2.3] - 2026-01-01 - title\n"
    assert pf.changelog_has("1.2.3", text)
    assert not pf.changelog_has("1.2.4", text)
    assert not pf.changelog_has("1.2", text), "a prefix is not a heading"


def test_only_a_mergeable_clean_contributor_pr_blocks():
    prs = [
        {
            "number": 1,
            "author": {"login": "someone"},
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
        },
        {
            "number": 2,
            "author": {"login": "someone"},
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "BLOCKED",
        },
        {
            "number": 3,
            "author": {"login": "someone"},
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
        },
        {
            "number": 4,
            "author": {"login": pf.OWNER},
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
        },
    ]
    assert pf.mergeable_contributor_prs(prs) == ["#1 someone"]


# ---- policy 3b: a PR the maintainer has asked to change does not hold a release
#
# The gate refused every release while a contributor PR read MERGEABLE CLEAN, and
# CLEAN says nothing about review: a PR with a real defect and a posted
# changes-requested review held our release until the contributor revised it,
# the coupling policy 2e forbids. The hold is lifted only while the maintainer's
# LATEST review requests changes ON THE CURRENT HEAD; a new push puts the PR back
# in line, because then it may be ready.

HEAD = "a" * 40


def _review(state, commit=HEAD, login=None, at="2026-10-14T20:00:00Z"):
    return {"user": {"login": login or pf.OWNER}, "state": state, "commit_id": commit, "submitted_at": at}


def _lines(reviews):
    """What `gh api --paginate --jq '.[]'` prints: one review per line, every page."""
    return NL.join(json.dumps(r) for r in reviews)


NL = chr(10)


def test_changes_requested_on_the_head_releases_the_hold():
    assert pf.changes_requested_on_head([_review("CHANGES_REQUESTED")], HEAD) is True


def test_a_push_after_the_review_puts_the_pr_back_in_line():
    assert pf.changes_requested_on_head([_review("CHANGES_REQUESTED", commit="b" * 40)], HEAD) is False


def test_a_later_approval_or_dismissal_ends_the_request():
    for later in ("APPROVED", "DISMISSED"):
        reviews = [_review("CHANGES_REQUESTED", at="2026-10-14T20:00:00Z"), _review(later, at="2026-10-14T21:00:00Z")]
        assert pf.changes_requested_on_head(reviews, HEAD) is False, later


def test_a_later_comment_does_not_end_the_request():
    reviews = [_review("CHANGES_REQUESTED", at="2026-10-14T20:00:00Z"), _review("COMMENTED", at="2026-10-14T21:00:00Z")]
    assert pf.changes_requested_on_head(reviews, HEAD) is True


def test_only_the_maintainer_can_lift_the_hold():
    assert pf.changes_requested_on_head([_review("CHANGES_REQUESTED", login="someone-else")], HEAD) is False


def test_no_reviews_holds_as_before():
    assert pf.changes_requested_on_head([], HEAD) is False


def test_check_prs_names_a_held_pr_and_passes(monkeypatch):
    prs = [{"number": 1080, "author": {"login": "someone"}, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "headRefOid": HEAD}]
    calls = []

    def fake_run(cmd, gh=False):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs)
        return 0, _lines([_review("CHANGES_REQUESTED")])

    monkeypatch.setattr(pf, "_run", fake_run)
    ok, msg = pf.check_prs()
    assert ok is True, msg
    assert "#1080" in msg and "changes requested" in msg
    review_call = next(c for c in calls if any("pulls/1080/reviews" in part for part in c))
    assert f"repos/{pf.SLUG}/pulls/1080/reviews" in review_call[2]
    assert "--paginate" in review_call, "a PR with over 100 reviews would lose its newest decision"


def test_check_prs_still_refuses_a_ready_pr(monkeypatch):
    prs = [{"number": 1081, "author": {"login": "someone"}, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "headRefOid": HEAD}]

    def fake_run(cmd, gh=False):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs)
        return 0, _lines([])

    monkeypatch.setattr(pf, "_run", fake_run)
    ok, msg = pf.check_prs()
    assert ok is False and "#1081" in msg


def test_unreadable_reviews_hold_the_release(monkeypatch):
    """Could not ask is not 'changes requested': the PR keeps holding."""
    prs = [{"number": 1082, "author": {"login": "someone"}, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "headRefOid": HEAD}]

    def fake_run(cmd, gh=False):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs)
        return 1, "HTTP 502"

    monkeypatch.setattr(pf, "_run", fake_run)
    ok, msg = pf.check_prs()
    assert ok is False and "#1082" in msg


def test_a_dismissal_rewrites_the_review_in_place():
    """GitHub keeps a dismissed review's commit and time and changes its state."""
    assert pf.changes_requested_on_head([_review("DISMISSED")], HEAD) is False


def test_the_newest_decision_on_a_later_page_wins(monkeypatch):
    """Reviews arrive oldest first across pages; an approval on page two ends the request."""
    prs = [{"number": 1083, "author": {"login": "someone"}, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "headRefOid": HEAD}]
    page_one = [_review("COMMENTED", at=f"2026-10-14T10:{i:02d}:00Z") for i in range(59)]
    page_one.append(_review("CHANGES_REQUESTED", at="2026-10-14T11:00:00Z"))
    page_two = [_review("APPROVED", at="2026-10-14T12:00:00Z")]

    def fake_run(cmd, gh=False):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs)
        return 0, _lines(page_one) + NL + _lines(page_two)

    monkeypatch.setattr(pf, "_run", fake_run)
    ok, msg = pf.check_prs()
    assert ok is False and "#1083" in msg


def test_a_malformed_reviews_body_holds_the_release(monkeypatch):
    prs = [{"number": 1084, "author": {"login": "someone"}, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "headRefOid": HEAD}]

    def fake_run(cmd, gh=False):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs)
        return 0, "<html>rate limited</html>"

    monkeypatch.setattr(pf, "_run", fake_run)
    ok, msg = pf.check_prs()
    assert ok is False and "#1084" in msg


# --- check-runs over more than one page ---
# `gh api --paginate --jq .check_runs` prints one JSON array per page, each on
# its own line. A HEAD whose check-runs filled more than one page came back as
# several documents, json.loads raised "Extra data", and the pre-flight failed
# a green build with "could not read CI".


def _check_run_pages(*sizes):
    pages, n = [], 0
    for size in sizes:
        page = []
        for _ in range(size):
            page.append({"name": f"job {n}", "conclusion": "success"})
            n += 1
        pages.append(page)
    # The witnesses ride on page one, so a reader that drops a later page
    # passes on them and only the later page's content can fail it.
    pages[0].extend(_runs(**WITNESSES_OK))
    return pages


def _fake_gh(body):
    def fake_run(cmd, gh=False):
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, HEAD + NL
        return 0, body

    return fake_run


def test_check_runs_on_two_pages_are_read_as_one_list(monkeypatch):
    pages = _check_run_pages(100, 25)
    body = NL.join(json.dumps(p) for p in pages) + NL
    monkeypatch.setattr(pf, "_run", _fake_gh(body))
    runs = pf._head_runs()
    assert len(runs) == 100 + 25 + len(WITNESSES_OK)
    ok, msg = pf.check_ci()
    assert ok, msg


def test_check_runs_on_one_page_still_read(monkeypatch):
    body = json.dumps(_check_run_pages(3)[0]) + NL
    monkeypatch.setattr(pf, "_run", _fake_gh(body))
    assert len(pf._head_runs()) == 3 + len(WITNESSES_OK)


def test_a_failed_run_on_the_second_page_still_fails(monkeypatch):
    pages = _check_run_pages(100, 5)
    pages[1][0]["conclusion"] = "failure"
    body = NL.join(json.dumps(p) for p in pages) + NL
    monkeypatch.setattr(pf, "_run", _fake_gh(body))
    ok, msg = pf.check_ci()
    assert ok is False and "job 100: failure" in msg, msg


def test_an_unparseable_page_fails_closed(monkeypatch):
    body = json.dumps(_check_run_pages(2)[0]) + NL + "<html>rate limited</html>" + NL
    monkeypatch.setattr(pf, "_run", _fake_gh(body))
    ok, msg = pf.check_ci()
    assert ok is False and "could not read CI" in msg


def test_an_empty_paginated_body_is_no_runs_not_a_pass(monkeypatch):
    monkeypatch.setattr(pf, "_run", _fake_gh(""))
    ok, msg = pf.check_ci()
    assert ok is False and "no check-runs on HEAD" in msg, msg


def test_a_page_that_is_not_a_list_of_runs_fails_closed(monkeypatch):
    body = json.dumps(_check_run_pages(2)[0]) + NL + "null" + NL
    monkeypatch.setattr(pf, "_run", _fake_gh(body))
    ok, msg = pf.check_ci()
    assert ok is False and "could not read CI" in msg, msg


def test_gh_json_refuses_paginate(monkeypatch):
    """A paginated read goes through the page reader; json.loads cannot parse one."""
    import pytest

    def no_gh(cmd, gh=False):
        raise AssertionError("gh must not run")

    monkeypatch.setattr(pf, "_run", no_gh)
    with pytest.raises(ValueError, match="paginate"):
        pf._gh_json("repos/x/y", "--paginate")


# --- C-29 (1.108.529, 2026-12-05): a Dependabot security-update job is not a build.
# Its check-run is named "Dependabot" and lands on main's HEAD from a `dynamic`
# workflow run (`dynamic/dependabot/dependabot-updates`). When the updater cannot
# resolve a patched version it concludes `failure`, and that alone failed the
# 1.108.529 pre-flight with every witness green. It is excused only when the
# workflow RUN says it is an updater; a job that is merely NAMED Dependabot is not.

UPDATER_SUITE = 128332675450


def _updater(conclusion="failure", tagged=True):
    r = {"name": "Dependabot", "conclusion": conclusion, "check_suite": {"id": UPDATER_SUITE}}
    if tagged:
        r["_dependabot_update"] = True
    return r


def test_a_failed_dependabot_updater_does_not_hold_the_release():
    ok, pending, msg = pf.main_witness_verdict(_runs(**WITNESSES_OK) + [_updater()])
    assert ok and pending is None, msg
    assert "Dependabot" in msg and "not a build" in msg  # named, never dropped silently


def test_a_run_merely_named_dependabot_still_fails():
    """The name is not the evidence: only the workflow run's origin excuses it."""
    ok, pending, msg = pf.main_witness_verdict(
        _runs(**WITNESSES_OK) + [_updater(tagged=False)]
    )
    assert not ok and "Dependabot: failure" in msg


def test_an_updater_tag_on_another_name_excuses_nothing():
    runs = _runs(**{**WITNESSES_OK, "codeql (python)": "failure"})
    for r in runs:
        r["_dependabot_update"] = True
    ok, pending, msg = pf.main_witness_verdict(runs)
    assert not ok and "codeql (python): failure" in msg


def test_an_updater_does_not_stand_in_for_a_witness():
    runs = _runs(**{k: v for k, v in WITNESSES_OK.items() if "bench" not in k}) + [
        _updater(conclusion="success")
    ]
    ok, pending, msg = pf.main_witness_verdict(runs)
    assert not ok and "witness absent" in msg


def test_only_updater_runs_on_head_is_still_no_runs():
    ok, pending, msg = pf.main_witness_verdict([_updater()])
    assert not ok and "no check-runs" in msg


def _fake_gh_pair(check_runs, workflow_runs):
    def pages(path, jq):
        assert "/check-runs" in path, path
        return [check_runs]

    def one(path, *extra):
        assert "/actions/runs" in path and "head_sha=" in path and "event=dynamic" in path, path
        return {"workflow_runs": workflow_runs}

    return pages, one


def test_head_runs_tags_only_check_runs_of_a_dependabot_updates_run(monkeypatch):
    runs = [
        {"name": "Dependabot", "conclusion": "failure", "check_suite": {"id": 1}},
        {"name": "Dependabot", "conclusion": "failure", "check_suite": {"id": 2}},
        {"name": "Dependabot", "conclusion": "failure", "check_suite": {"id": 3}},
        {"name": "update-uv-graph", "conclusion": "success", "check_suite": {"id": 4}},
    ]
    wruns = [
        {"check_suite_id": 1, "event": "dynamic", "path": "dynamic/dependabot/dependabot-updates",
         "actor": {"login": "dependabot[bot]"}},
        # the same path from another actor is not Dependabot's
        {"check_suite_id": 2, "event": "dynamic", "path": "dynamic/dependabot/dependabot-updates",
         "actor": {"login": "someone"}},
        # Dependabot's graph job is a different path and is judged like any run
        {"check_suite_id": 4, "event": "dynamic", "path": "dynamic/dependabot/update-graph",
         "actor": {"login": "dependabot[bot]"}},
    ]
    pages, one = _fake_gh_pair(runs, wruns)
    monkeypatch.setattr(pf, "_gh_json_pages", pages)
    monkeypatch.setattr(pf, "_gh_json", one)
    monkeypatch.setattr(pf, "_run", lambda cmd, **k: (0, "f" * 40 + "\n"))
    flat = pf._head_runs()
    tagged = {r["check_suite"]["id"] for r in flat if r.get("_dependabot_update")}
    assert tagged == {1}, tagged


def test_head_runs_fails_closed_when_the_workflow_runs_cannot_be_read(monkeypatch):
    def boom(path, *extra):
        raise RuntimeError("HTTP 403: Resource not accessible by integration")

    monkeypatch.setattr(pf, "_gh_json_pages", lambda path, jq: [[_updater(tagged=False)]])
    monkeypatch.setattr(pf, "_gh_json", boom)
    monkeypatch.setattr(pf, "_run", lambda cmd, **k: (0, "f" * 40 + "\n"))
    monkeypatch.setattr(pf, "time", _Clock())
    ok, msg = pf.check_ci(0)
    assert not ok and "could not read CI" in msg


def _tag(monkeypatch, runs, wruns):
    pages, one = _fake_gh_pair(runs, wruns)
    monkeypatch.setattr(pf, "_gh_json_pages", pages)
    monkeypatch.setattr(pf, "_gh_json", one)
    monkeypatch.setattr(pf, "_run", lambda cmd, **k: (0, "f" * 40 + "\n"))
    return pf._head_runs()


UPDATES = {"event": "dynamic", "path": "dynamic/dependabot/dependabot-updates"}


def test_a_workflow_run_with_no_actor_excuses_nothing(monkeypatch):
    flat = _tag(
        monkeypatch,
        [{"name": "Dependabot", "conclusion": "failure", "check_suite": {"id": 1}}],
        [{"check_suite_id": 1, **UPDATES}],
    )
    assert not any(r.get("_dependabot_update") for r in flat)


def test_a_dependabot_run_from_another_path_excuses_nothing(monkeypatch):
    """Same actor, same event, the graph job's path: only the updates path is excused."""
    flat = _tag(
        monkeypatch,
        [{"name": "Dependabot", "conclusion": "failure", "check_suite": {"id": 1}}],
        [{"check_suite_id": 1, "event": "dynamic",
          "path": "dynamic/dependabot/update-graph", "actor": {"login": "dependabot[bot]"}}],
    )
    assert not any(r.get("_dependabot_update") for r in flat)


def test_an_absent_suite_id_never_matches_an_absent_suite_id(monkeypatch):
    flat = _tag(
        monkeypatch,
        [{"name": "Dependabot", "conclusion": "failure"}],
        [{**UPDATES, "actor": {"login": "dependabot[bot]"}}],
    )
    assert not any(r.get("_dependabot_update") for r in flat)
    ok, pending, msg = pf.main_witness_verdict(_runs(**WITNESSES_OK) + flat)
    assert not ok and "Dependabot: failure" in msg


def test_a_malformed_workflow_runs_body_fails_closed(monkeypatch):
    monkeypatch.setattr(pf, "_gh_json_pages", lambda path, jq: [[_updater(tagged=False)]])
    monkeypatch.setattr(pf, "_gh_json", lambda path, *extra: {"message": "Not Found"})
    monkeypatch.setattr(pf, "_run", lambda cmd, **k: (0, "f" * 40 + "\n"))
    monkeypatch.setattr(pf, "time", _Clock())
    ok, msg = pf.check_ci(0)
    assert not ok and "could not read CI" in msg and "not a list of runs" in msg


def test_a_successful_dependabot_run_costs_no_lookup(monkeypatch):
    def never(path, *extra):
        raise AssertionError("looked up workflow runs with nothing to excuse")

    monkeypatch.setattr(
        pf, "_gh_json_pages",
        lambda path, jq: [_runs(**WITNESSES_OK) + [_updater("success", tagged=False)]],
    )
    monkeypatch.setattr(pf, "_gh_json", never)
    monkeypatch.setattr(pf, "_run", lambda cmd, **k: (0, "f" * 40 + "\n"))
    monkeypatch.setattr(pf, "time", _Clock())
    ok, msg = pf.check_ci(0)
    assert ok, msg


def test_the_pre_flight_job_may_read_workflow_runs():
    """Without `actions: read` the updater lookup 403s and every release fails closed."""
    import yaml

    wf = yaml.safe_load(
        (REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    perms = wf["jobs"]["preflight"]["permissions"]
    assert perms.get("actions") == "read", perms
    assert all(v == "read" for v in perms.values()), perms  # still read-only
