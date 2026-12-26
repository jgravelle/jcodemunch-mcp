"""Do the files the index left out write a name?

A file over ``max_file_size``, and one that could not be read, has no symbols,
imports or text in the index, so nothing that walks the index can see a use in
it. Such a file is on the disk, and a rename asks it there.

Text decides, not syntax: these files are too large to parse in a tool call, so
the name in a comment counts too. That errs toward "undecided" and never
toward "safe". A lock file or a JSON sample is not asked: one small enough to be
indexed is no use of a name either.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Iterable, Optional

from ..parser.languages import get_language_for_path
from ..retrieval.verdict import WITHHELD_FILES_KEY
from ..security import resolve_within
from ..word_rule import word_pattern
from ._corpus_adequacy import DATA_LANGUAGES

logger = logging.getLogger(__name__)

#: What one call reads of these files, all together. Past it a file is not
#: searched, and says so: 200 files of any size would hold a tool call for minutes.
SEARCH_MAX_BYTES = 128 * 1024 * 1024
#: How many files an answer names; the totals count every one.
_NAMED = 20


def _bytes_of(path: Path, room: int) -> Optional[bytes]:
    """The bytes of *path*, or None when it is over *room* or cannot be read.

    Raises FileNotFoundError when it is gone.

    NUL bytes are dropped, which leaves the ASCII names of a UTF-16 file readable.
    """
    try:
        with open(path, "rb") as fh:
            # Asked first: `read(limit)` sets the whole limit aside for each file.
            if os.fstat(fh.fileno()).st_size > room:
                return None
            raw = fh.read()
    except FileNotFoundError:
        raise
    except OSError:
        logger.debug("left-out file %s could not be read", path, exc_info=True)
        return None
    return raw.replace(b"\0", b"") if b"\0" in raw else raw


def _line_of(raw: bytes, word: str) -> Optional[int]:
    """The first line of *raw* that writes *word* as a whole name.

    The bytes are asked first: decoding is most of the time, and nearly every
    file does not hold the name. Bytes that are not UTF-8 cannot hide an ASCII name.
    """
    if word.encode() not in raw:
        return None
    text = raw.decode("utf-8", "replace")
    match = re.search(word_pattern(word), text)
    return text.count("\n", 0, match.start()) + 1 if match else None


def _is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _spelling(name: str) -> str:
    """How *name* is written at a use: `add` for Erlang's `add/2`, `btn` for `.btn`."""
    if re.search(r"[./:#]", name):
        return max(re.findall(r"\w+", name) or [name], key=len)
    return name


def _record(index) -> Optional[tuple[set[str], int]]:
    """The files the index says it left out, and how many more it only counted.

    None when the record is not of the form index_folder writes: then nobody
    knows what was left out, which is not the same as nothing.
    """
    from .index_folder import UNREADABLE_FILES_KEY  # noqa: PLC0415

    cov = getattr(index, "coverage", None) or {}
    if not isinstance(cov, dict):
        return None
    withheld = cov.get("withheld") or {}
    large, unread = cov.get(WITHHELD_FILES_KEY) or {}, cov.get(UNREADABLE_FILES_KEY) or []
    if not (isinstance(withheld, dict) and isinstance(large, dict) and isinstance(unread, (list, tuple))):
        return None
    total = cov.get("withheld_files_total")
    counts = [(withheld.get("too_large") if total is None else total) or 0, withheld.get("unreadable") or 0]
    if not all(isinstance(n, int) for n in counts) or not all(isinstance(f, str) for f in [*large, *unread]):
        return None
    not_named = max(0, counts[0] - len(large)) + max(0, counts[1] - len(set(unread)))
    return set(large) | set(unread), not_named


def named_in_left_out_files(index, names: Iterable[str]) -> Optional[dict]:
    """Why a rename of these *names* is undecided for the files left out, or None.

    ``name_in_left_out_file``: ``files`` holds the first place in each of them.
    ``left_out_files_not_searched``: none was found, but ``not_read`` could not
    be searched, or ``not_named`` files are only counted in the index.
    """
    record = _record(index)
    if record is None:
        return {
            "reason": "left_out_files_not_searched",
            "note": "The index's record of the files it left out cannot be read. Run index_folder on the whole folder.",
        }
    left_out, not_named = record
    listed = sorted(f for f in left_out if get_language_for_path(f) not in DATA_LANGUAGES)
    if not listed and not not_named:
        return None

    names = list(dict.fromkeys(names))
    root = getattr(index, "source_root", None)
    if not root:
        count = len(listed) + not_named
        return {
            "reason": "left_out_files_not_searched",
            "not_named": count,
            "note": (
                f"{count} file(s) of this repository are over max_file_size, so they are not in the index, and an "
                "index made from GitHub has no folder to search them in. Clone the repository and run index_folder "
                "on the clone, or raise max_file_size and index again."
            ),
        }

    words = [(name, _spelling(name)) for name in names]
    base = Path(root)
    base_resolved = str(base.resolve())
    there = os.path.isdir(base)
    found: list[dict] = []
    not_read: list[str] = []
    room = SEARCH_MAX_BYTES
    for rel in listed:
        path = resolve_within(base, rel, base_resolved=base_resolved) if there else None
        try:
            raw = _bytes_of(path, room) if path is not None else None
        except FileNotFoundError:
            continue
        if raw is None:
            not_read.append(rel)
            continue
        room -= len(raw)
        for name, word in words:
            line = _line_of(raw, word)
            if line is not None:
                found.append({"file": rel, "line": line, "name": name})
                break
        else:
            # In another encoding a name with an accent is other bytes.
            if not all(word.isascii() for _, word in words) and not _is_utf8(raw):
                not_read.append(rel)
    if not found and not not_read and not not_named:
        return None

    note = "This index leaves out files over max_file_size, so no use in them is in this answer. "
    out: dict = {"reason": "name_in_left_out_file" if found else "left_out_files_not_searched"}
    if found:
        out["files"], out["files_total"] = found[:_NAMED], len(found)
        first = found[0]
        note += (
            f"{first['name']!r} is written in {first['file']} (line {first['line']})"
            + (f" and in {len(found) - 1} more" if len(found) > 1 else "")
            + ". Read it there first, or raise max_file_size and run index_folder."
        )
    if not_read:
        out["not_read"], out["not_read_total"] = not_read[:_NAMED], len(not_read)
        note += f" {len(not_read)} could not be searched, {not_read[0]} among them."
    if not_named:
        out["not_named"] = not_named
        note += f" {not_named} are only counted, not named: run index_folder on the whole folder to record them."
    out["note"] = note.replace("  ", " ")
    return out
