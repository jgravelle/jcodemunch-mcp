"""The commit hook runs its commands as argument lists, never through a shell,
and the inbound scanner's source carries no invisible characters.

Both come from a third-party scan of the repository (AgentAvow, 2026-12-16).
`.claude/hooks/_common.run_budgeted` took a `shell` flag and the commit hook
passed `shell=True` with a command string read out of `pr-gate.yml`, so a
workflow edit reached a shell on the developer's machine. The command is a
fixed `uvx ruff@<pin> format --check <dirs>` line, so splitting it with
`shlex` runs the same program with the same arguments and needs no shell.

`.github/inbound/scan.py` wrote its zero-width character class as the raw
characters themselves, which no reviewer can see. The class is spelled with
escapes now; the scanner must still strip every one of the eight.
"""
from __future__ import annotations

import ast
import importlib.util
import shlex
import sys
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / ".claude" / "hooks"
SCAN = ROOT / ".github" / "inbound" / "scan.py"

# U+200B, U+200C, U+200D, U+2060, U+FEFF, U+00AD, U+034F, U+180E
_INVISIBLE = [chr(c) for c in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x00AD, 0x034F, 0x180E)]


def _load(name: str, path: Path):
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(path.parent))


@pytest.fixture(scope="module")
def common():
    return _load("_wf_common_noshell", HOOKS / "_common.py")


def test_no_hook_passes_shell_true():
    offenders = []
    for path in sorted(HOOKS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "shell" and not (
                        isinstance(kw.value, ast.Constant) and kw.value.value is False
                    ):
                        offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], f"a hook passes shell=: {offenders}"


def test_run_budgeted_has_no_shell_parameter(common):
    import inspect

    assert "shell" not in inspect.signature(common.run_budgeted).parameters


def test_run_budgeted_runs_an_argument_list(common):
    budget = common.Budget(30)
    rc, out = common.run_budgeted([sys.executable, "-c", "print('ran')"], budget)
    assert rc == 0
    assert "ran" in out


def test_the_format_check_is_split_into_the_pinned_arguments():
    pre_commit = _load("_wf_pre_commit_noshell", HOOKS / "pre_commit.py")
    fmt = pre_commit._format_command()
    assert fmt is not None, "pr-gate.yml's format step was not found"
    argv = shlex.split(fmt)
    assert argv[0] == "uvx"
    assert argv[1].startswith("ruff@")
    assert argv[2:4] == ["format", "--check"]

    tree = ast.parse((HOOKS / "pre_commit.py").read_text(encoding="utf-8"))
    first_args = [
        ast.unparse(n.args[0])
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and getattr(n.func, "id", None) == "run_budgeted"
        and n.args
        and "fmt" in ast.unparse(n.args[0])
    ]
    assert first_args == ["shlex.split(fmt)"], first_args


def test_the_scanner_source_carries_no_invisible_characters():
    text = SCAN.read_text(encoding="utf-8")
    found = sorted(
        {f"U+{ord(ch):04X}" for ch in text if ch in _INVISIBLE or unicodedata.category(ch) == "Cf"}
    )
    assert found == [], f"invisible characters in scan.py: {found}"


def test_the_scanner_still_strips_every_invisible_character():
    scan = _load("_inbound_scan_noshell", SCAN)
    for ch in _INVISIBLE:
        assert scan.normalise(f"cred{ch}ential") == "credential", f"U+{ord(ch):04X}"


def test_a_program_that_cannot_start_fails_the_check_instead_of_crashing_the_hook(common):
    """With a shell, a missing program came back as a non-zero exit code and the
    commit hook blocked the commit. Without one, Popen raises instead, the hook
    died with exit 1, and Claude Code lets a commit through on exit 1. A program
    that cannot start must come back as a failed check that names it."""
    missing = "jcm-no-such-program-for-the-hook-test"
    rc, out = common.run_budgeted([missing, "--version"], common.Budget(30))
    assert rc is not None and rc != 0
    assert missing in out
