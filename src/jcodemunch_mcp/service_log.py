"""The managed watcher's log: one private file, rotated at a fixed size (#1627).

`watch-install` registered `watch-all` with the service manager writing the
process's stdout and stderr straight to files: launchd's `StandardOutPath` /
`StandardErrorPath`, systemd's `append:`, and on Windows a file the pythonw
trampoline opened for append. Nothing bounded any of them. @mmashwani found a
`watch.err` of 1.23 GB, about 9.7 million lines, mostly routine notices.

The service now runs this module instead of the watcher directly:

    python -m jcodemunch_mcp.service_log --log <path> watch-all [args...]

It imports only the standard library, so the capture is in place before the
server module (and anything it imports) can fail. stdout, stderr and uncaught
exceptions all go to one `BoundedLog`, which rotates at `MAX_BYTES` and keeps
`BACKUPS` older segments, so the files never hold more than
`MAX_BYTES * (BACKUPS + 1)` bytes. The newest segment always holds the newest
lines, so a recent failure survives rotation. On POSIX the files are created
mode 0600: a watcher log names repository paths.

⚠ This process is the only writer. On Windows the trampoline's child writes
to a pipe the parent pumps into the same `BoundedLog`, because a file another
process holds open cannot be renamed there.
"""

from __future__ import annotations

import os
import sys
import threading
import traceback
from pathlib import Path
from typing import IO, Any, Optional

MAX_BYTES = 10 * 1024 * 1024
BACKUPS = 3
LOG_NAME = "watch-service.log"


def _open_private(path: Path):
    """Open `path` for append, created 0600 on POSIX (an existing file is narrowed too)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(str(path), flags, 0o600)
    if os.name == "posix":
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
    return os.fdopen(fd, "a", encoding="utf-8", errors="replace", newline="")


class BoundedLog:
    """A thread-safe text sink that rotates `path` before a write would pass `max_bytes`.

    Segments are `path`, `path.1` (newest old segment) ... `path.<backups>`,
    so the files hold at most `max_bytes * (backups + 1)` bytes. A single write
    longer than `max_bytes` is cut to its last `max_bytes` BYTES (UTF-8).

    ⚠ `write` never raises and never blocks on itself. It is `sys.stdout` and
    `sys.stderr` of the managed watcher, and on Windows the trampoline's pump
    writes through it: an exception here ends the watcher, and a hang is never
    restarted. A write that arrives while the same thread is already inside
    `write` (`sys.unraisablehook` reporting a `__del__` during a collection
    the outer write triggered) is dropped, not queued behind its own lock.

    ⚠ Rotation can be refused on Windows while another process holds a file
    open (a tail, a scanner, an indexer's memory map). The rename of `path`
    is tried FIRST, before any older segment is touched, so a refusal costs no
    backup. Refused, the current segment is emptied in place; refused again,
    a line that would carry the segment past the cap is dropped, so the cap
    holds in every case and only lines are lost.

    ⚠ The `except Exception: pass` blocks here are the one place Maintenance
    Practice 2 cannot apply: this object is where log records go, so logging
    a failure from inside it writes back into it.
    """

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, path, max_bytes: int = MAX_BYTES, backups: int = BACKUPS) -> None:
        self.path = Path(path)
        self.max_bytes = max(1, int(max_bytes))
        self.backups = max(0, int(backups))
        self._lock = threading.Lock()
        self._inside = threading.local()
        self._fh = _open_private(self.path)
        self._size = self._current_size()

    def _current_size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def _segment(self, n: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{n}")

    def _staging(self, n: int) -> Path:
        """Where segment n waits mid-rotation; 0 is the current segment."""
        name = self.path.name if n == 0 else f"{self.path.name}.{n}"
        return self.path.with_name(f"{name}.rotating")

    def _shift_segments(self) -> None:
        """Rotate, or raise having lost nothing.

        ⚠ On Windows any segment can be held open by another process, and a
        held file can be neither renamed nor deleted. So every step a holder
        can refuse runs first and is undone on refusal: phase 1 renames the
        current segment and each older one that moves to a staging name,
        phase 2 deletes the oldest segment (the one rotation is meant to drop).
        Only then are the staged files renamed into their new slots, names
        nothing else holds. A refusal anywhere in phase 1 or 2 puts every file
        back and raises; the caller then empties the current segment in place,
        so a holder of any segment costs that segment's lines and no backup.
        """
        if not self.path.exists():
            return
        for n in range(self.backups):
            # A staging file left by a crash between the two phases.
            try:
                self._staging(n).unlink(missing_ok=True)
            except Exception:
                pass
        moved: list[tuple[Path, Path]] = []
        try:
            sources = [self.path] + [self._segment(n) for n in range(1, self.backups)]
            for n, src in enumerate(sources):
                if src.exists():
                    os.replace(src, self._staging(n))
                    moved.append((self._staging(n), src))
            oldest = self._segment(self.backups) if self.backups else self._staging(0)
            oldest.unlink(missing_ok=True)
        except Exception:
            for staged, original in reversed(moved):
                try:
                    os.replace(staged, original)
                except Exception:
                    pass
            raise
        for n in range(self.backups - 1, -1, -1):
            staged = self._staging(n)
            if staged.exists():
                try:
                    os.replace(staged, self._segment(n + 1))
                except Exception:
                    try:
                        staged.unlink(missing_ok=True)
                    except Exception:
                        pass

    def _rotate(self) -> None:
        """Start a new segment, or empty this one. Never raises."""
        try:
            if self._fh is not None:
                self._fh.close()
        except Exception:
            pass
        try:
            self._shift_segments()
            self._fh = _open_private(self.path)
            self._size = 0
            return
        except Exception:
            pass
        try:
            # The rename was refused (on Windows, another process has the
            # current segment open). Empty it in place instead.
            self._fh = _open_private(self.path)
            self._fh.truncate(0)
            self._fh.seek(0)
            self._size = 0
            return
        except Exception:
            pass
        self._fh_reopen()

    def write(self, text: str) -> int:
        if not text:
            return 0
        if getattr(self._inside, "active", False):
            return len(text)
        data = text.encode("utf-8", "replace")
        if len(data) > self.max_bytes:
            data = data[-self.max_bytes:]
            text = data.decode("utf-8", "ignore")
            data = text.encode("utf-8")
        self._inside.active = True
        try:
            with self._lock:
                try:
                    self._write_locked(text, len(data))
                except Exception:
                    # Nowhere left to report it: this IS stderr. Reopen and
                    # try the line once more, so the failing line is not lost.
                    self._fh_reopen()
                    try:
                        self._write_locked(text, len(data))
                    except Exception:
                        self._fh_reopen()
        finally:
            self._inside.active = False
        return len(text)

    def _write_locked(self, text: str, n: int) -> None:
        if self._fh is None or (self._size and self._size + n > self.max_bytes):
            self._rotate()
        if self._fh is None or (self._size and self._size + n > self.max_bytes):
            return  # rotation refused twice: drop the line, keep the cap
        self._fh.write(text)
        self._fh.flush()
        self._size += n

    def _fh_reopen(self) -> None:
        try:
            if self._fh is not None:
                self._fh.close()
        except Exception:
            pass
        try:
            self._fh = _open_private(self.path)
            self._size = self._current_size()
        except Exception:
            self._fh = None

    def flush(self) -> None:
        if getattr(self._inside, "active", False):
            return
        with self._lock:
            try:
                if self._fh is not None:
                    self._fh.flush()
            except Exception:
                pass

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()


def pump(source: IO[Any], sink) -> None:
    """Copy `source` (a child's output pipe) into `sink` line by line until EOF."""
    for raw in iter(source.readline, b""):
        sink.write(raw.decode("utf-8", "replace"))
    sink.flush()


def capture(sink) -> None:
    """Send stdout, stderr and uncaught exceptions (any thread) to `sink`."""
    sys.stdout = sink
    sys.stderr = sink

    def _hook(exc_type, exc, tb):
        sink.write("".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = _hook
    threading.excepthook = lambda a: _hook(a.exc_type, a.exc_value, a.exc_traceback)


def active_sink() -> Optional[BoundedLog]:
    """The `BoundedLog` this process captured into, or None outside a managed service."""
    return sys.stderr if isinstance(sys.stderr, BoundedLog) else None


# Set by `main` and inherited by every process the service starts, so the
# watcher in the Windows trampoline's child, whose own stderr is a pipe to the
# parent, still knows it runs under the bounded log.
SERVICE_ENV = "JCODEMUNCH_SERVICE_LOG"


def service_log_path() -> Optional[Path]:
    """The managed service's log, when this process runs under it (or is its child)."""
    sink = active_sink()
    if sink is not None:
        return sink.path
    value = os.environ.get(SERVICE_ENV)
    return Path(value) if value else None


def _split_argv(argv: list[str]) -> tuple[Path, list[str]]:
    if len(argv) >= 2 and argv[0] == "--log":
        return Path(argv[1]).expanduser(), argv[2:]
    raise SystemExit("usage: python -m jcodemunch_mcp.service_log --log <path> <command> [args...]")


def main(argv: Optional[list[str]] = None) -> int:
    log_path, rest = _split_argv(list(sys.argv[1:] if argv is None else argv))
    sink = BoundedLog(log_path)
    os.environ[SERVICE_ENV] = str(log_path)
    capture(sink)
    code = 0
    try:
        from .cli_entry import cli

        cli(rest)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if exc.code not in (None, 0) and not isinstance(exc.code, int):
            sink.write(f"{exc.code}\n")
    except BaseException:
        sink.write(traceback.format_exc())
        code = 1
    finally:
        sink.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
