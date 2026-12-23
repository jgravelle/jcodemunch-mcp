"""Process-level coordination locks for multi-agent shared-index workflows.

When multiple MCP-server processes (Claude Code + Cursor + Codex + ...) share
the same on-disk index, they must coordinate so that:

* Only one process indexes a given repo at a time (otherwise two save_index
  calls race the SQLite write).
* Only one process actively watches a given repo (otherwise duplicate reindex
  storms on every file change).
* Other processes can *see* who currently holds each lock — `get_watch_status`
  surfaces holder identity (pid, client_id, started_at, age) so agents know a
  parallel session is live.

This module promotes the lock helpers originally written for watcher.py into a
generic primitive reusable from any code path that needs per-repo
single-writer coordination.

Semantics (same as the original watcher lock, deliberately preserved):

* Atomic ``os.O_CREAT | os.O_EXCL`` creation eliminates the TOCTOU race
  window of "check then write."
* On Unix, layered ``fcntl.flock(LOCK_EX | LOCK_NB)`` adds OS-level advisory
  locking — if the holder dies, the OS releases the lock automatically.
* Cross-platform stale-lock recovery via PID liveness check: if the lock
  metadata names a PID that no longer exists, the lock is reclaimed.
* Lock metadata is human-readable JSON; readers can ``inspect`` a lock
  without acquiring it (used by `get_watch_status`).

Read-only query paths (load_index, search, find_references, ...) never touch
these locks — SQLite WAL handles concurrent reads natively.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from .sqlite_store import _default_base_path

logger = logging.getLogger(__name__)

# fcntl is Unix-only. On Windows we rely on the atomic O_EXCL guarantee.
try:
    import fcntl
except ImportError:
    fcntl = None

#: A wait past this many seconds is a user-visible stall, not a debug detail,
#: so it is logged at WARNING with the holder NAMED. Chosen because a
#: single-file reindex should never queue: #557 measured `save=9.906s` on a
#: one-file change, where a contended lock and a slow write are
#: indistinguishable from the caller's side.
_SLOW_WAIT_SECONDS = 1.0

# Module-level registry of open file descriptors held for Unix flock. Keyed by
# (scope, target) so the same process can hold an index_write lock on a repo
# while another thread holds the watcher lock; a relative target's second,
# cwd-independent file is keyed (scope, target, "target") (L-363).
_held_fds: dict[tuple[str, ...], int] = {}

#: How long a release retries a delete that Windows refuses because a reader
#: has the lock file open (WinError 32; #1794). A reader holds it for one
#: ``read_text``, so the retry normally ends within milliseconds. A file that
#: outlives the wait is recorded in ``_unremoved`` and reclaimed by this
#: process's next acquire. ⚠ The watcher releases its lock ON THE EVENT LOOP,
#: where every second here is a second no tool call is answered, so a release
#: there waits ``_UNLINK_RETRY_SECONDS_ON_LOOP`` instead.
_UNLINK_RETRY_SECONDS = 0.5

#: The same retry for a release made ON an event loop's thread. Long enough for
#: an ordinary reader to finish its read; a longer holder (a virus scanner) is
#: left to ``_unremoved``. Skipping the retry there entirely would turn every
#: brief collision on a watcher release into a lock no other server can take
#: over until this process exits.
_UNLINK_RETRY_SECONDS_ON_LOOP = 0.05
# Only Windows refuses to delete a file a reader holds open, so only there is a
# refused delete worth waiting out. A name of its own, not ``sys.platform``
# read in place: a test that patches the platform also changes how
# ``_path_hash`` spells a lock's path, and then releases a file it never made.
_DELETE_REFUSED_WHILE_OPEN = sys.platform == "win32"


def _on_event_loop() -> bool:
    """True when this thread is running an asyncio event loop."""
    asyncio = sys.modules.get("asyncio")
    if asyncio is None:
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True

# The text this process wrote to each lock file it holds, keyed by path.
_written: dict[str, str] = {}

# Each lock file this process released but could not delete, as (path, text)
# (#1794). Such a file names this live PID, so every other process and thread
# reads it as held; only this record shows that nobody holds it. ⚠⚠ Keyed by
# PATH as well as text: the two files of one hold often carry identical text,
# and a set of texts kept one record for both, so reclaiming one left the
# other held for the rest of the process.
_unremoved: set[tuple[str, str]] = set()
_unremoved_guard = threading.Lock()


def _forget_records_in_child() -> None:
    """A forked child holds none of its parent's locks, so it keeps no records.

    ⚠⚠ An inherited ``_unremoved`` would let the child delete a file the parent
    then reclaimed and re-took. ``_remove_unremoved`` also refuses any file
    that does not name this PID; this clears the records and a guard another
    thread may have held at the fork.
    """
    global _unremoved_guard
    _written.clear()
    _unremoved.clear()
    _unremoved_guard = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_records_in_child)


def _client_id() -> str:
    """Best-effort identification of which agent runtime spawned us.

    Read JCODEMUNCH_CLIENT_ID if set (the explicit, documented path). Fall
    back to the basename of sys.argv[0] (catches `claude`, `cursor`, `codex`
    when they exec our entry point). Return "unknown" if neither produces
    anything meaningful — better than guessing wrong.
    """
    explicit = os.environ.get("JCODEMUNCH_CLIENT_ID", "").strip()
    if explicit:
        return explicit
    try:
        arg0 = (sys.argv[0] or "").strip()
        if arg0:
            return Path(arg0).name or "unknown"
    except Exception:
        pass
    return "unknown"


def _path_hash(target: str) -> str:
    """Return a stable 12-char hash of a normalized target identifier.

    Used to derive lock filenames from arbitrary repo identifiers (filesystem
    paths, owner/name slugs). Normalizing on Windows means C:\\Foo and c:\\foo
    map to the same lock.
    """
    resolved = target
    try:
        as_path = Path(target).resolve()
        resolved = str(as_path)
    except (OSError, ValueError):
        pass
    if sys.platform == "win32":
        resolved = resolved.lower()
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]


def _lock_dir(storage_path: Optional[str]) -> Path:
    """Return the directory for lock files, creating it if needed."""
    base = Path(storage_path) if storage_path else _default_base_path()
    base.mkdir(parents=True, exist_ok=True)
    return base


def lock_path(scope: str, target: str, storage_path: Optional[str]) -> Path:
    """Compute the lock file path for a (scope, target) pair.

    scope: short verb identifying the lock category (e.g. "watcher",
        "indexwrite"). Two locks with different scopes on the same target do
        not block each other.
    target: the repo identifier — a filesystem path for watcher locks, an
        "owner/name" slug for index-write locks.
    """
    safe_scope = scope.replace("/", "_").replace("\\", "_")
    return _lock_dir(storage_path) / f"_{safe_scope}_{_path_hash(target)}.lock"


def target_lock_path(scope: str, target: str, storage_path: Optional[str]) -> Optional[Path]:
    """The cwd-independent lock file for a relative target, or None (L-363).

    ⚠⚠ ``lock_path`` resolves its target as a filesystem path, so a relative
    target such as the index-write slug ``owner/name`` named a different file
    in every working directory, and two servers started in different folders
    did not exclude each other. This name hashes the target as written, in
    the storage directory, so every process sharing a store agrees on it.

    ⚠ It is a SECOND file, never a replacement: an older server reads only
    the ``lock_path`` name, so a new holder keeps that file too and a new and
    an old server in the same folder still exclude each other. Dropping the
    legacy name is undecided (LEDGER L-364).

    An absolute target (a watcher folder) already names one file from any
    working directory, so it gets None and takes one file as before.
    """
    if not target or Path(target).is_absolute():
        return None
    safe_scope = scope.replace("/", "_").replace("\\", "_")
    digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:12]
    return _lock_dir(storage_path) / f"_{safe_scope}_t_{digest}.lock"


@dataclass(frozen=True)
class LockHolder:
    """Metadata about the process currently holding a lock."""

    scope: str
    target: str
    pid: int
    client_id: str
    started_at: str
    lock_path: str

    def age_seconds(self) -> Optional[float]:
        """Best-effort age (seconds since started_at). None if unparseable."""
        try:
            started = datetime.fromisoformat(self.started_at.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            return max(0.0, (now - started).total_seconds())
        except (ValueError, TypeError):
            return None

    def as_dict(self) -> dict:
        d = {
            "scope": self.scope,
            "target": self.target,
            "pid": self.pid,
            "client_id": self.client_id,
            "started_at": self.started_at,
            "lock_path": self.lock_path,
        }
        age = self.age_seconds()
        if age is not None:
            d["age_seconds"] = round(age, 1)
        return d


_STILL_ACTIVE = 259


def _is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID is running.

    ⚠ Windows: a successful ``OpenProcess`` does NOT mean the process is alive.
    While any handle to it remains open, the PID stays queryable after exit, and
    the parent that spawned it normally holds exactly such a handle. So a
    crashed server read as alive, which made its lock file look permanently held
    (``inspect`` treats a dead holder as stale and ignorable) and inflated the
    process-registry sprawl count with processes whose memory was already freed.
    ``GetExitCodeProcess`` is the authoritative check: anything other than
    ``STILL_ACTIVE`` means it has exited.

    ⚠ ``argtypes``/``restype`` are REQUIRED, not decoration. ``OpenProcess``
    returns a pointer-sized HANDLE and ctypes defaults the return type to
    ``c_int``, which truncates it on 64-bit — the same trap already documented
    for ``GetProcessTimes`` in ``runtime_identity``. A truncated handle is then
    closed by ``CloseHandle``, which is at best a no-op on the wrong value.
    """
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                # Cannot determine: fall back to "the handle opened", the old
                # behavior, rather than declaring a possibly-live process dead.
                return True
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except (OSError, ProcessLookupError):
            return False
        # A zombie answers signal 0 but holds no memory. Reap-state is only
        # visible for our own children, so this is best effort by design.
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                fields = fh.read().rsplit(b")", 1)[-1].split()
            if fields and fields[0] == b"Z":
                return False
        except (OSError, IndexError):
            pass
        return True


# FILETIME epoch (1601-01-01) to Unix epoch (1970-01-01), in seconds.
_FILETIME_EPOCH_DELTA = 11644473600


# struct proc_bsdinfo (<sys/proc_info.h>): twelve uint32 fields, comm[16],
# name[32], five uint32 and one int32, then pbi_start_tvsec and
# pbi_start_tvusec as uint64. 136 bytes; the start sits at offset 120.
_PROC_PIDTBSDINFO = 3
_PROC_BSDINFO_SIZE = 136
_BSDINFO_PID_OFFSET = 12
_BSDINFO_START_OFFSET = 120


def _parse_proc_bsdinfo(buf: bytes, pid: int) -> Optional[float]:
    """The start time in a ``proc_bsdinfo`` record as epoch seconds, or None.

    None for a short record, a record for another PID, or a zero start: each is
    UNKNOWN, never a time to compare against.
    """
    import struct

    if len(buf) < _PROC_BSDINFO_SIZE:
        return None
    (got_pid,) = struct.unpack_from("=I", buf, _BSDINFO_PID_OFFSET)
    if got_pid != pid:
        return None
    sec, usec = struct.unpack_from("=QQ", buf, _BSDINFO_START_OFFSET)
    if sec == 0:
        return None
    return sec + usec / 1e6


def _darwin_process_start(pid: int) -> Optional[float]:
    """macOS process start (epoch seconds) via libproc, or None.

    ``p_start`` is stamped once at fork and is not re-derived from the current
    clock, so two readings of one process agree exactly, like Windows'
    FILETIME and unlike a value built from Linux's ``btime``.
    """
    if sys.platform != "darwin":
        return None
    try:
        import ctypes

        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        libproc.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        libproc.proc_pidinfo.restype = ctypes.c_int
        buf = ctypes.create_string_buffer(_PROC_BSDINFO_SIZE)
        n = libproc.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, buf, _PROC_BSDINFO_SIZE)
        if n != _PROC_BSDINFO_SIZE:
            return None
        return _parse_proc_bsdinfo(buf.raw, pid)
    except (OSError, AttributeError, ValueError):
        logger.debug("libproc start time unreadable for %s", pid, exc_info=True)
        return None


_kernel32: Any = None
_kernel32_guard = threading.Lock()


def _private_kernel32():
    """A kernel32 whose ``argtypes`` belong to this module alone (Windows; #1794).

    ⚠⚠ ``argtypes`` on the shared ``ctypes.windll.kernel32`` are one object for
    every thread and module. This module used to build a new FILETIME class on
    each call and install it there, so two threads reading a creation time at
    once made one call raise ``ArgumentError`` -- inside ``acquire``, after its
    first lock file was taken. Configured once, published only when complete.
    """
    global _kernel32
    if sys.platform != "win32":  # also tells type checkers WinDLL exists below
        raise OSError("kernel32 exists only on Windows")
    with _kernel32_guard:
        if _kernel32 is None:
            import ctypes
            from ctypes import wintypes

            k = ctypes.WinDLL("kernel32")
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
                ctypes.POINTER(wintypes.FILETIME)
            ] * 4
            k.GetProcessTimes.restype = wintypes.BOOL
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            k.CloseHandle.restype = wintypes.BOOL
            _kernel32 = k
        return _kernel32


def _process_create_time(pid: int) -> Optional[float]:
    """OS creation time of an arbitrary PID as Unix-epoch seconds, or None.

    jcm#450: ``_is_pid_alive`` answers "is this PID taken?", not "is my process
    still there?" — after PID reuse a registry row or lock file for a long-dead
    holder reads as live forever (observed: two-week-old rows resolving to a
    Chrome renderer and an AMD service). Creation time is the identity anchor:
    recorded at write time, compared at read time; a mismatch means a recycled
    PID, never our holder.

    Windows: OpenProcess + GetProcessTimes (same primitive runtime_identity
    uses for self; here against a foreign PID) — seconds since the Unix epoch.
    ``argtypes``/``restype`` are REQUIRED — see the warning on ``_is_pid_alive``.
    Linux: /proc/<pid>/stat starttime (field 22) — SECONDS SINCE BOOT, not
    epoch. The two platforms deliberately do not share an epoch; values are
    only ever compared against ones produced by this same function on the same
    machine, so the domain only has to be internally stable (see the Linux
    branch comment for why boot-relative is the safe choice there).
    macOS: libproc ``proc_pidinfo(PROC_PIDTBSDINFO)`` start time, epoch
    seconds. Without it every identity check there was liveness alone, so a
    reused PID read as the old process (first macOS full tier).
    Other platforms: None (identity check degrades to liveness-only).
    """
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        _FILETIME = wintypes.FILETIME
        kernel32 = _private_kernel32()

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            creation, exit_t, kernel_t, user_t = (
                _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME(),
            )
            ok = kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            )
            if not ok:
                return None
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            if ticks == 0:
                return None
            return ticks / 1e7 - _FILETIME_EPOCH_DELTA
        finally:
            kernel32.CloseHandle(handle)
    elif sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                fields = fh.read().rsplit(b")", 1)[-1].split()
            # After the comm field: fields[0] is stat field 3; starttime is
            # stat field 22 -> index 19.
            start_ticks = int(fields[19])
            # ⚠ Deliberately NOT converted to wall clock. /proc/stat's btime is
            # derived from the current wall clock, so a settimeofday-class step
            # (suspend/resume, VM restore, first NTP sync) moves every recorded
            # value at once and reads live holders as recycled. This value is
            # only ever compared against one produced by this same function on
            # this same machine, so the epoch is irrelevant to the comparison
            # and seconds-since-boot is strictly safer than seconds-since-epoch.
            # (A lock file surviving a reboot degrades to bare-PID matching —
            # exactly pre-fix behavior, and far rarer than a clock step.)
            return start_ticks / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError):
            return None
    elif sys.platform == "darwin":
        return _darwin_process_start(pid)
    return None


# Both sides derive the value with the same code from the same OS constant
# (Windows: absolute FILETIME; Linux: boot-relative starttime ticks — neither
# moves under wall-clock adjustment), so a real match is near-exact and the
# tolerance only absorbs float rounding. A recycled PID's mismatch is
# minutes-to-weeks, never within this window.
_CREATE_TIME_TOLERANCE_S = 2.0


# #728: how far AFTER a lock's `started_at` a process may have been created and
# still be believed to hold it. A genuine holder was created BEFORE it wrote the
# lock, so the true difference is negative; the margin only absorbs a wall clock
# that was corrected between the two readings. A recycled PID's difference is
# the age of the stale lock -- a month, in the report -- never this.
_STARTED_AT_MARGIN_S = 300.0


def _process_wall_create_time(pid: int) -> Optional[float]:
    """Creation time of ``pid`` as Unix-epoch seconds, or None if unreadable.

    ⚠ NOT interchangeable with ``_process_create_time``, which on Linux is
    deliberately boot-relative so that its EXACT comparison survives a clock
    step. This one exists for a single question with a five-minute margin
    ("was this process created after the lock was written?"), where a wall
    clock is the only thing a lock's ``started_at`` can be compared with.

    ⚠ NOT step-proof, and the weak direction is the common one: on Linux
    ``btime`` is re-derived from the CURRENT clock, so a forward step larger
    than the margin after the lock was written makes a genuine holder look
    newer than its lock. ``_flock_proves_a_holder`` exists for that case; a
    caller that acts on a stale verdict without it (the process registry, which
    has no flock) can only mis-PRUNE a diagnostics row, never start a watcher.
    """
    if sys.platform in ("win32", "darwin"):
        return _process_create_time(pid)  # already epoch seconds there
    if sys.platform.startswith("linux"):
        since_boot = _process_create_time(pid)
        if since_boot is None:
            return None
        try:
            with open("/proc/stat", "rb") as fh:
                for line in fh:
                    if line.startswith(b"btime "):
                        return float(line.split()[1]) + since_boot
        except (OSError, ValueError, IndexError):
            return None
    return None


def _parse_started_at(started_at: object) -> Optional[float]:
    """A lock's ``started_at`` as epoch seconds; None if it cannot be read.

    Naive timestamps are UTC: that is what ``acquire`` has always written.
    """
    if not isinstance(started_at, str) or not started_at:
        return None
    try:
        parsed = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _flock_proves_a_holder(lock_fp: Path, expected_create_time: object) -> bool:
    """True when a LEGACY lock file is flock-held by some live process (Unix).

    ⚠⚠ The ``started_at`` rule compares a process's creation time with a
    timestamp FROZEN when the lock was written, so a wall clock stepped forward
    by more than the margin in between (a board with no RTC corrected by NTP, a
    WSL2 or VM clock that lagged through host sleep) makes a GENUINE legacy
    holder read as recycled. On Linux the creation time is ``btime`` + ticks
    and ``btime`` moves with every step, so that is the common direction. A
    false STALE is the destructive verdict: ``acquire`` unlinks the file and a
    second watcher starts beside the live one.

    Every lock writer this project has shipped takes ``flock(LOCK_EX)`` on Unix
    and holds it for the life of the process, so a REFUSED probe is positive
    proof of a live holder and outranks any arithmetic on timestamps. An
    obtained probe is released at once and proves nothing (the stale verdict
    stands). Any error is UNKNOWN and proves nothing either.

    ⚠ "Some live process", NOT necessarily the recorded PID. A forked child that
    inherited the descriptor keeps the flock after the recorded parent dies, so
    a DEAD-pid lock can read as held here (it was reclaimed before #728), and
    the ``LockHolder`` built from the file still names the dead PID. Something
    does hold the lock, so refusing to reclaim is right; a reader chasing that
    PID is looking at the wrong process.

    Legacy locks only: a lock carrying a numeric ``create_time`` is decided
    exactly by #450. Callers consult this only AFTER ``_is_live_holder`` said
    stale, and a writer between its create and its flock has a live PID and
    a numeric ``create_time`` (Linux, Windows, macOS; elsewhere a live
    verdict), so the probe cannot reach the file IT READ while
    that file's writer is mid-acquire. The residual window is a reader stalled
    >50 ms between its read and its open while another ``acquire`` replaces the
    file: that acquirer loses its flock race and returns False. Safe direction
    (no watcher starts, a retry succeeds), and two racing ``acquire`` calls
    already had it. Where flock is a no-op (some NFS mounts) this proves nothing.
    Windows has no flock layer; there the residual false-stale needs a BACKWARD
    step over the margin between process creation and the lock write.
    """
    if fcntl is None or isinstance(expected_create_time, (int, float)):
        return False
    try:
        fd = os.open(str(lock_fp), os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def _is_live_holder(
    pid: int, expected_create_time: object, started_at: object = None,
) -> bool:
    """Liveness + identity: the PID is alive AND is still the recorded process.

    ``expected_create_time`` is the value recorded at write time. When it is
    present the comparison is exact (jcm#450) and nothing else is consulted.

    ⚠⚠ When it is ABSENT -- every lock written before #450 -- this used to fall
    back to liveness alone, "there is nothing to compare against". There is
    (#728): ``started_at`` is in every lock ever written, and a process cannot
    hold a lock that was written before the process existed. A holder created
    more than ``_STARTED_AT_MARGIN_S`` after ``started_at`` is a recycled PID.

    UNKNOWN is never a verdict: if ``started_at`` does not parse, or the
    creation time cannot be read while the PID is alive, fall back to
    liveness-only rather than declaring a possibly-live holder dead.
    """
    if not _is_pid_alive(pid):
        return False
    if isinstance(expected_create_time, (int, float)):
        actual = _process_create_time(pid)
        if actual is None:
            return True
        return abs(actual - float(expected_create_time)) <= _CREATE_TIME_TOLERANCE_S
    written = _parse_started_at(started_at)
    if written is None:
        return True
    created = _process_wall_create_time(pid)
    if created is None:
        return True
    return created - written <= _STARTED_AT_MARGIN_S


def inspect(scope: str, target: str, storage_path: Optional[str] = None) -> Optional[LockHolder]:
    """Read the holder of a lock without acquiring it.

    Returns ``None`` if no lock file exists, or every one is corrupted or
    names a PID that is no longer alive or has been recycled (jcm#450).

    The cwd-independent file is read first (L-363), so a holder started in
    another folder is seen; the legacy file names an older server's hold.
    """
    second = target_lock_path(scope, target, storage_path)
    if second is not None:
        holder = _inspect_file(scope, target, second)
        if holder is not None:
            return holder
    return _inspect_file(scope, target, lock_path(scope, target, storage_path))


def _inspect_file(scope: str, target: str, lock_fp: Path) -> Optional[LockHolder]:
    """Read the holder named by one lock file, without acquiring it.

    Returns ``None`` if the lock file does not exist, is corrupted, or names
    a PID that is no longer alive — or that has been recycled to a different
    process (creation-time mismatch, jcm#450). Stale either way.
    """
    if not lock_fp.exists():
        return None
    try:
        data = json.loads(lock_fp.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    pid = data.get("pid")
    if pid is None or not isinstance(pid, int):
        return None
    if not _is_live_holder(
        pid, data.get("create_time"), data.get("started_at"),
    ) and not _flock_proves_a_holder(lock_fp, data.get("create_time")):
        return None
    return LockHolder(
        scope=scope,
        target=str(data.get("target", target)),
        pid=pid,
        client_id=str(data.get("client_id") or "unknown"),
        started_at=str(data.get("started_at") or ""),
        lock_path=str(lock_fp),
    )


def acquire(scope: str, target: str, storage_path: Optional[str] = None) -> bool:
    """Attempt to acquire an exclusive lock for (scope, target).

    Returns True on success, False if another live process holds the lock.
    Caller is responsible for matching :func:`release` on the way out — or
    use :func:`held` as a context manager.

    ⚠⚠ A relative target takes TWO files, always in this order (L-363): the
    legacy cwd-resolved ``lock_path`` name, which an older server in the same
    folder reads, then ``target_lock_path``, which every new server reads from
    any folder. If the second is refused, the first is released, so a refused
    caller holds nothing -- and the same when taking the second one RAISES
    (#1794: the first file used to stay behind, naming this live PID).
    """
    if not _acquire_file(scope, target, lock_path(scope, target, storage_path), (scope, target)):
        return False
    second = target_lock_path(scope, target, storage_path)
    if second is None:
        return True
    got_second = False
    try:
        got_second = _acquire_file(scope, target, second, (scope, target, "target"))
    finally:
        if not got_second:
            _release_file(lock_path(scope, target, storage_path), (scope, target))
    return got_second


def _acquire_file(scope: str, target: str, lock_fp: Path, fd_key: tuple[str, ...]) -> bool:
    """Take one lock file for (scope, target).

    Returns True on success, False if another live process holds the lock.
    Caller is responsible for matching :func:`release` on the way out — or
    use :func:`held` as a context manager.

    Implementation: atomic O_EXCL create with PID+client_id+started_at
    metadata, plus an fcntl.flock layer on Unix so OS-level lock release
    fires automatically if the holder dies without unlinking.
    """

    metadata = {
        "scope": scope,
        "target": target,
        "pid": os.getpid(),
        "client_id": _client_id(),
        "started_at": datetime.now(timezone.utc).isoformat(),
        # Identity anchor against PID reuse (jcm#450); None on platforms
        # without a creation-time source, which readers treat as "no identity
        # recorded" (liveness-only).
        "create_time": _process_create_time(os.getpid()),
    }
    payload = json.dumps(metadata).encode("utf-8")

    def _write_new(path: Path) -> None:
        # 0o600: the metadata names a pid, a client id and a start time, and every
        # reader is a process of the same user under the same storage root; the
        # 0o644 it had made it world-readable for nothing (code-scanning alert 15).
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)

    def _try_create() -> bool:
        """``_create_whole``, recording the text so a release can recognise it (#1794)."""
        if not _create_whole():
            return False
        _written[str(lock_fp)] = payload.decode("utf-8")
        return True

    def _create_whole() -> bool:
        """Put a WHOLE lock file in place, or report that one exists.

        ⚠⚠ The metadata is written to a private file and hard-linked into
        place (#1519). Creating the lock with O_EXCL and writing after left
        an empty file on disk for the length of the write; a rival reading
        it then took the "corrupted" branch below, unlinked it with no
        liveness check and created its own, and on Linux both processes
        held the lock. ``os.link`` fails if the lock exists, so it is as
        exclusive as O_EXCL and a reader sees no file or a whole one. A
        filesystem without hard links falls back to the O_EXCL write.
        """
        tmp: Optional[Path] = lock_fp.with_name(
            f"{lock_fp.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
        )
        try:
            _write_new(tmp)
        except OSError:
            logger.debug("could not write %s", tmp, exc_info=True)
            tmp = None
        if tmp is not None:
            try:
                os.link(str(tmp), str(lock_fp))
                return True
            except FileExistsError:
                return False
            except OSError:
                logger.debug(
                    "no hard link for %s; writing in place", lock_fp, exc_info=True
                )
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    logger.debug("could not remove %s", tmp, exc_info=True)
        try:
            _write_new(lock_fp)
            return True
        except FileExistsError:
            return False
        except OSError:
            return False

    def _apply_flock() -> bool:
        """Layer OS-level flock on Unix. Returns False on race loss."""
        if fcntl is None:
            return True  # Windows — atomic create is enough
        try:
            fd = os.open(str(lock_fp), os.O_RDWR)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            _written.pop(str(lock_fp), None)
            try:
                lock_fp.unlink()
            except OSError:
                pass
            return False
        _held_fds[fd_key] = fd
        return True

    # Fast path: atomic create succeeds outright.
    if _try_create():
        return _apply_flock()

    # Stale-lock recovery: inspect existing holder.
    try:
        raw = lock_fp.read_text(encoding="utf-8")
    except FileNotFoundError:
        # ⚠⚠ The holder released between our create and this read (#1519).
        # Nothing is stale, so nothing is removed: a blind unlink here would
        # delete the lock a third process linked in the meantime and hand the
        # lock to two holders. Try the create once more instead.
        if _try_create():
            return _apply_flock()
        logger.info("%s lock for %s was taken again before this retry", scope, target)
        return False
    except OSError:
        raw = None
    if raw is not None and _remove_unremoved(lock_fp, raw):
        logger.info(
            "Removed the %s lock file for %s that this process released "
            "but could not delete then", scope, target,
        )
        return _try_create() and _apply_flock()
    try:
        if raw is None:
            raise OSError("lock file unreadable")
        existing = json.loads(raw)
        existing_pid = existing.get("pid")
        if existing_pid is None:
            logger.info("Removing stale %s lock for %s (no pid)", scope, target)
        elif _is_live_holder(
            existing_pid, existing.get("create_time"), existing.get("started_at"),
        ) or _flock_proves_a_holder(lock_fp, existing.get("create_time")):
            client = existing.get("client_id", "unknown")
            logger.info(
                "%s lock held for %s by pid %s (%s)",
                scope, target, existing_pid, client,
            )
            return False
        else:
            logger.info(
                "Removing stale %s lock for %s (pid %s is dead or recycled)",
                scope, target, existing_pid,
            )
    except (json.JSONDecodeError, OSError):
        logger.info("Removing corrupted %s lock for %s", scope, target)

    # Clean up stale lock and retry.
    try:
        lock_fp.unlink()
    except OSError:
        # Windows may hold the file open; O_EXCL on retry will reject anyway.
        pass

    time.sleep(0.05)  # Brief pause narrows the collision window.

    if _try_create():
        return _apply_flock()

    logger.warning("Could not acquire %s lock for %s", scope, target)
    return False


def release(scope: str, target: str, storage_path: Optional[str] = None) -> None:
    """Release the (scope, target) lock and remove its lock files.

    The cwd-independent file goes first, the reverse of :func:`acquire`.
    """
    deadline = _release_deadline()  # one wait for the whole release, not one per file
    second = target_lock_path(scope, target, storage_path)
    if second is not None:
        _release_file(second, (scope, target, "target"), deadline)
    _release_file(lock_path(scope, target, storage_path), (scope, target), deadline)


def _release_deadline() -> float:
    """When a release stops retrying a refused delete (#1794)."""
    window = _UNLINK_RETRY_SECONDS_ON_LOOP if _on_event_loop() else _UNLINK_RETRY_SECONDS
    return time.monotonic() + window


def _release_file(
    lock_fp: Path, fd_key: tuple[str, ...], deadline: Optional[float] = None,
) -> None:
    if fd_key in _held_fds:
        try:
            os.close(_held_fds[fd_key])
        except OSError:
            pass
        del _held_fds[fd_key]
    written = _written.pop(str(lock_fp), None)
    if deadline is None:
        deadline = _release_deadline()
    pause = 0.005
    while True:
        try:
            lock_fp.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError as e:
            # ⚠⚠ Windows refuses the delete while any reader has the file
            # open (#1794), and the file then names this LIVE PID, so every
            # later acquire reads the lock as held. Swallowing this used to
            # leave a released lock blocking all index writes until exit.
            if _DELETE_REFUSED_WHILE_OPEN and time.monotonic() < deadline:
                time.sleep(pause)
                pause = min(pause * 2, 0.05)
                continue
            failure: OSError = e
        except OSError as e:
            failure = e
        break
    logger.warning("could not remove the released lock file %s: %s", lock_fp, failure)
    if written is not None:
        with _unremoved_guard:
            _unremoved.add((str(lock_fp), written))


def _remove_unremoved(lock_fp: Path, raw: str) -> bool:
    """Delete a lock file this process released but could not delete then (#1794).

    True when the file is gone, so the caller may create its own. ⚠⚠ This is
    the one path that deletes a file naming a LIVE holder, so every check
    happens under the guard, and only a file this process wrote and released
    qualifies:

    - ``(path, raw)`` is in ``_unremoved``, the record a failed release made
      for THIS path. One thread consumes it; a second thread finds it gone.
    - The file names THIS PID. A forked child starts with no records
      (``_forget_records_in_child``), and this refuses one anyway.
    - The file still holds exactly ``raw``, re-read here: the caller read it
      before taking the guard.

    Nobody else deletes such a file -- it names this live process -- so the
    file cannot change between the re-read and the delete.
    """
    key = (str(lock_fp), raw)
    with _unremoved_guard:
        if key not in _unremoved:
            return False
        try:
            owner = json.loads(raw).get("pid")
        except (json.JSONDecodeError, AttributeError):
            owner = None
        if owner != os.getpid():
            return False
        try:
            current = lock_fp.read_text(encoding="utf-8")
        except FileNotFoundError:
            _unremoved.discard(key)
            return True
        except OSError:
            logger.debug("cannot re-read %s", lock_fp, exc_info=True)
            return False
        if current != raw:
            _unremoved.discard(key)  # that file is gone; this text never comes back
            return False
        try:
            lock_fp.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.debug("still cannot remove %s", lock_fp, exc_info=True)
            return False
        _unremoved.discard(key)
        return True


class held:  # noqa: N801 — context-manager helper, lowercase reads natural at call sites
    """Context manager wrapping :func:`acquire` / :func:`release`.

    By default behaves like ``acquire`` — returns immediately on failure with
    ``False``. Pass ``wait_seconds > 0`` to poll for up to that long, useful
    for serialise-concurrent-writes scenarios like ``save_index`` where two
    MCP processes legitimately want the same lock and should wait their turn
    rather than error.

    Usage::

        with held("indexwrite", f"{owner}/{name}", storage_path, wait_seconds=30) as got:
            if not got:
                raise RuntimeError("another process held the index-write lock too long")
            sqlite_store.save_index(...)
    """

    def __init__(
        self,
        scope: str,
        target: str,
        storage_path: Optional[str] = None,
        *,
        wait_seconds: float = 0.0,
        poll_seconds: float = 0.5,
    ) -> None:
        self.scope = scope
        self.target = target
        self.storage_path = storage_path
        self.wait_seconds = max(0.0, wait_seconds)
        self.poll_seconds = max(0.05, poll_seconds)
        self._acquired = False
        #: Wall-clock spent waiting. 0.0 when the lock was free on the
        #: first attempt, which is the ordinary case.
        self.waited_seconds = 0.0

    def __enter__(self) -> bool:
        """Acquire, polling until ``wait_seconds`` elapses.

        ⚠⚠ **A CONTENDED LOCK AND SLOW WORK ARE INDISTINGUISHABLE FROM THE
        OUTSIDE, and that is the whole reason `waited_seconds` exists** (#557).
        The caller measures `save=9.906s` either way: waiting for another
        process to finish writing looks exactly like writing slowly. Only the
        wait itself can tell them apart, and only this function can see it.

        ⚠ Logged at WARNING past `_SLOW_WAIT_SECONDS` because a multi-second
        stall on a single-file reindex is a user-visible problem, not a debug
        detail -- and the holder is NAMED, since "something else has the lock"
        without saying what sends the reader looking in the wrong process.
        """
        started = time.monotonic()
        deadline = started + self.wait_seconds
        while True:
            self._acquired = acquire(self.scope, self.target, self.storage_path)
            if self._acquired or time.monotonic() >= deadline:
                self.waited_seconds = time.monotonic() - started
                if self.waited_seconds >= _SLOW_WAIT_SECONDS:
                    logger.warning(
                        "waited %.3fs for the %s lock on %s%s%s",
                        self.waited_seconds, self.scope, self.target,
                        current_holder_diagnostic(
                            self.scope, self.target, self.storage_path
                        ),
                        "" if self._acquired else " -- GAVE UP",
                    )
                elif self.waited_seconds > 0.0:
                    logger.debug(
                        "waited %.3fs for the %s lock on %s",
                        self.waited_seconds, self.scope, self.target,
                    )
                return self._acquired
            time.sleep(self.poll_seconds)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._acquired:
            release(self.scope, self.target, self.storage_path)
            self._acquired = False


def current_holder_diagnostic(scope: str, target: str, storage_path: Optional[str] = None) -> str:
    """Return a one-line diagnostic about the current holder, or '' if free.

    Convenience helper for error messages: "another process is indexing
    {target}{diagnostic}; gave up after 30s".
    """
    h = inspect(scope, target, storage_path)
    if h is None:
        return ""
    age = h.age_seconds()
    age_str = f", started {age:.0f}s ago" if age is not None else ""
    return f" (held by pid {h.pid}, client={h.client_id}{age_str})"
