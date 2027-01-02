"""Which client a live journal belongs to: wrappers, PID 1, reused PIDs, clients that are gone."""

import json
import os
import sys

import pytest

from jcodemunch_mcp import parent_watch
from jcodemunch_mcp.tools.session_journal import SessionJournal
from jcodemunch_mcp.tools.session_state import load_live_journal, save_live_journal


def _journal():
    journal = SessionJournal()
    journal.record_search("alpha_query", 3)
    return journal


def _tree(monkeypatch, parent, tree):
    """Fake a Unix process tree: {pid: (parent pid, name)}."""
    parent_watch._client_above.cache_clear()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_watch, "_process_create_time", lambda pid: None)
    monkeypatch.setattr(parent_watch, "_is_pid_alive", lambda pid: True)
    monkeypatch.setattr(parent_watch.os, "getppid", lambda: parent)
    monkeypatch.setattr(parent_watch, "_process_lookup", lambda: lambda pid: tree.get(pid, (None, "")))


def _windows(monkeypatch, parent, tree):
    """The same with Windows' process list. Returns the list of snapshots taken."""
    parent_watch._client_above.cache_clear()
    taken = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["server.py"])
    monkeypatch.setattr(parent_watch, "_process_create_time", lambda pid: None)
    monkeypatch.setattr(parent_watch, "_is_pid_alive", lambda pid: True)
    monkeypatch.setattr(parent_watch.os, "getppid", lambda: parent)
    monkeypatch.setattr(parent_watch, "_win_image_path", lambda pid: None)
    monkeypatch.setattr(parent_watch, "_win_processes", lambda: taken.append(1) or tree)
    return taken


@pytest.fixture(autouse=True)
def _forget_the_client():
    parent_watch._client_above.cache_clear()
    yield
    parent_watch._client_above.cache_clear()


@pytest.mark.parametrize("runner", ["uv", "uvx", "sh", "bash", "-bash", "/bin/zsh", "jmunch-mcp"])
def test_the_client_is_found_behind_a_wrapper_and_the_exit_rule_is_unchanged(monkeypatch, runner):
    _tree(monkeypatch, 30, {30: (20, runner), 20: (10, "claude"), 10: (1, "bash")})
    assert parent_watch.client_pid() == 20
    assert parent_watch.watched_parent() == 30


def test_more_than_four_wrappers_in_a_row(monkeypatch):
    chain = ["uv", "sh", "jmunch-mcp", "uvx", "bash", "sh", "claude", "bash"]
    _tree(monkeypatch, 30, {30 - i: (29 - i, name) for i, name in enumerate(chain)})
    assert parent_watch.client_pid() == 24


def test_an_unknown_wrapper_is_named_as_the_client(monkeypatch):
    """Not covered, and said so in the CHANGELOG: the hook then finds nothing."""
    _tree(monkeypatch, 30, {30: (20, "node"), 20: (1, "claude")})
    assert parent_watch.client_pid() == 30


@pytest.mark.parametrize("wrappers", [
    ["cmd.exe"],
    ["CMD.EXE", "powershell.exe"],
    ["python.exe", "python.exe", "jmunch-mcp.exe", "cmd.exe"],  # a venv's python.exe starts the base one
])
def test_the_client_is_found_behind_windows_wrappers(monkeypatch, wrappers):
    chain = [*wrappers, "claude.exe", "explorer.exe"]
    _windows(monkeypatch, 30, {30 - i: (29 - i, name) for i, name in enumerate(chain)})
    assert parent_watch.client_pid() == 30 - len(wrappers)


def test_a_python_client_on_windows_is_not_taken_for_the_proxy(monkeypatch):
    _windows(monkeypatch, 30, {30: (20, "python.exe"), 20: (10, "claude.exe"), 10: (1, "jmunch-mcp.exe")})
    assert parent_watch.client_pid() == 30


def test_one_snapshot_answers_the_whole_walk(monkeypatch):
    taken = _windows(monkeypatch, 30, {pid: (pid - 1, "cmd.exe") for pid in range(20, 31)})
    assert len(parent_watch.ancestor_pids()) > 8
    assert len(taken) == 1
    parent_watch.client_pid()
    assert len(taken) == 2


def test_an_orphan_has_no_client_and_writes_no_journal(tmp_path, monkeypatch):
    _tree(monkeypatch, 1, {})
    assert parent_watch.client_pid() is None
    assert save_live_journal(_journal(), base_path=str(tmp_path)) is False
    assert list(tmp_path.iterdir()) == []


def test_ancestors_stop_before_pid_1_and_at_a_loop(monkeypatch):
    _tree(monkeypatch, 30, {30: (20, "sh"), 20: (1, "claude")})
    assert parent_watch.ancestor_pids() == [30, 20]
    _tree(monkeypatch, 30, {30: (20, "sh"), 20: (30, "claude")})
    assert parent_watch.ancestor_pids() == [30, 20]


def test_the_real_parent_is_read():
    assert parent_watch._parent_pid(os.getpid()) == os.getppid()


def test_a_reused_pid_does_not_get_the_old_clients_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(parent_watch, "_process_create_time", lambda pid: 100.0)
    assert save_live_journal(_journal(), base_path=str(tmp_path)) is True
    assert load_live_journal(base_path=str(tmp_path)) is not None
    monkeypatch.setattr(parent_watch, "_process_create_time", lambda pid: 600.0)
    assert load_live_journal(base_path=str(tmp_path)) is None


def test_a_new_client_removes_the_files_of_dead_ones_and_the_old_shared_one(tmp_path, monkeypatch):
    for pid in (987654, 77777):
        (tmp_path / f"_session_live_{pid}.json").write_text(
            json.dumps({"client_pid": pid, "client_create_time": None}), encoding="utf-8")
    (tmp_path / "_session_live.json").write_text("{}", encoding="utf-8")
    me = parent_watch.client_pid()
    monkeypatch.setattr(parent_watch, "_no_such_process", lambda pid: pid not in (me, 77777))
    assert save_live_journal(_journal(), base_path=str(tmp_path)) is True
    assert {p.name for p in tmp_path.iterdir()} == {"_session_live_77777.json", f"_session_live_{me}.json"}


def test_a_windows_console_script_is_stepped_over_when_argv0_lost_its_exe(monkeypatch):
    script = r"C:\venv\Scripts\jcodemunch-mcp"
    images = {30: script + ".exe", 20: r"C:\app\claude.exe"}
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", [script])
    monkeypatch.setattr(parent_watch.os, "getppid", lambda: 30)
    monkeypatch.setattr(parent_watch, "_win_image_path", images.get)
    monkeypatch.setattr(parent_watch, "_win_processes",
                        lambda: {30: (20, "jcodemunch-mcp.exe"), 20: (1, "claude.exe")})
    monkeypatch.setattr(parent_watch, "_process_create_time", lambda pid: None)
    parent_watch._client_above.cache_clear()
    assert parent_watch.client_pid() == 20


def test_a_parent_younger_than_its_child_is_not_an_ancestor(monkeypatch):
    """Windows keeps a dead parent's PID, and 20 is now another client."""
    _tree(monkeypatch, 30, {30: (20, "claude"), 20: (10, "claude")})
    born = {os.getpid(): 300.0, 30: 100.0, 20: 200.0, 10: 50.0}
    monkeypatch.setattr(parent_watch, "_process_create_time", born.get)
    assert parent_watch.ancestor_pids() == [30]


def test_a_parent_that_is_gone_is_not_the_client(monkeypatch):
    """A launcher starts the shell and exits: the shell is the outermost one left."""
    _windows(monkeypatch, 30, {30: (20, "powershell.exe")})
    monkeypatch.setattr(parent_watch, "_is_pid_alive", lambda pid: pid == 30)
    monkeypatch.setattr(parent_watch, "_no_such_process", lambda pid: pid != 30)
    assert parent_watch.ancestor_pids() == [30]
    assert parent_watch.client_pid() == 30


def test_an_ancestor_that_may_not_be_queried_is_kept(monkeypatch):
    _windows(monkeypatch, 30, {30: (20, "cmd.exe")})
    monkeypatch.setattr(parent_watch, "_is_pid_alive", lambda pid: pid == 30)
    monkeypatch.setattr(parent_watch, "_no_such_process", lambda pid: False)
    assert parent_watch.client_pid() == 20


def test_a_dead_parents_reused_pid_is_not_the_client(tmp_path, monkeypatch):
    _tree(monkeypatch, 30, {30: (20, "claude"), 20: (1, "claude")})
    monkeypatch.setattr(parent_watch, "_process_create_time", {os.getpid(): 100.0, 30: 200.0}.get)
    assert parent_watch.client_pid() is None
    assert save_live_journal(_journal(), base_path=str(tmp_path)) is False


@pytest.mark.parametrize("args, found", [
    ("/Library/My Python/bin/python3 /usr/local/bin/jmunch-mcp --config x", 20),
    ("/Library/My Python/bin/python3 -m jmunch_mcp", 20),
    ("python3 /usr/local/bin/jmunch-mcp", 20),
    ("/Library/My Python/bin/python3 client.py jmunch-mcp", 30),  # a client that only names it
])
def test_the_proxy_is_recognised_from_what_ps_prints(monkeypatch, args, found):
    _tree(monkeypatch, 30, {30: (20, "/Library/My Python/bin/python3"), 20: (1, "claude")})
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(parent_watch, "_ps", lambda *a: args + "\n")
    assert parent_watch.client_pid() == found


def test_a_damaged_nearer_file_does_not_hide_the_clients_own(tmp_path, monkeypatch):
    assert save_live_journal(_journal(), base_path=str(tmp_path)) is True
    me = parent_watch.client_pid()
    (tmp_path / "_session_live_77777.json").write_text("{half", encoding="utf-8")
    monkeypatch.setattr(parent_watch, "ancestor_pids", lambda: [88888, 77777, me])
    assert load_live_journal(base_path=str(tmp_path))["client_pid"] == me


def test_a_client_that_may_not_be_queried_keeps_its_file(tmp_path, monkeypatch):
    other = tmp_path / "_session_live_77777.json"
    other.write_text(json.dumps({"client_pid": 77777, "client_create_time": 5.0}), encoding="utf-8")
    monkeypatch.setattr(parent_watch, "_is_pid_alive", lambda pid: False)
    monkeypatch.setattr(parent_watch, "_no_such_process", lambda pid: False)
    monkeypatch.setattr(parent_watch, "_process_create_time", lambda pid: None)
    assert save_live_journal(_journal(), base_path=str(tmp_path)) is True
    assert other.exists()


def test_a_live_client_keeps_its_file_when_windows_can_open_its_process(tmp_path, monkeypatch):
    """There `_no_such_process` is True for every process that can be opened, a live one too."""
    monkeypatch.setattr(parent_watch, "_no_such_process", lambda pid: True)
    assert save_live_journal(_journal(), base_path=str(tmp_path)) is True
    assert load_live_journal(base_path=str(tmp_path)) is not None


def test_the_client_is_looked_up_once(monkeypatch):
    _tree(monkeypatch, 30, {})
    asked = []
    monkeypatch.setattr(parent_watch, "_process_lookup", lambda: asked.append(1) or (lambda pid: (None, "node")))
    assert [parent_watch.client_pid() for _ in range(3)] == [30, 30, 30]
    assert asked == [1]
