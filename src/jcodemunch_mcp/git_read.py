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
import secrets
import subprocess
import time
from functools import lru_cache
from typing import Mapping, Optional

from .exe_path import resolve_program
from .path_names import join_local

_ALWAYS = ["-c", "log.showSignature=false", "-c", "submodule.recurse=false"]
#: Settings that name a program Git starts for a `status`, a `diff` or an `ls-files --others`.
#: `lfs.extension` is read by the Git LFS filter, which the user may have set for every project,
#: and it does not mind upper or lower case.
_PROGRAMS = r"^(filter\..*\.(clean|smudge|process|required)|core\.fsmonitor|lfs\.[Ee][Xx][Tt][Ee][Nn][Ss][Ii][Oo][Nn]\..*)$"
#: What `git lfs install --local` writes: the user's own `git-lfs`, found on PATH.
_GIT_LFS = frozenset(
    f"git-lfs {what}"
    for what in ("clean -- %f", "smudge -- %f", "smudge --skip -- %f", "filter-process", "filter-process --skip")
)
_OFF, _ON = ("", "false", "no", "off", "0"), ("true", "yes", "on", "1")
#: A protocol nobody can name, so that no other one is allowed.
_NO_PROTOCOL = secrets.token_hex(16)

_NOT_IN_CLONE = (
    "This clone was made without the old versions of files (a partial clone), and jCodeMunch does not let Git "
    "download them. `git fetch --refetch --no-filter` in the project brings them in (Git 2.36 or later)."
)
_RENAMES = (
    "In this partial clone, a file that was renamed and changed in the same commit counts as a new file from "
    "there on. `git fetch --refetch --no-filter` in the project brings in what is missing (Git 2.36 or later)."
)


class GitNotStarted(FileNotFoundError):
    """Git could start a program the project names, so it was not asked. Handled as an absent Git is."""


def git_env(env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """The environment for a `git_read` command: Git downloads nothing.

    A partial clone fetches an object it lacks, and that starts ssh, a credential
    helper or a program the project names. A setting cannot stop it: a project's
    own `protocol.<name>.allow` wins, and the project chooses the name.
    """
    return {**(os.environ if env is None else env), "GIT_ALLOW_PROTOCOL": _NO_PROTOCOL, "GIT_NO_LAZY_FETCH": "1"}


def git_read(cwd, *args: str, into_submodules: bool = False) -> list[str]:
    """The command line for ``git <args>`` in ``cwd``, which only reads. Run it with ``env=git_env()``.

    *into_submodules*: only for submodules `names_no_program` said yes to.
    """
    git, at = resolve_program("git"), 2 if args[0] == "-C" else 0
    command, off = args[at], list(_ALWAYS)
    if command in ("status", "diff", "ls-files"):  # they compare files on disk
        off += ["-c", f"core.hooksPath={os.devnull}"]
        if command == "ls-files" and "--others" not in args:
            off += ["-c", "core.fsmonitor=false"]  # it reads only the list Git keeps
        else:
            off += _project_programs_off(git, cwd)
    plain = ["--no-ext-diff", "--no-textconv", "--submodule=short"] if command in ("diff", "show", "log") else []
    if command in ("status", "diff") and not into_submodules:
        # Git would look into each submodule with that submodule's own settings,
        # which are not read here. `subject_state` asks each one through here.
        plain.append("--ignore-submodules=dirty")
    rest = args[at + 1 :]
    if _FOLLOWS_RENAMES & set(rest) and "--no-renames" not in rest and is_partial(cwd):
        if not _answers([git, *args[:at], *off, command, *plain, *rest], cwd):
            # A file renamed and changed at once is found by reading both versions.
            # One renamed as it was needs neither.
            plain.append("--find-renames=100%")
            rest = tuple(a for a in rest if a != "-M")
            _shortened[str(cwd)] = time.monotonic()
    return [git, *args[:at], *off, command, *plain, *rest]


_FOLLOWS_RENAMES = {"--follow", "--name-only", "--name-status", "-M"}
#: When a command was last asked for less, by folder: a partial clone can be filled in at any time.
_shortened: dict[str, float] = {}
_SHORTENED_FOR = 120.0


def _answers(command: list[str], cwd) -> bool:
    """Whether *command* has all it needs. Only a partial clone pays for asking twice."""
    try:
        done = subprocess.run(
            command, env=git_env(), cwd=str(cwd),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
    except subprocess.SubprocessError:
        return False
    return done.returncode == 0


def _project_programs_off(git: str, cwd) -> list[str]:
    ask = ["-z", "--get-regexp", _PROGRAMS]
    code, said = _config(git, cwd, "--show-scope", *ask)
    if code == 129:  # before Git 2.26 there is no scope: what this project's own file says
        code, said = _config(git, cwd, "--local", "--includes", *ask)
        said = b"".join(b"local\0" + entry + b"\0" for entry in said.split(b"\0") if entry)
    if code not in (0, 1):
        raise GitNotStarted(f"git config answered {code}, so the project's own settings are not known")
    fields, off = said.split(b"\0"), []
    for scope, entry in zip(fields[::2], fields[1::2]):
        if scope in (b"system", b"global", b"command"):  # the user's own
            continue
        raw, _, raw_value = entry.partition(b"\n")
        value = raw_value.decode("utf-8", errors="replace")
        try:
            name = raw.decode("utf-8")
        except UnicodeDecodeError:
            name = "="  # as below
        if name == "core.fsmonitor":
            if value.lower() not in _OFF + _ON:  # `true` is Git's own monitor
                off += ["-c", "core.fsmonitor=false"]
        elif name.startswith("lfs.") or "=" in name:  # not to be turned off, or `-c` cannot carry the name
            raise GitNotStarted(f"git is not started: the project's setting {raw!r} cannot be turned off")
        elif not name.endswith(".required") and value not in _GIT_LFS:
            off += ["-c", f"{name}=", "-c", f"{name.rpartition('.')[0]}.required=false"]
    return off


def _config(git: str, cwd, *args: str) -> tuple[int, bytes]:
    try:
        said = subprocess.run(
            [git, "config", *args], env=git_env(),
            cwd=str(cwd), capture_output=True, stdin=subprocess.DEVNULL, timeout=10,
        )
    except subprocess.SubprocessError as exc:
        raise GitNotStarted("git config did not answer") from exc
    return said.returncode, said.stdout


def git_folder(folder: str) -> Optional[str]:
    """Where Git keeps its data for *folder*, from its own `.git` and read as Git reads it. None: not certain.

    Raises `GitNotStarted` when that is on another computer.
    """
    own = os.path.join(folder, ".git")
    if os.path.isdir(own):
        return own
    try:
        with open(own, "rb") as file:
            text = file.read(65536).rstrip(b"\r\n").decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    named = text.removeprefix("gitdir: ")
    if named == text or named != named.strip() or not named.isprintable():
        return None
    at = join_local(folder, named)
    if at is None:
        raise GitNotStarted("the Git data of a folder is on another computer")
    return str(at)


def names_no_program(folder: str) -> bool:
    """Whether *folder*'s own Git settings hold nothing that could name a program for `git status`.

    By the words in the file, so that Git is not started for each submodule.
    Yes is certain. No means that Git has to be asked (`git_read`).
    """
    at = git_folder(folder)
    if at is None or os.path.lexists(os.path.join(at, "commondir")):  # the settings are somewhere else
        return False
    try:
        with open(os.path.join(at, "config"), "rb") as file:
            # Git drops a backslash inside a quoted name.
            text = file.read().replace(b"\\", b"").lower()
    except OSError:
        return False
    return not any(word in text for word in (b"filter", b"fsmonitor", b"include", b"extension.", b"worktreeconfig"))


@lru_cache(maxsize=256)
def is_partial(cwd) -> bool:
    """Whether this is a partial clone. By its settings and not by Git's message, which Git translates."""
    try:
        code, _ = _config(
            resolve_program("git"), cwd, "--get-regexp", r"^(remote\..*\.promisor|extensions\.partialclone)$"
        )
    except OSError:
        return False
    return code == 0


def why_not_read(cwd) -> str:
    """What to tell the user when a read of an old file version failed: a sentence, or ""."""
    return _NOT_IN_CLONE if is_partial(cwd) else ""


def renames_note(cwd) -> dict[str, str]:
    """What an answer says about renames when `git_read` just asked for less. Nothing for a whole clone."""
    at = _shortened.get(str(cwd))
    return {"history_note": _RENAMES} if at is not None and time.monotonic() - at < _SHORTENED_FOR else {}
