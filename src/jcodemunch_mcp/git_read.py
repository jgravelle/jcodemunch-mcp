"""The one way this package asks Git a question about a project.

⚠⚠ A project's own Git settings can name programs, and Git starts them for a
plain ``git status``. A clone brings no settings, but an archive or a copied
folder does. So a read turns off what the PROJECT names; what the user set for
all their projects stays. What stays open is in SECURITY.md.

`tests/test_git_reads_start_no_program_of_the_project.py` runs every command
the package uses against such a project, and fails on a Git call that does not
come through here.
"""

from __future__ import annotations

import os
import subprocess

from .exe_path import resolve_program

#: No download of an object a partial clone lacks: that starts ssh, a credential
#: helper or a command of the remote. Each protocol by name, or the project's
#: own `protocol.<name>.allow` wins.
_ALWAYS = ["-c", "log.showSignature=false", "-c", "submodule.recurse=false", "-c", "protocol.allow=never"] + [
    part for name in ("file", "git", "ssh", "http", "https", "ext") for part in ("-c", f"protocol.{name}.allow=never")
]
_PROGRAMS = r"^(filter\..*\.(clean|smudge|process|required)|core\.fsmonitor)$"

_NOT_IN_CLONE = (
    "This clone was made without the old versions of files (a partial clone), and jCodeMunch does not let Git "
    "download them. `git fetch --refetch --no-filter` in the project brings them in (Git 2.36 or later)."
)


def git_read(cwd, *args: str) -> list[str]:
    """The command line for ``git <args>`` in ``cwd``, which only reads."""
    git, at = resolve_program("git"), 2 if args[0] == "-C" else 0
    command, off = args[at], list(_ALWAYS)
    if command in ("status", "diff", "ls-files"):  # they compare files on disk
        off += ["-c", f"core.hooksPath={os.devnull}"]
        if command == "ls-files" and "--others" not in args:
            off += ["-c", "core.fsmonitor=false"]  # it reads only the list Git keeps
        else:
            off += _project_programs_off(git, cwd)
    plain = ["--no-ext-diff", "--no-textconv", "--submodule=short"] if command in ("diff", "show", "log") else []
    if command in ("status", "diff"):
        # Git would look into each submodule with that submodule's own settings,
        # which are not read here. `subject_state` asks each one through here.
        plain.append("--ignore-submodules=dirty")
    return [git, *args[:at], *off, command, *plain, *args[at + 1 :]]


def _project_programs_off(git: str, cwd) -> list[str]:
    try:
        said = subprocess.run(
            [git, "config", "--show-scope", "-z", "--get-regexp", _PROGRAMS],
            cwd=str(cwd), capture_output=True, stdin=subprocess.DEVNULL, timeout=10,
        )
    except subprocess.SubprocessError as exc:
        raise FileNotFoundError("git config did not answer") from exc  # as when git is absent
    if said.returncode not in (0, 1):  # before Git 2.26 there is no scope
        return ["-c", "core.fsmonitor=false"]
    fields, off = said.stdout.decode("utf-8", errors="replace").split("\0"), []
    for scope, entry in zip(fields[::2], fields[1::2]):
        name, _, value = entry.partition("\n")
        if scope in ("system", "global") or (name == "core.fsmonitor" and value.lower() in ("", "true", "yes", "on", "1")):
            continue
        if "=" in name:  # `-c` cannot carry it
            raise FileNotFoundError(f"git is not started: the project's setting {name!r} cannot be turned off")
        off += ["-c", f"{name}={'false' if name.endswith(('.required', 'fsmonitor')) else ''}"]
    return off


def why_not_read(cwd) -> str:
    """What to tell the user when a read of an old file version failed: a sentence, or "".

    By the clone's settings and not by Git's message, which Git translates.
    """
    try:
        said = subprocess.run(
            git_read(cwd, "config", "--get-regexp", r"^(remote\..*\.promisor|extensions\.partialclone)$"),
            cwd=str(cwd), capture_output=True, stdin=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return _NOT_IN_CLONE if said.returncode == 0 else ""
