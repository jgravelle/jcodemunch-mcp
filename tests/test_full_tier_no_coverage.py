"""The windows 3.10 and 3.11 full legs run without coverage, and say so (J, 2026-12-03, i1802).

Those two legs are where coverage runs its C tracer on windows (3.12 and up
use sysmon), and two of them were cancelled at the job limit on 2026-12-03
(docs/harness/FINDINGS.md F-38). No coverage figure depends on them: each full
leg gates `coverage.min` for itself and nothing combines coverage across legs,
so the Floor stays enforced on the six legs that still measure it.

Two properties, both asserted on outcomes rather than on source text:

- `harness full --no-coverage` hands pytest no `--cov` argument, and reports
  `coverage.min` as NOT MEASURED with its reason. It never reports PASS for a
  gate that did not run, and a refusal is not a zero (Standing lesson 08-28).
- In every workflow that runs the full tier, the legs that pass
  `--no-coverage` are exactly windows 3.10 and 3.11. An ubuntu leg or a sysmon
  leg that loses its coverage reading by accident fails here.
"""

from __future__ import annotations

import io
import itertools
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
COVERAGE_OFF = {("windows-latest", "3.10"), ("windows-latest", "3.11")}

_FAKE_PYTEST_OUT = (
    "10780 passed, 24 skipped, 75 warnings in 200.00s (0:03:20)\n"
    "TOTAL                     52510   9471    82%\n"
)


def _run_full(monkeypatch, **kwargs):
    from harness import __main__ as harness_main

    captured = {}

    def fake_run(cmd, *, env=None, echo=None):
        captured["cmd"] = list(cmd)
        return 0, _FAKE_PYTEST_OUT, 1.0

    monkeypatch.setattr(harness_main, "_run", fake_run)
    monkeypatch.setattr(harness_main, "warm_assets", lambda: True)
    tee = harness_main._Tee(io.StringIO())
    monkeypatch.setattr("sys.stdout", tee)
    result = {"tiers": {}}
    harness_main.tier_full(result, **kwargs)
    return captured, tee, result


def test_no_coverage_hands_pytest_no_cov_argument(monkeypatch):
    captured, _, result = _run_full(monkeypatch, coverage=False)
    assert not [a for a in captured["cmd"] if a.startswith("--cov")], captured["cmd"]
    assert result["tiers"]["full"]["coverage_pct"] is None


def test_no_coverage_reports_not_measured_and_never_pass(monkeypatch):
    _, tee, _ = _run_full(monkeypatch, coverage=False)
    lines = [ln for ln in tee.lines if "coverage.min" in ln]
    assert lines, "the run printed no coverage.min line at all"
    assert all("NOT MEASURED" in ln for ln in lines), lines
    assert not any(ln.rstrip().endswith(("PASS", "FAIL")) for ln in lines), lines
    assert all("--no-coverage" in ln for ln in lines), "the line must name why"
    assert [v for t, _c, _f, _o, v in tee.verdicts() if t == "coverage.min"] == []
    rows = [r for r in tee.checks() if r[0] == "coverage.min"]
    assert [v for _, v, _ in rows] == ["NOT MEASURED"], rows
    md = tee.summary_markdown("harness full", True)
    row = next(ln for ln in md.splitlines() if "`coverage.min`" in ln)
    assert "NOT MEASURED" in row and "PASS" not in row, row


def test_the_default_still_measures_coverage(monkeypatch):
    captured, tee, result = _run_full(monkeypatch)
    assert "--cov=src" in captured["cmd"]
    assert any(a.startswith("--cov-fail-under=") for a in captured["cmd"])
    assert result["tiers"]["full"]["coverage_pct"] == 82
    assert not any("NOT MEASURED" in ln for ln in tee.lines)


def test_no_coverage_is_refused_outside_the_full_tier(capsys):
    from harness import __main__ as harness_main

    # The refusal names the rule, so an unknown-argument exit (the pre-change
    # tree's) cannot pass for it, and no tier runs before it.
    with pytest.raises(SystemExit) as exc:
        harness_main.main(["fast", "--no-coverage"])
    assert exc.value.code == 2
    assert "--no-coverage applies to `full` only" in capsys.readouterr().err


def _full_tier_jobs():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_id, job in (data.get("jobs") or {}).items():
            runs = [str(s.get("run", "")) for s in job.get("steps") or []]
            if any("harness full" in r for r in runs):
                yield path.name, job_id, job, runs


def _legs(job: dict) -> list[dict]:
    """GitHub's matrix expansion: the product, then each `include` merged into
    every combination it matches (an include that matches none adds a leg)."""
    matrix = dict((job.get("strategy") or {}).get("matrix") or {})
    include = matrix.pop("include", []) or []
    matrix.pop("exclude", None)
    keys = list(matrix)
    legs = [dict(zip(keys, vals)) for vals in itertools.product(*(matrix[k] for k in keys))] or [{}]
    for inc in include:
        hit = False
        for leg in legs:
            if all(str(leg.get(k)) == str(v) for k, v in inc.items() if k in keys):
                leg.update(inc)
                hit = True
        if not hit:
            legs.append(dict(inc))
    return legs


def _coverage_off_legs(job: dict, runs: list[str]) -> set[tuple[str, str]]:
    off = set()
    full_runs = [r for r in runs if "harness full" in r]
    for leg in _legs(job):
        os_ = str(leg.get("os", job.get("runs-on", "")))
        py = str(leg.get("python-version", ""))
        for r in full_runs:
            text = r
            for k, v in leg.items():
                text = text.replace("${{ matrix." + k + " }}", str(v))
            text = text.replace("${{ matrix.harness_flags }}", "")
            if "--no-coverage" in text:
                off.add((os_, py))
    return off


def test_the_scan_finds_the_matrix_full_jobs():
    found = {(name, job_id) for name, job_id, _, _ in _full_tier_jobs()}
    assert {("pr-gate.yml", "full"), ("nightly.yml", "full")} <= found, found


@pytest.mark.parametrize("name", ["pr-gate.yml", "nightly.yml"])
def test_coverage_is_off_on_exactly_windows_310_and_311(name):
    jobs = [(job, runs) for n, _, job, runs in _full_tier_jobs() if n == name]
    assert len(jobs) == 1, name
    job, runs = jobs[0]
    assert _coverage_off_legs(job, runs) == COVERAGE_OFF
    # Eight legs before and after: an include that matched nothing would have
    # ADDED a leg, which is a new required-check name (a protection change).
    assert len(_legs(job)) == 8


def test_every_other_full_tier_job_measures_coverage():
    for name, job_id, job, runs in _full_tier_jobs():
        if name in ("pr-gate.yml", "nightly.yml"):
            continue
        assert _coverage_off_legs(job, runs) == set(), f"{name}:{job_id}"


def test_the_leg_scan_sees_a_coverage_off_ubuntu_leg():
    # Non-vacuity: give an ubuntu leg the flag and the scan must name it.
    job = {
        "runs-on": "${{ matrix.os }}",
        "strategy": {"matrix": {
            "os": ["ubuntu-latest", "windows-latest"],
            "python-version": ["3.10", "3.12"],
            "include": [{"os": "ubuntu-latest", "python-version": "3.10", "harness_flags": "--no-coverage"}],
        }},
    }
    runs = ["uv run python -m harness full ${{ matrix.harness_flags }}"]
    assert _coverage_off_legs(job, runs) == {("ubuntu-latest", "3.10")}
    assert len(_legs(job)) == 4
