"""The service-managed watcher writes one size-bounded log on every platform (#1627, @mmashwani).

`watch-install` let the service manager append the watcher's stdout and stderr
to files nothing rotated: launchd's `StandardOutPath`/`StandardErrorPath`,
systemd's `append:`, and on Windows a `--log-file` the pythonw trampoline
opened for append. The reporter found a 1.23 GB `watch.err`. Now each service
runs `python -m jcodemunch_mcp.service_log --log <file> watch-all`, which
captures everything before the server imports and rotates at a fixed size.

Nothing here installs or reads a real service; every probe is patched.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from jcodemunch_mcp import service_installer as si
from jcodemunch_mcp import windowless

LOG_NAME = "watch-service.log"


def _sl():
    # Imported per test, so on a tree without the module each test FAILS on its
    # own assertion instead of the whole file erroring at collection.
    from jcodemunch_mcp import service_log

    return service_log

SRC = str(Path(__file__).resolve().parents[1] / "src")


def _segments(path: Path) -> list[Path]:
    return sorted(p for p in path.parent.iterdir() if p.name == path.name or p.name.startswith(path.name + "."))


# ── the sink ────────────────────────────────────────────────────────────────


def test_rotation_keeps_the_files_under_the_cap_and_the_newest_line(tmp_path):
    path = tmp_path / "logs" / "w.log"
    log = _sl().BoundedLog(path, max_bytes=1000, backups=2)
    for i in range(2000):
        log.write(f"routine notice {i:05d}\n")
    log.write("FAILED reindex: the newest failure\n")
    log.close()

    segs = _segments(path)
    assert len(segs) <= 3, segs
    assert sum(p.stat().st_size for p in segs) <= 1000 * 3
    assert all(p.stat().st_size <= 1000 for p in segs)
    assert path.read_text(encoding="utf-8").endswith("FAILED reindex: the newest failure\n")


def test_the_check_sees_an_unbounded_file(tmp_path):
    # Non-vacuity: without rotation the same writes pass the cap many times over.
    path = tmp_path / "w.log"
    with open(path, "a", encoding="utf-8") as fh:
        for i in range(2000):
            fh.write(f"routine notice {i:05d}\n")
    assert path.stat().st_size > 1000 * 3


def test_one_write_longer_than_the_cap_is_cut_to_it(tmp_path):
    path = tmp_path / "w.log"
    log = _sl().BoundedLog(path, max_bytes=100, backups=1)
    log.write("x" * 5000 + "TAIL\n")
    log.close()
    text = path.read_text(encoding="utf-8")
    assert len(text.encode("utf-8")) <= 100 and text.endswith("TAIL\n")


def test_an_existing_log_counts_toward_the_cap(tmp_path):
    path = tmp_path / "w.log"
    path.write_text("y" * 900, encoding="utf-8")
    log = _sl().BoundedLog(path, max_bytes=1000, backups=1)
    log.write("z" * 200)
    log.close()
    assert path.read_text(encoding="utf-8") == "z" * 200
    assert path.with_name("w.log.1").read_text(encoding="utf-8") == "y" * 900


def test_the_log_is_private(tmp_path):
    # POSIX: every segment is narrowed to 0o600. Windows has no mode bits
    # beyond read-only, so there the check is that the rotated segments exist
    # and stay writable; the test runs, and is not skipped, on every OS.
    path = tmp_path / "w.log"
    path.write_text("", encoding="utf-8")
    os.chmod(path, 0o700)  # not 0o600, so the log must narrow it
    log = _sl().BoundedLog(path, max_bytes=50, backups=1)
    for _ in range(10):
        log.write("0123456789\n")
    log.close()
    segments = list(_segments(path))
    assert len(segments) == 2, segments
    for p in segments:
        if os.name == "posix":
            assert (p.stat().st_mode & 0o777) == 0o600, p
        else:
            assert p.stat().st_mode & 0o200, p


def _run(args: list[str], tmp_path: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=SRC, CODE_INDEX_PATH=str(tmp_path / "idx"))
    env.pop("PYTHONIOENCODING", None)
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, env=env, timeout=120, cwd=str(tmp_path),
    )


def test_a_traceback_before_the_watcher_starts_reaches_the_sink(tmp_path):
    path = tmp_path / "w.log"
    code = (
        "import sys; from jcodemunch_mcp import service_log as s;"
        "s.capture(s.BoundedLog(sys.argv[1])); print('started');"
        "raise RuntimeError('boom-1627')"
    )
    r = _run(["-c", code, str(path)], tmp_path)
    assert r.returncode != 0
    assert r.stdout == "" and r.stderr == ""
    text = path.read_text(encoding="utf-8")
    assert "started" in text and "RuntimeError: boom-1627" in text


def test_the_entry_module_captures_a_command_that_fails_to_start(tmp_path):
    path = tmp_path / "w.log"
    r = _run(["-m", "jcodemunch_mcp.service_log", "--log", str(path), "watch-all", "--no-such-flag"], tmp_path)
    assert r.returncode == 2
    assert r.stdout == "" and r.stderr == ""
    assert "--no-such-flag" in path.read_text(encoding="utf-8")


# ── what each installer writes ──────────────────────────────────────────────


@pytest.fixture
def logs(tmp_path, monkeypatch):
    d = tmp_path / "my logs"
    monkeypatch.setattr(si, "_log_dir", lambda: d)
    return d


def test_every_platform_runs_the_bounded_entry(logs):
    cmd = si._exec_cmd()
    assert _sl().LOG_NAME == LOG_NAME
    assert cmd[1:] == ["-m", "jcodemunch_mcp.service_log", "--log", str(logs / LOG_NAME), "watch-all"]


def test_the_systemd_unit_appends_to_no_file(logs):
    unit = si._SYSTEMD_TEMPLATE.format(
        exec_cmd=" ".join(si._shell_quote(x) for x in si._exec_cmd()), log_dir=str(logs), env_lines="",
    )
    assert "append:" not in unit and "file:" not in unit
    assert "StandardOutput=journal" in unit and "StandardError=journal" in unit
    assert "jcodemunch_mcp.service_log" in unit


def test_the_launchd_plist_names_no_output_file(logs):
    plist = si._LAUNCHD_TEMPLATE.format(
        label=si.LAUNCHD_LABEL,
        args="\n".join(f"    <string>{si._xml_escape(a)}</string>" for a in si._exec_cmd()),
        log_dir=str(logs), env="",
    )
    assert "StandardOutPath" not in plist and "StandardErrorPath" not in plist
    assert "jcodemunch_mcp.service_log" in plist


def test_the_windows_task_passes_no_log_file(logs, tmp_path):
    d = tmp_path / "Python 3"
    d.mkdir()
    (d / "python.exe").write_bytes(b"")
    (d / "pythonw.exe").write_bytes(b"")
    with patch.object(si.sys, "executable", str(d / "python.exe")):
        cmd = si._windows_exec_cmd()
    assert cmd[0] == str(d / "pythonw.exe")
    assert "--log-file" not in cmd
    assert cmd[1:] == ["-m", "jcodemunch_mcp.service_log", "--log", str(logs / LOG_NAME), "watch-all"]


# ── an install from before the fix is named ─────────────────────────────────


@pytest.mark.parametrize(
    "definition,warns",
    [
        ("ExecStart=/py -m jcodemunch_mcp watch-all\nStandardError=append:/x/watch.err\n", True),
        ("-m jcodemunch_mcp watch-all --log-file \"C:\\logs\\watch-all.log\"", True),
        ("ExecStart=/py -m jcodemunch_mcp.service_log --log /x/watch-service.log watch-all\n", False),
        (None, False),
    ],
    ids=["old-unit", "old-task", "new", "unread"],
)
def test_status_names_a_service_installed_before_the_bound(definition, warns):
    with (
        patch.object(si.platform, "system", lambda: "Linux"),
        patch.object(si, "_status_systemd", lambda: {"platform": "systemd", "active": True, "status": "active"}),
        patch.object(si, "_installed_definition", lambda _s: definition),
    ):
        out = si.service_status()
    assert (si._UNBOUNDED_LOG_WARNING in out.get("warnings", [])) is warns


def test_no_warning_when_nothing_is_installed():
    with (
        patch.object(si.platform, "system", lambda: "Linux"),
        patch.object(si, "_status_systemd", lambda: {"platform": "systemd", "active": False, "status": "not_installed"}),
        patch.object(si, "_installed_definition", lambda _s: "old -m jcodemunch_mcp watch-all"),
    ):
        assert "warnings" not in si.service_status()


# ── the Windows trampoline pumps its child into the one sink ───────────────


def test_the_trampoline_pumps_the_child_into_the_bounded_log(tmp_path, monkeypatch):
    d = tmp_path / "Python 3"
    d.mkdir()
    (d / "python.exe").write_bytes(b"")
    (d / "pythonw.exe").write_bytes(b"")
    sink = _sl().BoundedLog(tmp_path / "w.log", max_bytes=10_000, backups=1)
    seen = {}

    class _Proc:
        stdout = io.BytesIO(b"child line 1\nchild warning 2\n")

        def wait(self):
            return 3

    def _spawn(cmd, log):
        seen["cmd"], seen["log"] = cmd, log
        return _Proc()

    monkeypatch.setattr(windowless.sys, "platform", "win32")
    monkeypatch.setattr(windowless.sys, "executable", str(d / "pythonw.exe"))
    monkeypatch.setattr(windowless, "spawn_hidden", _spawn)
    monkeypatch.setattr(_sl(), "active_sink", lambda: sink)
    default = tmp_path / "default.log"
    code = windowless.run_with_hidden_console(["watch-all"], default)
    sink.close()

    assert code == 3
    assert seen["log"] is subprocess.PIPE
    assert seen["cmd"][1:] == ["-m", "jcodemunch_mcp", "watch-all"]
    assert (tmp_path / "w.log").read_text(encoding="utf-8") == "child line 1\nchild warning 2\n"
    assert not default.exists()


def test_the_disclosure_states_the_cap_the_code_enforces():
    # SECURITY.md "Background behavior" names the bound; a changed constant must move it.
    sl = _sl()
    raw = (Path(__file__).resolve().parents[1] / "SECURITY.md").read_text(encoding="utf-8")
    text = " ".join(raw.split())
    assert f"rotated at {sl.MAX_BYTES // 2**20} MiB" in text
    assert f"never holds more than {sl.MAX_BYTES * (sl.BACKUPS + 1) // 2**20} MiB" in text
    assert sl.LOG_NAME in text


# ── review round 1 ──────────────────────────────────────────────────────────


def test_a_refused_rotation_keeps_the_log_open_and_bounded(tmp_path, monkeypatch):
    # On Windows a rename raises WinError 32 while another process holds the
    # file open; the sink must keep writing and keep the cap, never raise.
    sl = _sl()
    path = tmp_path / "w.log"
    log = sl.BoundedLog(path, max_bytes=500, backups=2)

    def refuse(*a, **kw):
        raise PermissionError(32, "The process cannot access the file")

    monkeypatch.setattr(sl.os, "replace", refuse)
    for i in range(500):
        assert log.write(f"routine notice {i:05d}\n") > 0
    log.write("FAILED reindex: the newest failure\n")
    log.close()
    assert path.stat().st_size <= 500
    assert path.read_text(encoding="utf-8").endswith("FAILED reindex: the newest failure\n")


def test_a_write_that_cannot_reach_the_file_does_not_raise(tmp_path, monkeypatch):
    sl = _sl()
    log = sl.BoundedLog(tmp_path / "w.log", max_bytes=500, backups=1)
    log._fh.close()  # the handle died under it
    assert log.write("after the handle closed\n") > 0
    log.close()
    assert (tmp_path / "w.log").read_text(encoding="utf-8").endswith("after the handle closed\n")


def test_the_cut_counts_bytes_not_characters(tmp_path):
    sl = _sl()
    path = tmp_path / "w.log"
    log = sl.BoundedLog(path, max_bytes=100, backups=1)
    log.write("\u00e9" * 100)  # 200 bytes in UTF-8
    log.write("\u00e9" * 100)
    log.close()
    for p in _segments(path):
        assert p.stat().st_size <= 100, p


def test_a_configured_log_file_is_not_opened_under_the_service(tmp_path, monkeypatch):
    # Round 4: the file is global, so another jcodemunch process may hold it;
    # under the service its records go to stderr, which the service captures.
    import logging

    from jcodemunch_mcp import server

    sl = _sl()
    target = tmp_path / "configured.log"
    service = tmp_path / "watch-service.log"
    monkeypatch.setattr(sl, "active_sink", lambda: None)
    # The Windows trampoline's child: no sink of its own, only the marker the
    # service set before starting it (review round 2).
    monkeypatch.setenv(sl.SERVICE_ENV, str(service))
    for path in (target, service):
        h = server._log_file_handler(path)
        assert type(h) is logging.StreamHandler and not isinstance(h.stream, sl.BoundedLog)
    assert not target.exists()
    assert server._log_file_ignored_by_service(target) == service
    assert server._log_file_ignored_by_service(service) is None
    monkeypatch.delenv(sl.SERVICE_ENV)
    assert server._log_file_ignored_by_service(target) is None
    h2 = server._log_file_handler(target)
    try:
        assert type(h2) is logging.FileHandler  # outside the service: unchanged
    finally:
        h2.close()


def test_the_service_leaves_a_shared_log_file_to_its_other_writer(tmp_path):
    # Round 4, at the entry point: the real `service_log.main` and the real
    # `_setup_logging`, with a configured file an editor's MCP server already
    # holds open. The service must never open it, so the other process's
    # lines come through untouched.
    import logging

    shared = tmp_path / "jcodemunch.log"
    other = logging.FileHandler(shared)
    other.setFormatter(logging.Formatter("%(message)s"))
    other.emit(logging.makeLogRecord({"msg": "mcp early"}))
    other.flush()
    service = tmp_path / "watch-service.log"
    code = (
        "import sys, types, logging; from jcodemunch_mcp import service_log as s;"
        ""
        "import jcodemunch_mcp.cli_entry as c;"
        "from jcodemunch_mcp import server\n"
        "def run(argv):\n"
        "    server._setup_logging(types.SimpleNamespace(log_level='INFO', log_file=sys.argv[2]))\n"
        "    log = logging.getLogger('jcodemunch_mcp.watcher')\n"
        "    [log.warning('watcher line %04d', i) for i in range(60)]\n"
        "c.cli = run;"
        "sys.exit(s.main(['--log', sys.argv[1], 'watch-all']))"
    )
    try:
        r = _run(["-c", code, str(service), str(shared)], tmp_path)
        assert r.returncode == 0, r.stderr
        other.emit(logging.makeLogRecord({"msg": "mcp late"}))
        other.flush()
    finally:
        other.close()
    assert shared.read_text(encoding="utf-8").splitlines() == ["mcp early", "mcp late"]
    assert not list(tmp_path.glob("jcodemunch.log.*"))
    segs = _segments(service)
    current = service.read_text(encoding="utf-8")
    assert "watcher line 0059" in current
    everything = "".join(p.read_text(encoding="utf-8") for p in segs)
    assert f"log file {shared} is not written under the login service" in everything


def test_the_service_entry_marks_the_processes_it_starts(tmp_path):
    path = tmp_path / "w.log"
    code = (
        "import os, sys; from jcodemunch_mcp import service_log as s;"
        "sys.argv[1:] = ['--log', sys.argv[1], '--version'];"
        "import jcodemunch_mcp.cli_entry as c;"
        "c.cli = lambda argv: print('marker=' + os.environ.get(s.SERVICE_ENV, ''));"
        "sys.exit(s.main(sys.argv[1:]))"
    )
    r = _run(["-c", code, str(path)], tmp_path)
    assert r.returncode == 0, r.stderr
    assert f"marker={path}" in path.read_text(encoding="utf-8")


def test_a_nested_write_is_dropped_not_deadlocked(tmp_path):
    # sys.unraisablehook writing from a __del__ while the outer write holds the lock.
    import threading

    sl = _sl()
    log = sl.BoundedLog(tmp_path / "w.log", max_bytes=10_000, backups=1)
    real_write = log._fh.write

    def reenter(text):
        log.write("nested\n")
        log.flush()
        return real_write(text)

    log._fh.write = reenter
    t = threading.Thread(target=log.write, args=("outer\n",), daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive(), "write deadlocked on its own lock"
    log._fh.write = real_write
    log.write("after\n")
    log.close()
    assert (tmp_path / "w.log").read_text(encoding="utf-8") == "outer\nafter\n"


def _seed_segments(path, backups):
    for n in range(backups, 0, -1):
        path.with_name(f"{path.name}.{n}").write_text(f"gen-{n}\n", encoding="utf-8")


def test_a_held_current_segment_costs_no_backup(tmp_path):
    # Windows refuses to rename a file another process holds. POSIX does not,
    # so there the rotation proceeds and only the cap and the temp name are
    # checked: the same writes run on every OS and nothing is skipped.
    sl = _sl()
    path = tmp_path / "w.log"
    _seed_segments(path, 3)
    log = sl.BoundedLog(path, max_bytes=200, backups=3)
    holder = open(path, "rb")
    try:
        for i in range(200):
            log.write(f"line {i:04d}\n")
    finally:
        holder.close()
    log.close()
    if os.name == "nt":
        for n in (1, 2, 3):
            assert path.with_name(f"w.log.{n}").read_text(encoding="utf-8") == f"gen-{n}\n", n
    assert path.stat().st_size <= 200
    assert not path.with_name("w.log.rotating").exists()


def test_a_mapped_segment_never_passes_the_cap(tmp_path):
    # Windows refuses to rename or truncate a mapped file; POSIX allows both.
    # The cap holds either way, so the test runs on every OS.
    import mmap

    sl = _sl()
    path = tmp_path / "w.log"
    log = sl.BoundedLog(path, max_bytes=100, backups=2)
    log.write("x" * 90 + "\n")
    fh = open(path, "rb")
    m = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        for i in range(200):
            assert log.write(f"line {i:04d}\n") > 0
        assert path.stat().st_size <= 100
    finally:
        m.close()
        fh.close()
    log.write("after the map\n")
    log.close()
    assert path.stat().st_size <= 100
    assert path.read_text(encoding="utf-8").endswith("after the map\n")


@pytest.mark.parametrize("held", [1, 2, 3], ids=["holds-.1", "holds-.2", "holds-.3-the-oldest"])
def test_a_refused_step_anywhere_costs_no_backup(tmp_path, monkeypatch, held):
    # Round 3: at the shipped BACKUPS=3, a refusal on any older segment used to
    # delete the oldest first. Every refusable step now runs before anything is
    # dropped, and is undone. Refused here by a patched rename/unlink so the
    # case runs on every OS; the Windows test below uses a real holder.
    sl = _sl()
    path = tmp_path / "w.log"
    _seed_segments(path, 3)
    log = sl.BoundedLog(path, max_bytes=60, backups=3)
    target = f"w.log.{held}"
    real_replace, real_unlink = sl.os.replace, Path.unlink

    def refuse_replace(src, dst):
        if Path(src).name == target or Path(dst).name == target:
            raise PermissionError(32, "held")
        return real_replace(src, dst)

    def refuse_unlink(self, *a, **kw):
        if self.name == target:
            raise PermissionError(32, "held")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(sl.os, "replace", refuse_replace)
    monkeypatch.setattr(Path, "unlink", refuse_unlink)
    for i in range(40):
        log.write(f"line {i:04d}\n")
    log.close()
    monkeypatch.undo()
    for n in (1, 2, 3):
        assert path.with_name(f"w.log.{n}").read_text(encoding="utf-8") == f"gen-{n}\n", n
    assert not list(tmp_path.glob("*.rotating"))
    assert path.stat().st_size <= 60


@pytest.mark.parametrize("held", [1, 3], ids=["holds-.1", "holds-.3-the-oldest"])
def test_a_real_holder_of_an_older_segment_costs_no_backup(tmp_path, held):
    # Only Windows refuses to rename or delete a held file, so only there are
    # the backups unchanged; the patched test above covers that on every OS.
    sl = _sl()
    path = tmp_path / "w.log"
    _seed_segments(path, 3)
    log = sl.BoundedLog(path, max_bytes=60, backups=3)
    holder = open(path.with_name(f"w.log.{held}"), "rb")
    try:
        for i in range(40):
            log.write(f"line {i:04d}\n")
    finally:
        holder.close()
    log.close()
    if os.name == "nt":
        for n in (1, 2, 3):
            assert path.with_name(f"w.log.{n}").read_text(encoding="utf-8") == f"gen-{n}\n", n
    assert not list(tmp_path.glob("*.rotating"))
    assert path.stat().st_size <= 60


def test_a_full_rotation_still_drops_the_oldest(tmp_path):
    # Non-vacuity for the two tests above: with nothing held, rotation moves
    # every segment up and the oldest goes.
    sl = _sl()
    path = tmp_path / "w.log"
    _seed_segments(path, 3)
    log = sl.BoundedLog(path, max_bytes=20, backups=3)
    log.write("a" * 15 + "\n")
    log.write("b" * 15 + "\n")
    log.close()
    assert path.with_name("w.log.1").read_text(encoding="utf-8") == "a" * 15 + "\n"
    assert path.with_name("w.log.2").read_text(encoding="utf-8") == "gen-1\n"
    assert path.with_name("w.log.3").read_text(encoding="utf-8") == "gen-2\n"
    assert not list(tmp_path.glob("*.rotating"))


# The status readers themselves, not a mock of them.

_OLD_UNIT = "[Service]\nExecStart=/py -m jcodemunch_mcp watch-all\nStandardError=append:/x/watch.err\n"


@pytest.mark.parametrize("platform_name,attr", [("Linux", "_systemd_unit_path"), ("Darwin", "_launchd_plist_path")])
def test_the_installed_definition_is_read_from_the_real_file(tmp_path, monkeypatch, platform_name, attr):
    f = tmp_path / "definition"
    monkeypatch.setattr(si, attr, lambda: f)
    assert si._installed_definition(platform_name) is None  # nothing installed: unread, never warns
    f.write_text(_OLD_UNIT, encoding="utf-8")
    assert si._definition_is_unbounded(si._installed_definition(platform_name)) is True
    unit = si._SYSTEMD_TEMPLATE.format(
        exec_cmd=" ".join(si._shell_quote(x) for x in si._exec_cmd()), log_dir=str(tmp_path), env_lines="",
    )
    f.write_text(unit, encoding="utf-8")
    assert si._definition_is_unbounded(si._installed_definition(platform_name)) is False


@pytest.mark.parametrize(
    "stdout,rc,expected",
    [
        (rb"-m jcodemunch_mcp watch-all --log-file C:\logs\watch-all.log" + b"\r\n", 0, True),
        (rb"-m jcodemunch_mcp.service_log --log C:\logs\watch-service.log watch-all" + b"\r\n", 0, False),
        (b"", 1, None),
    ],
    ids=["old-task", "new-task", "probe-failed"],
)
def test_the_windows_task_arguments_are_read_from_powershell(monkeypatch, stdout, rc, expected):
    seen = {}

    def fake_run(args, **kw):
        seen["args"] = args
        return subprocess.CompletedProcess(args, rc, stdout, b"")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    assert si._definition_is_unbounded(si._installed_definition("Windows")) is expected
    assert seen["args"][-1].endswith(".Actions[0].Arguments")
