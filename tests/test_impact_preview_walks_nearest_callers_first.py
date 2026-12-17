"""get_impact_preview lists every caller within its step limit, the same way in every process (L-428).

The walk took callers from the END of a list (depth first) under a five-step
limit, and marked a symbol visited the first time it was reached. A symbol first
reached at step five by a long path was never expanded, even when a shorter path
to it existed, so its own callers were left out of the reply with nothing to say
so. The order callers were visited in came from iterating a set of file names,
so Python's per-process hash seed decided WHICH symbols went missing: the same
index gave a different answer in a different process.

The graph below has two paths from ``shared_caller`` down to ``target_fn``: one
of two steps and one of five. ``top_caller`` sits one step above
``shared_caller``, three steps from the target, well inside the limit.

    target_fn <- short_one <- shared_caller <- top_caller
    target_fn <- long_one <- long_two <- long_three <- long_four <- shared_caller

Each process gets its own ``PYTHONHASHSEED``, because the defect only shows in
the processes whose seed sends the walk down the long path first. A second copy
of the project swaps which branch sorts first by file name, so a fix that only
happens to pick the right branch alphabetically still fails.

NON-VACUITY: on main, the shortest-path test fails under most of the seeds
below, and the replies differ between seeds.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jcodemunch_mcp.tools.index_folder import index_folder

_SRC = Path(__file__).resolve().parents[1] / "src"
_SEEDS = ["0", "1", "2", "3", "4", "5"]

# caller -> the functions it calls
_GRAPH = {
    "target_fn": [],
    "short_one": ["target_fn"],
    "long_one": ["target_fn"],
    "long_two": ["long_one"],
    "long_three": ["long_two"],
    "long_four": ["long_three"],
    "shared_caller": ["short_one", "long_four"],
    "top_caller": ["shared_caller"],
}

# Steps from target_fn along the SHORTEST path: what every caller's chain must be.
_STEPS = {
    "short_one": 1,
    "long_one": 1,
    "long_two": 2,
    "shared_caller": 2,
    "long_three": 3,
    "top_caller": 3,
    "long_four": 4,
}


def _module(fn: str, flip: bool) -> str:
    renames = {"short_one": "b_short", "long_one": "a_long"} if flip else {}
    return f"{renames.get(fn, fn)}_m"


def _write_project(root: Path, flip: bool) -> None:
    root.mkdir(parents=True)
    for fn, callees in _GRAPH.items():
        imports = "".join(f"from {_module(c, flip)} import {c}\n" for c in callees)
        body = " + ".join(f"{c}()" for c in callees) or "1"
        (root / f"{_module(fn, flip)}.py").write_text(
            f"{imports}\n\ndef {fn}():\n    return {body}\n", encoding="utf-8"
        )


_PROBE = """
import json, sys
from jcodemunch_mcp.tools.get_impact_preview import get_impact_preview
out = {}
for repo in sys.argv[1:]:
    r = get_impact_preview(repo=repo, symbol_id="target_fn")
    out[repo] = [[a["name"], len(a["call_chain"]) - 1] for a in r["affected_symbols"]]
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def replies(tmp_path_factory):
    base = tmp_path_factory.mktemp("l428")
    store = base / "store"
    repos = []
    for flip in (False, True):
        root = base / ("flipped" if flip else "plain")
        _write_project(root, flip)
        r = index_folder(str(root), use_ai_summaries=False, storage_path=str(store))
        assert r["success"], r
        repos.append(r["repo"])

    by_seed = {}
    for seed in _SEEDS:
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = str(_SRC)
        env["CODE_INDEX_PATH"] = str(store)
        proc = subprocess.run(
            [sys.executable, "-c", _PROBE, *repos],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        by_seed[seed] = json.loads(proc.stdout.strip().splitlines()[-1])
    return repos, by_seed


@pytest.mark.parametrize("seed", _SEEDS)
def test_every_caller_within_the_limit_is_listed_on_its_shortest_path(replies, seed):
    repos, by_seed = replies
    for repo in repos:
        got = {name: steps for name, steps in by_seed[seed][repo]}
        assert got == _STEPS, (seed, repo, by_seed[seed][repo])


def test_the_reply_is_the_same_in_every_process(replies):
    repos, by_seed = replies
    first = by_seed[_SEEDS[0]]
    differing = [s for s in _SEEDS[1:] if by_seed[s] != first]
    assert not differing, {s: by_seed[s] for s in [_SEEDS[0], *differing]}


def test_nearer_callers_come_first(replies):
    """A cut reply (L-412) keeps the first rows, so the nearest callers must lead."""
    repos, by_seed = replies
    for repo in repos:
        steps = [s for _, s in by_seed[_SEEDS[0]][repo]]
        assert steps == sorted(steps), (repo, by_seed[_SEEDS[0]][repo])
