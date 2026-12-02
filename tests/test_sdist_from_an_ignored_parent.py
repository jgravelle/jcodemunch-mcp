"""(L-395) An sdist built under a parent directory the .gitignore names ships nothing more.

hatchling drops every .gitignore pattern when the project root's own path
matches one of them (`load_vcs_exclusion_patterns`: "validate project root is
not excluded by vcs"). The match is against the ABSOLUTE root, so a checkout
under `.../var/...`, `.../build/...`, `.../lib/...` or `.../.worktrees/...`
built an sdist with the whole .gitignore switched off: a planted
`.mcpregistry_github_token` at the root shipped. CI builds under
`/home/runner/work/...` and never saw it; `tests/test_sdist_exclusions.py`
builds in place and never saw it either.

This module copies the tracked tree twice, under `var/` and under a neutral
parent, plants one untracked file for EVERY .gitignore pattern (so a rule added
later is exercised on arrival), builds both, and requires the two sdists to be
identical, made of tracked files only, and free of every planted file.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CANARY = "sdist_ignore_canary.txt"
# Unanchored patterns match at any depth, so their canaries are planted at the
# root AND inside directories the sdist does ship.
NESTED_HOMES = (
    "src/jcodemunch_mcp",
    "tests",
    "benchmarks",
    "docs/harness",
    "munch-bench",
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    ).stdout


def _tracked() -> list[str]:
    return [p for p in _git("ls-files", "-z").split("\0") if p]


def _concrete(pattern: str) -> tuple[str, bool]:
    """One path a .gitignore pattern matches, and whether the pattern is anchored."""
    is_dir = pattern.endswith("/")
    core = pattern.rstrip("/")
    anchored = core.startswith("/") or "/" in core
    core = core.lstrip("/")
    if core.startswith("**/"):
        core, anchored = core[3:], False
    core = re.sub(r"\[([^\]])[^\]]*\]", r"\1", core).replace("*", "canary")
    return (f"{core}/{CANARY}" if is_dir else core), anchored


def _canaries(tracked: set[str]) -> list[str]:
    """An untracked path for every .gitignore pattern, kept only if git ignores it."""
    candidates: set[str] = set()
    for raw in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "!")):
            continue
        leaf, anchored = _concrete(line)
        candidates.add(leaf)
        if not anchored:
            candidates.update(f"{home}/{leaf}" for home in NESTED_HOMES)
    lowered = {t.lower() for t in tracked}
    # `.vbw-planning` and `.vbw-planning/` both appear: the directory form wins,
    # since a file and a directory cannot share the path.
    candidates = {
        c for c in candidates if not any(o.startswith(c + "/") for o in candidates)
    }
    fresh = sorted(c for c in candidates if c.lower() not in lowered)
    # -z on both sides: a text-mode pipe on Windows writes CRLF, and git then
    # asks about ".mcpregistry_github_token\r", which nothing ignores.
    out = _git(
        "check-ignore", "--no-index", "--stdin", "-z", stdin="\0".join(fresh) + "\0"
    )
    ignored = {p for p in out.split("\0") if p}
    return [c for c in fresh if c in ignored]


def _build(root: Path, outdir: Path) -> list[str]:
    """Build an sdist from `root`; never skip (see test_sdist_exclusions._build_sdist)."""
    attempts: list[str] = []
    for argv in (
        [sys.executable, "-m", "build", "--sdist", "--outdir", str(outdir)],
        ["uv", "build", "--sdist", "--out-dir", str(outdir)],
    ):
        try:
            result = subprocess.run(argv, cwd=root, capture_output=True, text=True)
        except FileNotFoundError:
            attempts.append(f"{argv[0]}: not on PATH")
            continue
        if result.returncode != 0 and "No module named build" in result.stderr:
            attempts.append(f"{argv[0]} -m build: module not installed")
            continue
        assert result.returncode == 0, (
            f"sdist build failed in {root}:\n{result.stderr[-4000:]}"
        )
        (archive,) = outdir.glob("*.tar.gz")
        with tarfile.open(archive) as tar:
            return sorted(
                m.name.split("/", 1)[1] for m in tar.getmembers() if m.isfile()
            )
    raise AssertionError("no sdist builder available: " + "; ".join(attempts))


@pytest.fixture(scope="module")
def two_builds(tmp_path_factory) -> dict:
    tracked = _tracked()
    canaries = _canaries(set(tracked))
    built = {}
    for parent in ("var", "plain"):
        base = tmp_path_factory.mktemp(f"l395_{parent}")
        root = base / parent / "jcm"
        for rel in tracked:
            src = REPO_ROOT / rel
            if src.is_file():
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
        # The boundary hatchling stops at when it looks for the .gitignore.
        (root / ".git").mkdir()
        for rel in canaries:
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(
                "planted by test_sdist_from_an_ignored_parent\n", encoding="utf-8"
            )
        outdir = base / "dist"
        outdir.mkdir()
        built[parent] = _build(root, outdir)
    return {"tracked": set(tracked), "canaries": canaries, **built}


def test_the_root_allowlist_matches_the_sdist_guard():
    # pyproject's `only-include` names the root files that may ship; the sdist
    # guard's ALLOWED_ROOT_FILES says the same thing from the artifact side. Two
    # copies of one list must stay one list.
    if sys.version_info >= (3, 11):
        import tomllib
    else:  # 3.10: pytest depends on tomli there
        import tomli as tomllib
    from tests.test_sdist_exclusions import ALLOWED_ROOT_FILES

    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    only = config["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"]
    roots = {p for p in only if "/" not in p}
    assert roots == set(ALLOWED_ROOT_FILES) - {"PKG-INFO"}


def test_the_parent_name_is_one_the_gitignore_names():
    # Non-vacuity: if `var/` ever left the .gitignore, this module would test nothing.
    assert _git("check-ignore", "--no-index", "var/jcm").strip() == "var/jcm"


def test_every_gitignore_rule_planted_something(two_builds):
    canaries = two_builds["canaries"]
    assert ".mcpregistry_github_token" in canaries
    assert ".mcpregistry_registry_token" in canaries
    assert "src/jcodemunch_mcp/__pycache__/" + CANARY in canaries
    assert len(canaries) >= 60, len(canaries)


def test_no_planted_file_ships_from_an_ignored_parent(two_builds):
    shipped = sorted(set(two_builds["var"]) & set(two_builds["canaries"]))
    assert shipped == [], f"gitignored files shipped from a var/ parent: {shipped}"


def test_only_tracked_files_ship_from_an_ignored_parent(two_builds):
    extra = sorted(set(two_builds["var"]) - two_builds["tracked"] - {"PKG-INFO"})
    assert extra == [], f"untracked files shipped from a var/ parent: {extra[:40]}"


def test_the_parent_name_changes_nothing(two_builds):
    var, plain = set(two_builds["var"]), set(two_builds["plain"])
    assert var == plain, {
        "only_under_var": sorted(var - plain)[:40],
        "only_under_plain": sorted(plain - var)[:40],
    }
