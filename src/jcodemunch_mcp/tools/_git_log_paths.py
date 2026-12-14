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


def git_log_meta_format(fields: str) -> str:
    """``--format`` that frames each commit's ``fields`` for :func:`parse_commits_with_meta`.

    ``fields`` is a ``git log`` placeholder string. It may hold newlines (``%b``)
    but never NUL, which git cannot put in a commit message. It must render
    non-empty for every commit, so include ``%H`` or another always-present
    placeholder: an empty metadata field reads as a commit boundary, and the
    first path would then be taken for the metadata.
    """
    # The `format:` prefix stays a literal, so git can never read this as a
    # format NAME whatever `fields` holds (the #667 shape).
    return "--format=format:%x00" + fields + "%x00"


def _decode_path(field: bytes) -> str:
    try:
        return os.fsdecode(field)
    except UnicodeDecodeError:
        return field.decode("utf-8", errors="replace")


def parse_commits_with_meta(data: bytes) -> Iterator[tuple[str, tuple[str, ...]]]:
    """Read ``git log --name-only -z`` written with :func:`git_log_meta_format`.

    Yields ``(metadata, paths)`` per commit, newest first, as git wrote them.
    Each commit opens with an empty NUL field, then its metadata field, then
    one field per path. Git puts one structural LF before a nonempty name list;
    only that byte is removed, so a path keeps its own blanks, newlines and
    non-ASCII bytes, which is what the index stores. A commit with no paths
    under the pathspec yields an empty tuple.
    """
    meta: str | None = None
    paths: list[str] = []
    expect_meta = True
    for field in data.split(b"\0"):
        if not field:
            expect_meta = True
            continue
        if expect_meta:
            if meta is not None:
                yield meta, tuple(paths)
            meta = field.decode("utf-8", errors="replace")
            paths = []
            expect_meta = False
            continue
        if not paths:
            field = field.removeprefix(b"\n")
            if not field:
                continue
        paths.append(_decode_path(field))
    if meta is not None:
        yield meta, tuple(paths)
