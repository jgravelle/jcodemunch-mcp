"""One folder under two names (`src` and `SRC`), on every system.

Windows and macOS disks ignore letter case, so a folder renamed by its letters
still answers to the old name. Linux disks tell the two apart. There the second
name is made as a symbolic link, which a listing then leaves out: both names
lead to one folder and the disk shows one of them, as on the other two. Where
the disk ignores letter case itself, nothing is made or changed.

⚠ An imitation. Programs the tests start, such as git, see the link, and
`resolve()` always gives the name the folder has now, as on Windows and unlike
macOS. Windows and macOS stay the systems these tests are about.
"""

import os
from pathlib import Path


class _OneName:
    """`os.scandir` without the links that are a second name."""

    def __init__(self, entries):
        self._entries = entries
        found = list(entries)
        shown = {e.name.lower() for e in found if not e.is_symlink()}
        self._shown = iter([e for e in found if not (e.is_symlink() and e.name.lower() in shown)])

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._shown)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        self._entries.close()


def second_name(monkeypatch, folder: Path, other: Path) -> None:
    """Make ``other`` a name of ``folder`` too, where the disk does not already."""
    if other.exists():
        return
    other.symlink_to(folder.name, target_is_directory=True)
    real = os.scandir

    def scandir(path="."):
        return _OneName(real(path))

    def listdir(path="."):
        with scandir(path) as entries:
            return [e.name for e in entries]

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", listdir)


def recase(monkeypatch, folder: Path, to: Path) -> None:
    """Rename ``folder`` by its letters; the old name still leads to it."""
    if to.is_symlink():
        to.unlink()
    folder.rename(folder.with_name("between"))
    folder.with_name("between").rename(to)
    second_name(monkeypatch, to, folder)
