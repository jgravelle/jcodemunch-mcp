"""THE folder-prefix rule for a containment check: `folder` plus one separator.

A filesystem root already ends in a separator (`C:\\`, `/`), so the spelling
`folder + os.sep` doubles it there and nothing under the root ever matches.
That spelling sat in the hooks (L-195), the indexer's path filter (L-197) and
the indexer's `.gitignore` prefixes, each found separately. Every caller asks
here instead; `tests/test_path_prefix_is_the_only_rule.py` fails on the old
spelling anywhere else in `src/`.

A leaf, stdlib only: the hooks import it on every call.
"""

from __future__ import annotations

import os
import unicodedata
from typing import Optional


def dir_prefix(folder: str) -> str:
    """`folder` with exactly one trailing separator."""
    return folder if folder.endswith(os.sep) else folder + os.sep


def letters(path: str) -> str:
    """`path` with letter case and Unicode form taken out."""
    if path.isascii():
        return path.lower()
    folded = unicodedata.normalize("NFC", path).casefold()
    return unicodedata.normalize("NFC", folded)


def below_on_disk(path: str, root: str) -> Optional[str]:
    """`path`'s part below `root` when their letters disagree, or None outside.

    Both already resolved. ⚠⚠ Ask this before calling a path outside a folder.
    macOS keeps the letter case a path was given while its disk ignores it, so
    after `src` became `SRC` every file in it read as outside `src` and was
    dropped without a word. `os.path.normcase` changes nothing there, so the
    disk decides: the parent of `path` that IS `root`, by `samestat`.
    ⚠ A security boundary, so it fails closed: the two names must also be equal
    but for letters, and a file system that reports no file ids matches nothing.
    """
    try:
        wanted = os.stat(root)
    except OSError:
        return None
    if not wanted.st_ino:
        return None
    name = letters(root)
    here = os.path.dirname(path)
    while True:
        try:
            if letters(here) == name and os.path.samestat(os.stat(here), wanted):
                return path[len(dir_prefix(here)) :].replace("\\", "/") or None
        except OSError:
            pass  # a deleted file's folder may be gone too; its parents are not
        above = os.path.dirname(here)
        if above == here:
            return None
        here = above
