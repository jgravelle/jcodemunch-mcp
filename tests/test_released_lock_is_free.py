"""A released lock is free, even if a reader had its file open at the release (#1794).

Reported by @MariusAdrian88 with a reproduction and a patch; the tests marked
"from #1794" are theirs, the rest pin what review added: the reclaim acts only on
this process's own file, re-reads it under the guard, and forgets its records
in a forked child; a release waits a bounded time; and the lock stays usable
when two threads or two processes compete for it.
"""
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from jcodemunch_mcp.storage import process_locks as pl

LOCK = ("indexwrite", "owner/name")
@pytest.fixture(autouse=True)
def _fresh_records():
    # getattr: the red run on the unfixed tree must fail on the behaviour, not here.
    for name in ("_written", "_unremoved"):
        getattr(pl, name, {}).clear()
    yield
    for name in ("_written", "_unremoved"):
        getattr(pl, name, {}).clear()


@pytest.fixture
def refused(monkeypatch):
    """Paths whose delete is refused the way Windows refuses it while a reader has
    the file open (WinError 32), so the retry and the reclaim run on every system.

    The retry runs only where a delete can be refused this way, so
    ``release_as_windows`` turns on that one decision for one release. It never
    patches ``sys.platform``, which also changes how a lock's path is hashed.
    ``tries`` counts the refused deletes, so a test can show the file it means
    to refuse is the one the release tried to delete.
    """
    refusals = Refusals()
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if str(self) in refusals.paths:
            refusals.tries[str(self)] += 1
            raise PermissionError(13, "simulated: a reader has the file open", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    return refusals


class Refusals:
    def __init__(self) -> None:
        self.paths: set[str] = set()
        self.tries: Counter[str] = Counter()

    def retried_each(self) -> bool:
        """Every refused path was tried more than once, so the retry ran on it."""
        return bool(self.paths) and all(self.tries[p] >= 2 for p in self.paths)

    def tried_each(self) -> bool:
        """Every refused path was tried, and the retry ran on at least one."""
        tried = all(self.tries[p] >= 1 for p in self.paths)
        return bool(self.paths) and tried and sum(self.tries.values()) > len(self.paths)


def release_as_windows(monkeypatch, root: str) -> float:
    """``pl.release`` with the Windows retry decision on; returns the seconds it took."""
    monkeypatch.setattr(pl, "_DELETE_REFUSED_WHILE_OPEN", True)
    try:
        started = time.monotonic()
        pl.release(*LOCK, root)
        return time.monotonic() - started
    finally:
        monkeypatch.setattr(pl, "_DELETE_REFUSED_WHILE_OPEN", sys.platform == "win32")


def test_release_waits_for_a_reader_to_close_the_file(tmp_path):
    """From #1794. A real reader: on Windows the delete is refused until it closes;
    elsewhere the delete succeeds at once. Either way nothing is left behind."""
    root = str(tmp_path)
    assert pl.acquire(*LOCK, root)
    reader = open(pl.lock_path(*LOCK, root), encoding="utf-8")
    timer = threading.Timer(0.2, reader.close)
    timer.start()
    pl.release(*LOCK, root)
    timer.join()
    assert list(tmp_path.glob("*.lock")) == []


def test_a_real_reader_held_past_the_wait_leaves_the_lock_free(tmp_path):
    """The reported fault with a real reader, no fake: it keeps the file open for
    the whole release. On Windows the delete is refused past the wait and the
    leftover is reclaimed; elsewhere the delete succeeds. Either way the next
    acquire gets the lock and a real hold is still refused."""
    root = str(tmp_path)
    assert pl.acquire(*LOCK, root)
    with open(pl.lock_path(*LOCK, root), encoding="utf-8"):
        pl.release(*LOCK, root)
    assert pl.acquire(*LOCK, root)
    assert not pl.acquire(*LOCK, root)
    pl.release(*LOCK, root)
    assert list(tmp_path.glob("*.lock")) == []


def test_a_lock_file_that_outlived_its_release_is_reclaimed(tmp_path, monkeypatch, refused):
    """From #1794, without shortening the retry: the delete is refused for all of it."""
    root = str(tmp_path)
    assert pl.acquire(*LOCK, root)
    refused.paths.add(str(pl.lock_path(*LOCK, root)))
    elapsed = release_as_windows(monkeypatch, root)
    assert refused.retried_each(), refused.tries
    # The release gives up after a bounded wait: the watcher releases its lock
    # on the event loop, so a long wait there would stall every tool call.
    assert elapsed < pl._UNLINK_RETRY_SECONDS + 1.0
    assert pl.lock_path(*LOCK, root).exists()  # the refused file is still there
    refused.paths.clear()
    assert pl.acquire(*LOCK, root)
    assert not pl.acquire(*LOCK, root)  # a real hold is never reclaimed
    pl.release(*LOCK, root)
    assert list(tmp_path.glob("*.lock")) == []


def test_one_release_waits_once_for_both_files(tmp_path, monkeypatch, refused):
    """A release covers two files; the wait is shared, not paid once per file."""
    monkeypatch.setattr(pl, "_UNLINK_RETRY_SECONDS", 1.0)
    root = str(tmp_path)
    assert pl.acquire(*LOCK, root)
    second = pl.target_lock_path(*LOCK, root)
    refused.paths.update({str(pl.lock_path(*LOCK, root)), str(second)})
    elapsed = release_as_windows(monkeypatch, root)
    # The shared wait is spent on the first file, so the second is tried once.
    assert refused.tried_each(), refused.tries
    assert 0.9 <= elapsed < 1.8, elapsed  # one wait, not one per file
    refused.paths.clear()
    assert pl.acquire(*LOCK, root)
    pl.release(*LOCK, root)
    assert list(tmp_path.glob("*.lock")) == []


def test_a_release_on_the_event_loop_waits_only_briefly(tmp_path, monkeypatch, refused):
    """The watcher releases on the loop; a long wait there stalls every tool call."""
    import asyncio

    monkeypatch.setattr(pl, "_UNLINK_RETRY_SECONDS", 5.0)
    root = str(tmp_path)
    assert pl.acquire(*LOCK, root)
    refused.paths.add(str(pl.lock_path(*LOCK, root)))

    async def release_on_loop():
        return release_as_windows(monkeypatch, root)

    elapsed = asyncio.run(release_on_loop())
    assert elapsed < 1.0
    assert refused.retried_each(), refused.tries
    refused.paths.clear()
    assert pl.acquire(*LOCK, root)  # the leftover is reclaimed
    pl.release(*LOCK, root)


def test_on_event_loop_is_true_only_inside_a_running_loop():
    import asyncio

    async def inside():
        return pl._on_event_loop()

    assert pl._on_event_loop() is False
    assert asyncio.run(inside()) is True


def test_acquire_that_raises_holds_nothing(tmp_path, monkeypatch):
    """From #1794."""
    real = pl._acquire_file

    def second_raises(scope, target, lock_fp, fd_key):
        if len(fd_key) == 3:
            raise RuntimeError("second file")
        return real(scope, target, lock_fp, fd_key)

    monkeypatch.setattr(pl, "_acquire_file", second_raises)
    with pytest.raises(RuntimeError):
        pl.acquire(*LOCK, str(tmp_path))
    assert list(tmp_path.glob("*.lock")) == []


def test_creation_time_does_not_use_the_shared_kernel32(monkeypatch):
    """From #1794: another thread's argtypes on the shared kernel32 cannot break it.

    Off Windows there is no kernel32: the private one refuses, and the creation
    time still comes from the platform's own source.
    """
    if sys.platform != "win32":
        with pytest.raises(OSError):
            pl._private_kernel32()
        assert pl._process_create_time(os.getpid()) is not None
        return
    import ctypes

    shared = ctypes.windll.kernel32.GetProcessTimes
    monkeypatch.setattr(shared, "argtypes", [ctypes.c_void_p] * 5)
    before = shared.argtypes
    assert pl._process_create_time(os.getpid()) is not None
    assert shared.argtypes == before


def _leftover(tmp_path: Path, pid: int) -> tuple[Path, str]:
    """A lock file as a failed release leaves it, recorded as unremoved."""
    lock_fp = pl.lock_path(*LOCK, str(tmp_path))
    text = json.dumps({
        "scope": LOCK[0], "target": LOCK[1], "pid": pid, "client_id": "test",
        "started_at": "2026-12-23T00:00:00+00:00",
        "create_time": pl._process_create_time(pid),
    })
    lock_fp.write_text(text, encoding="utf-8")
    pl._unremoved.add((str(lock_fp), text))
    return lock_fp, text


def test_a_record_naming_another_process_is_never_reclaimed(tmp_path):
    """A forked child inherits the parent's record; it must not delete the parent's file."""
    parent = os.getppid()
    lock_fp, text = _leftover(tmp_path, parent)
    assert pl._remove_unremoved(lock_fp, text) is False
    assert lock_fp.read_text(encoding="utf-8") == text


def test_the_reclaim_rereads_the_file_under_its_guard(tmp_path):
    """A file replaced after the caller read it is not the one the record names."""
    lock_fp, text = _leftover(tmp_path, os.getpid())
    newer = text.replace("2026-12-23T00:00:00", "2026-12-23T00:00:01")
    lock_fp.write_text(newer, encoding="utf-8")
    assert pl._remove_unremoved(lock_fp, text) is False
    assert lock_fp.read_text(encoding="utf-8") == newer


def test_the_reclaim_removes_this_process_file(tmp_path):
    lock_fp, text = _leftover(tmp_path, os.getpid())
    assert pl._remove_unremoved(lock_fp, text) is True
    assert not lock_fp.exists()
    assert (str(lock_fp), text) not in pl._unremoved


def test_both_files_of_one_hold_are_reclaimed_when_their_text_is_the_same(tmp_path):
    """The two files of one hold often carry identical text; one record must not cover both."""
    root = str(tmp_path)
    first, text = _leftover(tmp_path, os.getpid())
    second = pl.target_lock_path(*LOCK, root)
    assert second is not None
    second.write_text(text, encoding="utf-8")
    pl._unremoved.add((str(second), text))
    assert pl.acquire(*LOCK, root)
    pl.release(*LOCK, root)
    assert list(tmp_path.glob("*.lock")) == []


def test_a_record_for_one_path_does_not_approve_the_other(tmp_path):
    root = str(tmp_path)
    first, text = _leftover(tmp_path, os.getpid())
    second = pl.target_lock_path(*LOCK, root)
    second.write_text(text, encoding="utf-8")
    assert pl._remove_unremoved(second, text) is False
    assert second.read_text(encoding="utf-8") == text


def test_a_forked_child_starts_with_no_records(tmp_path):
    """Where fork exists, a real child; elsewhere the after-fork hook itself."""
    pl._unremoved.add(("a parent path", "a parent record"))
    pl._written["a parent path"] = "a parent text"
    if not hasattr(os, "fork"):
        pl._forget_records_in_child()
        assert not pl._unremoved and not pl._written
        return
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os.close(r)
        os.write(w, b"%d" % (len(pl._unremoved) + len(pl._written)))
        os._exit(0)
    os.close(w)
    count = os.read(r, 16)
    os.close(r)
    os.waitpid(pid, 0)
    assert count == b"0"


def _compete(root: str, seconds: float) -> tuple[int, dict]:
    taken: list[int] = []
    errors: dict[str, int] = {}
    end = time.monotonic() + seconds

    def work():
        while time.monotonic() < end:
            try:
                with pl.held(*LOCK, root, wait_seconds=2.0) as got:
                    if got:
                        taken.append(1)
                        time.sleep(0.002)
            except Exception as e:  # pragma: no cover - the failure being tested
                errors[type(e).__name__] = errors.get(type(e).__name__, 0) + 1

    threads = [threading.Thread(target=work) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return len(taken), errors


def test_two_threads_keep_taking_the_lock(tmp_path):
    """From the #1794 reproduction: before the fix, 1 lock in 5 s and a lock left behind."""
    root = str(tmp_path)
    taken, errors = _compete(root, 2.0)
    assert errors == {}
    assert taken > 10
    assert pl.acquire(*LOCK, root)
    pl.release(*LOCK, root)


_WORKER = textwrap.dedent(
    """
    import sys, time
    from jcodemunch_mcp.storage import process_locks as pl
    root, seconds = sys.argv[1], float(sys.argv[2])
    end = time.monotonic() + seconds
    taken = 0
    while time.monotonic() < end:
        with pl.held("indexwrite", "owner/name", root, wait_seconds=2.0) as got:
            if got:
                taken += 1
                time.sleep(0.002)
    print(taken)
    """
)


def test_two_processes_keep_taking_the_lock(tmp_path):
    """From the #1794 report: two processes saw 1 lock in 5 s and a file left behind."""
    root = str(tmp_path / "store")
    os.makedirs(root)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _WORKER, root, "3"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
        )
        for _ in range(2)
    ]
    counts = []
    for p in procs:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        counts.append(int(out.strip()))
    # The total, not each share: a process that re-takes the lock at once can
    # starve the one polling every 0.5 s, which is fairness, not this defect.
    # Before the fix the two together took 2 (one each) and left a file behind.
    assert sum(counts) > 10, counts
    assert pl.acquire(*LOCK, root)
    pl.release(*LOCK, root)
    assert [f.name for f in Path(root).glob("*.lock")] == []
