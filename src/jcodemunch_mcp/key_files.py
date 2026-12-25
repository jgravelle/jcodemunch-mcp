"""Which key text a reply can hold: read from the files the reply names.

A tool cuts a file in its own way (a line, a syntax node, a signature stored
years ago), so no tool masks. The reply is masked where it leaves, with the key
text of the WHOLE file behind each part of it (`private_keys.py`).
"""

from __future__ import annotations

import logging
import os
import re
import stat
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

from .private_keys import (
    NO_KEYS,
    KeyPieces,
    key_pieces,
    mask_lookalikes,
    mask_pieces,
    may_hold_a_piece,
)

logger = logging.getLogger(__name__)

_CACHED_FILES = 65_536  # two for each file of a large repository; most hold no key
#: A larger file is not read for this; what it holds is not known.
_LARGEST = 64 * 1024 * 1024
#: `get_project_intel` reads no more than this of a file the index does not hold.
_OUTSIDE_LARGEST = 1024 * 1024
_cache: "OrderedDict[tuple, KeyPieces]" = OrderedDict()
_cache_lock = threading.Lock()
#: Windows opens a device for these in any folder, whatever follows the dot.
_DEVICE = re.compile(
    r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])\s*(?:\.|$)",
    re.I,
)
_NAME_END = re.compile(r"""[\s"'`()\[\]{},<>|]+""")


def _pieces_of(path: Path) -> Optional[KeyPieces]:
    """The key text of the file at ``path``, read once for each state of the
    file. None: there is no such file. OSError: there is, and it is not readable."""
    try:
        state = path.stat()
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None
    stamp = (str(path), state.st_mtime_ns, state.st_size)
    with _cache_lock:
        if stamp in _cache:
            _cache.move_to_end(stamp)
            return _cache[stamp]
    if state.st_size > _LARGEST:
        raise OSError(f"{path} is too large to read for its key text")
    data = path.read_bytes()
    found = (
        key_pieces([data.decode("utf-8", errors="replace")])
        if b"PRIVATE" in data
        else NO_KEYS
    )
    with _cache_lock:
        _cache[stamp] = found
        while len(_cache) > _CACHED_FILES:
            _cache.popitem(last=False)
    return found


def _joined(found: Iterable[KeyPieces]) -> KeyPieces:
    lines = frozenset().union(*(pieces.lines for pieces in found))
    return KeyPieces("\0".join(sorted(lines)), lines) if lines else NO_KEYS


def pieces_of_files(
    store: Any, owner: str, name: str, files: Iterable[str], root: Optional[str] = None
) -> tuple[KeyPieces, set[str]]:
    """``(key text, unread)`` of ``files``: from the index's own copy, and from
    the file under ``root``, which some tools read instead. ``unread`` are those
    with no copy that could be read (`cache_mode: metadata_only` and the file is
    gone, a locked file): of them nothing is known, which is not "no key"."""
    bases = [
        Path(base)
        for base in (store._sqlite._content_dir_or_none(owner, name), root)
        if base
    ]
    found, unread = [], set()
    for file in files:
        copies = []
        for base in bases:
            path = store._sqlite._safe_content_path(base, file)
            try:
                copy = _pieces_of(path) if path else None
            except OSError:
                logger.debug("cannot read %s for its key text", path, exc_info=True)
                unread.add(file)
                continue
            if copy is not None:
                copies.append(copy)
        if not copies:
            unread.add(file)
        found += copies
    return _joined(found), unread


def _strings(value: Any, depth: int = 0) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif depth <= 20 and isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from _strings(item, depth + 1)
    elif depth <= 20 and isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item, depth + 1)


def _named_files(strings: Iterable[str], known: set) -> set[str]:
    """The files of the index named anywhere: alone, in a symbol id
    (`a.py::f#function`), with a line (`a.py:12`) or inside a text."""
    found: set[str] = set()
    for text in strings:
        for word in {
            text,
            *text.split(),
            *_NAME_END.split(text),
        }:  # `app/[id]/page.tsx` too
            for form in (
                word,
                word.split("::", 1)[0],
                re.sub(r"(?::\d+(?:-\d+)?)+:?$", "", word),
            ):
                if form in known:
                    found.add(form)
    return found


def _is_own_file(root: str, name: str) -> bool:
    """Is ``name`` a file of the project at ``root``, reached through no link?

    ⚠⚠ ``name`` is any text of a repository. Joined to a folder,
    `//host/share/x.js` drops the folder, and asking Windows for it contacts
    that host. So the name is refused by its form, and each part is asked for
    without following it, before anything else is.
    """
    parts = name.split("/")
    if "\\" in name or ":" in name or any(part in ("", ".", "..") for part in parts):
        return False
    if os.name == "nt" and any(_DEVICE.match(part) for part in parts):
        return False
    at = root
    try:
        for part in parts:
            at = os.path.join(at, part)
            found = os.lstat(at)
            if stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0):
                return False
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(found.st_mode) and found.st_size <= _OUTSIDE_LARGEST


def _files_outside_the_index(strings: Iterable[str], known: set, root: str) -> set[str]:
    """Files of the project a reply names that the index does not hold: some
    tools read a `.env.example` or a Dockerfile from the disk."""
    try:
        top = set(os.listdir(root))
    except OSError:
        return set()
    names = {
        name
        for text in strings
        if len(text) <= 300
        for name in (text, text.split(":", 1)[0])  # `Dockerfile:ENTRYPOINT`
        if name.split("/", 1)[0] in top and name not in known
    }
    return {name for name in names if _is_own_file(root, name)}


def _is_repo_id(value: Any) -> bool:
    """`owner/name` or a name. Never a path: this is text of a reply (`_is_own_file`)."""
    return (
        isinstance(value, str)
        and ".." not in value
        and re.fullmatch(r"\w[\w.-]*(?:/[\w.-]+)?", value) is not None
    )


def _repos(result: Any, arguments: dict) -> set[str]:
    out = set()
    for key, value in arguments.items():
        if "repo" in key:
            out |= {
                v
                for v in (value if isinstance(value, list) else [value])
                if isinstance(v, str) and v
            }

    def walk(value: Any, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(value, dict):
            out.update(
                value[key]
                for key in ("repo", "source_repo")
                if _is_repo_id(value.get(key))
            )
            for item in value.values():
                walk(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                walk(item, depth + 1)

    walk(result, 0)
    return out


def _in_every_string(
    value: Any, mask: Callable[[str], tuple[str, int]], depth: int = 0
) -> tuple[Any, int]:
    """``value`` with ``mask`` applied to every string of it, and the sum of what it counted."""
    if isinstance(value, str):
        return mask(value)
    if depth > 20 or not isinstance(value, (dict, list, tuple)):
        return value, 0
    count = 0

    def one(item: Any) -> Any:
        nonlocal count
        item, n = _in_every_string(item, mask, depth + 1)
        count += n
        return item

    if isinstance(value, dict):
        return {key: one(item) for key, item in value.items()}, count
    return type(value)(map(one, value)) if type(value) in (list, tuple) else [
        one(item) for item in value
    ], count


def mask_text_of(text: str, pieces: KeyPieces, unread: bool) -> str:
    """``text`` of one file, about to be sent to a service. With no copy of the
    file to learn from, everything that could be a part of a key is masked."""
    return mask_lookalikes(text, _SENT)[0] if unread else mask_pieces(text, pieces)[0]


def mask_unread(
    result: Any, sent: bool = False, paths: Iterable[str] = ()
) -> tuple[Any, int]:
    """``result`` without any long run that looks like key text. A run that is a
    part of ``paths`` stays: a long path looks like one, and the reply is no use
    without it."""
    keep = "\0".join(paths)
    size = (_SENT,) if sent else ()
    return _in_every_string(
        result, lambda text: mask_lookalikes(text, *size, keep=keep)
    )


#: Sent to a service and no file to ask: the shortest run that is masked.
_SENT = 8


def mask_reply_keys(
    result: Any,
    arguments: dict,
    storage_path: Optional[str] = None,
    *,
    sent: bool = False,
) -> tuple[Any, int, bool]:
    """``(result, count, unread)``: ``result`` without any part of a private key
    that stands in a file it names, how many strings held one, and whether text
    was masked because a named file could not be read. Then every long run that
    looks like key text is masked as well; every short one too when the text is
    ``sent`` to a service.

    Nothing is read unless some string looks like key text.
    """
    strings = set(_strings(result))
    if not any(may_hold_a_piece(text) for text in strings):
        return result, 0, False
    from .storage import IndexStore
    from .tools._utils import resolve_repo

    strings.update(_strings(arguments))
    store, found, unread = IndexStore(base_path=storage_path), [], False
    paths: set[str] = set()
    for repo in _repos(result, arguments):
        try:
            owner, name = resolve_repo(repo, storage_path)
        except ValueError:
            continue  # no such index, so no text of one
        try:
            index = store.open_selective(owner, name, symbol_ids=())
        except Exception:
            logger.warning(
                "cannot read the index of %s for its key text", repo, exc_info=True
            )
            unread = True
            continue
        if index is None:
            continue
        root = getattr(index, "source_root", None) or None
        root = root if root and os.path.isdir(root) else None
        known = set(index.source_files)
        paths |= known
        files = _named_files(strings, known)
        if root:
            files |= _files_outside_the_index(strings, known, root)
        pieces, missed = pieces_of_files(store, owner, name, files, root)
        found.append(pieces)
        unread = unread or bool(missed)
    pieces, count = _joined(found), 0
    if pieces.lines:
        result, count = _in_every_string(result, lambda text: mask_pieces(text, pieces))
    if unread:
        result, more = mask_unread(result, sent, paths)
        return result, count + more, bool(more)
    return result, count, False
