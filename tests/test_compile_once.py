"""The workers compile the test files once between them, and never leave a stale one.

`compile_once.py` uses functions of pytest that are not public. If a new pytest
changes them, the suite still runs as it did before, only slower, and
`test_pytest_uses_what_was_compiled_ahead` fails here to say so.
"""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from tests import compile_once as once

rewrite = pytest.importorskip("_pytest.assertion.rewrite")
PASSING = "def test_one():\n    assert 1 == 1\n"


@pytest.fixture(autouse=True)
def _compiled_files_are_written(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)


def _worker(args, folder, real, number=0, count=1):
    return types.SimpleNamespace(
        workerinput={"workerid": f"gw{number}", "workercount": count},
        args=args, invocation_params=types.SimpleNamespace(dir=folder), stash=real.stash, getini=real.getini,
    )


def _compiled(fn: Path):
    return rewrite._read_pyc(fn, rewrite.get_cache_dir(fn) / (fn.name[:-3] + rewrite.PYC_TAIL))


def _files(folder: Path, count=7) -> list[Path]:
    for i in range(count):
        (folder / f"test_f{i}.py").write_text(PASSING + "# pad\n" * i, encoding="utf-8")
    return sorted(folder.glob("test_*.py"))


@pytest.mark.parametrize("workers", [1, 2, 4, 9])
def test_every_file_is_in_exactly_one_share(tmp_path, workers):
    files = _files(tmp_path)
    shares = [once.share(files, k, workers) for k in range(workers)]
    assert sorted(f for s in shares for f in s) == files


def test_the_files_are_those_pytest_was_asked_for(tmp_path):
    files = _files(tmp_path)
    (tmp_path / "helper.py").write_text("", encoding="utf-8")
    assert once.files_asked_for(["."], tmp_path) == files
    assert once.files_asked_for(["test_f2.py::test_one", "test_f2.py"], tmp_path) == [files[2]]
    assert once.files_asked_for(["gone.py"], tmp_path) == []


def test_the_workers_together_compile_everything_once(tmp_path, pytestconfig):
    files = _files(tmp_path)
    did = [once.compile_my_share(_worker(["."], tmp_path, pytestconfig, k, 3)) for k in range(3)]
    assert sum(did) == len(files) and all(did)
    assert all(_compiled(f) for f in files)
    again = [once.compile_my_share(_worker(["."], tmp_path, pytestconfig, k, 3)) for k in range(3)]
    assert again == [0, 0, 0]


def test_pytest_uses_what_was_compiled_ahead(tmp_path, pytestconfig):
    """The text of an assert reaches the report through the compiled file: a marker
    put into that file, and not into the source, shows that pytest read it."""
    fn = tmp_path / "test_marked.py"
    fn.write_text("def test_one():\n    assert 'aaaa' == 'b'\n", encoding="utf-8")
    assert once.compile_files([fn], pytestconfig) == 1
    stored = next((tmp_path / "__pycache__").glob("test_marked*"))
    data = stored.read_bytes()
    assert b"aaaa" in data
    stored.write_bytes(data.replace(b"aaaa", b"zzzz"))
    assert "zzzz" in _run(tmp_path)


@pytest.mark.parametrize("same_size", [False, True])
def test_a_file_changed_after_it_was_compiled_is_compiled_again(tmp_path, pytestconfig, same_size):
    fn = tmp_path / "test_changed.py"
    fn.write_text(PASSING, encoding="utf-8")
    assert once.compile_files([fn], pytestconfig) == 1
    before = fn.stat()
    fn.write_text(PASSING.replace("1 == 1", "1 == 2" if same_size else "1 == 20"), encoding="utf-8")
    assert (fn.stat().st_size == before.st_size) is same_size
    when = before.st_mtime + (2 if same_size else 0)
    os.utime(fn, (when, when))
    assert _compiled(fn) is None
    assert "1 failed" in _run(tmp_path)


def test_a_file_changed_while_it_is_compiled_is_not_taken_for_current(tmp_path, pytestconfig, monkeypatch):
    fn = tmp_path / "test_during.py"
    fn.write_text(PASSING, encoding="utf-8")
    real = rewrite.rewrite_asserts

    def slow(*args, **kwargs):
        fn.write_text(PASSING + "# more\n", encoding="utf-8")
        return real(*args, **kwargs)

    monkeypatch.setattr(rewrite, "rewrite_asserts", slow)
    once.compile_files([fn], pytestconfig)
    assert _compiled(fn) is None


@pytest.mark.parametrize("missing", ["_read_pyc", "_rewrite_test", "_write_pyc", "PYC_TAIL", "assertstate_key"])
def test_a_pytest_without_these_functions_runs_as_before(tmp_path, pytestconfig, monkeypatch, caplog, missing):
    files = _files(tmp_path, 1)
    monkeypatch.delattr(rewrite, missing)
    assert once.compile_my_share(_worker(["."], tmp_path, pytestconfig)) is None
    assert "not compiled ahead" in caplog.text
    assert not list(files[0].parent.glob("__pycache__/*.pyc"))


def test_a_file_that_does_not_parse_is_left_to_pytest(tmp_path, pytestconfig):
    good, bad = _files(tmp_path, 1)[0], tmp_path / "test_bad.py"
    bad.write_text("def broken(:\n", encoding="utf-8")
    assert once.compile_files([bad, good], pytestconfig) == 1
    assert _compiled(good) and "SyntaxError" in _run(tmp_path)


def test_a_file_with_a_warning_is_left_to_pytest_which_shows_it(tmp_path, pytestconfig):
    fn = tmp_path / "test_warns.py"
    fn.write_text("def test_one():\n    assert (1, 'always true')\n", encoding="utf-8")
    assert once.compile_files([fn], pytestconfig) == 0
    assert "assertion is always true" in _run(tmp_path)


def test_nothing_is_written_where_python_must_not_or_outside_a_worker(tmp_path, pytestconfig, monkeypatch):
    _files(tmp_path)
    alone = types.SimpleNamespace(args=["."], stash=pytestconfig.stash)
    assert once.compile_my_share(alone) is None
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    assert once.compile_my_share(_worker(["."], tmp_path, pytestconfig)) == 0
    assert not (tmp_path / "__pycache__").exists()


def _run(folder: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist", "--rootdir", str(folder), str(folder)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, cwd=folder, timeout=120,
    )
    return done.stdout + done.stderr
