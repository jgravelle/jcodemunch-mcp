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


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_the_log_is_private(tmp_path):
    path = tmp_path / "w.log"
    path.write_text("", encoding="utf-8")
    os.chmod(path, 0o644)
    log = _sl().BoundedLog(path, max_bytes=50, backups=1)
    for _ in range(10):
        log.write("0123456789\n")
    log.close()
    for p in _segments(path):
        assert (p.stat().st_mode & 0o777) == 0o600, p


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
