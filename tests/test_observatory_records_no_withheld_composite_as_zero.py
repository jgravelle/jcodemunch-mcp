"""L-365: the observatory records and draws a withheld composite as not measured.

`get_repo_health` withholds the composite and the grade (both None) when an
axis could not be measured. The recorder stored that as composite 0.0, so the
repository was drawn at the bottom of its sparkline and sorted last as if it
had scored zero. A refusal is not a zero (the L-359 rule for the axes).

A history written before the fix holds the withheld run as composite 0.0 with
grade None; the renderer reads that pair as not measured too, because a real
composite of 0.0 always carries the grade F.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from jcodemunch_mcp.tools import observatory as obs
from jcodemunch_mcp.tools import observatory_render as render


def _withheld_health() -> dict:
    return {
        "summary": "grade withheld",
        "total_files": 3,
        "total_symbols": 9,
        "radar": {
            "composite": None,
            "grade": None,
            "grade_withheld": "dead_code could not be measured",
            "unmeasurable_axes": ["dead_code"],
            "axes": {
                "complexity": {"score": 80.0},
                "dead_code": {"score": None, "measured": False},
            },
        },
    }


def _measured_health(composite: float, grade: str) -> dict:
    return {
        "summary": "",
        "total_files": 3,
        "total_symbols": 9,
        "radar": {"composite": composite, "grade": grade, "axes": {"complexity": {"score": composite}}},
    }


def _config() -> SimpleNamespace:
    return SimpleNamespace(url="https://github.com/o/r", blurb="")


# A composite printed as zero: "0.0" as a cell or heading value, never the
# "80.0%" of an axis bar's width.
_ZERO_SHOWN = re.compile(r">\s*0\.0(?![0-9%])|\(0\.0\)")


def _polyline_points(svg: str) -> int:
    m = re.search(r'points="([^"]*)"', svg)
    return len(m.group(1).split()) if m else 0


def test_withheld_composite_is_recorded_as_none(tmp_path: Path):
    rec = obs.append_run(tmp_path, "o--r", "sha1", _withheld_health())
    assert rec["composite"] is None
    assert rec["grade"] is None
    stored = json.loads(obs.history_path(tmp_path, "o--r").read_text(encoding="utf-8"))
    assert stored[0]["composite"] is None


def test_measured_composite_is_recorded_unchanged(tmp_path: Path):
    rec = obs.append_run(tmp_path, "o--r", "sha1", _measured_health(72.4, "C"))
    assert rec["composite"] == 72.4
    assert rec["grade"] == "C"


def test_repo_page_shows_not_measured_and_no_zero(tmp_path: Path):
    obs.append_run(tmp_path, "o--r", "sha1", _measured_health(81.0, "B"))
    obs.append_run(tmp_path, "o--r", "sha2", _withheld_health())
    history = obs.load_history(tmp_path, "o--r")
    render.render_repo_page(tmp_path, "o--r", "OR", _config(), history, _withheld_health())
    page = (tmp_path / "o--r" / "index.html").read_text(encoding="utf-8")
    assert "not measured" in page
    assert not _ZERO_SHOWN.search(page)
    assert ">None<" not in page
    # No scale beside a composite that does not exist, and the reason is shown.
    assert not re.search(r"not measured<span[^>]*> / 100", page)
    assert "Withheld: Dead code could not be measured." in page
    feed = (tmp_path / "o--r" / "feed.xml").read_text(encoding="utf-8")
    # Read the item titles, not the whole feed: each guid carries the run's
    # ISO timestamp, and a time like `20:51:30.046687` holds "0.0" (failed
    # on CI, release PR #1619).
    titles = re.findall(r"<title>([^<]*)</title>", feed)
    assert "? (not measured) at sha2" in titles
    assert "B (81.0) at sha1" in titles
    assert not any("(0.0)" in t for t in titles)
    assert "None" not in feed


def test_sparkline_skips_an_unmeasured_run():
    svg = render.render_sparkline([None, 80.0, 70.0], width=100, height=20)
    assert _polyline_points(svg) == 2
    assert render.render_sparkline([None]) == ""


def test_a_pre_fix_history_row_reads_as_not_measured(tmp_path: Path):
    # Written by the old recorder: composite 0.0 beside a withheld grade.
    legacy = [
        {"timestamp": "2026-11-23T06:00:00+00:00", "sha": "s2", "summary": "", "grade": None,
         "composite": 0.0, "axes": {}},
        {"timestamp": "2026-11-16T06:00:00+00:00", "sha": "s1", "summary": "", "grade": "B",
         "composite": 81.0, "axes": {}},
    ]
    render.render_repo_page(tmp_path, "o--r", "OR", _config(), legacy, _withheld_health())
    page = (tmp_path / "o--r" / "index.html").read_text(encoding="utf-8")
    assert not _ZERO_SHOWN.search(page)
    assert "not measured" in page
    spark = re.search(r'<svg class="spark".*?</svg>', page, re.S).group(0)
    assert "points=" not in spark  # one measured run left: drawn as a dot, not a line to zero


def test_a_measured_page_keeps_its_scale_and_no_withheld_line(tmp_path: Path):
    obs.append_run(tmp_path, "o--r", "sha1", _measured_health(81.0, "B"))
    history = obs.load_history(tmp_path, "o--r")
    render.render_repo_page(tmp_path, "o--r", "OR", _config(), history, _measured_health(81.0, "B"))
    page = (tmp_path / "o--r" / "index.html").read_text(encoding="utf-8")
    assert re.search(r"81\.0<span[^>]*> / 100", page)
    assert "Withheld:" not in page


def test_a_real_zero_with_a_grade_is_still_drawn():
    assert render.measured_composite({"composite": 0.0, "grade": "F"}) == 0.0
    assert render.measured_composite({"composite": 0.0, "grade": None}) is None
    assert render.measured_composite({"composite": None, "grade": None}) is None


def test_leaderboard_puts_a_withheld_repo_after_every_measured_one(tmp_path: Path):
    obs.append_run(tmp_path, "low--low", "s", _measured_health(5.0, "F"))
    obs.append_run(tmp_path, "held--held", "s", _withheld_health())
    obs.append_run(tmp_path, "zero--zero", "s", _measured_health(0.0, "F"))
    # A measured 0.0 listed AFTER the withheld repo: it still sorts first, so
    # the test fails if an unmeasured composite is ranked as 0.0.
    summaries = [
        {"slug": "held--held", "label": "Held", "status": "ok", "grade": None, "composite": None},
        {"slug": "low--low", "label": "Low", "status": "ok", "grade": "F", "composite": 5.0},
        {"slug": "zero--zero", "label": "Zero", "status": "ok", "grade": "F", "composite": 0.0},
    ]
    render.render_index_page(tmp_path, summaries)
    render.render_index_feed(tmp_path, summaries)
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert page.find("Low</h3>") < page.find("Zero</h3>") < page.find("Held</h3>")
    held_tile = page[page.find("Held</h3>"):]
    held_tile = held_tile[: held_tile.find("</a>")]
    assert "not measured" in held_tile
    assert "0.0" not in held_tile and ">None<" not in held_tile
    assert "/ 100" not in held_tile
    low_tile = page[page.find("Low</h3>"):]
    assert "/ 100" in low_tile[: low_tile.find("</a>")]
    payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    held = next(s for s in payload["summaries"] if s["slug"] == "held--held")
    assert held["composite"] is None
    feed = (tmp_path / "feed.xml").read_text(encoding="utf-8")
    assert "None" not in feed
    assert "Held: ? (not measured)" in feed and "Held: ? (0.0)" not in feed
    assert "Zero: F (0.0)" in feed
