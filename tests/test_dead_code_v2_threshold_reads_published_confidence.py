"""`get_dead_code_v2`'s `min_confidence` is judged on the confidence it publishes (LEDGER L-358).

v2 publishes `confidence` rounded to two places (0.33, 0.67, 1.0), and its tool
description tells a caller to pass `min_confidence=0.67` for two-signal results.
The compare used the unrounded vote, and `2/3` is 0.6667, so a symbol shown at
0.67 failed `>= 0.67`: every caller following the advice got three-signal
symbols only, `get_repo_health`'s dead-code count among them. The call-graph-only
fallback (a repository with no import graph) published every candidate at 0.5
and never read `min_confidence` at all.
"""

from __future__ import annotations

from jcodemunch_mcp.tools.get_dead_code_v2 import get_dead_code_v2
from jcodemunch_mcp.tools.index_folder import index_folder

# `lonely` fires `unreachable_file` and `no_callers`, both of which discriminate
# here, so it is shown at 0.67. `e` fires `no_callers` only.
TWO_SIGNAL_FILES = {
    "main.py": "from lib import a, b, c, d\n\n\ndef main():\n    return a() + b() + c() + d()\n",
    "lib.py": "".join(f"def {n}():\n    return 1\n\n\n" for n in "abcde"),
    "lonely.py": "def lonely():\n    return 2\n",
}

# No file imports another, so v2 takes the call-graph-only fallback.
NO_IMPORT_FILES = {
    "solo.py": "def used():\n    return 1\n\n\ndef unused():\n    return used()\n",
}


def _build(tmp_path, files):
    root = tmp_path / "fx"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    store = str(tmp_path / "store")
    res = index_folder(path=str(root), identity_mode="local", use_ai_summaries=False, storage_path=store)
    assert res["success"], res
    return res["repo"], store


def _names(out):
    return {e["name"]: e for e in out["dead_symbols"]}


def test_the_published_two_signal_confidence_meets_the_documented_threshold(tmp_path):
    repo, store = _build(tmp_path, TWO_SIGNAL_FILES)
    every = _names(get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0))
    assert every["lonely"]["confidence"] == 0.67, every["lonely"]
    out = get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0.67)
    assert "lonely" in _names(out), out["dead_symbols"]
    assert out["_meta"]["total_matches"] == len(out["dead_symbols"])


def test_a_threshold_above_the_published_value_still_excludes_it(tmp_path):
    """Non-vacuity: the rounding admits 0.67 and nothing above it."""
    repo, store = _build(tmp_path, TWO_SIGNAL_FILES)
    out = get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0.68)
    assert "lonely" not in _names(out)
    assert "e" not in _names(get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0.34))


def test_the_call_graph_only_fallback_applies_min_confidence(tmp_path):
    repo, store = _build(tmp_path, NO_IMPORT_FILES)
    low = get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0.5)
    assert low["_meta"].get("mode") == "call_graph_only", low["_meta"]
    assert low["dead_symbols"], low
    assert all(e["confidence"] == 0.5 for e in low["dead_symbols"])
    assert "signal_warning" not in low
    high = get_dead_code_v2(repo=repo, storage_path=store, min_confidence=0.67)
    assert high["dead_symbols"] == [], high["dead_symbols"]
    assert high["_meta"]["total_matches"] == 0
    # Nothing can reach 0.67 here: the empty list is a refusal and says so.
    assert "not a claim that the repository has no dead code" in high["signal_warning"]


def test_repo_health_counts_a_two_signal_symbol(tmp_path):
    from jcodemunch_mcp.tools.get_repo_health import get_repo_health

    repo, store = _build(tmp_path, TWO_SIGNAL_FILES)
    out = get_repo_health(repo=repo, storage_path=store)
    assert "error" not in out, out
    assert out["dead_code_pct"] > 0, out


def test_repo_health_withholds_the_grade_where_the_fallback_cannot_answer(tmp_path):
    """Review of L-358: an empty fallback answer at 0.67 graded as no dead
    code (dead_code 100) would be a refusal rendered as a zero (#559)."""
    from jcodemunch_mcp.tools.get_repo_health import get_repo_health

    repo, store = _build(tmp_path, NO_IMPORT_FILES)
    out = get_repo_health(repo=repo, storage_path=store)
    assert "error" not in out, out
    radar = out["radar"]
    assert "dead_code" in (radar.get("unmeasurable_axes") or []), radar
    assert radar.get("grade") is None and radar.get("composite") is None, radar
