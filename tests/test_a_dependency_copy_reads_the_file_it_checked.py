"""The snapshot of a dependency holds files of the package, whatever is swapped in meanwhile.

`_copy_snapshot` checked a path and then copied the path. A program that put a
link there in between had a file from outside the package copied into the
index. ⚠ The swap runs at one fixed place, right before the file is opened: a
race that is only likely would pass against the defect.
"""

import os
from pathlib import Path

import pytest

from jcodemunch_mcp.tools import index_dependency


@pytest.fixture
def package(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "module.py").write_text("x = 1\n", encoding="utf-8")
    (root / "other.py").write_text("y = 2\n", encoding="utf-8")
    (tmp_path / "private.py").write_text("OUTSIDE = 1\n", encoding="utf-8")
    return root


def _swap_before_open(monkeypatch, victim: Path, swap):
    """Run *swap* once, when the copy opens *victim*: every check is done by then."""
    real, done = os.open, []

    def opening(path, *args, **kwargs):
        if Path(path) == victim and not done:
            done.append(1)
            swap()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(index_dependency.os, "open", opening)
    return done


def _replace_with(source: Path, victim: Path):
    """Put *source*'s file at *victim*: a link where the system allows one, else a hard link."""
    victim.unlink()
    try:
        victim.symlink_to(source)
    except OSError:
        os.link(source, victim)


def _copied(dest: Path) -> dict:
    return {p.name: p.read_text(encoding="utf-8") for p in dest.rglob("*") if p.is_file()}


def test_an_unchanged_package_is_copied_as_it_is(package, tmp_path):
    got = index_dependency._copy_snapshot(package, tmp_path / "out", 10)
    assert _copied(tmp_path / "out") == {"module.py": "x = 1\n", "other.py": "y = 2\n"}
    assert (got["files_copied"], got["skipped"]) == (2, {})
    assert (tmp_path / "out" / "module.py").stat().st_mtime_ns == (package / "module.py").stat().st_mtime_ns


def test_a_folder_swapped_for_one_outside_brings_nothing_in(package, tmp_path, monkeypatch):
    """Works on every system: the path's own folder now names another place."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "module.py").write_text("OUTSIDE = 1\n", encoding="utf-8")
    victim = package / "module.py"
    real, swapped = os.open, []

    def opening(path, *args, **kwargs):
        if Path(path) == victim:
            swapped.append(1)
            path = outside / "module.py"  # what the path means while the folder is swapped
        return real(path, *args, **kwargs)

    monkeypatch.setattr(index_dependency.os, "open", opening)
    got = index_dependency._copy_snapshot(package, tmp_path / "out", 10)
    assert swapped and _copied(tmp_path / "out") == {"other.py": "y = 2\n"}
    assert got["skipped"] == {"changed_during_copy": 1} and got["code_rels"] == ["other.py"]


def test_a_file_swapped_for_a_link_brings_nothing_in(package, tmp_path, monkeypatch):
    probe = tmp_path / "probe"
    try:
        probe.symlink_to(tmp_path / "private.py")
    except OSError:
        return  # this account may not make links, so nobody here can swap one in
    victim = package / "module.py"
    done = _swap_before_open(monkeypatch, victim, lambda: _replace_with(tmp_path / "private.py", victim))
    index_dependency._copy_snapshot(package, tmp_path / "out", 10)
    assert done and "OUTSIDE" not in str(_copied(tmp_path / "out"))


def test_a_file_that_grew_or_turned_binary_is_left_out(package, tmp_path, monkeypatch):
    victim = package / "module.py"
    for body in (b"x" * 5000, b"\x00\x01" * 50):
        victim.write_text("x = 1\n", encoding="utf-8")
        monkeypatch.setattr(index_dependency, "get_max_file_size", lambda *_a, **_k: 4096)
        done = _swap_before_open(monkeypatch, victim, lambda body=body: victim.write_bytes(body))
        out = tmp_path / f"out{len(body)}"
        index_dependency._copy_snapshot(package, out, 10)
        assert done and "module.py" not in _copied(out)
        monkeypatch.undo()
