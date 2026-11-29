"""(L-359) An axis the radar could not measure is not scored, anywhere.

`compute_radar` withheld `composite` and `grade` when an axis was in
`unmeasurable_axes`, but it still scored that axis into `axes` and into
`partial_composite`, while `grade_withheld` said the per-axis scores listed
were the axes that WERE measured. `get_repo_health` passes `dead_code_pct`
even when `get_dead_code_v2` refused (0.0 from an empty refusal), so the
refused axis read `{score: 100.0}` and counted at full marks in the partial
figure, and `diff_radar`, which walks `axes`, compared it. Measured on a
one-file repository with no import graph: `axes.dead_code` 100.0 and
`partial_composite` 80.0.

Second half: the call-graph-only fallback's `mode: "unavailable"` exit (no
call-reference index) returned `dead_symbols: []` with no `signal_warning`,
so `get_repo_health` graded it a dead_code axis of 100.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

from jcodemunch_mcp.tools.get_dead_code_v2 import _call_graph_only_dead_code
from jcodemunch_mcp.tools.health_radar import compute_radar, diff_radar

INPUTS = dict(
    avg_complexity=3.0,
    dead_code_pct=0.0,
    cycle_count=0,
    unstable_modules=0,
    total_files=10,
    untested_pct=50.0,
    top_hotspot_score=None,
)


def test_an_unmeasurable_axis_carries_no_score():
    radar = compute_radar(**INPUTS, unmeasurable_axes=["dead_code"])
    assert radar["composite"] is None and radar["grade"] is None
    assert radar["axes"]["dead_code"]["score"] is None
    assert radar["axes"]["dead_code"]["measured"] is False


def test_the_partial_composite_leaves_the_unmeasured_axis_out():
    radar = compute_radar(**INPUTS, unmeasurable_axes=["dead_code"])
    measured = [
        a["score"] for axis, a in radar["axes"].items() if axis != "dead_code"
    ]
    assert radar["partial_composite"] == round(sum(measured) / len(measured), 1)
    # The refused axis at full marks would have raised it.
    full = compute_radar(**INPUTS)
    assert radar["partial_composite"] < full["composite"]


def test_a_measured_radar_is_unchanged():
    radar = compute_radar(**INPUTS)
    assert radar["axes"]["dead_code"]["score"] == 100.0
    assert "measured" not in radar["axes"]["dead_code"]
    assert "partial_composite" not in radar


def test_diff_radar_compares_no_unmeasured_axis():
    baseline = compute_radar(**{**INPUTS, "dead_code_pct": 40.0})
    current = compute_radar(**INPUTS, unmeasurable_axes=["dead_code"])
    d = diff_radar(baseline, current)
    assert d["axis_deltas"]["dead_code"]["delta"] is None
    assert "dead_code" not in d["improvements"]
    assert "dead_code" not in d["regressions"]
    assert d["axis_deltas"]["dead_code"]["note"] == "axis not measured on one side"


def test_the_unavailable_fallback_says_it_refused():
    # An index with no import data and no call-reference index.
    index = SimpleNamespace(symbols=[], imports=None)
    result = _call_graph_only_dead_code(index, "o", "r", time.monotonic())
    assert result["dead_symbols"] == []
    assert result["_meta"]["mode"] == "unavailable"
    assert result.get("signal_warning")


def _unmeasured_health() -> dict:
    radar = compute_radar(**INPUTS, unmeasurable_axes=["dead_code"])
    return {"summary": "s", "total_files": 1, "total_symbols": 1, "radar": radar}


def test_the_observatory_records_no_score_for_an_unmeasured_axis(tmp_path):
    # The scorecard's history turned a missing score into 0.0, which would
    # publish the refused axis at the bottom of the scale.
    from jcodemunch_mcp.tools import observatory as obs

    rec = obs.append_run(tmp_path, "owner--repo", "deadbeef", _unmeasured_health())
    assert rec["axes"]["dead_code"] is None
    assert rec["axes"]["complexity"] is not None


def test_the_observatory_page_says_an_axis_was_not_measured(tmp_path):
    from jcodemunch_mcp.tools import observatory as obs
    from jcodemunch_mcp.tools import observatory_render as render

    health = _unmeasured_health()
    rec = obs.append_run(tmp_path, "owner--repo", "deadbeef", health)
    repo = SimpleNamespace(url="https://example.invalid/o/r", label="R", blurb="b", branch=None)
    render.render_repo_page(tmp_path, "owner--repo", "R", repo, [rec], health)
    page = (tmp_path / "owner--repo" / "index.html").read_text(encoding="utf-8")
    assert "not measured" in page
