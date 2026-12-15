"""Opt-in operator proxy transport for the fixed Jev HTTPS endpoints.

The decision client dials the fixed Jev hosts directly unless an operator sets
``SWITCHYARD_JEV_HTTPS_PROXY`` in the active Hermes profile's secret scope.
With that opt-in, every connection becomes ``CONNECT host:443`` through the
proxy followed by TLS to the pinned Jev host: certificate chain and hostname are
verified on the target, and also on the proxy for an ``https://`` proxy URL.
Nothing here ever falls back to a direct connection after a proxy failure.

The proxy setting comes only from the operator's profile scope. It is never a
tool argument, a model-visible value, a receipt field, or part of any message
this module raises. Stdlib only.
"""
from __future__ import annotations

import base64
import http.client
import io
import re
import socket
import ssl
import time
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

PROXY_SETTING_NAME = "SWITCHYARD_JEV_HTTPS_PROXY"
NO_PROXY_SETTING_NAME = "SWITCHYARD_JEV_NO_PROXY"
# Closed set of diagnostic sub-codes. None carries a host, URL, header or credential.
PROXY_ERROR_DETAILS = frozenset(
    {
        "proxy_config_invalid",
        "proxy_connect_failed",
        "proxy_tls_failed",
        "proxy_auth_required",
        "proxy_refused",
        "proxy_target_tls_failed",
    }
)
_MAX_SETTING_CHARS = 2048
_MAX_CONNECT_RESPONSE_BYTES = 8192
_MAX_NO_PROXY_ENTRIES = 64
_UNSAFE_TEXT = re.compile(r"[\x00-\x20\x7f-\uffff]")
_SAFE_TARGET_HOST = re.compile(r"[A-Za-z0-9.-]{1,253}")
_STATUS_LINE = re.compile(rb"HTTP/1\.[01] ([0-9]{3})(?: |$)")


class ProxyConfigError(ValueError):
    """The operator proxy setting is present but unusable. Never echoes the setting."""

    detail = "proxy_config_invalid"

    def __init__(self) -> None:
        super().__init__("Jev HTTPS proxy setting is invalid")


class ProxyTransportError(Exception):
    """A proxied connection could not be established. ``detail`` is a closed-set code."""

    def __init__(self, detail: str) -> None:
        if detail not in PROXY_ERROR_DETAILS:
            detail = "proxy_connect_failed"
        super().__init__(f"Jev proxy connection failed: {detail}")
        self.detail = detail


@dataclass(frozen=True)
class ProxySettings:
    """A validated proxy. The repr never shows the host, port or credential."""

    scheme: str
    host: str
    port: int
    authorization: str | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        return f"ProxySettings(scheme={self.scheme!r}, authenticated={self.authorization is not None})"

    @property
    def route(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)


def parse_proxy_url(value: Any) -> ProxySettings:
    """Validate ``http://`` or ``https://`` ``[user[:password]@]host[:port]``.

    Anything else (another scheme, a path, query or fragment, whitespace, an
    empty host, a bad port, a control character) raises ``ProxyConfigError``.
    """
    if type(value) is not str:
        raise ProxyConfigError()
    text = value.strip()
    if not text or len(text) > _MAX_SETTING_CHARS or _UNSAFE_TEXT.search(text):
        raise ProxyConfigError()
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise ProxyConfigError() from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host or not host.isascii():
        raise ProxyConfigError()
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProxyConfigError()
    if port is None:
        port = 443 if scheme == "https" else 80
    if not 1 <= port <= 65535:
        raise ProxyConfigError()
    authorization = None
    if "@" in parts.netloc:
        try:
            user = urllib.parse.unquote(parts.username or "", errors="strict")
            secret_part = urllib.parse.unquote(parts.password or "", errors="strict")
        except UnicodeDecodeError:
            raise ProxyConfigError() from None
        if not user or ":" in user or re.search(r"[\x00-\x1f\x7f]", user + secret_part):
            raise ProxyConfigError()
        token = base64.b64encode(f"{user}:{secret_part}".encode()).decode("ascii")
        authorization = f"Basic {token}"
    return ProxySettings(scheme, host.lower(), port, authorization)


def parse_no_proxy(value: Any) -> tuple[tuple[str, int | None], ...]:
    """Parse comma or whitespace separated bypass entries into ``(suffix, port)`` pairs.

    ``*`` bypasses everything, ``example.com`` / ``.example.com`` / ``*.example.com``
    match the host and its subdomains, and an optional ``:port`` narrows the match.
    Malformed entries are dropped, which keeps traffic on the proxy. Address and
    CIDR entries are not supported: the Jev hosts are fixed DNS names.
    """
    if type(value) is not str:
        return ()
    entries: list[tuple[str, int | None]] = []
    for token in re.split(r"[\s,]+", value.strip().lower()):
        if not token or len(token) > 255 or _UNSAFE_TEXT.search(token):
            continue
        port: int | None = None
        name, _, tail = token.rpartition(":")
        if name and tail.isdigit():
            token, port = name, int(tail)
        if token == "*":
            entries.append(("*", port))
            continue
        token = token.removeprefix("*.").lstrip(".").rstrip(".")
        if token and _SAFE_TARGET_HOST.fullmatch(token):
            entries.append((token, port))
        if len(entries) >= _MAX_NO_PROXY_ENTRIES:
            break
    return tuple(entries)


def no_proxy_matches(entries: tuple[tuple[str, int | None], ...], host: str, port: int) -> bool:
    host = host.lower().rstrip(".")
    for name, entry_port in entries:
        if entry_port is not None and entry_port != port:
            continue
        if name == "*" or host == name or host.endswith("." + name):
            return True
    return False


def proxy_from_scope(host: str, port: int) -> ProxySettings | None:
    """Resolve the operator proxy for a pinned target from the active profile scope.

    Returns None (direct) when the setting is absent or blank, when the host
    cannot supply a scope at all, or when ``SWITCHYARD_JEV_NO_PROXY`` names the
    target. A present but invalid setting raises ``ProxyConfigError``; so does a
    scope read that fails while the host is present: neither may become direct.
    """
    from .host_compat import require_host_attr

    try:
        read_scope = require_host_attr("agent.secret_scope", "get_secret")
    except ImportError:
        return None
    try:
        raw = read_scope(PROXY_SETTING_NAME)
        bypass = read_scope(NO_PROXY_SETTING_NAME)
    except Exception:  # noqa: BLE001 -- an unreadable scope must not become a direct call
        raise ProxyConfigError() from None
    if raw is None or (type(raw) is str and not raw.strip()):
        return None
    settings = parse_proxy_url(raw)
    if no_proxy_matches(parse_no_proxy(bypass), host, port):
        return None
    return settings


def pool_route(settings: ProxySettings | None, authorization_slot: int | None) -> tuple[Any, ...] | None:
    """Pool-key element that keeps proxied and direct sockets, and different proxies, apart."""
    if settings is None:
        return None
    return (*settings.route, authorization_slot)


def _is_verifying(context: Any) -> bool:
    # ``ssl._SSLContext`` is the C base of every context class. A platform-trust
    # wrapper the host injects over ``ssl.SSLContext`` (truststore) is not a base of
    # the stdlib or explicit-CA contexts the host also hands out, so checking against
    # ``ssl.SSLContext`` alone would wrongly refuse a verifying context.
    return (
        isinstance(context, (ssl.SSLContext, getattr(ssl, "_SSLContext", ssl.SSLContext)))
        and context.verify_mode == ssl.CERT_REQUIRED
        and context.check_hostname is True
    )


def _arm(sock: Any, deadline: float) -> None:
    """Bound the next blocking step of connection setup by what is left of the timeout."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Jev proxy connection setup timed out")
    sock.settimeout(remaining)


@contextmanager
def _translate(tls_detail: str):
    """Map socket and TLS failures to closed-set codes; timeouts keep their type."""
    try:
        yield
    except (ProxyTransportError, TimeoutError):
        raise
    except ssl.SSLError:
        raise ProxyTransportError(tls_detail) from None
    except OSError:
        raise ProxyTransportError("proxy_connect_failed") from None


class _TlsInTls:
    """Socket-like verified TLS session carried inside an established TLS socket.

    ``http.client`` needs ``sendall``, ``makefile``, ``settimeout`` and ``close``.
    The inner session runs on memory BIOs; ``outer`` carries its bytes.
    """

    def __init__(self, outer: ssl.SSLSocket, context: ssl.SSLContext, hostname: str, deadline: float) -> None:
        self._outer = outer
        self._deadline: float | None = deadline
        self._incoming = ssl.MemoryBIO()
        self._outgoing = ssl.MemoryBIO()
        self._ssl = context.wrap_bio(self._incoming, self._outgoing, server_hostname=hostname)
        self._run(self._ssl.do_handshake)
        self._deadline = None

    def _flush(self) -> None:
        pending = self._outgoing.read()
        if pending:
            self._outer.sendall(pending)

    def _run(self, operation: Any, *args: Any) -> Any:
        while True:
            if self._deadline is not None:
                _arm(self._outer, self._deadline)
            try:
                result = operation(*args)
            except ssl.SSLWantReadError:
                self._flush()
                chunk = self._outer.recv(16384)
                if chunk:
                    self._incoming.write(chunk)
                else:
                    self._incoming.write_eof()
                continue
            except ssl.SSLWantWriteError:
                self._flush()
                continue
            self._flush()
            return result

    def sendall(self, data: Any) -> None:
        view = memoryview(data).cast("B")
        while view:
            written = self._run(self._ssl.write, view)
            view = view[written:]

    def recv_into(self, buffer: Any, nbytes: int = 0) -> int:
        size = nbytes or len(buffer)
        try:
            return int(self._run(self._ssl.read, size, buffer))
        except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
            return 0  # end of stream, as an SSLSocket reports a peer close

    def makefile(self, mode: str = "rb", buffering: int | None = None, **_kwargs: Any) -> Any:
        if mode != "rb":
            raise ValueError("only binary reads are supported")
        return io.BufferedReader(_TlsReader(self))

    def settimeout(self, value: float | None) -> None:
        self._outer.settimeout(value)

    def gettimeout(self) -> float | None:
        return self._outer.gettimeout()

    def close(self) -> None:
        self._outer.close()


class _TlsReader(io.RawIOBase):
    def __init__(self, transport: _TlsInTls) -> None:
        self._transport = transport

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        return self._transport.recv_into(buffer)


def _send_connect(sock: Any, host: str, port: int, authorization: str | None, deadline: float) -> None:
    if not _SAFE_TARGET_HOST.fullmatch(host):
        raise ProxyTransportError("proxy_refused")
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if authorization is not None:
        lines.append(f"Proxy-Authorization: {authorization}")
    request = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
    with _translate("proxy_tls_failed"):
        _arm(sock, deadline)
        sock.sendall(request)
        received = b""
        while b"\r\n\r\n" not in received:
            if len(received) > _MAX_CONNECT_RESPONSE_BYTES:
                raise ProxyTransportError("proxy_refused")
            _arm(sock, deadline)
            chunk = sock.recv(4096)
            if not chunk:
                raise ProxyTransportError("proxy_refused")
            received += chunk
    head, _, extra = received.partition(b"\r\n\r\n")
    match = _STATUS_LINE.match(head.split(b"\r\n", 1)[0])
    if match is None:
        raise ProxyTransportError("proxy_refused")
    status = int(match.group(1))
    if status == 407:
        raise ProxyTransportError("proxy_auth_required")
    # A tunnel is a 2xx. Redirects are never followed, and bytes after the headers
    # cannot be a TLS server reply, since the client speaks first.
    if not 200 <= status < 300 or extra:
        raise ProxyTransportError("proxy_refused")


def open_tunnel(settings: ProxySettings, host: str, port: int, context: Any, timeout: float) -> Any:
    """Open a verified TLS connection to ``host:port`` through the proxy, or raise.

    Returns a socket-like object that ``http.client`` can use. A failure closes
    every socket opened here and raises ``ProxyTransportError`` or ``TimeoutError``.
    """
    if not _is_verifying(context):
        raise ProxyTransportError("proxy_tls_failed")
    deadline = time.monotonic() + timeout
    with _translate("proxy_tls_failed"):
        raw = socket.create_connection((settings.host, settings.port), timeout=timeout)
    sock: Any = raw
    try:
        try:
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        if settings.scheme == "https":
            with _translate("proxy_tls_failed"):
                _arm(raw, deadline)
                sock = context.wrap_socket(raw, server_hostname=settings.host)
        _send_connect(sock, host, port, settings.authorization, deadline)
        with _translate("proxy_target_tls_failed"):
            if settings.scheme == "https":
                tunnel: Any = _TlsInTls(sock, context, host, deadline)
            else:
                _arm(sock, deadline)
                tunnel = context.wrap_socket(sock, server_hostname=host)
        tunnel.settimeout(timeout)
        return tunnel
    except BaseException:
        for opened in (sock, raw):
            try:
                opened.close()
            except Exception:  # noqa: BLE001 -- closing a failed setup never masks its error
                pass
        raise


class ProxiedHTTPSConnection(http.client.HTTPSConnection):
    """``HTTPSConnection`` whose socket is a verified tunnel through the operator proxy."""

    def __init__(self, host: str, port: int | None, *, proxy: ProxySettings, timeout: float, context: Any) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._switchyard_proxy = proxy

    def connect(self) -> None:
        self.sock = open_tunnel(
            self._switchyard_proxy, self.host, self.port, self._context, float(self.timeout)
        )
