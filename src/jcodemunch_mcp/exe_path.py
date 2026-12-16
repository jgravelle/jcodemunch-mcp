"""Find a program on PATH, never in the working directory (L-431).

On Windows, starting a program by a bare name lets process creation look in
the current working directory before PATH, unless the
NoDefaultCurrentDirectoryInExePath variable is set. Python's `shutil.which`
also answers from the working directory there. The server is often started
inside the repository it indexes, so a program file shipped in a repository
could be started in place of the real one.

- `resolve_program(name)` is for a spawn. It walks PATH itself and skips an
  empty or relative entry, an entry with no drive on Windows (`\\tools` is
  relative to the current drive), and an entry that is the working directory.
  On Windows it looks for `<name>.exe` only, which is all a bare spawn ever
  found. It returns an absolute path or raises FileNotFoundError, as starting
  a missing program does.
- `windows_program(name)` is for `schtasks` and `powershell`: their path is
  built from SystemRoot and nothing is searched, so a server whose working
  directory is System32 still finds them.
- `which(name)` replaces `shutil.which` for a lookup: it asks `shutil.which`
  (so PATHEXT still finds a `.cmd` shim) and walks PATH as above when that
  answer is relative or in the working directory.

No setting of NoDefaultCurrentDirectoryInExePath: every child process would
inherit it. Matches jcodemunch v2 row 62. A leaf module: stdlib only.
`tests/test_a_spawned_program_is_found_on_path_never_in_the_working_directory.py`
fails on a bare-name spawn under `src/`.
"""
from __future__ import annotations

import os
import shutil
import sys
from typing import Optional

_WIN = sys.platform == "win32"
_cache: dict[tuple, str] = {}

_WINDOWS_PROGRAMS = {
    "schtasks": ("System32", "schtasks.exe"),
    "powershell": ("System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
}


def clear_cache() -> None:
    _cache.clear()


def _cwd() -> Optional[str]:
    try:
        return os.getcwd()
    except OSError:  # a deleted working directory: nothing to compare with
        return None


def _usable_dir(entry: str, cwd: Optional[str]) -> Optional[str]:
    entry = entry.strip().strip('"')
    if not entry or not os.path.isabs(entry):
        return None
    if _WIN and not os.path.splitdrive(entry)[0]:
        return None
    if cwd is not None:
        try:
            if os.path.samefile(entry, cwd):
                return None
        except OSError:
            pass
    return entry


def _search(name: str, exts: tuple[str, ...]) -> Optional[str]:
    path = os.environ.get("PATH")
    if path is None:
        path = os.defpath
    cwd = _cwd()
    key = (name, exts, path, cwd)
    hit = _cache.get(key)
    if hit is not None and os.path.isfile(hit):
        return hit
    names = [name + e for e in exts] if exts else [name]
    for entry in path.split(os.pathsep):
        d = _usable_dir(entry, cwd)
        if d is None:
            continue
        for cand in names:
            full = os.path.join(d, cand)
            if os.path.isfile(full) and (_WIN or os.access(full, os.X_OK)):
                _cache[key] = full
                return full
    return None


def resolve_program(name: str) -> str:
    """The absolute path of `name` on PATH, for a spawn."""
    exts: tuple[str, ...] = (".exe",) if _WIN and not name.lower().endswith(".exe") else ()
    found = _search(name, exts)
    if found is None:
        raise FileNotFoundError(f"{name} not found on PATH")
    return found


def windows_program(name: str) -> str:
    """The absolute path of a Windows system program, built from SystemRoot."""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(root, *_WINDOWS_PROGRAMS[name])


def _acceptable(found: str, cwd: Optional[str]) -> bool:
    """A rooted answer outside the working directory. A drive-relative answer
    (`\\tools\\x.exe`) is accepted here: it names the drive's top, not the
    working directory."""
    d = os.path.dirname(found)
    if not d or not (os.path.isabs(d) or d.startswith(("/", "\\"))):
        return False
    if cwd is not None:
        try:
            if os.path.samefile(d, cwd):
                return False
        except OSError:
            pass
    return True


def which(name: str) -> Optional[str]:
    """`shutil.which(name)`, never answered from the working directory."""
    if os.path.isabs(name) and (not _WIN or os.path.splitdrive(name)[0]):
        return name if os.path.isfile(name) else None
    found = shutil.which(name)
    if found is None:
        return None
    if _acceptable(found, _cwd()):
        return found
    if not _WIN:
        return _search(name, ())
    exts = tuple(e.lower() for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e)
    if os.path.splitext(name)[1].lower() in exts:
        exts = ()
    return _search(name, exts)
