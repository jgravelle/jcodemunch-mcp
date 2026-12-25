"""Which key text a reply can hold: read from the files the reply names.

A tool cuts a file in its own way (a line, a syntax node, a signature stored
years ago), so no tool masks. The reply is masked where it leaves, with the key
text of the WHOLE file behind each part of it (`private_keys.py`).
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from .private_keys import NO_KEYS, KeyPieces, key_pieces, mask_pieces, may_hold_a_piece

logger = logging.getLogger(__name__)

_CACHED_FILES = 4096
_cache: "OrderedDict[tuple, KeyPieces]" = OrderedDict()
_cache_lock = threading.Lock()
_NAME_END = re.compile(r"""[\s"'`()\[\]{},<>|]+""")


def _pieces_of(path: Path) -> KeyPieces:
    """The key text of the file at ``path``, read once for each state of the file."""
    try:
        stat = path.stat()
    except (OSError, ValueError):
        return NO_KEYS
    stamp = (str(path), stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        if stamp in _cache:
            _cache.move_to_end(stamp)
            return _cache[stamp]
    try:
        data = path.read_bytes()
    except OSError:
        return NO_KEYS
    found = key_pieces([data.decode("utf-8", errors="replace")]) if b"PRIVATE" in data else NO_KEYS
    with _cache_lock:
        _cache[stamp] = found
        while len(_cache) > _CACHED_FILES:
            _cache.popitem(last=False)
    return found


def _joined(found: Iterable[KeyPieces]) -> KeyPieces:
    lines = frozenset().union(*(pieces.lines for pieces in found))
    return KeyPieces("\0".join(sorted(lines)), lines) if lines else NO_KEYS


def pieces_of_files(store: Any, owner: str, name: str, files: Iterable[str], root: Optional[str] = None) -> KeyPieces:
    """The key text of ``files``: the index's own copy, and the file on disk,
    which some tools read instead."""
    sqlite = store._sqlite
    bases = [Path(base) for base in (sqlite._content_dir_or_none(owner, name), root) if base]
    paths = [sqlite._safe_content_path(base, file) for file in files for base in bases]
    return _joined([_pieces_of(path) for path in paths if path])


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
        for word in {text, *_NAME_END.split(text)}:
            for form in (word, word.split("::", 1)[0], re.sub(r"(?::\d+(?:-\d+)?)+:?$", "", word)):
                if form in known:
                    found.add(form)
    return found


def _repos(result: Any, arguments: dict) -> set[str]:
    out = set()
    for key, value in arguments.items():
        if "repo" in key:
            out |= {v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str) and v}

    def walk(value: Any, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(value, dict):
            if isinstance(value.get("repo"), str) and value["repo"]:
                out.add(value["repo"])
            for item in value.values():
                walk(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                walk(item, depth + 1)

    walk(result, 0)
    return out


def mask_known(value: Any, pieces: KeyPieces, depth: int = 0) -> tuple[Any, int]:
    """``value`` with the key text in ``pieces`` masked in every string of it."""
    if isinstance(value, str):
        return mask_pieces(value, pieces)
    if depth > 20 or not isinstance(value, (dict, list, tuple)):
        return value, 0
    count = 0

    def one(item: Any) -> Any:
        nonlocal count
        item, n = mask_known(item, pieces, depth + 1)
        count += n
        return item

    if isinstance(value, dict):
        return {key: one(item) for key, item in value.items()}, count
    return type(value)(map(one, value)) if type(value) in (list, tuple) else [one(item) for item in value], count


def mask_reply_keys(result: Any, arguments: dict, storage_path: Optional[str] = None) -> tuple[Any, int]:
    """``result`` without any part of a private key that stands in a file it
    names, and how many strings held one.

    Nothing is read unless some string looks like key text.
    """
    strings = list(_strings(result))
    if not any(may_hold_a_piece(text) for text in strings):
        return result, 0
    from .storage import IndexStore
    from .tools._utils import resolve_repo

    strings += _strings(arguments)
    store, found = IndexStore(base_path=storage_path), []
    for repo in _repos(result, arguments):
        try:
            owner, name = resolve_repo(repo, storage_path)
            index = store.open_selective(owner, name, symbol_ids=())
        except Exception:
            logger.debug("no index to read the key text of %s from", repo, exc_info=True)
            continue
        if index is None:
            continue
        files = _named_files(strings, set(index.source_files))
        root = getattr(index, "source_root", None) or None
        found.append(pieces_of_files(store, owner, name, files, root if root and os.path.isdir(root) else None))
    pieces = _joined(found)
    return mask_known(result, pieces) if pieces.lines else (result, 0)
