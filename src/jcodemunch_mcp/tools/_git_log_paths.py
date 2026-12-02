"""Decode successful Git history without treating pathname bytes as display text."""

import os
from collections.abc import Iterator


GIT_LOG_PATH_FORMAT = "--format=format:%x00"


def parse_changed_path_commits(data: bytes) -> Iterator[tuple[str, ...]]:
    """Read ``git log --name-only -z`` groups with ``GIT_LOG_PATH_FORMAT``.

    Empty NUL fields delimit commits and cannot be pathnames. Git places one
    structural LF before each nonempty name list; remove only that byte, then
    decode paths with the filesystem codec. Empty commits contribute no group.
    Callers suppress signature diagnostics so only framed pathname data arrives.
    """
    paths: list[str] = []
    for field in data.split(b"\0"):
        if not field:
            if paths:
                yield tuple(paths)
                paths = []
            continue
        if not paths:
            field = field.removeprefix(b"\n")
        if field:
            try:
                path = os.fsdecode(field)
            except UnicodeDecodeError:
                path = field.decode("utf-8", errors="replace")
            paths.append(path)
    if paths:
        yield tuple(paths)
