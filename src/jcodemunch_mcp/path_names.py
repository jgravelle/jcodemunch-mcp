"""Does a path taken from a project's own text lead to another computer?

A folder joined with ``//host/share/x`` is no longer that folder: the join drops
it. On Windows the next question about the result (a stat, a listing, resolving
it) goes to that host. The text of a repository, a file name in a GitHub tree
and a row of an index somebody else made are all written by others, so a path
from one of them is joined here, and is refused before the disk is asked.

A leaf, stdlib only: the parsers, the store and the git readers all use it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, "os.PathLike[str]"]

_WINDOWS = os.name == "nt"
_SEPARATORS = "/\\"


def _share(path: PathLike) -> str:
    """The share or device ``path`` starts with, "" for a drive or a plain name."""
    text = os.fspath(path)
    if text[:1] not in _SEPARATORS or text[1:2] not in _SEPARATORS or len(text) < 2:
        return ""
    return os.path.splitdrive(text)[0].replace("/", "\\").lower() or "\\\\"


def on_another_host(path: PathLike, base: PathLike) -> bool:
    """Is ``path`` on a network share, or a device, that ``base`` is not on?

    A project kept on a share reads its own files. Only Windows sends such a
    path anywhere; elsewhere it is an ordinary local path."""
    return _WINDOWS and _share(path) not in ("", _share(base))


def join_local(base: PathLike, name: PathLike) -> Optional[Path]:
    """``base / name``, or None when ``name`` leads to another host."""
    joined = os.path.join(os.fspath(base), os.fspath(name))
    return None if on_another_host(joined, base) else Path(joined)


def leaves_its_folder(name: str) -> bool:
    """Would joining ``name`` to a folder drop the folder?

    For a path an index holds, which is always relative and spelled with ``/``.
    On Windows one that starts with a separator or names a drive is not a file of
    that project, whoever wrote it."""
    return _WINDOWS and (name[:1] in _SEPARATORS or name[1:2] == ":") and bool(name)


def any_row_leaves(conn, tables=(("files", "path"), ("symbols", "file"))) -> bool:
    """Does an index hold a path that leaves its folder? Ranges over the columns'
    own indexes, so the size of the index does not matter."""
    if not _WINDOWS:
        return False
    starts = [("/", "0"), ("\\", "]")] + [
        (f"{letter}:", f"{letter};")
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    ]
    for table, column in tables:
        for low, high in starts:
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} >= ? AND {column} < ? LIMIT 1",
                (low, high),
            ).fetchone():
                return True
    return False
