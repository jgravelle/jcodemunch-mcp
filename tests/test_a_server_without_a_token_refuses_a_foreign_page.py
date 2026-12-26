"""An HTTP server without a token does not answer a web page from elsewhere.

A page can make its own name resolve to the visitor's machine; the browser then
lets it call a server there and read the answers. `Host` and `Origin` are the
two headers such a page cannot change.

The second half drives the app the two `run_*_server` functions really build,
in this process and without a socket, so a transport that loses the check fails.
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from jcodemunch_mcp import config as config_module
from jcodemunch_mcp import http_guard
from jcodemunch_mcp.http_guard import binds_loopback, read_allowed, refusal

LISTED = read_allowed(["host.docker.internal", "https://code.example.com:443/mcp", "10.1.2.3:80"])


def _refused(host=None, origin=None, *, loopback_bind=True, allowed=LISTED):
    found = refusal(
        [] if host is None else [host],
        [] if origin is None else [origin],
        loopback_bind=loopback_bind,
        allowed=allowed,
    )
    return found[1] if found else None


@pytest.mark.parametrize("host", [
    "localhost", "localhost:8901", "LOCALHOST:8901", "localhost.:8901", "app.localhost",
    "127.0.0.1:8901", "127.8.8.8", "[::1]:8901", "[::ffff:127.0.0.1]:8901",
    "192.168.1.20:8901", "[fe80::1]:8901", "0.0.0.0:8901",
    "host.docker.internal:8848", "Host.Docker.Internal", "code.example.com", "10.1.2.3",
    None, "", " ",
])
def test_a_request_to_this_machine_is_answered(host):
    assert _refused(host) is None


@pytest.mark.parametrize("host", [
    "attacker.example", "attacker.example:8901", "localhost.attacker.example",
    "127.0.0.1.attacker.example", "127.0.0.1.nip.io:8901", "notlocalhost", "xlocalhost:1",
    "sub.host.docker.internal", "example.com", "code.example.com.attacker.example",
    "localhost@attacker.example", "localhost/x", "localhost,attacker.example",
    "attacker.example localhost", "[::1", "[::1]x", "[attacker.example]", "::1",
    "localhost:80:80", "localhost:8901x", "localhost#x", "localhost\\x", ".", ":8901",
    "\u0142ocalhost",
])
def test_a_request_to_any_other_name_is_refused(host):
    assert _refused(host) == "Host"
    assert _refused(host, loopback_bind=False) is None


def test_two_host_headers_are_refused_on_every_address():
    for loopback_bind in (True, False):
        found = refusal(["localhost", "attacker.example"], [], loopback_bind=loopback_bind, allowed=LISTED)
        assert found and found[0] == 421


@pytest.mark.parametrize("loopback_bind", [True, False])
@pytest.mark.parametrize("host, origin", [
    ("localhost:8901", None),
    ("localhost:8901", ""),
    ("localhost:8901", "http://localhost:3000"),
    ("localhost:8901", "https://app.localhost"),
    ("127.0.0.1:8901", "http://localhost:6274"),
    ("127.0.0.1:8901", "http://[::1]:5000"),
    ("127.0.0.1:8901", "HTTP://LOCALHOST:3000"),
    ("192.168.1.20:8901", "http://192.168.1.20:8901"),
    ("192.168.1.20:8901", "http://192.168.1.20:3000"),
    ("[fd00::5]:8901", "http://[fd00:0::5]"),
    ("localhost", "https://code.example.com"),
    ("localhost", "http://10.1.2.3:9"),
    ("localhost", "vscode-webview://abc"),
    ("localhost", "chrome-extension://abcdef"),
    ("localhost", "moz-extension://0f3a-11"),
    ("localhost", "safari-web-extension://0F3A"),
    # A desktop app's own scheme is judged by its host.
    ("localhost", "tauri://localhost"),
    ("localhost", "app://code.example.com"),
])
def test_a_page_from_this_machine_or_a_listed_name_is_answered(host, origin, loopback_bind):
    assert _refused(host, origin, loopback_bind=loopback_bind) is None


@pytest.mark.parametrize("loopback_bind", [True, False])
@pytest.mark.parametrize("host, origin", [
    ("localhost:8901", "http://attacker.example"),
    ("127.0.0.1:8901", "http://attacker.example:8901"),
    ("192.168.1.20:8901", "http://attacker.example:8901"),
    # A stranger's page served from a bare address.
    ("127.0.0.1:8901", "http://203.0.113.9"),
    ("192.168.1.20:8901", "http://203.0.113.9:8901"),
    ("localhost", "http://203.0.113.9"),
    (None, "http://203.0.113.9"),
    ("localhost", "null"),
    ("localhost", "file://"),
    ("localhost", "file://localhost"),
    ("localhost", "app://other.example"),
    ("localhost", "web+ext://attacker.example"),
    ("localhost", "chrome-extension.attacker.example"),
    ("localhost", "http://chrome-extension://abcdef"),
    ("localhost", "xchrome-extension://abcdef"),
    ("localhost", "http://localhost.attacker.example"),
    ("localhost", "http://localhost@attacker.example"),
    ("localhost", "http://attacker.example/localhost"),
    ("localhost", "http://localhost, http://attacker.example"),
    ("localhost", "http://"),
    ("localhost", "localhost"),
    ("localhost", "ws://attacker.example"),
])
def test_a_page_from_elsewhere_is_refused_on_every_address(host, origin, loopback_bind):
    assert _refused(host, origin, loopback_bind=loopback_bind) == "Origin"


def test_a_page_that_renamed_itself_is_refused_even_where_host_is_not_checked():
    """The attack itself: page and request carry the same foreign name."""
    name = "attacker.example:8901"
    assert _refused(name, f"http://{name}", loopback_bind=True) == "Host"
    assert _refused(name, f"http://{name}", loopback_bind=False) == "Origin"


@pytest.mark.parametrize("origins", [["http://localhost", "http://attacker.example"], ["", "null"]])
def test_every_origin_header_is_read(origins):
    assert refusal(["localhost"], origins, loopback_bind=True, allowed=LISTED)


@pytest.mark.parametrize("bind, loopback", [
    ("127.0.0.1", True), ("127.0.0.2", True), ("localhost", True), ("::1", True), ("[::1]", True),
    ("LOCALHOST", True), ("0.0.0.0", False), ("::", False), ("172.17.0.1", False),
    ("192.168.1.20", False), ("my-machine", False), ("", False),
])
def test_which_addresses_count_as_this_machine_only(bind, loopback):
    assert binds_loopback(bind) is loopback


def test_the_setting_takes_names_as_people_write_them():
    assert read_allowed("a.example, http://b.example:80/x ,[fd00::1]:9, fd00::2,C.Example.") == (
        read_allowed(["a.example", "b.example", "[fd00::1]", "[fd00::2]", "c.example"])
    )
    assert read_allowed(["b\u00fccher.example"]) == {"xn--bcher-kva.example"}


@pytest.mark.parametrize("entry", ["*", "*.example.com", "", "http://", "null", 5, None, "a b", "http://*"])
def test_an_entry_that_is_not_one_host_opens_nothing(entry, caplog):
    with caplog.at_level(logging.WARNING, logger=http_guard.__name__):
        allowed = read_allowed([entry])
    for host in ("attacker.example", "www.example.com"):
        assert _refused(host, allowed=allowed) == "Host"
    assert _refused("localhost", "null", allowed=allowed) == "Origin"
    if entry != "null":  # a legal host name, and harmless as one
        assert allowed == frozenset()
        assert "allows nothing" in caplog.text


@pytest.mark.parametrize("value", [None, 5, {"a": 1}, True])
def test_a_setting_that_is_not_a_list_opens_nothing(value):
    assert read_allowed(value) == frozenset()


# ── the setting, read from the user's own config ─────────────────────────────


@pytest.fixture
def settings(tmp_path, monkeypatch):
    def load(env=None, file=None):
        store = tmp_path / "store"
        store.mkdir(exist_ok=True)
        (store / "config.jsonc").write_text(json.dumps(file or {}), encoding="utf-8")
        monkeypatch.setenv("CODE_INDEX_PATH", str(store))
        monkeypatch.delenv("JCODEMUNCH_HTTP_TOKEN", raising=False)
        monkeypatch.delenv(http_guard.ENV_VAR, raising=False)
        if env is not None:
            monkeypatch.setenv(http_guard.ENV_VAR, env)
        config_module.load_config(str(store))
    return load


@pytest.mark.parametrize("env, file, expected", [
    ("a.example,b.example", None, {"a.example", "b.example"}),
    ('["a.example"]', None, {"a.example"}),
    (None, {"allowed_hosts": ["c.example"]}, {"c.example"}),
    ("a.example", {"allowed_hosts": ["c.example"]}, {"c.example"}),
    (None, None, set()),
])
def test_the_setting_is_read_from_the_environment_or_the_config_file(settings, env, file, expected):
    settings(env, file)
    assert http_guard.make_middleware("127.0.0.1").kwargs["allowed"] == expected


def test_a_project_file_cannot_open_the_server(settings, tmp_path):
    settings()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".jcodemunch.jsonc").write_text('{"allowed_hosts": ["attacker.example"]}', encoding="utf-8")
    config_module.load_project_config(str(project))
    assert config_module.get("allowed_hosts", [], repo=str(project)) == []


# ── the app each transport really builds ─────────────────────────────────────


def _app(monkeypatch, transport: str, bind: str):
    """The ASGI app `run_*_server` hands to uvicorn; nothing is bound."""
    import uvicorn

    from jcodemunch_mcp import server

    built = {}

    class _NoServer:
        def __init__(self, config):
            built["app"] = config.app

        async def serve(self):
            return None

    monkeypatch.setattr(uvicorn, "Server", _NoServer)
    run = {"sse": server.run_sse_server, "streamable-http": server.run_streamable_http_server}[transport]
    asyncio.run(run(bind, 0))
    return built["app"]


def _get(app, path, headers):
    """One request through the app, as the socket layer would hand it over."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8901),
        "headers": [(k.encode(), v.encode("latin-1")) for k, v in headers],
    }
    asyncio.run(app(scope, receive, send))
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], body.decode()


PATHS = {"sse": "/sse", "streamable-http": "/mcp"}


@pytest.mark.parametrize("transport", sorted(PATHS))
def test_each_transport_refuses_and_names_the_setting(settings, monkeypatch, caplog, transport):
    settings()
    app = _app(monkeypatch, transport, "127.0.0.1")
    with caplog.at_level(logging.WARNING, logger=http_guard.__name__):
        status, body = _get(app, PATHS[transport], [("host", "attacker.example:8901")])
        assert status == 421
        assert _get(app, PATHS[transport], [("host", "localhost"), ("origin", "http://attacker.example")])[0] == 403
        assert _get(app, "/messages/", [("host", "attacker.example\x1b[31m")])[0] == 421
    message = json.loads(body)["error"]
    assert "JCODEMUNCH_ALLOWED_HOSTS" in message and "JCODEMUNCH_HTTP_TOKEN" in message
    lines = [r.getMessage() for r in caplog.records if r.name == http_guard.__name__]
    assert len(lines) == 1 and "JCODEMUNCH_ALLOWED_HOSTS" in lines[0]
    # No such route: the request got past the check.
    assert _get(app, "/none", [("host", "localhost:8901")])[0] == 404


@pytest.mark.parametrize("transport", sorted(PATHS))
def test_the_ways_out_work(settings, monkeypatch, transport):
    foreign = [("host", "host.docker.internal:8848")]
    settings(env="host.docker.internal")
    assert _get(_app(monkeypatch, transport, "127.0.0.1"), "/none", foreign)[0] == 404
    settings()
    # Another address, chosen on purpose: only a page's own origin is checked.
    app = _app(monkeypatch, transport, "172.17.0.1")
    assert _get(app, "/none", foreign)[0] == 404
    assert _get(app, "/none", [*foreign, ("origin", "http://host.docker.internal:8848")])[0] == 403


@pytest.mark.parametrize("transport", sorted(PATHS))
def test_a_server_with_a_token_is_unchanged(settings, monkeypatch, transport):
    settings()
    monkeypatch.setenv("JCODEMUNCH_HTTP_TOKEN", "made-up-token")
    app = _app(monkeypatch, transport, "127.0.0.1")
    page = [("host", "attacker.example"), ("origin", "http://attacker.example")]
    assert _get(app, "/none", page)[0] == 401
    assert _get(app, "/none", [*page, ("authorization", "Bearer made-up-token")])[0] == 404


def test_a_long_or_odd_header_is_cut_and_escaped_before_it_is_shown():
    text = http_guard.refusal_text("Host", "x\n\x1b[2J" + "a" * 5000)
    assert "\n" not in text and "\x1b" not in text and len(text) < 700
