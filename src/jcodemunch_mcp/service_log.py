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

    Segments are `path`, `path.1` (newest old segment) ... `path.<backups>`.
    A single write longer than `max_bytes` is cut to its last `max_bytes`
    BYTES (UTF-8), so even that cannot grow a segment past the cap.

    ⚠ `write` never raises. It is `sys.stdout` and `sys.stderr` of the
    managed watcher, and on Windows the trampoline's pump writes through it:
    an exception here ends the watcher. Rotation fails for real when another
    process holds the file open on Windows (a tail, a scanner, an editor),
    because a rename then raises `WinError 32`. The fallback empties the
    current segment in place, which keeps the cap and loses only what that
    segment held; if even that fails, the line is appended past the cap and
    rotation is tried again on the next write.

    ⚠ The `except Exception: pass` blocks here are the one place Maintenance
    Practice 2 cannot apply: this object is where log records go, so logging
    a failure from inside it writes back into it while it holds its lock.
    """

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, path, max_bytes: int = MAX_BYTES, backups: int = BACKUPS) -> None:
        self.path = Path(path)
        self.max_bytes = max(1, int(max_bytes))
        self.backups = max(0, int(backups))
        self._lock = threading.Lock()
        self._fh = _open_private(self.path)
        self._size = self._current_size()

    def _current_size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def _shift_segments(self) -> None:
        """Rename `path` to `path.1` and so on; raises on any failure."""
        if self.backups == 0:
            self.path.unlink(missing_ok=True)
            return
        oldest = self.path.with_name(f"{self.path.name}.{self.backups}")
        oldest.unlink(missing_ok=True)
        for n in range(self.backups - 1, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{n}")
            if src.exists():
                os.replace(src, self.path.with_name(f"{self.path.name}.{n + 1}"))
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))

    def _rotate(self) -> None:
        """Start a new segment. Never raises; `self._fh` is None only if no open succeeded."""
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
            # file open). Empty the current segment in place instead.
            self._fh = _open_private(self.path)
            self._fh.truncate(0)
            self._fh.seek(0)
            self._size = 0
            return
        except Exception:
            pass
        try:
            self._fh = _open_private(self.path)
        except Exception:
            self._fh = None
        self._size = self._current_size()

    def write(self, text: str) -> int:
        if not text:
            return 0
        data = text.encode("utf-8", "replace")
        if len(data) > self.max_bytes:
            data = data[-self.max_bytes:]
            text = data.decode("utf-8", "ignore")
            data = text.encode("utf-8")
        with self._lock:
            try:
                if self._fh is None or self._size + len(data) > self.max_bytes:
                    if self._size or self._fh is None:
                        self._rotate()
                if self._fh is None:
                    return len(text)
                self._fh.write(text)
                self._fh.flush()
                self._size += len(data)
            except Exception:
                # Nowhere left to report it: this IS stderr. Reopen and try
                # the line once more, so the failing line is not the lost one.
                self._fh_reopen()
                try:
                    if self._fh is not None:
                        self._fh.write(text)
                        self._fh.flush()
                        self._size += len(data)
                except Exception:
                    self._fh_reopen()
        return len(text)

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


def _split_argv(argv: list[str]) -> tuple[Path, list[str]]:
    if len(argv) >= 2 and argv[0] == "--log":
        return Path(argv[1]).expanduser(), argv[2:]
    raise SystemExit("usage: python -m jcodemunch_mcp.service_log --log <path> <command> [args...]")


def main(argv: Optional[list[str]] = None) -> int:
    log_path, rest = _split_argv(list(sys.argv[1:] if argv is None else argv))
    sink = BoundedLog(log_path)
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
