"""A keyring reference that did not resolve is never used as the HTTP token (L-430).

``JCODEMUNCH_HTTP_TOKEN`` may be set to ``keyring:<name>``, and at startup the
resolver replaces that text with the secret stored under ``<name>``. When the
lookup fails (no such entry, no ``keyring`` package, a backend error, or a bare
``keyring:`` with no name) the resolver leaves the reference text in place. The
HTTP transports then treated that text as a configured token: the bearer check
compared requests against it, and the startup warning about an open server
stayed quiet. ``config`` reported the token as set.

Now a value that still carries the ``keyring:`` prefix after resolution counts
as unresolved, whatever the reason. ``serve`` on an HTTP transport exits 1 before
it binds and says which variable and entry failed, the auth middleware refuses to
build around it, the ingest gate treats it as no token, and ``config`` reports
it as unresolved. stdio never reads the token, so it still starts.

NON-VACUITY: on main, the serve tests start a server (the subprocess runs until
its timeout and the in-process runners reach ``uvicorn``), the middleware is
built around the reference text, the ingest gate reports a token present, and
``config`` prints the row as ``set``.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from jcodemunch_mcp import credentials as _creds
from jcodemunch_mcp import server as S

_SRC = Path(__file__).resolve().parents[1] / "src"
_REF = "keyring:jcm-test-entry-that-does-not-exist"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in _creds.CREDENTIAL_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    _creds._resolution_source.clear()
    yield
    _creds._resolution_source.clear()


def _fake_keyring(returns=None, raises=None):
    fake = MagicMock()
    if raises is not None:
        fake.get_password.side_effect = raises
    else:
        fake.get_password.return_value = returns
    return fake


# --- every failure state leaves an unresolved value, and it is named ---------


def _state_missing_entry(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", _REF)
    with patch.dict(sys.modules, {"keyring": _fake_keyring(returns=None)}):
        _creds.resolve_credentials_in_env()


def _state_backend_raises(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", _REF)
    with patch.dict(
        sys.modules, {"keyring": _fake_keyring(raises=RuntimeError("locked"))}
    ):
        _creds.resolve_credentials_in_env()


def _state_no_package(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", _REF)
    with patch.dict(sys.modules, {"keyring": None}):
        _creds.resolve_credentials_in_env()


def _state_bare_prefix(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", "keyring:")
    with patch.dict(sys.modules, {"keyring": _fake_keyring(returns="never-used")}):
        _creds.resolve_credentials_in_env()


def _state_leading_space(monkeypatch):
    # The resolver tests the raw value, so " keyring:x" is never resolved.
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", " " + _REF)
    with patch.dict(sys.modules, {"keyring": _fake_keyring(returns="never-used")}):
        _creds.resolve_credentials_in_env()


def _state_never_resolved(monkeypatch):
    # The resolver's own call site swallows any exception, so a reference
    # can reach the transport without resolution having run at all.
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", _REF)


_STATES = {
    "missing_entry": _state_missing_entry,
    "backend_raises": _state_backend_raises,
    "no_package": _state_no_package,
    "bare_prefix": _state_bare_prefix,
    "leading_space": _state_leading_space,
    "never_resolved": _state_never_resolved,
}


@pytest.mark.parametrize("state", sorted(_STATES))
def test_a_failed_lookup_is_reported_as_unresolved(monkeypatch, state):
    _STATES[state](monkeypatch)
    assert _creds.unresolved_keyring_reference("JCODEMUNCH_HTTP_TOKEN") is not None


def test_a_resolved_or_plain_token_is_not_unresolved(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", "keyring:good")
    with patch.dict(sys.modules, {"keyring": _fake_keyring(returns="s3cret-value")}):
        _creds.resolve_credentials_in_env()
    assert os.environ["JCODEMUNCH_HTTP_TOKEN"] == "s3cret-value"
    assert _creds.unresolved_keyring_reference("JCODEMUNCH_HTTP_TOKEN") is None
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", "plain-token")
    assert _creds.unresolved_keyring_reference("JCODEMUNCH_HTTP_TOKEN") is None
    monkeypatch.delenv("JCODEMUNCH_HTTP_TOKEN")
    assert _creds.unresolved_keyring_reference("JCODEMUNCH_HTTP_TOKEN") is None


# --- nothing builds a token check around the reference text -----------------


@pytest.mark.parametrize("state", sorted(_STATES))
def test_the_auth_middleware_refuses_an_unresolved_token(monkeypatch, state):
    _STATES[state](monkeypatch)
    with pytest.raises(RuntimeError, match="JCODEMUNCH_HTTP_TOKEN"):
        S._make_auth_middleware()


@pytest.mark.parametrize("state", sorted(_STATES))
def test_the_ingest_gate_treats_an_unresolved_token_as_none(monkeypatch, state):
    from jcodemunch_mcp.runtime import http_routes

    _STATES[state](monkeypatch)
    assert http_routes._http_auth_token_present() is False


@pytest.mark.parametrize("runner", ["run_sse_server", "run_streamable_http_server"])
def test_an_http_runner_exits_before_it_serves(monkeypatch, capsys, runner):
    _state_missing_entry(monkeypatch)
    reached = []

    async def _never(self, *a, **k):
        reached.append(True)

    with patch("uvicorn.Server.serve", _never):
        with pytest.raises(SystemExit) as exc:
            asyncio.run(getattr(S, runner)("127.0.0.1", 0))
    assert not reached, "the server started with an unresolved token"
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert (
        "JCODEMUNCH_HTTP_TOKEN" in err and "jcm-test-entry-that-does-not-exist" in err
    )


# --- through the CLI, as a user runs it ----------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if k not in _creds.CREDENTIAL_ENV_VARS}
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        CODE_INDEX_PATH=str(tmp_path / "ci"),
        PYTHONPATH=str(_SRC),
        PYTHONIOENCODING="utf-8",
        # Never ask a real keyring: the null backend finds nothing, and with
        # no keyring package installed the lookup fails on import instead.
        PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
        JCODEMUNCH_HTTP_TOKEN=_REF,
    )
    env.update(extra)
    return env


@pytest.mark.parametrize("transport", ["sse", "streamable-http"])
def test_serve_on_http_refuses_to_start(tmp_path, transport):
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "jcodemunch_mcp.server",
                "serve",
                "--transport",
                transport,
                "--host",
                "127.0.0.1",
                "--port",
                str(_free_port()),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_env(tmp_path),
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("serve kept running with an unresolved keyring token")
    assert proc.returncode == 1, proc.stderr[-2000:]
    assert "JCODEMUNCH_HTTP_TOKEN" in proc.stderr
    assert "jcm-test-entry-that-does-not-exist" in proc.stderr


def test_serve_on_stdio_still_starts(tmp_path):
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "jcodemunch_mcp.server",
            "serve",
            "--transport",
            "stdio",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env(tmp_path),
        timeout=60,
    )
    assert "not starting." not in proc.stderr, proc.stderr[-2000:]
    assert proc.returncode == 0, proc.stderr[-2000:]


def test_config_reports_the_token_as_unresolved(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "jcodemunch_mcp.server", "config"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env(tmp_path, JCODEMUNCH_TRANSPORT="streamable-http", NO_COLOR="1"),
        timeout=120,
    )
    line = next(
        (l for l in proc.stdout.splitlines() if "JCODEMUNCH_HTTP_TOKEN" in l), None
    )
    assert line is not None, proc.stdout[-3000:]
    assert f"unresolved ({_REF})" in line, line
    assert " set " not in f" {line} ", line
    assert (
        "serve will not start: streamable-http on 127.0.0.1 needs a usable JCODEMUNCH_HTTP_TOKEN"
        in proc.stdout
    )


def test_org_report_never_sends_the_reference_as_a_token(monkeypatch):
    from jcodemunch_mcp.org import report

    _state_missing_entry(monkeypatch)
    with patch("httpx.post") as post:
        out = report._post_to_endpoint("http://127.0.0.1:9", {"org_id": "o"})
    post.assert_not_called()
    assert out["reported"] is False and "JCODEMUNCH_HTTP_TOKEN" in out["error"]


def test_serve_with_the_watcher_refuses_before_the_watcher_starts(tmp_path):
    pytest.importorskip("watchfiles")
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "jcodemunch_mcp.server",
                "serve",
                "--transport",
                "streamable-http",
                "--host",
                "127.0.0.1",
                "--port",
                str(_free_port()),
                "--watcher",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_env(tmp_path),
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("serve --watcher kept running with an unresolved keyring token")
    assert proc.returncode == 1, proc.stderr[-2000:]
    assert "not starting." in proc.stderr and "JCODEMUNCH_HTTP_TOKEN" in proc.stderr
