"""A default we ship never serves the network without a token (L-427).

The HTTP transports serve anyone who can reach them unless
``JCODEMUNCH_HTTP_TOKEN`` is set: a non-loopback bind without one prints a
warning and serves anyway (``server.py``). So the only thing standing between
a user who copies one of OUR defaults and an open server is the default itself.

Before this file, three did not hold:

- the ``.deb`` built by ``packaging/debian/build_deb.sh`` wrote
  ``"host": "0.0.0.0"`` and ``--host 0.0.0.0`` with no token, so enabling the
  service opened it to the network;
- ``docker-compose.yml`` published ``8901:8901`` on every host interface and
  defaulted the token to empty, and its Caddy service proxied 80/443 to the
  same unauthenticated server;
- the Odysseus recipe in ``CLIENTS.md`` and ``USER_GUIDE.md`` told users to
  run ``--host 0.0.0.0`` with the token unset.

The checks read the files as shipped. A recipe that must run without a token
(Odysseus sends no ``Authorization`` header) may bind one specific address,
never every interface.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent

ALL_INTERFACES = ("0.0.0.0", "::", "[::]")


def _tracked(pattern: str) -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", pattern],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split()
    return [ROOT / p for p in out]


# History files quote what used to be true; they are records, not instructions.
_HISTORY = {"CHANGELOG.md", "ISSUE-HISTORY.md"}
_HISTORY_DIRS = ("docs/workflows/", "docs/harness/", "docs/competitive/", "benchmarks/")


def _instruction_docs() -> list[Path]:
    docs = []
    for path in _tracked("*.md"):
        rel = path.relative_to(ROOT).as_posix()
        if rel in _HISTORY or rel.startswith(_HISTORY_DIRS):
            continue
        docs.append(path)
    return docs


def _code_blocks(text: str) -> list[str]:
    """Backtick and tilde fences, and indented blocks."""
    fenced = re.findall(r"^(`{3,}|~{3,})[^\n]*\n(.*?)^\1", text, flags=re.S | re.M)
    indented = re.findall(r"(?:^\n)((?:(?: {4}|\t)[^\n]*\n)+)", text, flags=re.M)
    return [body for _, body in fenced] + indented


# Every spelling a bind takes: the CLI flag, the env var, the config key.
_BIND = re.compile(
    r"""(?:--host[ =]|JCODEMUNCH_HOST[ =:]\s*|["']host["']\s*:\s*)["']?([^\s"',]+)"""
)


def _binds_all_interfaces(command: str) -> bool:
    return any(v in ALL_INTERFACES for v in _BIND.findall(command))


def _sets_a_token(block: str) -> bool:
    return re.search(r"JCODEMUNCH_HTTP_TOKEN(?:=|:[ \t]*)[\"']?[^\s\"'$]", block) is not None


def test_the_deb_binds_loopback():
    text = (ROOT / "packaging/debian/build_deb.sh").read_text(encoding="utf-8")
    assert '"host": "127.0.0.1"' in text
    exec_lines = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
    assert exec_lines, "the unit file lost its ExecStart line"
    for line in exec_lines:
        assert "--host 127.0.0.1" in line, line
    # The header comment shows how to open it WITH a token; only a line the
    # script runs or writes into the package counts.
    live = [ln for ln in text.splitlines() if "0.0.0.0" in ln and not ln.lstrip().startswith("#")]
    assert not live, (
        "build_deb.sh still binds 0.0.0.0; a .deb a user enables must not "
        f"serve the network without a token: {live}"
    )


def _compose() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def test_compose_publishes_the_server_on_loopback_only():
    service = _compose()["services"]["jcodemunch"]
    ports = service.get("ports", [])
    assert ports, "the jcodemunch service publishes nothing; this test needs a new reading"
    for port in ports:
        spec = str(port)
        assert spec.startswith("127.0.0.1:"), (
            f"{spec!r} publishes on every host interface; use 127.0.0.1:HOST:CONTAINER"
        )


def test_compose_refuses_to_start_without_a_token():
    """Caddy publishes 80/443 and proxies every request to the server, so a
    loopback publish alone does not keep it off the network. Compose's
    ``${VAR:?message}`` form stops ``docker compose up`` when the token is unset
    or empty, which an empty ``:-`` default never did."""
    env = _compose()["services"]["jcodemunch"]["environment"]
    token = [e for e in env if str(e).startswith("JCODEMUNCH_HTTP_TOKEN=")]
    assert len(token) == 1, env
    assert re.fullmatch(r"JCODEMUNCH_HTTP_TOKEN=\$\{JCODEMUNCH_HTTP_TOKEN:\?[^}]+\}", token[0]), token[0]


@pytest.mark.parametrize("path", _instruction_docs(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_no_doc_tells_a_user_to_serve_every_interface_without_a_token(path):
    for block in _code_blocks(path.read_text(encoding="utf-8")):
        if not any(_binds_all_interfaces(line) for line in block.splitlines()):
            continue
        assert _sets_a_token(block), (
            f"{path.name}: a command binds every interface and nothing in its block "
            f"sets JCODEMUNCH_HTTP_TOKEN:\n{block}"
        )


def test_no_doc_says_the_transport_refuses_a_tokenless_request():
    """The server warns and serves; a doc that says it refuses tells a user
    their open server is closed."""
    for path in _instruction_docs():
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"refuses every request from a non-loopback", text), path.name


def test_the_doc_scan_reads_the_files_it_claims_to():
    """Non-vacuity: the doc scan must see the recipe files, and the bind check
    must fire on the spelling it exists to catch."""
    names = {p.relative_to(ROOT).as_posix() for p in _instruction_docs()}
    assert {"CLIENTS.md", "USER_GUIDE.md", "GROQ.md", "examples/otel-collector/README.md"} <= names
    assert _binds_all_interfaces("jcodemunch-mcp serve --transport sse --host 0.0.0.0 --port 8848")
    assert _binds_all_interfaces("serve --host=0.0.0.0")
    assert not _binds_all_interfaces("serve --host 127.0.0.1")
    assert _binds_all_interfaces("JCODEMUNCH_HOST=0.0.0.0 jcodemunch-mcp serve")
    assert _binds_all_interfaces('{"host": "0.0.0.0", "port": 8901}')
    assert _binds_all_interfaces("serve --host '::'")
    assert not _sets_a_token("JCODEMUNCH_HTTP_TOKEN= jcodemunch-mcp serve")
    assert _sets_a_token("export JCODEMUNCH_HTTP_TOKEN=<long-random-string>")
    assert _code_blocks("x\n~~~bash\nserve --host 0.0.0.0\n~~~\n") == ["serve --host 0.0.0.0\n"]
    assert _code_blocks("x\n\n    serve --host 0.0.0.0\n") == ["    serve --host 0.0.0.0\n"]
