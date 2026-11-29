"""(L-363) An ``owner/name`` lock is one lock whatever folder a server starts in.

``process_locks._path_hash`` resolved every target as a filesystem path, and
the index-write callers pass the relative slug ``f"{owner}/{name}"``, so the
lock file's name depended on the process's working directory. Two servers
started in different folders took two different files and did not exclude
each other's index writes. Found by the review of Pro PR #4
(REVIEW-pro4-2026-11-28, "Follow-up outside this PR"): a parent in folder A
held ``indexwrite`` for ``local/myrepo-abc123``, a child in folder A was
refused, and a child in folder B acquired it on a file with another name.

The fix (ruled "dual lock") takes two files for a relative target, in a fixed
order: the legacy cwd-resolved name, which an older server in the same folder
still reads, then a name keyed on the storage path and the target alone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from jcodemunch_mcp.storage import process_locks

SRC = str(Path(process_locks.__file__).resolve().parents[2])
SLUG = "local/myrepo-abc123"
SCOPE = "indexwrite"

CHILD = (
    "import sys\n"
    "from jcodemunch_mcp.storage import process_locks as p\n"
    "scope, target, store, mode = sys.argv[1:5]\n"
    "if mode == 'acquire':\n"
    "    got = p.acquire(scope, target, store)\n"
    "    print('ACQUIRED' if got else 'REFUSED')\n"
    "    if got:\n"
    "        p.release(scope, target, store)\n"
    "else:\n"
    "    h = p.inspect(scope, target, store)\n"
    "    print('NONE' if h is None else f'HELD {h.pid}')\n"
)


def _child(cwd: Path, store: Path, mode: str = "acquire", target: str = SLUG) -> str:
    env = dict(os.environ, PYTHONPATH=SRC)
    r = subprocess.run(
        [sys.executable, "-c", CHILD, SCOPE, target, str(store), mode],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip().splitlines()[-1]


def _folders(tmp_path: Path) -> tuple[Path, Path, Path]:
    a, b, store = tmp_path / "folder_a", tmp_path / "folder_b", tmp_path / "store"
    for d in (a, b, store):
        d.mkdir()
    return a, b, store


def test_a_server_in_another_folder_is_refused(tmp_path, monkeypatch):
    # The review's two-folder repro.
    a, b, store = _folders(tmp_path)
    monkeypatch.chdir(a)
    assert process_locks.acquire(SCOPE, SLUG, str(store))
    ours = sorted(p.name for p in store.glob("*.lock"))
    try:
        assert _child(a, store) == "REFUSED"
        assert _child(b, store) == "REFUSED"
        # The folder-B child took its own legacy name before it was refused
        # on the shared one; a refused caller must hold nothing afterwards.
        assert sorted(p.name for p in store.glob("*.lock")) == ours
    finally:
        process_locks.release(SCOPE, SLUG, str(store))
    assert _child(b, store) == "ACQUIRED"


def test_a_holder_is_seen_from_another_folder(tmp_path, monkeypatch):
    a, b, store = _folders(tmp_path)
    monkeypatch.chdir(a)
    assert process_locks.acquire(SCOPE, SLUG, str(store))
    try:
        assert _child(b, store, mode="inspect") == f"HELD {os.getpid()}"
        assert process_locks.inspect(SCOPE, SLUG, str(store)) is not None
    finally:
        process_locks.release(SCOPE, SLUG, str(store))
    assert _child(b, store, mode="inspect") == "NONE"


def test_the_legacy_name_is_still_taken_for_an_older_server(tmp_path, monkeypatch):
    # An older server in the same folder reads only the cwd-resolved name, so
    # a new holder must keep that file, naming itself, for the whole hold.
    a, _, store = _folders(tmp_path)
    monkeypatch.chdir(a)
    legacy = process_locks.lock_path(SCOPE, SLUG, str(store))
    assert process_locks.acquire(SCOPE, SLUG, str(store))
    try:
        assert legacy.exists()
        assert json.loads(legacy.read_text(encoding="utf-8"))["pid"] == os.getpid()
    finally:
        process_locks.release(SCOPE, SLUG, str(store))
    assert not legacy.exists()
    assert list(store.glob("*.lock")) == []


def test_an_older_servers_legacy_lock_refuses_a_new_one(tmp_path, monkeypatch):
    # An older server in folder A holds only the cwd-resolved file. A new
    # server started in folder A must not take the lock beside it, and must
    # leave nothing behind when it is refused.
    a, _, store = _folders(tmp_path)
    holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    try:
        create_time = process_locks._process_create_time(holder.pid)
        monkeypatch.chdir(a)
        legacy = process_locks.lock_path(SCOPE, SLUG, str(store))
        legacy.write_text(json.dumps({
            "scope": SCOPE, "target": SLUG, "pid": holder.pid,
            "client_id": "older-server", "started_at": "2026-11-28T00:00:00+00:00",
            "create_time": create_time,
        }), encoding="utf-8")
        assert _child(a, store) == "REFUSED"
        assert sorted(p.name for p in store.glob("*.lock")) == [legacy.name]
    finally:
        holder.kill()
        holder.wait()


def test_an_absolute_target_takes_one_file(tmp_path, monkeypatch):
    # A watcher target is a folder: its resolved name already ignores the
    # working directory, so it needs no second file.
    a, _, store = _folders(tmp_path)
    monkeypatch.chdir(a)
    target = str(tmp_path / "some_repo")
    assert process_locks.acquire("watcher", target, str(store))
    try:
        assert [p.name for p in store.glob("*.lock")] == [
            process_locks.lock_path("watcher", target, str(store)).name
        ]
    finally:
        process_locks.release("watcher", target, str(store))
