"""Several clients on one host share CODE_INDEX_PATH. The SessionStart hook must restore its own client's journal."""

import json
import os
import subprocess
import sys
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[1] / "src")

# A stand-in for the MCP client: it starts a server process that flushes its journal, and runs the hook when told to.
CLIENT = r'''
import json, subprocess, sys
search = sys.argv[1]
server = """
import sys
from jcodemunch_mcp.tools.session_journal import SessionJournal
from jcodemunch_mcp.tools.session_state import save_live_journal
journal = SessionJournal()
if sys.argv[1]:
    journal.record_search(sys.argv[1], 3)
    assert save_live_journal(journal)
"""
subprocess.run([sys.executable, "-c", server, search], check=True)
print("ready", flush=True)
sys.stdin.readline()
hook = "from jcodemunch_mcp.cli.hooks.snapshot import run_sessionstart; raise SystemExit(run_sessionstart())"
done = subprocess.run([sys.executable, "-c", hook], input=json.dumps({"source": "compact", "session_id": "s"}),
                      capture_output=True, text=True, check=True)
print(json.dumps(done.stdout), flush=True)
'''


def _start(tmp_path, search):
    env = {**os.environ, "PYTHONPATH": SRC, "CODE_INDEX_PATH": str(tmp_path)}
    client = subprocess.Popen([sys.executable, "-c", CLIENT, search], env=env, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert client.stdout.readline().strip() == "ready"
    return client


def _restored(client):
    out, _ = client.communicate("go\n", timeout=60)
    return json.loads(out.strip().splitlines()[-1])


def test_each_client_gets_its_own_searches_back(tmp_path):
    first = _start(tmp_path, "alpha_query")
    second = _start(tmp_path, "beta_query")  # writes last
    one, two = _restored(first), _restored(second)
    assert "alpha_query" in one and "beta_query" not in one
    assert "beta_query" in two and "alpha_query" not in two


def test_a_client_that_used_nothing_gets_nothing(tmp_path):
    busy = _start(tmp_path, "alpha_query")
    idle = _start(tmp_path, "")
    assert _restored(idle) == ""
    assert "alpha_query" in _restored(busy)
