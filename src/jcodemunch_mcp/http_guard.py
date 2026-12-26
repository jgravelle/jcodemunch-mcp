"""Which requests a server without a token answers over HTTP.

A web page can reach a server on the visitor's own machine. It cannot read the
answer from another origin, unless its own name is made to resolve to this
machine (DNS rebinding): then the browser treats the server as the page's own
site. Two headers give such a page away, and no page can change either: `Host`
is the name in the address it used, `Origin` is the site it came from.

The rule, applied only when `JCODEMUNCH_HTTP_TOKEN` is not set (with a token the
page has no way to send it):

* server bound to a loopback address: `Host` must be localhost, an IP address
  or a name in `allowed_hosts`. An address passes because a page reached by
  address cannot have been rebound.
* server bound to another address on purpose: `Host` is not checked.
* always: a web `Origin` must be a loopback name or address, a listed name, or
  the same IP address as the request's own `Host`. A bare IP is not enough by
  itself: a stranger's page can be served from one.

A request with no `Origin` passes: programs do not send one, browsers put one
on every POST. A browser or editor extension passes by its scheme
(`_EXTENSION_SCHEMES`): the browser writes `Origin`, and a web page's is always
http or https. Any other scheme is judged by its host, as a page is.
`null` and `file://` never pass and cannot be listed: any page can have `null`
sent for it (a sandboxed frame), so only a token tells the caller apart.

The decision is `refusal()`, a pure function; the middleware only reads headers.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any, Iterable, Optional, Union

logger = logging.getLogger(__name__)

ENV_VAR = "JCODEMUNCH_ALLOWED_HOSTS"
CONFIG_KEY = "allowed_hosts"

_IP = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# `host[:port]`, or `[v6][:port]`. Anything else (a path, a user name, a space)
# is not an authority and is never trimmed into one.
_AUTHORITY = re.compile(r"(?:\[([0-9A-Za-z:.%]+)\]|([^\s\[\]:/\\?#@,]+))(?::[0-9]{0,5})?")
_ORIGIN = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*)://(.*)", re.DOTALL)
_EXTENSION_SCHEMES = frozenset(
    {"chrome-extension", "moz-extension", "safari-web-extension", "vscode-webview"}
)


def host_of(authority: str) -> Optional[Union[str, _IP]]:
    """The host in ``host[:port]``: an address, a lower-case name, or None if unreadable."""
    match = _AUTHORITY.fullmatch(authority)
    if match is None:
        return None
    bracketed, plain = match.groups()
    if bracketed is not None:
        try:
            return _plain_ip(ipaddress.IPv6Address(bracketed))
        except ValueError:
            return None
    try:
        return ipaddress.IPv4Address(plain)
    except ValueError:
        return plain.lower().removesuffix(".") or None


def _plain_ip(address: _IP) -> _IP:
    """`::ffff:127.0.0.1` as the IPv4 address it stands for."""
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped if mapped is not None else address


def is_loopback(host: Optional[Union[str, _IP]]) -> bool:
    """True for a loopback address, `localhost` and any `*.localhost` (RFC 6761)."""
    if host is None:
        return False
    if isinstance(host, str):
        return host == "localhost" or host.endswith(".localhost")
    return host.is_loopback


def binds_loopback(bind_host: str) -> bool:
    """Whether a server told to listen on ``bind_host`` listens on loopback only."""
    text = bind_host.strip()
    try:
        return _plain_ip(ipaddress.ip_address(text.strip("[]"))).is_loopback
    except ValueError:
        return is_loopback(text.lower().removesuffix("."))


def read_allowed(value: Any) -> frozenset:
    """The hosts named by the `allowed_hosts` setting.

    An entry may be written as a name, `name:port` or a whole address with its
    scheme; the port is not compared. An entry that names no one host (a
    wildcard, an empty string) is left out, with a warning: a wildcard would
    let every page in.
    """
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple, set, frozenset)):
        return frozenset()
    hosts = set()
    for entry in value:
        host = _entry_host(entry)
        if host is None:
            logger.warning(
                "%s: %r is not one host name or address, so it allows nothing", CONFIG_KEY, entry
            )
        else:
            hosts.add(host)
    return frozenset(hosts)


def _entry_host(entry: Any) -> Optional[Union[str, _IP]]:
    if not isinstance(entry, str):
        return None
    text = entry.strip()
    try:
        return _plain_ip(ipaddress.ip_address(text))  # a bare IPv6 address has no brackets
    except ValueError:
        pass
    scheme = _ORIGIN.fullmatch(text)
    if scheme is not None:
        text = scheme.group(2).split("/", 1)[0]
    host = host_of(text)
    if not isinstance(host, str):
        return host
    if "*" in host:
        return None
    if not host.isascii():
        try:
            return host.encode("idna").decode("ascii")  # as a client sends it
        except UnicodeError:
            return None
    return host


def refusal(
    hosts: Iterable[str],
    origins: Iterable[str],
    *,
    loopback_bind: bool,
    allowed: frozenset,
) -> Optional[tuple[int, str, str]]:
    """``(status, header, value)`` for a request to refuse, None for one to answer.

    ``hosts`` and ``origins`` are every value the request carries for the header.
    A blank value counts as none: no browser sends one.
    """
    host_values = [v.strip() for v in hosts if v.strip()]
    if len(host_values) > 1:
        return 421, "Host", ", ".join(host_values)
    own = host_of(host_values[0]) if host_values else None
    if loopback_bind and host_values:
        if own is None or (isinstance(own, str) and not is_loopback(own) and own not in allowed):
            return 421, "Host", host_values[0]
    for origin in (v.strip() for v in origins):
        if origin and not _origin_ok(origin, own, allowed):
            return 403, "Origin", origin
    return None


def _origin_ok(origin: str, own: Optional[Union[str, _IP]], allowed: frozenset) -> bool:
    match = _ORIGIN.fullmatch(origin)
    if match is None:
        return False  # "null": a sandboxed frame or a local file, so any page
    scheme, rest = match.group(1).lower(), match.group(2)
    if scheme in _EXTENSION_SCHEMES:
        return True
    if scheme == "file":
        return False
    site = host_of(rest)
    if site is None:
        return False
    if is_loopback(site) or site in allowed:
        return True
    return not isinstance(site, str) and site == own


def _shown(value: str) -> str:
    """A header value as it may be written to a log: escaped and cut."""
    return ascii(value[:100])


def refusal_text(header: str, value: str) -> str:
    """What the client is told, and what the log says once."""
    return (
        f"Refused: this server has no token, and the request's {header} header {_shown(value)} "
        "does not name this machine. A web page that points its own name at this machine looks "
        f"the same. If you use this name yourself, add it to {ENV_VAR} (config key "
        f"`{CONFIG_KEY}`), or set JCODEMUNCH_HTTP_TOKEN and send it as a bearer token."
    )


class HostGuardMiddleware:
    """ASGI middleware that answers a refused request before any route sees it."""

    def __init__(self, app: Any, *, loopback_bind: bool, allowed: frozenset) -> None:
        self.app = app
        self.loopback_bind = loopback_bind
        self.allowed = allowed
        self._logged = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers") or []
        refused = refusal(
            [v.decode("latin-1") for k, v in headers if k.lower() == b"host"],
            [v.decode("latin-1") for k, v in headers if k.lower() == b"origin"],
            loopback_bind=self.loopback_bind,
            allowed=self.allowed,
        )
        if refused is None:
            await self.app(scope, receive, send)
            return
        status, header, value = refused
        text = refusal_text(header, value)
        if not self._logged:
            self._logged = True
            logger.warning("%s Later refusals are not logged.", text)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        from starlette.responses import JSONResponse

        await JSONResponse({"error": text}, status_code=status)(scope, receive, send)


def make_middleware(bind_host: str) -> Any:
    """The Starlette middleware for a server without a token on ``bind_host``."""
    from starlette.middleware import Middleware

    from . import config as config_module

    return Middleware(
        HostGuardMiddleware,
        loopback_bind=binds_loopback(bind_host),
        allowed=read_allowed(config_module.get(CONFIG_KEY, [])),
    )
