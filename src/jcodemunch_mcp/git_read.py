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
import re
import secrets
import subprocess
import time
from functools import lru_cache
from typing import Mapping, Optional

from .exe_path import resolve_program

_ALWAYS = ["-c", "log.showSignature=false", "-c", "submodule.recurse=false"]
#: Settings that name a program Git starts for a `status`, a `diff` or an `ls-files --others`.
#: `lfs.extension` is read by the Git LFS filter, which the user may have set for every project,
#: and it does not mind upper or lower case. Matched here and not by Git, whose own
#: matching can pass over a name that is not text.
_PROGRAMS = re.compile(
    rb"filter\..*\.(?:clean|smudge|process|required)|core\.fsmonitor|lfs\.(?i:extension)\..*", re.DOTALL
)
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
    "download them. "
)
_RENAMES = (
    "In this partial clone, a file that was renamed and changed in the same commit counts as a new file from "
    "there on. "
)
_REPAIR = (
    "To bring in what is missing, run `git config --unset remote.{0}.partialclonefilter` and then `git fetch "
    "--refetch {0}` in the project (Git 2.36 or later). Do this only if you trust the project: the fetch runs "
    "programs that its Git settings name. It also changes this clone's Git setting and downloads its full "
    "history, which can be large."
)
#: Stands for a remote whose name is not put into a command. (A shell reads `<remote>` as a file.)
_SOME_REMOTE = "REMOTE_NAME"
#: `git config` reads the file this names and nothing else; the other commands do not know it.
_ONLY_FOR_CONFIG = "GIT_CONFIG"


class GitNotStarted(FileNotFoundError):
    """Git could start a program the project names, so it was not asked. Handled as an absent Git is."""


def git_env(env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """The environment for a `git_read` command: Git downloads nothing.

    A partial clone fetches an object it lacks, and that starts ssh, a credential
    helper or a program the project names. A setting cannot stop it: a project's
    own `protocol.<name>.allow` wins, and the project chooses the name.
    """
    kept = {k: v for k, v in (os.environ if env is None else env).items() if k.upper() != _ONLY_FOR_CONFIG}
    return {**kept, "GIT_ALLOW_PROTOCOL": _NO_PROTOCOL, "GIT_NO_LAZY_FETCH": "1"}


def git_read(cwd, *args: str, seconds: float = 10) -> list[str]:
    """The command line for ``git <args>`` in ``cwd``, which only reads. Run it with ``env=git_env()``.

    *seconds*: how long the question about the project's settings may take.
    """
    git, at = resolve_program("git"), 2 if args[0] == "-C" else 0
    command, off = args[at], list(_ALWAYS)
    if command in ("status", "diff", "ls-files"):  # they compare files on disk
        off += ["-c", f"core.hooksPath={os.devnull}"]
        if command == "ls-files" and "--others" not in args:
            off += ["-c", "core.fsmonitor=false"]  # it reads only the list Git keeps
        else:
            off += _project_programs_off(git, cwd, seconds)
    plain = ["--no-ext-diff", "--no-textconv", "--submodule=short"] if command in ("diff", "show", "log") else []
    if command in ("status", "diff"):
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


def _project_programs_off(git: str, cwd, seconds: float) -> list[str]:
    code, said = _config(git, cwd, "--list", "-z", "--show-scope", seconds=seconds)
    if code == 129:  # before Git 2.26 there is no scope: what this project's own file says
        code, said = _config(git, cwd, "--local", "--includes", "--list", "-z", seconds=seconds)
        said = b"".join(b"local\0" + entry + b"\0" for entry in said.split(b"\0") if entry)
    if code:
        raise GitNotStarted(f"git config answered {code}, so the project's own settings are not known")
    fields, off = said.split(b"\0"), []
    for scope, entry in zip(fields[::2], fields[1::2]):
        if scope in (b"system", b"global", b"command"):  # the user's own
            continue
        raw, _, raw_value = entry.partition(b"\n")
        if not _PROGRAMS.fullmatch(raw):
            continue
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


def _config(git: str, cwd, *args: str, seconds: float = 10) -> tuple[int, bytes]:
    try:
        said = subprocess.run(
            [git, "config", *args], env=git_env(),
            cwd=str(cwd), capture_output=True, stdin=subprocess.DEVNULL, timeout=seconds,
        )
    except subprocess.SubprocessError as exc:
        raise GitNotStarted("git config did not answer") from exc
    return said.returncode, said.stdout


@lru_cache(maxsize=256)
def _partial_remote(cwd) -> Optional[str]:
    """The remote a partial clone gets the rest from, `_SOME_REMOTE` for one that is not shown, None for a whole clone.

    By its settings and not by Git's message, which Git translates.
    """
    try:
        code, said = _config(resolve_program("git"), cwd, "--list", "-z")
    except OSError:
        return None
    if code:
        return None
    partial, known = set(), set()
    for entry in said.split(b"\0"):
        setting, _, value = entry.partition(b"\n")
        name, _, what = setting.removeprefix(b"remote.").rpartition(b".")
        if setting == b"extensions.partialclone":
            partial.add(value)
        elif setting.startswith(b"remote.") and what in (b"promisor", b"partialclonefilter"):
            partial.add(name)
        elif setting.startswith(b"remote.") and what == b"url":
            known.add(name)
    if not partial:
        return None
    name = partial.pop()
    # The project chose the name, and a person or an agent may run the command as it is shown.
    # Git reads the name of a remote that is not there as a folder.
    if partial or name not in known or not re.fullmatch(rb"\w[\w./-]*", name):
        return _SOME_REMOTE
    return name.decode()


def is_partial(cwd) -> bool:
    """Whether this is a partial clone."""
    return _partial_remote(cwd) is not None


def why_not_read(cwd) -> str:
    """What to tell the user when a read of an old file version failed: a sentence, or ""."""
    remote = _partial_remote(cwd)
    return "" if remote is None else _NOT_IN_CLONE + _repair(remote)


def is_not_read(said) -> bool:
    """Whether another tool's error or note is `why_not_read`'s, so that its caller can pass it on."""
    return _NOT_IN_CLONE in str(said or "")


def _repair(remote: str) -> str:
    said = _REPAIR.format(remote)
    if remote == _SOME_REMOTE:
        said += f" Here {_SOME_REMOTE} stands for the name of the clone's remote; if it has more than one, do it for each."
    return said


def renames_note(cwd) -> dict[str, str]:
    """What an answer says about renames when `git_read` just asked for less. Nothing for a whole clone."""
    at = _shortened.get(str(cwd))
    if at is None or time.monotonic() - at >= _SHORTENED_FOR:
        return {}
    return {"history_note": _RENAMES + _repair(_partial_remote(cwd) or _SOME_REMOTE)}
