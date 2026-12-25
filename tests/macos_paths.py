"""macOS's path rules on Windows, whose disk also ignores letter case.

There, `resolve()` keeps the letters a path was given and `normcase` changes
nothing, so one folder has two spellings no string test can match. CI has no
macOS runner: without this, a file dropped for its letters fails only on a Mac.
On any other system this changes nothing.
"""

import ntpath
import os
import pathlib


def use(monkeypatch) -> None:
    if os.name != "nt":
        return
    real = ntpath.realpath

    def realpath(path, **kw):
        out, given = real(path, **kw), ntpath.abspath(os.fspath(path))
        return given if out.lower() == given.lower() else out  # a link is still followed

    def commonpath(paths):
        columns = zip(*(os.fspath(p).replace("/", "\\").split("\\") for p in paths))
        common = []
        for column in columns:
            if len(set(column)) > 1:
                break
            common.append(column[0])
        if not common:
            raise ValueError("Paths don't have the same drive")
        return "\\".join(common)

    monkeypatch.setattr(ntpath, "realpath", realpath)
    monkeypatch.setattr(ntpath, "commonpath", commonpath)
    monkeypatch.setattr(ntpath, "normcase", os.fspath)
    for name, value in (("_str_normcase", str), ("_parts_normcase", lambda p: str(p).split("\\")), ("_cparts", lambda p: p._parts)):
        for cls in (pathlib.PurePath, pathlib.PureWindowsPath):
            if name in vars(cls):
                monkeypatch.setattr(cls, name, property(value))
