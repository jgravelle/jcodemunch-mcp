"""Several clients on one host share CODE_INDEX_PATH. The SessionStart hook must restore its own client's journal."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")

# What the server does after a tool call. `stdio` is what run_stdio_server sets.
SERVER = """
import sys
from jcodemunch_mcp import server
from jcodemunch_mcp.tools.session_journal import SessionJournal
journal = SessionJournal()
journal.record_search(sys.argv[1], 3)
server._serves_one_client = sys.argv[2] == "stdio"
server._maybe_flush_live_journal(journal)
"""
HOOK = "from jcodemunch_mcp.cli.hooks.snapshot import run_sessionstart; raise SystemExit(run_sessionstart())"
PROXY = "#!{python}\nimport subprocess, sys\nsys.exit(subprocess.run(sys.argv[1:]).returncode)\n"

# A stand-in for the MCP client: for each line on stdin it starts a program and prints its output.
CLIENT = """
import json, subprocess, sys
for line in sys.stdin:
    job = json.loads(line)
    done = subprocess.run(job["cmd"], input=job["stdin"], capture_output=True, text=True)
    print(json.dumps([done.returncode, done.stdout, done.stderr]), flush=True)
"""


class Client:
    def __init__(self, folder):
        env = {**os.environ, "PYTHONPATH": SRC, "CODE_INDEX_PATH": str(folder / "index")}
        env.pop("JCODEMUNCH_LIVE_JOURNAL", None)
        self.folder = folder
        (folder / "server.py").write_text(SERVER, encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-c", CLIENT], env=env, text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def run(self, cmd, stdin=""):
        self.proc.stdin.write(json.dumps({"cmd": cmd, "stdin": stdin}) + "\n")
        self.proc.stdin.flush()
        code, out, err = json.loads(self.proc.stdout.readline())
        assert code == 0, err
        return out

    def search(self, query, transport="stdio", wrapper=()):
        self.run([*wrapper, sys.executable, str(self.folder / "server.py"), query, transport])

    def restored(self, source="compact"):
        return self.run([sys.executable, "-c", HOOK], json.dumps({"source": source, "session_id": "s"}))

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=60)
        self.proc.stdout.close()


@pytest.fixture
def client(tmp_path):
    started = []

    def start():
        started.append(Client(tmp_path))
        return started[-1]
    yield start
    for one in started:
        if not one.proc.stdin.closed:
            one.close()


def _journals(tmp_path):
    return {p.name for p in (tmp_path / "index").glob("_session_live*")}


def test_each_client_gets_its_own_searches_back(client):
    first, second = client(), client()
    first.search("alpha_query")
    second.search("beta_query")  # writes last
    one, two = first.restored(), second.restored()
    assert "alpha_query" in one and "beta_query" not in one
    assert "beta_query" in two and "alpha_query" not in two


def test_a_client_that_used_nothing_gets_nothing(client):
    busy, idle = client(), client()
    busy.search("alpha_query")
    assert idle.restored() == ""
    assert "alpha_query" in busy.restored()


def test_a_server_behind_a_shell_still_belongs_to_its_client(client, tmp_path):
    if sys.platform == "win32":
        shell = ["cmd", "/c"]
    else:
        shell = ["sh", "-c", '"$@"; exit $?', "sh"]  # a second command, so sh doesn't exec the first
    one, idle = client(), client()
    one.search("alpha_query", wrapper=shell)
    assert _journals(tmp_path) == {f"_session_live_{one.proc.pid}.json"} or sys.platform == "win32"
    assert "alpha_query" in one.restored()
    assert idle.restored() == ""


# On Windows the proxy started through python isn't recognised (see the CHANGELOG), so that case isn't run there.
@pytest.mark.parametrize("through_python", [False] if sys.platform == "win32" else [False, True])
def test_a_server_behind_the_proxy_still_belongs_to_its_client(client, tmp_path, through_python):
    proxy = tmp_path / "jmunch-mcp"
    proxy.write_text(PROXY.format(python=sys.executable), encoding="utf-8")
    proxy.chmod(0o755)
    wrapper = [sys.executable, str(proxy)] if through_python else [str(proxy)]
    if sys.platform == "win32":
        # A console script there is a small .exe that starts Python and waits. So is a venv's python.exe.
        venv.create(tmp_path / "env")
        launcher = tmp_path / "env" / "Scripts" / "jmunch-mcp.exe"
        shutil.copy(launcher.with_name("python.exe"), launcher)
        wrapper = [str(launcher), str(proxy)]
    one, idle = client(), client()
    one.search("alpha_query", wrapper=wrapper)
    assert idle.restored() == ""
    assert "alpha_query" in one.restored()


@pytest.mark.parametrize("source", ["resume", "fork"])
def test_a_session_resumed_in_a_new_client_process_restores_nothing(client, tmp_path, source):
    """Chosen over showing what may be another session's: the new process can't be matched to the old one.
    Its first write removes the old client's file."""
    old = client()
    old.search("alpha_query")
    assert "alpha_query" in old.restored(source)  # the same process still gets it
    before = _journals(tmp_path)
    old.close()
    new = client()
    assert new.restored(source) == ""
    new.search("beta_query")
    assert len(before) == 1 and len(_journals(tmp_path)) == 1 and not before & _journals(tmp_path)


def test_a_shared_http_server_leaves_nothing_for_a_client_with_the_same_parent(client, tmp_path):
    """Here the common parent is the stand-in: it starts the shared server, and runs the hook."""
    shell = client()
    shell.search("somebody_elses_query", transport="http")
    assert _journals(tmp_path) == set()
    assert shell.restored() == ""


def test_a_real_stdio_server_writes_the_journal(tmp_path):
    """The flag is set by run_stdio_server itself, not only by the stand-in above."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def use():
        env = {**os.environ, "PYTHONPATH": SRC, "CODE_INDEX_PATH": str(tmp_path / "index")}
        env.pop("JCODEMUNCH_LIVE_JOURNAL", None)
        params = StdioServerParameters(command=sys.executable, args=["-m", "jcodemunch_mcp"], env=env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            await session.call_tool("search_symbols", {"repo": "no/such", "query": "alpha_query"})
            return _journals(tmp_path)
    assert len(asyncio.run(asyncio.wait_for(use(), 90))) == 1
