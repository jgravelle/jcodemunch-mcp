"""The snapshot of a dependency holds files of the package, whatever is swapped in meanwhile.

`_copy_snapshot` checked a path and then copied the path. A program that put a
link there in between had a file from outside the package copied into the
index. ⚠ The swap runs at one fixed place, right before the file is opened: a
race that is only likely would pass against the defect.
"""

import errno
import os
import sys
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


def test_a_folder_swapped_back_before_the_check_brings_nothing_in(package, tmp_path, monkeypatch):
    """The path means the outside file at the open and at the look-up, and is right again between."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "module.py").write_text("OUTSIDE = 1\n", encoding="utf-8")
    victim = package / "module.py"
    real_open, real_stat, asked = os.open, os.stat, []

    def opening(path, *args, **kwargs):
        return real_open(outside / "module.py" if Path(path) == victim else path, *args, **kwargs)

    def looking(path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == victim and sys._getframe(1).f_code.co_name == "_copy_checked":
            asked.append(1)
            path = outside / "module.py"
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(index_dependency.os, "open", opening)
    monkeypatch.setattr(index_dependency.os, "stat", looking)
    got = index_dependency._copy_snapshot(package, tmp_path / "out", 10)
    monkeypatch.undo()
    assert _copied(tmp_path / "out") == {"other.py": "y = 2\n"}
    assert got["skipped"] == {"changed_during_copy": 1}


def test_an_open_file_gives_its_own_name(package, monkeypatch):
    with open(package / "module.py", "rb") as f:
        name = index_dependency._opened_name(f.fileno())
    assert name is not None and Path(name) == Path(os.path.realpath(package / "module.py"))


def test_without_that_name_the_path_must_still_lead_to_the_file(package, tmp_path, monkeypatch):
    monkeypatch.setattr(index_dependency, "_opened_name", lambda _fd: None)
    got = index_dependency._copy_snapshot(package, tmp_path / "plain", 10)
    assert got["files_copied"] == 2 and got["skipped"] == {}
    victim, real = package / "module.py", os.open
    monkeypatch.setattr(
        index_dependency.os, "open",
        lambda path, *a, **k: real(tmp_path / "private.py" if Path(path) == victim else path, *a, **k),
    )
    got = index_dependency._copy_snapshot(package, tmp_path / "out", 10)
    assert got["skipped"] == {"changed_during_copy": 1} and "module.py" not in _copied(tmp_path / "out")


@pytest.mark.parametrize("answer", ["disk", "link"])
def test_a_name_in_other_letters_or_of_a_linked_copy_is_still_the_package(package, tmp_path, monkeypatch, answer):
    """macOS: `realpath` keeps the letters it was given and the open file has the
    disk's; a file with two names can answer with the one outside the package."""
    (tmp_path / "cache").mkdir()
    os.link(package / "module.py", tmp_path / "cache" / "module.py")
    inside = str(package).upper() if answer == "disk" else str(tmp_path / "cache")
    if answer == "disk":
        # `is_relative_to` ignores letters on Windows and `below_on_disk` needs a
        # disk that does: the comparison is made strict and the disk's answer given.
        strict = type(package)
        real_check = strict.is_relative_to
        monkeypatch.setattr(strict, "is_relative_to", lambda self, other: str(self).startswith(str(other)) and real_check(self, other))
        monkeypatch.setattr(
            index_dependency, "below_on_disk",
            lambda path, root: os.path.relpath(path, inside) if path.startswith(inside) and root == os.path.realpath(package) else None,
        )
    names = iter(["module.py", "other.py"])
    monkeypatch.setattr(index_dependency, "_opened_name", lambda _fd: os.path.join(inside, next(names)))
    if answer == "link":
        os.link(package / "other.py", tmp_path / "cache" / "other.py")
    got = index_dependency._copy_snapshot(package, tmp_path / "out", 10)
    assert (got["files_copied"], got["skipped"]) == (2, {})


@pytest.mark.parametrize("code", [errno.ELOOP, errno.ENOENT])
def test_a_file_that_is_a_link_or_gone_by_now_is_named_as_changed(package, tmp_path, monkeypatch, code):
    """ELOOP is what POSIX answers when `O_NOFOLLOW` meets a link."""
    victim, real = package / "module.py", os.open

    def opening(path, *args, **kwargs):
        if Path(path) == victim:
            raise OSError(code, os.strerror(code))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(index_dependency.os, "open", opening)
    got = index_dependency._copy_snapshot(package, tmp_path / "out", 10)
    assert got["skipped"] == {"changed_during_copy": 1}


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
