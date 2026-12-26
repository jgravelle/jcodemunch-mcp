"""Which key text a reply can hold: read from the files the reply names.

A tool cuts a file in its own way (a line, a syntax node, a signature stored
years ago), so no tool masks. The reply is masked where it leaves, with the key
text of the WHOLE file behind each part of it (`private_keys.py`).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from .path_names import join_local, on_another_host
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
_cache: "OrderedDict[tuple, tuple[KeyPieces, str]]" = OrderedDict()
_cache_lock = threading.Lock()
#: Windows opens a device for these in any folder, whatever follows the dot.
_DEVICE = re.compile(
    r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])\s*(?:\.|$)",
    re.I,
)
_NAME_END = re.compile(r"""[\s"'`()\[\]{},<>|]+""")


def text_hash(text: str) -> str:
    """What the indexer stores for a file's text (`file_hashes`)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _pieces_of(path: Path) -> Optional[tuple[KeyPieces, str]]:
    """The key text of the file at ``path`` and the hash of its text, read once
    for each state of the file. None: there is no such file. OSError: there is,
    and it is not readable."""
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
    text = path.read_bytes().decode("utf-8", errors="replace")
    found = key_pieces([text]) if "PRIVATE" in text else NO_KEYS, text_hash(text)
    with _cache_lock:
        _cache[stamp] = found
        while len(_cache) > _CACHED_FILES:
            _cache.popitem(last=False)
    return found


def _joined(found: Iterable[KeyPieces]) -> KeyPieces:
    lines = frozenset().union(*(pieces.lines for pieces in found))
    return KeyPieces("\0".join(sorted(lines)), lines) if lines else NO_KEYS


def pieces_of_files(
    store: Any,
    owner: str,
    name: str,
    files: Iterable[str],
    root: Optional[str] = None,
    *,
    hashes: Optional[Mapping[str, str]],
) -> tuple[KeyPieces, set[str]]:
    """``(key text, unread)`` of ``files``: from the index's own copy, and from
    the file under ``root``, which some tools read instead. ``unread`` are those
    of which nothing is known, which is not "no key".

    ⚠⚠ A signature or a summary is text of the file AS IT WAS INDEXED. A copy
    that could be read says nothing about it unless it is that text: the key may
    have been changed or taken out since, and a line of the old one then shows
    with nothing to know it by. So a file counts as read only when a copy has
    the hash the index stored (``hashes``). The two copies can both fail that:
    `cache_mode: metadata_only` keeps none, and one can be missing or old.
    ``hashes`` None: files the index does not hold, read from the disk by the
    tool itself. The text it served is the text that is there."""
    bases = [
        Path(base)
        for base in (store._sqlite._content_dir_or_none(owner, name), root)
        if base
    ]
    disk = Path(root) if root else None
    found, unread, seen = [], set(), {}
    for file in files:
        copies, known = [], False
        for base in bases:
            try:
                if base == disk and _behind_a_link(str(base), file, seen):
                    continue  # resolving it asks for what the link names
                path = store._sqlite._safe_content_path(base, file)
                copy = _pieces_of(path) if path else None
            except (FileNotFoundError, NotADirectoryError, ValueError):
                continue
            except OSError:
                logger.debug("cannot read %s for its key text", file, exc_info=True)
                unread.add(file)
                continue
            if copy is not None:
                copies.append(copy[0])
                known = known or hashes is None or copy[1] == hashes.get(file)
        if not known:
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


def read_own_file(root: Optional[str], name: str) -> Optional[str]:
    """The text of ``name`` under ``root``. None: there is none, or it is behind
    a link, or it cannot be read."""
    try:
        path = join_local(root, name) if root else None
        if path is None or _behind_a_link(str(root), name):
            return None
        if path.stat().st_size > _LARGEST:
            return None
        return path.read_bytes().decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return None


#: Set in the tag of a link and a junction, not in that of a file kept in a cloud.
_NAME_SURROGATE = 0x20000000


def _behind_a_link(root: str, name: str, seen: Optional[dict] = None) -> bool:
    """Is a part of ``name``, a file under ``root``, a link? Asked of each part
    in turn, so no link is followed to find out. OSError: there is no such file.
    ValueError: ``name`` leads to another drive or share, which is not asked."""
    at, drive = root, os.path.splitdrive(root)[0]
    for part in name.split("/"):
        at = os.path.join(at, part)
        if os.path.splitdrive(at)[0] != drive or on_another_host(at, root):
            raise ValueError(name)
        if seen is None or at not in seen:
            found = os.lstat(at)
            tag = getattr(found, "st_reparse_tag", 0)
            link = stat.S_ISLNK(found.st_mode) or bool(tag & _NAME_SURROGATE)
            if seen is not None:
                seen[at] = link
        else:
            link = seen[at]
        if link:
            return True
    return False


def _is_own_file(root: str, name: str) -> Optional[bool]:
    """Is ``name`` a file of the project at ``root``? None: it may be, but a link
    leads to it, so it is not read.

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
    try:
        if _behind_a_link(root, name):
            # A linked folder is named often and holds no text itself.
            return None if "." in parts[-1] else False
        found = os.lstat(os.path.join(root, name))
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(found.st_mode) and found.st_size <= _OUTSIDE_LARGEST


def _files_outside_the_index(
    strings: Iterable[str], known: set, root: str
) -> tuple[set[str], bool]:
    """Files of the project a reply names that the index does not hold: some
    tools read a `.env.example` or a Dockerfile from the disk. And whether a link
    leads to one of them, which is then not read."""
    try:
        top = set(os.listdir(root))
    except OSError:
        return set(), False
    names = {
        name
        for text in strings
        if len(text) <= 300
        for name in (text, text.split(":", 1)[0])  # `Dockerfile:ENTRYPOINT`
        if name.split("/", 1)[0] in top and name not in known
    }
    own = {name: _is_own_file(root, name) for name in names}
    return {name for name in names if own[name]}, None in own.values()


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


def _names(value: Any, depth: int = 0) -> Iterator[str]:
    """What the reply gives as the name of something: an identifier shorter than
    a full line of a key."""
    if depth > 20:
        return
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str) and len(name) < _KEY_LINE and name.isidentifier():
            yield name
    for item in value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple)) else ():
        yield from _names(item, depth + 1)


def mask_unread(
    result: Any, sent: bool = False, paths: Iterable[str] = ()
) -> tuple[Any, int]:
    """``result`` without any long run that looks like key text. A run that is a
    part of ``paths`` stays: a long path looks like one, and the reply is no use
    without it. So does the name of a symbol, unless it is ``sent``."""
    keep = "\0".join([*paths, *(() if sent else _names(result))])
    size = (_SENT,) if sent else ()
    return _in_every_string(
        result, lambda text: mask_lookalikes(text, *size, keep=keep)
    )


#: The narrowest key line that is masked whatever stands around it.
_KEY_LINE = 40
#: Sent to a service and no file to ask: the shortest run that is masked.
_SENT = 8


def index_marks(arguments: dict, storage_path: Optional[str] = None) -> dict:
    """The state of each index a call names, one value for each save of it."""
    from .storage import IndexStore
    from .tools._utils import resolve_repo

    marks: dict[str, Any] = {}
    for repo in _repos(None, arguments):
        try:
            store = IndexStore(base_path=storage_path)
            marks[repo] = store.content_mark(*resolve_repo(repo, storage_path))
        except Exception:
            # Equal to nothing: not known is not "unchanged".
            marks[repo] = object()
            logger.debug("no state of the index of %s", repo, exc_info=True)
    return marks


def mask_reply_keys(
    result: Any,
    arguments: dict,
    storage_path: Optional[str] = None,
    *,
    sent: bool = False,
    before: Optional[dict] = None,
) -> tuple[Any, int, bool]:
    """``(result, count, unread)``: ``result`` without any part of a private key
    that stands in a file it names, how many strings held one, and whether text
    was masked because a named file could not be read. Then every long run that
    looks like key text is masked as well; every short one too when the text is
    ``sent`` to a service.

    ``before`` is :func:`index_marks` from before the tool ran. An index saved
    again since holds another text than the reply may show, so none is known.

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
        pieces, missed = pieces_of_files(
            store, owner, name, files, root, hashes=index.file_hashes or {}
        )
        found.append(pieces)
        unread = unread or bool(missed)
        if root:
            more, linked = _files_outside_the_index(strings, known, root)
            pieces, missed = pieces_of_files(
                store, owner, name, more, root, hashes=None
            )
            found.append(pieces)
            unread = unread or linked or bool(missed)
        if before is not None and repo in before:  # asked last: a save may still run
            unread = unread or index_marks({"repo": repo}, storage_path) != {
                repo: before[repo]
            }
    pieces, count = _joined(found), 0
    if pieces.lines:
        result, count = _in_every_string(result, lambda text: mask_pieces(text, pieces))
    if unread:
        result, more = mask_unread(result, sent, paths)
        return result, count + more, bool(more)
    return result, count, False
