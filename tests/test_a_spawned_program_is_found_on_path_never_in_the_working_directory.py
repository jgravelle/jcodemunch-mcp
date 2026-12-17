"""Every program the server starts is found on PATH, never in the working directory (L-431).

On Windows, starting a program by a bare name ("git") lets process creation
look in the server's own working directory before PATH, unless the
NoDefaultCurrentDirectoryInExePath variable is set, and Python's
`shutil.which` also answers from the working directory there. The server is
often started inside the repository it indexes, so a program file that ships in
a repository could be started in place of the real one.

The fix finds each program on the usable PATH entries (`exe_path`) and every
spawn passes the absolute path. These tests check that the resolver skips the
working directory and relative entries; that no spawn under `src/` starts `git`,
a service tool or `ffmpeg` by bare name; and that `get_watch_status` (a
read-only tool the repository report calls) and a language server start only
absolute paths.
"""
from __future__ import annotations

import ast
import importlib
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "jcodemunch_mcp"

_SPAWNERS = {"run", "Popen", "check_output", "check_call", "call"}
# Programs that are only ever started, never written into a client config.
_PROGRAMS = {"git", "schtasks", "powershell", "systemctl", "launchctl", "ffmpeg"}


def _bare(node: ast.AST) -> str | None:
    """The bare program name a spawn argument starts with, if it has one."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _bare(node.left)
    if isinstance(node, ast.List) and node.elts:
        first = node.elts[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if "/" not in first.value and "\\" not in first.value:
                return first.value
    return None


def _spawn_offenders() -> list[str]:
    out = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name in _SPAWNERS:
                    arg = node.args[0] if node.args else next(
                        (k.value for k in node.keywords if k.arg == "args"), None
                    )
                    bare = _bare(arg) if arg is not None else None
                    if bare:
                        out.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno} {bare}")
            elif isinstance(node, ast.List):
                bare = _bare(node)
                if bare in _PROGRAMS:
                    out.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno} {bare}")
    return sorted(set(out))


def test_no_spawn_under_src_starts_a_bare_program_name():
    offenders = _spawn_offenders()
    assert offenders == [], "\n".join(offenders)


def _plant(directory: Path, name: str) -> Path:
    """A stand-in program file named like the real one. It is never started."""
    if os.name == "nt":
        p = directory / f"{name}.exe"
        p.write_bytes(b"MZ")
    else:
        p = directory / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


def _fresh(monkeypatch, repo: Path, path_entries: list[str]):
    exe_path = importlib.import_module("jcodemunch_mcp.exe_path")
    monkeypatch.chdir(repo)
    # Git Bash sets this, which hides the Windows lookup; the test must not rely on it.
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join(path_entries))
    exe_path.clear_cache()
    return exe_path


def _real_git_dir() -> str:
    exe_path = importlib.import_module("jcodemunch_mcp.exe_path")
    return str(Path(exe_path.resolve_program("git")).parent)


def test_the_resolver_skips_the_working_directory_and_relative_entries(tmp_path, monkeypatch):
    real = _real_git_dir()
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    planted = [_plant(repo, "git"), _plant(repo / "sub", "git")]
    _plant(repo, "jcm-l431-only-here")
    # "" and "." both name the working directory; "sub" is a relative entry that
    # does not, so all three rules are exercised. The working directory also
    # appears as an absolute entry, ahead of the real git.
    exe_path = _fresh(monkeypatch, repo, ["", ".", "sub", str(repo), real])

    found = Path(exe_path.resolve_program("git"))
    assert found.is_absolute()
    assert all(found.resolve() != p.resolve() for p in planted), found
    assert found.parent.resolve() == Path(real).resolve()
    with pytest.raises(FileNotFoundError):
        exe_path.resolve_program("jcm-l431-only-here")

    which_found = exe_path.which("git")
    assert which_found is not None
    assert all(Path(which_found).resolve() != p.resolve() for p in planted), which_found


def test_the_resolver_works_when_the_working_directory_is_gone(tmp_path, monkeypatch):
    real = _real_git_dir()
    exe_path = _fresh(monkeypatch, tmp_path, [real])

    def gone():
        raise FileNotFoundError("the working directory was removed")

    with monkeypatch.context() as m:
        m.setattr(exe_path.os, "getcwd", gone)
        exe_path.clear_cache()
        found = exe_path.resolve_program("git")
    assert os.path.normcase(os.path.dirname(found)) == os.path.normcase(real)


def test_windows_system_programs_come_from_systemroot(monkeypatch):
    exe_path = importlib.import_module("jcodemunch_mcp.exe_path")
    monkeypatch.setenv("SystemRoot", r"D:\Win")
    assert exe_path.windows_program("schtasks") == os.path.join(r"D:\Win", "System32", "schtasks.exe")
    assert exe_path.windows_program("powershell") == os.path.join(
        r"D:\Win", "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )


def test_get_watch_status_starts_only_absolute_paths(tmp_path, monkeypatch):
    from jcodemunch_mcp import service_installer
    from jcodemunch_mcp.tools import get_watch_status as gws

    started: list[str] = []

    def record(args, *a, **kw):
        started.append(str(args[0] if isinstance(args, (list, tuple)) else args))
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(service_installer.subprocess, "run", record)
    gws.get_watch_status(str(tmp_path), check_freshness=False, check_completeness=False)

    assert started, "the service check started nothing on this platform"
    bare = [s for s in started if not os.path.isabs(s)]
    assert bare == [], f"started by bare name: {bare}"


def test_a_language_server_is_started_by_its_absolute_path(tmp_path, monkeypatch):
    """The LSP argv comes from a table, so the scan above cannot see it."""
    from jcodemunch_mcp.enrichment import lsp_bridge

    started: list[str] = []

    def record(args, *a, **kw):
        started.append(str(args[0]))
        raise FileNotFoundError("recorded, not started")

    monkeypatch.setattr(lsp_bridge.subprocess, "Popen", record)
    server = lsp_bridge.LSPServer("python", ["git", "--version"], str(tmp_path))
    assert server.start() is False
    assert started and os.path.isabs(started[0]), started
