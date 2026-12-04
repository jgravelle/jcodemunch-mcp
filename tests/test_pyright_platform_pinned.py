"""`types.error_max` counts pyright errors for ONE platform, whatever box runs it.

pyright checks `sys.platform` branches for the host it runs on unless told
otherwise. On main b411e191 the same tree read 359 errors pinned to Linux and
365 unpinned on Windows, against a Floor of 369. With the counts apart, a
Windows reading can cross the Floor while CI's passes, and an error only
Windows sees can pass CI.
The harness pins `--pythonplatform Linux`, the platform CI's ubuntu job
measures, so the count is one number.
"""
from __future__ import annotations

import json

import harness.__main__ as hm


def _captured_argv(monkeypatch) -> list[str]:
    seen: list[list[str]] = []

    def fake_run(cmd, **_kw):
        seen.append(list(cmd))
        return 0, json.dumps({"summary": {"errorCount": 7}}), 0.0

    monkeypatch.setattr(hm, "_run", fake_run)
    assert hm._measure_types() == 7
    assert len(seen) == 1, seen
    return seen[0]


def test_pyright_is_told_which_platform_to_check(monkeypatch):
    argv = _captured_argv(monkeypatch)
    assert "--pythonplatform" in argv, argv
    assert argv[argv.index("--pythonplatform") + 1] == "Linux", argv


def test_the_floor_names_the_platform_it_was_measured_on():
    floors = json.loads((hm.HERE / "thresholds.json").read_text(encoding="utf-8"))["thresholds"]
    (row,) = [f for f in floors if f["id"] == "types.error_max"]
    assert "--pythonplatform Linux" in row["metric"], row["metric"]
