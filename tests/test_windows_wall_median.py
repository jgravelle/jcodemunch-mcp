"""The windows suite wall is judged on the median of the run's four windows legs (J, 2026-12-03, i1809).

Each windows full leg still fails on tests, coverage and skips, but reports its
own wall time without gating on it (`harness full --wall-out PATH`). One
aggregate job reads every leg's report and judges the median against
`suite.full_seconds_ci_windows` (`harness wall-median`). Why: on 2026-12-03
three windows legs crossed the per-leg Floor, each one runner while its sibling
legs were normal (docs/harness/FINDINGS.md F-38). A real suite slowdown moves
all four legs and the median; a slow runner moves one.

The aggregate fails when a leg did not report, so a cancelled leg can never
pass for a fast one, and it reads exactly the number of windows legs the
matrix defines.
"""

from __future__ import annotations

import io
import itertools
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
WIN = "suite.full_seconds_ci_windows"
_OUT = "10780 passed, 24 skipped, 75 warnings in 200.00s (0:03:20)\nTOTAL   52510   9471    82%\n"


def _hm():
    from harness import __main__ as hm

    return hm


def _floor() -> float:
    from harness import thresholds as T

    return T.floor(WIN)


def _run_full(monkeypatch, wall: float, floor_id: str = WIN, **kwargs):
    hm = _hm()
    monkeypatch.setattr(hm, "_run", lambda cmd, *, env=None, echo=None: (0, _OUT, 1.0))
    monkeypatch.setattr(hm, "warm_assets", lambda: True)
    monkeypatch.setattr(hm, "_full_wall_floor_id", lambda: floor_id)
    clock = itertools.chain([0.0], itertools.repeat(float(wall)))
    monkeypatch.setattr(hm.time, "perf_counter", lambda: next(clock))
    tee = hm._Tee(io.StringIO())
    monkeypatch.setattr("sys.stdout", tee)
    result = {"tiers": {}}
    ok = hm.tier_full(result, **kwargs)
    return ok, tee, result


# ---------------------------------------------------------------- per leg


def test_a_reported_leg_does_not_fail_on_its_wall(monkeypatch, tmp_path):
    out = tmp_path / "wall.json"
    ok, tee, _ = _run_full(monkeypatch, _floor() + 500, wall_out=str(out))
    assert ok is True
    lines = [ln for ln in tee.lines if ln.startswith(WIN)]
    assert lines and all("REPORTED" in ln for ln in lines), lines
    assert not any(ln.rstrip().endswith(("PASS", "FAIL")) for ln in lines), lines
    assert [v for t, *_ in tee.verdicts() for v in [t] if t == WIN] == []
    assert [r[1] for r in tee.checks() if r[0] == WIN] == ["REPORTED"]
    assert "REPORTED" in next(
        ln for ln in tee.summary_markdown("t", ok).splitlines() if f"`{WIN}`" in ln
    )
    rec = json.loads(out.read_text(encoding="utf-8"))
    assert rec["floor_id"] == WIN and rec["wall"] == round(_floor() + 500, 2)


def test_a_reported_leg_still_fails_on_its_tests(monkeypatch, tmp_path):
    hm = _hm()
    monkeypatch.setattr(
        hm,
        "_run",
        lambda cmd, *, env=None, echo=None: (
            1,
            _OUT.replace("10780 passed", "1 failed, 10779 passed"),
            1.0,
        ),
    )
    monkeypatch.setattr(hm, "warm_assets", lambda: True)
    monkeypatch.setattr(hm, "_full_wall_floor_id", lambda: WIN)
    monkeypatch.setattr("sys.stdout", hm._Tee(io.StringIO()))
    assert hm.tier_full({"tiers": {}}, wall_out=str(tmp_path / "w.json")) is False


def test_without_wall_out_the_leg_still_gates_its_wall(monkeypatch):
    ok, tee, _ = _run_full(monkeypatch, _floor() + 500)
    assert ok is False
    assert [v[-1] for v in tee.verdicts() if v[0] == WIN] == ["FAIL"]


def test_wall_out_is_refused_on_a_leg_with_no_aggregate(monkeypatch, tmp_path):
    # Only the windows Floor has an aggregate; an ubuntu leg passing the flag
    # would otherwise lose its wall gate with nothing judging it.
    out = tmp_path / "wall.json"
    ok, tee, _ = _run_full(
        monkeypatch,
        1.0,
        floor_id="suite.full_seconds_ci_ubuntu_ctrace",
        wall_out=str(out),
    )
    assert ok is False
    assert not out.exists()
    assert any(r[1] == "FAIL" for r in tee.checks()), tee.checks()


# ---------------------------------------------------------------- aggregate


def _write_legs(d: Path, walls, floor_id: str = WIN):
    d.mkdir(parents=True, exist_ok=True)
    for i, w in enumerate(walls):
        sub = d / f"wall-windows-3.1{i}"
        sub.mkdir()
        (sub / "wall.json").write_text(
            json.dumps({"floor_id": floor_id, "wall": w, "python": f"3.1{i}"}),
            encoding="utf-8",
        )


def _median_main(argv, capsys):
    rc = _hm().main(["wall-median", *argv])
    return rc, capsys.readouterr().out


def test_the_median_passes_when_one_slow_runner_crosses_the_floor(tmp_path, capsys):
    f = _floor()
    _write_legs(tmp_path, [f * 0.6, f * 0.7, f * 0.8, f * 1.2])
    rc, out = _median_main(["--legs", str(tmp_path), "--expect", "4"], capsys)
    assert rc == 0, out
    row = next(ln for ln in out.splitlines() if ln.startswith(WIN) and "observed" in ln)
    assert (
        row.rstrip().endswith("PASS")
        and f"observed {round((f * 0.7 + f * 0.8) / 2, 2)}" in row
    ), row


def test_the_median_fails_when_the_suite_is_slow(tmp_path, capsys):
    f = _floor()
    _write_legs(tmp_path, [f * 1.1, f * 1.2, f * 0.9, f * 1.3])
    rc, out = _median_main(["--legs", str(tmp_path), "--expect", "4"], capsys)
    assert rc == 1
    assert any(
        ln.startswith(WIN) and ln.rstrip().endswith("FAIL") for ln in out.splitlines()
    ), out


@pytest.mark.parametrize("n", [0, 3, 5])
def test_the_aggregate_fails_unless_exactly_the_expected_legs_reported(
    tmp_path, capsys, n
):
    _write_legs(tmp_path, [100.0] * n)
    rc, out = _median_main(["--legs", str(tmp_path), "--expect", "4"], capsys)
    assert rc == 1, out
    assert "check.wall_legs" in out and f"{n} of 4" in out, out
    # No median is published over a population that is not the run's.
    assert not any(
        ln.startswith(WIN) and "observed" in ln for ln in out.splitlines()
    ), out


def test_the_aggregate_refuses_a_report_for_another_floor(tmp_path, capsys):
    _write_legs(tmp_path, [100.0] * 4, floor_id="suite.full_seconds_ci_ubuntu_ctrace")
    rc, out = _median_main(["--legs", str(tmp_path), "--expect", "4"], capsys)
    assert rc == 1, out


def test_wall_flags_are_refused_on_the_wrong_command(capsys):
    # Each refusal names its rule, so an unknown-argument exit (the pre-change
    # tree's) cannot pass for it.
    hm = _hm()
    with pytest.raises(SystemExit) as exc:
        hm.main(["fast", "--wall-out", "x.json"])
    assert exc.value.code == 2
    assert "--wall-out applies to `full` only" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        hm.main(["wall-median"])
    assert exc.value.code == 2
    assert "wall-median needs --legs and --expect" in capsys.readouterr().err


# ---------------------------------------------------------------- workflows


def _legs(job: dict) -> list[dict]:
    matrix = dict((job.get("strategy") or {}).get("matrix") or {})
    include = matrix.pop("include", []) or []
    matrix.pop("exclude", None)
    keys = list(matrix)
    legs = [
        dict(zip(keys, v)) for v in itertools.product(*(matrix[k] for k in keys))
    ] or [{}]
    for inc in include:
        hit = False
        for leg in legs:
            if all(str(leg.get(k)) == str(v) for k, v in inc.items() if k in keys):
                leg.update(inc)
                hit = True
        if not hit:
            legs.append(dict(inc))
    return legs


def _expand(text: str, leg: dict) -> str:
    """Resolve the `${{ matrix.X }}` and the one `matrix.os == 'windows-latest' && A || B` form."""
    import re

    def cond(m):
        return m.group(2) if str(leg.get("os")) == m.group(1) else m.group(3)

    text = re.sub(
        r"\$\{\{\s*matrix\.os\s*==\s*'([^']+)'\s*&&\s*'([^']*)'\s*\|\|\s*'([^']*)'\s*\}\}",
        cond,
        text,
    )
    for k, v in leg.items():
        text = text.replace("${{ matrix." + k + " }}", str(v))
    return re.sub(r"\$\{\{\s*matrix\.[a-z_-]+\s*\}\}", "", text)


@pytest.mark.parametrize("name", ["pr-gate.yml", "nightly.yml"])
def test_windows_legs_report_and_one_job_judges_exactly_their_count(name):
    jobs = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]
    full = jobs["full"]
    runs = [
        str(s.get("run", ""))
        for s in full["steps"]
        if "harness full" in str(s.get("run", ""))
    ]
    assert len(runs) == 1, runs
    legs = _legs(full)
    windows = [leg for leg in legs if leg["os"] == "windows-latest"]
    for leg in legs:
        line = _expand(runs[0], leg)
        assert ("--wall-out" in line) == (leg["os"] == "windows-latest"), (leg, line)
    uploads = [s for s in full["steps"] if "upload-artifact" in str(s.get("uses", ""))]
    assert len(uploads) == 1 and "windows-latest" in str(uploads[0].get("if", "")), (
        uploads
    )
    agg = [
        (jid, j)
        for jid, j in jobs.items()
        if any(
            "harness wall-median" in str(s.get("run", "")) for s in j.get("steps", [])
        )
    ]
    assert len(agg) == 1, agg
    _, job = agg[0]
    needs = job["needs"] if isinstance(job["needs"], list) else [job["needs"]]
    assert "full" in needs
    assert "cancelled()" in str(job.get("if", "")), (
        "it must run when a leg failed, or a red leg hides the wall"
    )
    run = next(
        str(s["run"])
        for s in job["steps"]
        if "harness wall-median" in str(s.get("run", ""))
    )
    m = re.search(r"--expect (\d+)\b", run)
    assert m and int(m.group(1)) == len(windows), (run, len(windows))
    assert len(windows) == 4


def test_the_aggregate_job_name_is_the_documented_check():
    jobs = yaml.safe_load((WORKFLOWS / "pr-gate.yml").read_text(encoding="utf-8"))[
        "jobs"
    ]
    names = [
        j.get("name")
        for j in jobs.values()
        if any(
            "harness wall-median" in str(s.get("run", "")) for s in j.get("steps", [])
        )
    ]
    assert names == ["full: windows wall (median of 4)"]
