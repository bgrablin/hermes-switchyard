"""Synthetic offline tests for the opt-in Jev HTTPS proxy transport.

Every server here is a loopback protocol double with a throwaway CA generated
by the ``openssl`` command line tool. No provider, real proxy, real credential or
external network is involved. Dials to any non-loopback host are intercepted and
refused, so a silent direct fallback would be recorded and fail the test.
"""
from __future__ import annotations

import base64
import contextlib
import logging
import os
import selectors
import shutil
import socket
import sys
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from hermes_switchyard import client as module
from hermes_switchyard import host_compat, jev_proxy, receipt_state
from hermes_switchyard.client import DecisionClient
from hermes_switchyard.jev_proxy import ProxyConfigError, ProxySettings

_API_KEY = "test-key"
_API_KEY_B = "sk-proxy-test-key-0002"
_PROXY_USER = "proxyuser"
_PROXY_PASSWORD = "fixture-key-value"
_TARGET_HOST = module.urllib.parse.urlsplit(module.DEFAULT_ENDPOINT).hostname
_OK_BODY = b'{"model":"typesafe/jev-1.13","answers":{"answer":{"noul":0.9}},"usage":{}}'
_QUESTIONS = {"answer": {"type": "noul", "instructions": "Is it true?"}}
_SERVER_IO_TIMEOUT = 3.0
_STOP_CHECK_INTERVAL = 0.1


def _openssl(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


def _stdlib_context_class() -> type:
    """The stdlib ``ssl.SSLContext``, even when the Hermes host has injected the OS-trust wrapper.

    ``truststore.inject_into_ssl()`` (run by the host's TLS setup earlier in a shared test
    process) replaces ``ssl.SSLContext``. That wrapper verifies the peer chain after every
    handshake, including a server-side one, and on Windows it rejects a peer that sent no
    certificate, which is every loopback server double here. The doubles and the client
    context below therefore use the stdlib class, which keeps full chain and hostname
    verification against only the throwaway test CA. No global state is touched.

    While the wrapper is injected, the stdlib class's Python property setters
    (``verify_mode``, ``check_hostname``, ``verify_flags``) recurse through the rebound
    module name, so contexts made from it rely on the defaults of their protocol
    (``PROTOCOL_TLS_CLIENT`` verifies the chain and hostname; ``PROTOCOL_TLS_SERVER``
    verifies nothing) and are never reconfigured through those setters.
    """
    return next(
        (cls for cls in ssl.SSLContext.__mro__ if cls.__module__ == "ssl" and cls.__name__ == "SSLContext"),
        ssl.SSLContext,
    )


class _Pki:
    """Two CAs (one trusted by the client) and leaf certificates for the doubles."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.trusted = self._ca("trusted")
        self.other = self._ca("other")
        self.target = self._leaf("target", "trusted", f"DNS:{_TARGET_HOST}")
        self.target_wrong_name = self._leaf("target_wrong", "trusted", "DNS:other.example")
        self.target_untrusted = self._leaf("target_untrusted", "other", f"DNS:{_TARGET_HOST}")
        self.proxy = self._leaf("proxy", "trusted", "IP:127.0.0.1,DNS:localhost")
        self.proxy_wrong_name = self._leaf("proxy_wrong", "trusted", "DNS:other.example")
        self.proxy_untrusted = self._leaf("proxy_untrusted", "other", "IP:127.0.0.1,DNS:localhost")

    def _ca(self, name: str) -> tuple[str, str]:
        _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", f"{name}.key", cwd=self.root)
        _openssl(
            "req", "-x509", "-new", "-key", f"{name}.key", "-subj", f"/CN={name}-test-ca",
            "-days", "2", "-out", f"{name}.pem",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            cwd=self.root,
        )
        return str(self.root / f"{name}.pem"), str(self.root / f"{name}.key")

    def _leaf(self, name: str, ca: str, san: str) -> tuple[str, str]:
        _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", f"{name}.key", cwd=self.root)
        _openssl("req", "-new", "-key", f"{name}.key", "-subj", f"/CN={name}", "-out", f"{name}.csr", cwd=self.root)
        (self.root / f"{name}.ext").write_text(
            f"subjectAltName={san}\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature\n"
            "extendedKeyUsage=serverAuth\n",
            encoding="ascii",
        )
        _openssl(
            "x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key",
            "-CAcreateserial", "-days", "2", "-out", f"{name}.pem", "-extfile", f"{name}.ext",
            cwd=self.root,
        )
        return str(self.root / f"{name}.pem"), str(self.root / f"{name}.key")

    def server_context(self, leaf: tuple[str, str]) -> ssl.SSLContext:
        context = _stdlib_context_class()(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*leaf)
        return context

    def client_context(self) -> ssl.SSLContext:
        # ``PROTOCOL_TLS_CLIENT`` already requires and hostname-checks the peer chain.
        context = _stdlib_context_class()(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=self.trusted[0])
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
        return context


class _Server(threading.Thread):
    """Accepts loopback connections and serves each on its own thread."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        self.accepted = 0
        self._workers: list[threading.Thread] = []
        self._stopping = threading.Event()
        # Bounded, sanitized record of exceptions a double swallowed: where it
        # happened and the exception type only, never a message or any data.
        self.faults: list[str] = []
        self.start()

    def record_fault(self, exc: BaseException) -> None:
        frame = "?"
        tb = exc.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        if tb is not None:
            frame = f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}"
        if len(self.faults) < 8:
            self.faults.append(f"{type(self).__name__}.{frame}:{type(exc).__name__}:errno={getattr(exc, 'errno', None)}")

    def run(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.accepted += 1
            worker = threading.Thread(target=self._serve, args=(connection,), daemon=True)
            self._workers.append(worker)
            worker.start()

    def _serve(self, connection: socket.socket) -> None:
        try:
            # The worker owns its stream through close. Bound handshake and
            # setup I/O within the join deadline even if the peer stalls.
            with connection:
                connection.settimeout(_SERVER_IO_TIMEOUT)
                self.handle(connection)
        except Exception as exc:  # a double never fails the test by raising
            self.record_fault(exc)

    def handle(self, connection: socket.socket) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def stop(self) -> None:
        self._stopping.set()
        # close() alone can leave a Linux accept() blocked in the listener thread.
        with contextlib.suppress(OSError):
            self.listener.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self.listener.close()
        self.join(5)
        for worker in self._workers:
            worker.join(5)
        active = sum(worker.is_alive() for worker in self._workers)
        if self.is_alive() or active:
            raise AssertionError(f"{type(self).__name__} did not stop (listener={self.is_alive()}, workers={active})")


def _read_head(connection: Any) -> bytes | None:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            return None
        data += chunk
    return data


class _Target(_Server):
    """TLS server speaking minimal HTTP/1.1 with keep-alive."""

    def __init__(self, context: ssl.SSLContext, status: int = 200, body: bytes = _OK_BODY) -> None:
        self.context = context
        self.status = status
        self.body = body
        self.requests: list[dict[str, str]] = []
        self._disconnect = threading.Event()
        super().__init__()

    def shutdown_connections(self) -> None:
        # End existing keep-alives for the stale tunnel test. The next
        # connection must still be able to serve the replay.
        previous = self._disconnect
        self._disconnect = threading.Event()
        previous.set()

    def handle(self, connection: socket.socket) -> None:
        with self.context.wrap_socket(connection, server_side=True) as tls:
            self._respond(tls)

    def _respond(self, tls: ssl.SSLSocket) -> None:
        disconnect = self._disconnect

        def read() -> bytes:
            # Shutting down a duplicate socket need not wake a Windows TLS
            # read. Check cancellation between bounded reads instead.
            while not self._stopping.is_set() and not disconnect.is_set():
                try:
                    return tls.recv(4096)
                except TimeoutError:
                    continue
            return b""

        buffered = b""
        while True:
            tls.settimeout(_STOP_CHECK_INTERVAL)
            while b"\r\n\r\n" not in buffered:
                chunk = read()
                if not chunk:
                    return
                buffered += chunk
            head, _, rest = buffered.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            headers = {line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip() for line in lines[1:]}
            length = int(headers.get("content-length", "0"))
            while len(rest) < length:
                chunk = read()
                if not chunk:
                    return
                rest += chunk
            buffered = rest[length:]
            self.requests.append({"request_line": lines[0], **headers})
            reason = {200: "OK", 302: "Found"}.get(self.status, "Status")
            extra = "Location: https://elsewhere.invalid/\r\n" if self.status == 302 else ""
            tls.settimeout(_SERVER_IO_TIMEOUT)
            tls.sendall(
                f"HTTP/1.1 {self.status} {reason}\r\nContent-Type: application/json\r\n{extra}"
                f"Content-Length: {len(self.body)}\r\n\r\n".encode() + self.body
            )


class _Proxy(_Server):
    """A CONNECT proxy double. ``mode`` selects the reply to the CONNECT request."""

    def __init__(
        self,
        *,
        target: _Target | None = None,
        tls: ssl.SSLContext | None = None,
        mode: str = "ok",
        require_auth: str | None = None,
    ) -> None:
        self.target = target
        self.tls = tls
        self.mode = mode
        self.require_auth = require_auth
        self.connects: list[list[str]] = []
        self.captured = b""
        self.plain_http_drained = threading.Event()
        # Set once a tunnel has been shut down and closed on both sides.
        self.relays_closed = threading.Event()
        super().__init__()

    def handle(self, connection: Any) -> None:
        if self.tls is not None:
            with self.tls.wrap_socket(connection, server_side=True) as tls:
                self._connect(tls)
        else:
            self._connect(connection)

    def _connect(self, connection: Any) -> None:
        if self.mode == "plain_http_only":
            # Capture both bytes used by the assertion before the HTTP reply
            # lets a TLS client reset the connection and discard unread bytes.
            prefix = bytearray()
            while len(prefix) < 2:
                chunk = connection.recv(2 - len(prefix))
                if not chunk:
                    return
                prefix.extend(chunk)
            self.captured += prefix
            connection.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            # Drain until the client closes. Closing with unread ClientHello bytes
            # can reset TCP before the client sees the HTTP response.
            with contextlib.suppress(ConnectionResetError):
                while data := connection.recv(4096):
                    self.captured += data
            self.plain_http_drained.set()
            return
        head = _read_head(connection)
        if head is None:
            return
        lines = head.split(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
        self.connects.append(lines)
        mode = self.mode
        auth = next((line for line in lines if line.lower().startswith("proxy-authorization:")), None)
        if self.require_auth is not None and (auth is None or auth.split(":", 1)[1].strip() != self.require_auth):
            mode = "407"
        if mode == "407":
            connection.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic\r\n\r\n")
        elif mode == "403":
            connection.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        elif mode == "redirect":
            connection.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://elsewhere.invalid/\r\n\r\n")
        elif mode == "garbage":
            connection.sendall(b"not http at all\r\n\r\n")
        elif mode == "oversize":
            connection.sendall(b"HTTP/1.1 200 OK\r\n" + b"X-Pad: " + b"a" * 20000)
            self._stopping.wait(0.2)
        elif mode == "extra_bytes":
            connection.sendall(b"HTTP/1.1 200 OK\r\n\r\nINJECTED")
            self._stopping.wait(0.2)
        elif mode == "close":
            return
        elif mode == "hang":
            self._stopping.wait(3)
        elif mode == "ok":
            assert self.target is not None
            with socket.create_connection(("127.0.0.1", self.target.port), timeout=_SERVER_IO_TIMEOUT) as upstream:
                connection.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                self._relay(connection, upstream)

    @staticmethod
    def _ready(readable, writable, timeout):
        # A busy test process can have socket numbers beyond select()'s FD_SETSIZE.
        with selectors.DefaultSelector() as selector:
            interests = dict.fromkeys(readable, selectors.EVENT_READ)
            for end in writable:
                interests[end] = interests.get(end, 0) | selectors.EVENT_WRITE
            for end, events in interests.items():
                selector.register(end, events)
            ready = selector.select(timeout)
            return (
                [key.fileobj for key, mask in ready if mask & selectors.EVENT_READ],
                [key.fileobj for key, mask in ready if mask & selectors.EVENT_WRITE],
            )

    def _relay(self, client_side: Any, upstream: socket.socket) -> None:
        """Copy bytes both ways from one thread, then tear both ends down in order.

        One thread owns both sockets, so an ``SSLSocket`` is never read and written
        concurrently. When either side ends, bytes already read are flushed to the other
        side, and then both ends are shut down before they are closed: a thread blocked
        in ``recv`` is never left holding a half-closed socket, and the peer always
        sees the end of the stream. ``relays_closed`` is set only after that.
        """
        sockets = (client_side, upstream)
        outbox: dict[Any, bytearray] = {client_side: bytearray(), upstream: bytearray()}
        done = False
        try:
            for end in sockets:
                end.setblocking(False)
            while not done and not self._stopping.is_set():
                readable = [end for end in sockets if len(outbox[upstream if end is client_side else client_side]) < 65536]
                writable = [end for end in sockets if outbox[end]]
                buffered = [end for end in readable if getattr(end, "pending", lambda: 0)()]
                ready_read, ready_write = self._ready(readable, writable, 0 if buffered else _STOP_CHECK_INTERVAL)
                for end in dict.fromkeys(buffered + ready_read):
                    try:
                        data = end.recv(16384)
                    except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                        continue
                    if not data:
                        done = True
                        continue
                    if end is client_side:
                        self.captured += data
                    outbox[upstream if end is client_side else client_side] += data
                for end in ready_write:
                    try:
                        sent = end.send(bytes(outbox[end][:65536]))
                    except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                        continue
                    del outbox[end][:sent]
                if done:
                    # Flush what was read before the other side ended, then stop.
                    for end in sockets:
                        while outbox[end] and not self._stopping.is_set():
                            _, ready_write = self._ready([], [end], 1.0)
                            if not ready_write:
                                break
                            try:
                                del outbox[end][: end.send(bytes(outbox[end][:65536]))]
                            except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                                continue
        except (OSError, ValueError) as exc:
            self.record_fault(exc)
        finally:
            for end in sockets:
                with contextlib.suppress(OSError):
                    end.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(OSError):
                    end.close()
            self.relays_closed.set()


class _ProxyTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if shutil.which("openssl") is None:
            raise unittest.SkipTest("openssl command line tool is required for loopback TLS doubles")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.pki = _Pki(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self._servers: list[_Server] = []
        self.dials: list[tuple[str, int]] = []
        self.client_ctx = self.pki.client_context()
        real_create = socket.create_connection

        def guarded(address, *args, **kwargs):
            host, port = address[0], address[1]
            self.dials.append((host, port))
            if host not in ("127.0.0.1", "localhost"):
                raise ConnectionRefusedError("test refuses non-loopback dials")
            return real_create(address, *args, **kwargs)

        patches = [
            mock.patch.object(socket, "create_connection", guarded),
            mock.patch.object(module, "_ssl_context", lambda: self.client_ctx),
            mock.patch.dict(os.environ, {}, clear=False),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "ALL_PROXY"):
            os.environ.pop(name, None)
        handler = logging.NullHandler()
        module.logger.addHandler(handler)
        self.addCleanup(module.logger.removeHandler, handler)
        self.addCleanup(module.close_idle_connections)
        module.close_idle_connections()

    def run(self, result: Any = None) -> Any:
        """On a failing test, print the doubles' swallowed-exception record to stderr."""
        before = len(result.failures) + len(result.errors) if result is not None else 0
        outcome = super().run(result)
        if result is not None and len(result.failures) + len(result.errors) > before:
            faults = [fault for server in getattr(self, "_servers", []) for fault in server.faults]
            print(f"double faults for {self.id().rsplit('.', 1)[-1]}: {faults or 'none'}", file=sys.stderr)
        return outcome

    def serve(self, server: _Server) -> _Server:
        self._servers.append(server)
        self.addCleanup(server.stop)
        return server

    def target(self, leaf=None, **kwargs) -> _Target:
        return self.serve(_Target(self.pki.server_context(leaf or self.pki.target), **kwargs))  # type: ignore[return-value]

    def proxy(self, **kwargs) -> _Proxy:
        return self.serve(_Proxy(**kwargs))  # type: ignore[return-value]

    @staticmethod
    def settings(proxy: _Proxy, *, scheme: str = "http", host: str = "127.0.0.1", auth: bool = False) -> ProxySettings:
        userinfo = f"{_PROXY_USER}:{_PROXY_PASSWORD}@" if auth else ""
        return jev_proxy.parse_proxy_url(f"{scheme}://{userinfo}{host}:{proxy.port}")

    @staticmethod
    def decide(client: DecisionClient):
        return client.decide("public", _QUESTIONS, public_or_sanitized_data_ack=True)

    def failure_of(self, client: DecisionClient) -> BaseException:
        with self.assertRaises(Exception) as caught:
            self.decide(client)
        return caught.exception

    def assert_redacted(self, *texts: str) -> None:
        forbidden = (_API_KEY, _API_KEY_B, _PROXY_USER, _PROXY_PASSWORD, "127.0.0.1", "localhost", "Proxy-Authorization")
        for text in texts:
            for secret in forbidden:
                self.assertNotIn(secret, text)
            self.assertNotIn(base64.b64encode(f"{_PROXY_USER}:{_PROXY_PASSWORD}".encode()).decode(), text)


class PlatformTrustInjectionTests(unittest.TestCase):
    """The host may replace ``ssl.SSLContext`` with an OS-trust subclass (truststore)."""

    def test_verifying_check_accepts_the_stdlib_context_when_the_class_is_replaced(self):
        stdlib = _stdlib_context_class()
        explicit_ca = stdlib(ssl.PROTOCOL_TLS_CLIENT)  # verifying by default
        weak = stdlib(ssl.PROTOCOL_TLS_SERVER)  # verifies nothing by default
        injected = type("InjectedContext", (stdlib,), {})
        with mock.patch.object(ssl, "SSLContext", injected):
            self.assertIs(_stdlib_context_class(), stdlib)
            self.assertTrue(jev_proxy._is_verifying(explicit_ca))
            self.assertTrue(jev_proxy._is_verifying(injected(ssl.PROTOCOL_TLS_CLIENT)))
            self.assertFalse(jev_proxy._is_verifying(weak))
            self.assertFalse(jev_proxy._is_verifying(object()))


class ProxyUrlValidationTests(unittest.TestCase):
    def test_accepts_http_and_https_with_defaults(self):
        http = jev_proxy.parse_proxy_url("http://Proxy.Example:3128")
        self.assertEqual((http.scheme, http.host, http.port, http.authorization), ("http", "proxy.example", 3128, None))
        self.assertEqual(jev_proxy.parse_proxy_url("http://p.example").port, 80)
        self.assertEqual(jev_proxy.parse_proxy_url("HTTPS://p.example/").port, 443)
        self.assertEqual(jev_proxy.parse_proxy_url("https://[::1]:8443").host, "::1")

    def test_userinfo_becomes_basic_header_and_is_percent_decoded(self):
        parsed = jev_proxy.parse_proxy_url("http://us%40er:p%3Aw%2Fd@p.example:1")
        expected = base64.b64encode("us@er:p:w/d".encode()).decode()
        self.assertEqual(parsed.authorization, f"Basic {expected}")

    def test_rejects_unsupported_or_ambiguous_values(self):
        bad = [
            "", "   ", None, 3128, b"http://p:1", "p.example:3128", "socks5://p.example:1080",
            "ftp://p.example", "http://", "http://:3128", "http://p.example:0", "http://p.example:65536",
            "http://p.example:abc", "http://p.example/path", "http://p.example?x=1", "http://p.example#f",
            "http://p .example", "http://p.example\r\nX: y", "http://p.example\x00", "http://é.example",
            "http://@p.example", "http://:pw@p.example", "http://u%3Ax:pw@p.example",
            "http://u:p%0d%0aX@p.example", "http://u:%ff@p.example", "http://" + "a" * 3000,
        ]
        for value in bad:
            with self.subTest(value=repr(value)[:40]):
                with self.assertRaises(ProxyConfigError) as caught:
                    jev_proxy.parse_proxy_url(value)
                self.assertNotIn("p.example", str(caught.exception))
                self.assertEqual(caught.exception.detail, "proxy_config_invalid")

    def test_repr_hides_host_port_and_credentials(self):
        parsed = jev_proxy.parse_proxy_url(f"http://{_PROXY_USER}:{_PROXY_PASSWORD}@secret-host.example:3128")
        for text in (repr(parsed), str(parsed), f"{parsed!r}"):
            self.assertNotIn("secret-host", text)
            self.assertNotIn("3128", text)
            self.assertNotIn(_PROXY_PASSWORD, text)
            self.assertNotIn(_PROXY_USER, text)

    def test_error_codes_are_in_the_receipt_closed_set(self):
        self.assertTrue(jev_proxy.PROXY_ERROR_DETAILS <= receipt_state.HOSTED_ERROR_DETAILS)


class NoProxyTests(unittest.TestCase):
    def match(self, value, host="api.example.com", port=443):
        return jev_proxy.no_proxy_matches(jev_proxy.parse_no_proxy(value), host, port)

    def test_matches_exact_suffix_wildcard_and_star(self):
        self.assertTrue(self.match("api.example.com"))
        self.assertTrue(self.match("API.Example.COM."))
        self.assertTrue(self.match("example.com"))
        self.assertTrue(self.match(".example.com"))
        self.assertTrue(self.match("*.example.com"))
        self.assertTrue(self.match("other.test, example.com ; x"))
        self.assertTrue(self.match("*"))

    def test_does_not_match_lookalikes_or_other_ports(self):
        self.assertFalse(self.match(""))
        self.assertFalse(self.match(None))
        self.assertFalse(self.match("xexample.com"))
        self.assertFalse(self.match("example.com.evil.test"))
        self.assertFalse(self.match("api.example.com:8443"))
        self.assertTrue(self.match("api.example.com:443"))

    def test_malformed_and_unsupported_entries_keep_the_proxy(self):
        for value in ("10.0.0.0/8", "bad host", "a\x00b", "http://api.example.com", "[::1]", "x" * 400):
            with self.subTest(value=value[:20]):
                self.assertFalse(self.match(value))


class ScopeResolutionTests(unittest.TestCase):
    @staticmethod
    def scope(values):
        def fake(module_name, name):
            if (module_name, name) == ("agent.secret_scope", "get_secret"):
                return lambda key, default=None: values.get(key, default)
            raise ImportError("unavailable")

        return mock.patch.object(host_compat, "require_host_attr", fake)

    def test_unset_and_blank_are_direct(self):
        for values in ({}, {jev_proxy.PROXY_SETTING_NAME: ""}, {jev_proxy.PROXY_SETTING_NAME: "  \n"}):
            with self.scope(values):
                self.assertIsNone(jev_proxy.proxy_from_scope("openrouter.ai", 443))

    def test_set_value_is_validated_and_returned(self):
        with self.scope({jev_proxy.PROXY_SETTING_NAME: "http://p.example:3128"}):
            self.assertEqual(jev_proxy.proxy_from_scope("openrouter.ai", 443).port, 3128)

    def test_invalid_value_fails_closed(self):
        with self.scope({jev_proxy.PROXY_SETTING_NAME: "socks5://p.example:1"}):
            with self.assertRaises(ProxyConfigError):
                jev_proxy.proxy_from_scope("openrouter.ai", 443)
        with self.scope({jev_proxy.PROXY_SETTING_NAME: "bad", jev_proxy.NO_PROXY_SETTING_NAME: "*"}):
            with self.assertRaises(ProxyConfigError):
                jev_proxy.proxy_from_scope("openrouter.ai", 443)

    def test_no_proxy_selects_direct_only_for_a_matching_target(self):
        values = {jev_proxy.PROXY_SETTING_NAME: "http://p.example:1", jev_proxy.NO_PROXY_SETTING_NAME: "openrouter.ai"}
        with self.scope(values):
            self.assertIsNone(jev_proxy.proxy_from_scope("openrouter.ai", 443))
            self.assertIsNotNone(jev_proxy.proxy_from_scope("api.typesafe.ai", 443))

    def test_unreadable_scope_fails_closed_but_missing_host_is_direct(self):
        def broken(module_name, name):
            def get_secret(*_args, **_kwargs):
                raise RuntimeError("no scope for http://leak.example")

            return get_secret

        with mock.patch.object(host_compat, "require_host_attr", broken):
            with self.assertRaises(ProxyConfigError) as caught:
                jev_proxy.proxy_from_scope("openrouter.ai", 443)
            self.assertNotIn("leak.example", str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)
        with mock.patch.object(host_compat, "require_host_attr", mock.Mock(side_effect=ImportError("absent"))):
            self.assertIsNone(jev_proxy.proxy_from_scope("openrouter.ai", 443))

    def test_real_host_scope_isolates_profiles(self):
        try:
            set_scope = host_compat.require_host_attr("agent.secret_scope", "set_secret_scope")
            reset_scope = host_compat.require_host_attr("agent.secret_scope", "reset_secret_scope")
        except ImportError:
            self.skipTest("pinned Hermes agent.secret_scope is not importable here")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(jev_proxy.PROXY_SETTING_NAME, None)
            os.environ.pop(jev_proxy.NO_PROXY_SETTING_NAME, None)
            outer = set_scope({jev_proxy.PROXY_SETTING_NAME: "http://profile-a.example:3128"})
            try:
                self.assertEqual(jev_proxy.proxy_from_scope("openrouter.ai", 443).host, "profile-a.example")
                inner = set_scope({jev_proxy.PROXY_SETTING_NAME: "http://profile-b.example:3128"})
                try:
                    self.assertEqual(jev_proxy.proxy_from_scope("openrouter.ai", 443).host, "profile-b.example")
                finally:
                    reset_scope(inner)
                self.assertEqual(jev_proxy.proxy_from_scope("openrouter.ai", 443).host, "profile-a.example")
            finally:
                reset_scope(outer)
            self.assertIsNone(jev_proxy.proxy_from_scope("openrouter.ai", 443))


class DefaultDirectTests(_ProxyTestCase):
    def test_ambient_proxy_environment_is_ignored_and_dials_the_pinned_host(self):
        proxy = self.proxy(target=None)
        os.environ["HTTPS_PROXY"] = f"http://127.0.0.1:{proxy.port}"
        os.environ["https_proxy"] = f"http://127.0.0.1:{proxy.port}"
        with mock.patch.object(host_compat, "require_host_attr", mock.Mock(side_effect=ImportError("absent"))):
            client = DecisionClient(api_key=_API_KEY, timeout=2)
        self.assertIsNone(client._proxy)
        self.assertIsNone(client._pool_key[3])
        self.failure_of(client)
        self.assertEqual(self.dials, [(_TARGET_HOST, 443)])
        self.assertEqual(proxy.accepted, 0)

    def test_scope_without_a_proxy_setting_is_direct_and_uses_stdlib_connection(self):
        with ScopeResolutionTests.scope({}):
            client = DecisionClient(api_key=_API_KEY, timeout=2)
        self.assertIsNone(client._proxy)
        with mock.patch.object(jev_proxy, "ProxiedHTTPSConnection", side_effect=AssertionError("proxied class used")):
            self.failure_of(client)
        self.assertEqual(self.dials, [(_TARGET_HOST, 443)])

    def test_injected_transport_never_reads_the_proxy_setting(self):
        with ScopeResolutionTests.scope({jev_proxy.PROXY_SETTING_NAME: "socks5://invalid"}):
            client = DecisionClient(api_key=_API_KEY, transport=lambda payload: {})
        self.assertIsNone(client._proxy)

    def test_proxy_cannot_be_a_string_argument_or_a_tool_schema_field(self):
        for value in ("http://127.0.0.1:3128", 3128, {"host": "x"}):
            with self.assertRaises(ProxyConfigError):
                DecisionClient(api_key=_API_KEY, proxy=value)
        from hermes_switchyard import schemas

        text = repr([getattr(schemas, name) for name in dir(schemas) if not name.startswith("_")]).lower()
        self.assertNotIn("proxy", text)


class ProxiedDecisionTests(_ProxyTestCase):
    def run_decision(self, proxy: _Proxy, target: _Target, *, scheme="http", host="127.0.0.1", auth=False):
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy, scheme=scheme, host=host, auth=auth), timeout=5)
        self.addCleanup(client.close)
        return client, self.decide(client)

    def test_http_proxy_connect_tunnel_carries_verified_tls_to_the_pinned_host(self):
        target = self.target()
        proxy = self.proxy(target=target)
        client, result = self.run_decision(proxy, target)
        self.assertEqual(result["answers"]["answer"]["noul"], 0.9)
        self.assertEqual(proxy.connects[0][0], f"CONNECT {_TARGET_HOST}:443 HTTP/1.1")
        self.assertIn(f"Host: {_TARGET_HOST}:443", proxy.connects[0])
        self.assertEqual(target.requests[0]["authorization"], f"Bearer {_API_KEY}")
        self.assertNotIn("proxy-authorization", target.requests[0])
        # The proxy relays only inner TLS ciphertext: neither key nor payload is visible to it.
        self.assertNotIn(_API_KEY.encode(), proxy.captured)
        self.assertNotIn(b"Is it true?", proxy.captured)
        self.assertEqual({host for host, _ in self.dials}, {"127.0.0.1"})

    def test_https_proxy_uses_verified_tls_to_proxy_then_to_target(self):
        target = self.target()
        proxy = self.proxy(target=target, tls=self.pki.server_context(self.pki.proxy))
        client, result = self.run_decision(proxy, target, scheme="https")
        self.assertEqual(result["answers"]["answer"]["noul"], 0.9)
        self.assertEqual(proxy.connects[0][0], f"CONNECT {_TARGET_HOST}:443 HTTP/1.1")
        self.assertNotIn(_API_KEY.encode(), proxy.captured)
        self.assertEqual(target.requests[0]["authorization"], f"Bearer {_API_KEY}")

    def test_tunnels_carry_large_bodies_in_both_directions(self):
        payload = bytes(range(256)) * 1200  # 300 KB, many TLS records each way
        for scheme in ("http", "https"):
            with self.subTest(scheme=scheme):
                target = self.target(body=payload)
                tls = self.pki.server_context(self.pki.proxy) if scheme == "https" else None
                proxy = self.proxy(target=target, tls=tls)
                connection = jev_proxy.ProxiedHTTPSConnection(
                    _TARGET_HOST, 443, proxy=self.settings(proxy, scheme=scheme), timeout=5, context=self.client_ctx
                )
                self.addCleanup(connection.close)
                connection.request("POST", "/", body=payload, headers={"Content-Type": "application/octet-stream"})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), payload)
                self.assertEqual(target.requests[0]["content-length"], str(len(payload)))

    def test_https_proxy_by_dns_name_is_verified_against_its_certificate(self):
        target = self.target()
        proxy = self.proxy(target=target, tls=self.pki.server_context(self.pki.proxy))
        client, result = self.run_decision(proxy, target, scheme="https", host="localhost")
        self.assertEqual(result["answers"]["answer"]["noul"], 0.9)

    def test_proxy_credentials_go_only_to_the_proxy(self):
        expected = "Basic " + base64.b64encode(f"{_PROXY_USER}:{_PROXY_PASSWORD}".encode()).decode()
        for scheme in ("http", "https"):
            with self.subTest(scheme=scheme):
                module.close_idle_connections()
                target = self.target()
                tls = self.pki.server_context(self.pki.proxy) if scheme == "https" else None
                proxy = self.proxy(target=target, tls=tls, require_auth=expected)
                client, result = self.run_decision(proxy, target, scheme=scheme, auth=True)
                self.assertEqual(result["answers"]["answer"]["noul"], 0.9)
                self.assertIn(f"Proxy-Authorization: {expected}", proxy.connects[0])
                self.assertNotIn("proxy-authorization", target.requests[0])
                self.assertNotIn(_PROXY_PASSWORD.encode(), proxy.captured)
                self.assertNotIn(_PROXY_PASSWORD, repr(client.__dict__))

    def test_missing_proxy_credentials_report_auth_required_without_direct_fallback(self):
        target = self.target()
        proxy = self.proxy(target=target, require_auth="Basic expected")
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
        error = self.failure_of(client)
        self.assertEqual(module.hosted_error_detail(error), "proxy_auth_required")
        self.assertEqual(target.accepted, 0)
        self.assertEqual({host for host, _ in self.dials}, {"127.0.0.1"})
        self.assert_redacted(str(error), repr(error))

    def test_refusals_and_malformed_replies_are_closed_set_and_never_go_direct(self):
        for mode, expected in (
            ("403", "proxy_refused"),
            ("redirect", "proxy_refused"),
            ("garbage", "proxy_refused"),
            ("oversize", "proxy_refused"),
            ("extra_bytes", "proxy_refused"),
            ("close", "proxy_refused"),
        ):
            with self.subTest(mode=mode), self.assertLogs("hermes_switchyard", level="DEBUG") as logs:
                logging.getLogger("hermes_switchyard").debug("sentinel")
                target = self.target()
                proxy = self.proxy(target=target, mode=mode)
                client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
                error = self.failure_of(client)
                self.assertEqual(module.hosted_error_detail(error), expected)
                self.assertEqual(target.accepted, 0)
                self.assertEqual({host for host, _ in self.dials}, {"127.0.0.1"})
                self.assert_redacted(str(error), repr(error), *logs.output)

    def test_unreachable_proxy_is_proxy_connect_failed(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        client = DecisionClient(
            api_key=_API_KEY, proxy=jev_proxy.parse_proxy_url(f"http://127.0.0.1:{port}"), timeout=5
        )
        error = self.failure_of(client)
        self.assertEqual(module.hosted_error_detail(error), "proxy_connect_failed")
        self.assertEqual({host for host, _ in self.dials}, {"127.0.0.1"})
        self.assert_redacted(str(error), repr(error))

    def test_proxy_that_never_answers_times_out_without_direct_fallback(self):
        proxy = self.proxy(target=None, mode="hang")
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=0.4)
        error = self.failure_of(client)
        self.assertIsInstance(error, TimeoutError)
        self.assertEqual(module.hosted_error_detail(error), "timeout")
        self.assertEqual({host for host, _ in self.dials}, {"127.0.0.1"})

    def test_untrusted_or_misnamed_proxy_certificates_are_rejected(self):
        for leaf in (self.pki.proxy_untrusted, self.pki.proxy_wrong_name):
            with self.subTest(leaf=Path(leaf[0]).name):
                target = self.target()
                proxy = self.proxy(target=target, tls=self.pki.server_context(leaf))
                client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy, scheme="https"), timeout=5)
                error = self.failure_of(client)
                self.assertEqual(module.hosted_error_detail(error), "proxy_tls_failed")
                self.assertEqual(proxy.connects, [])
                self.assertEqual(target.accepted, 0)
                self.assert_redacted(str(error), repr(error))

    def test_https_proxy_never_downgrades_to_plaintext(self):
        target = self.target()
        proxy = self.proxy(target=target, mode="plain_http_only")
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy, scheme="https"), timeout=2)
        error = self.failure_of(client)
        self.assertEqual(module.hosted_error_detail(error), "proxy_tls_failed")
        self.assertTrue(proxy.plain_http_drained.wait(5), "plain HTTP proxy did not finish reading")
        self.assertTrue(proxy.captured.startswith(b"\x16\x03"), "proxy did not receive a TLS handshake")
        self.assertFalse(b"CONNECT " in proxy.captured, "proxy received a plaintext CONNECT")
        self.assertEqual(self.dials, [("127.0.0.1", proxy.port)])
        self.assertEqual(proxy.accepted, 1)
        self.assertEqual(target.accepted, 0)

    def test_untrusted_or_misnamed_target_certificates_are_rejected_through_either_proxy_kind(self):
        for scheme in ("http", "https"):
            for leaf in (self.pki.target_untrusted, self.pki.target_wrong_name):
                with self.subTest(scheme=scheme, leaf=Path(leaf[0]).name):
                    target = self.target(leaf)
                    tls = self.pki.server_context(self.pki.proxy) if scheme == "https" else None
                    proxy = self.proxy(target=target, tls=tls)
                    client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy, scheme=scheme), timeout=5)
                    error = self.failure_of(client)
                    self.assertEqual(module.hosted_error_detail(error), "proxy_target_tls_failed")
                    self.assertEqual(target.requests, [])
                    self.assertNotIn(_API_KEY.encode(), proxy.captured)

    def test_a_non_verifying_tls_context_is_refused(self):
        target = self.target()
        proxy = self.proxy(target=target)
        insecure = _stdlib_context_class()(ssl.PROTOCOL_TLS_SERVER)  # verifies nothing by default
        with mock.patch.object(module, "_ssl_context", lambda: insecure):
            error = self.failure_of(DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5))
        self.assertEqual(module.hosted_error_detail(error), "proxy_tls_failed")
        self.assertEqual(proxy.accepted, 0)

    def test_redirects_through_the_tunnel_are_still_rejected(self):
        target = self.target(status=302)
        proxy = self.proxy(target=target)
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
        error = self.failure_of(client)
        self.assertEqual(module.hosted_error_detail(error), "redirect")
        self.assertEqual(len(proxy.connects), 1)

    def test_invalid_scope_proxy_blocks_construction_and_stays_off_the_network(self):
        with ScopeResolutionTests.scope({jev_proxy.PROXY_SETTING_NAME: "http://u:p@bad host:1"}):
            with self.assertRaises(ProxyConfigError) as caught:
                DecisionClient(api_key=_API_KEY)
        self.assertEqual(module.hosted_error_detail(caught.exception), "proxy_config_invalid")
        self.assertEqual(self.dials, [])

    def test_scope_proxy_is_used_and_no_proxy_bypass_is_explicit(self):
        target = self.target()
        proxy = self.proxy(target=target)
        values = {jev_proxy.PROXY_SETTING_NAME: f"http://127.0.0.1:{proxy.port}"}
        with ScopeResolutionTests.scope(values):
            client = DecisionClient(api_key=_API_KEY, timeout=5)
        self.addCleanup(client.close)
        self.assertEqual(self.decide(client)["answers"]["answer"]["noul"], 0.9)
        self.assertEqual(len(proxy.connects), 1)
        values[jev_proxy.NO_PROXY_SETTING_NAME] = _TARGET_HOST
        with ScopeResolutionTests.scope(values):
            bypassed = DecisionClient(api_key=_API_KEY_B, timeout=2)
        self.assertIsNone(bypassed._proxy)
        self.failure_of(bypassed)
        self.assertEqual(len(proxy.connects), 1)
        self.assertIn((_TARGET_HOST, 443), self.dials)


class ProxyPoolIsolationTests(_ProxyTestCase):
    def pooled(self):
        return [key for key, idle in module._IDLE_CONNECTIONS.items() if idle]

    def test_one_proxy_and_credential_reuses_the_tunnel(self):
        target = self.target()
        proxy = self.proxy(target=target)
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
        self.addCleanup(client.close)
        self.decide(client)
        other = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
        self.addCleanup(other.close)
        self.decide(other)
        self.assertEqual(len(proxy.connects), 1)
        self.assertEqual(len(target.requests), 2)

    def test_keys_separate_direct_proxied_proxies_and_proxy_credentials(self):
        target = self.target()
        proxy_a = self.proxy(target=target)
        proxy_b = self.proxy(target=target)
        keys = {
            "direct": DecisionClient(api_key=_API_KEY, proxy=None),
            "a": DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy_a)),
            "b": DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy_b)),
            "a_https": DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy_a, scheme="https")),
            "a_auth": DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy_a, auth=True)),
            "a_other_key": DecisionClient(api_key=_API_KEY_B, proxy=self.settings(proxy_a)),
        }
        pool_keys = {name: client._pool_key for name, client in keys.items()}
        self.assertEqual(len(set(pool_keys.values())), len(pool_keys))
        self.assertIsNone(pool_keys["direct"][3])
        for key in pool_keys.values():
            for secret in (_API_KEY, _API_KEY_B, _PROXY_PASSWORD, _PROXY_USER):
                self.assertNotIn(secret, repr(key))

    def test_same_proxy_with_different_credentials_never_shares_a_socket(self):
        target = self.target()
        proxy = self.proxy(target=target)
        plain = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
        authed = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy, auth=True), timeout=5)
        for client in (plain, authed):
            self.addCleanup(client.close)
            self.decide(client)
        self.assertEqual(len(proxy.connects), 2)

    def test_profile_scopes_never_exchange_tunnels_even_with_one_api_key(self):
        target = self.target()
        proxy = self.proxy(target=target)
        scoped = {jev_proxy.PROXY_SETTING_NAME: f"http://127.0.0.1:{proxy.port}"}
        with ScopeResolutionTests.scope(scoped):
            profile_a = DecisionClient(api_key=_API_KEY, timeout=5)
        with ScopeResolutionTests.scope({}):
            profile_b = DecisionClient(api_key=_API_KEY, timeout=2)
        self.addCleanup(profile_a.close)
        self.decide(profile_a)
        self.assertEqual(len(proxy.connects), 1)
        self.assertEqual(len(self.pooled()), 1)
        # Profile B has the same credential but no proxy: it must dial the pinned host
        # itself (refused here) rather than borrow profile A's idle tunnel.
        error = self.failure_of(profile_b)
        self.assertEqual(module.hosted_error_detail(error), "connect_failed")
        self.assertIn((_TARGET_HOST, 443), self.dials)
        self.assertEqual(len(proxy.connects), 1)
        self.assertEqual(len(target.requests), 1)

    def test_close_idle_connections_drops_proxied_sockets(self):
        target = self.target()
        proxy = self.proxy(target=target)
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
        self.decide(client)
        self.assertEqual(len(self.pooled()), 1)
        module.close_idle_connections()
        self.assertEqual(self.pooled(), [])
        self.decide(client)
        self.assertEqual(len(proxy.connects), 2)

    def test_stale_proxied_connection_is_replayed_through_the_proxy_only(self):
        target = self.target()
        proxy = self.proxy(target=target)
        client = DecisionClient(api_key=_API_KEY, proxy=self.settings(proxy), timeout=5)
        self.addCleanup(client.close)
        self.decide(client)
        target.shutdown_connections()
        # The target has ended the session. Wait until the proxy double has shut both
        # tunnel ends down, so the pooled client socket is genuinely stale (the peer's
        # end of stream has been sent) and the replay below does not depend on timing.
        self.assertTrue(proxy.relays_closed.wait(5), "proxy tunnel was not torn down")
        self.decide(client)
        self.assertEqual(len(proxy.connects), 2)
        self.assertEqual({host for host, _ in self.dials}, {"127.0.0.1"})


class ProxyDoubleRelayTests(_ProxyTestCase):
    """The relay double itself: it must propagate end of stream and never deadlock."""

    def test_stop_releases_a_waiting_listener(self):
        proxy = self.proxy(target=None)
        proxy.stop()
        self.assertFalse(proxy.is_alive())

    def test_stop_checks_preserve_a_fragmented_request(self):
        target = self.target()
        stream = mock.Mock()
        stream.recv.side_effect = [
            b"POST / HTTP/1.1\r\nContent-Len", TimeoutError(),
            b"gth: 2\r\n\r\na", TimeoutError(), b"b", b"",
        ]
        target._respond(stream)
        self.assertEqual(target.requests, [{"request_line": "POST / HTTP/1.1", "content-length": "2"}])
        stream.sendall.assert_called_once()

    def test_stop_finishes_a_tls_reader_before_the_next_test(self):
        workers = []

        class ObservedTarget(_Target):
            def handle(self, connection):
                workers.append(threading.current_thread())
                super().handle(connection)

        server = self.serve(ObservedTarget(self.pki.server_context(self.pki.target)))
        with socket.create_connection(("127.0.0.1", server.port), timeout=5) as raw:
            with self.client_ctx.wrap_socket(raw, server_hostname=_TARGET_HOST) as client:
                client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
                self.assertIn(b"HTTP/1.1 200 OK", _read_head(client) or b"")
                # Keep the peer open while the worker waits for another request.
                server.stop()
                self.assertFalse(workers[0].is_alive())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux select descriptor limit")
    def test_relay_flushes_to_a_socket_above_the_select_limit(self):
        import fcntl
        import resource

        limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if limit != resource.RLIM_INFINITY and limit <= 1024:
            self.skipTest("process descriptor limit is too low to exercise this case")
        proxy = self.proxy(target=None)
        sender, client = socket.socketpair()
        upstream, reader = socket.socketpair()
        for end in (sender, client, upstream, reader):
            self.addCleanup(end.close)
        high = self.enterContext(socket.socket(fileno=fcntl.fcntl(upstream, fcntl.F_DUPFD_CLOEXEC, 1024)))
        upstream.close()
        # Both ends are readable. EOF on the upstream side forces a final write.
        sender.sendall(b"last")
        reader.shutdown(socket.SHUT_WR)
        reader.settimeout(2)
        proxy._relay(client, high)
        self.assertEqual(proxy.faults, [])
        self.assertEqual(reader.recv(8), b"last")
        self.assertEqual(reader.recv(8), b"")

    def test_rejection_waits_for_a_fragmented_tls_prefix_before_reset(self):
        proxy = self.proxy(target=None, mode="plain_http_only")
        conn = mock.Mock()
        conn.recv.side_effect = [b"\x16", b"\x03", ConnectionResetError()]
        before_reply = []
        conn.sendall.side_effect = lambda _: before_reply.append(proxy.captured)
        proxy.handle(conn)
        self.assertEqual(before_reply, [b"\x16\x03"])
        self.assertTrue(proxy.plain_http_drained.is_set())

    def relay_pair(self):
        client_user, client_proxy = socket.socketpair()
        upstream_proxy, upstream_target = socket.socketpair()
        proxy = self.proxy(target=None)
        runner = threading.Thread(target=proxy._relay, args=(client_proxy, upstream_proxy), daemon=True)
        runner.start()

        def stop_relay():
            client_user.close()
            upstream_target.close()
            runner.join(5)
            self.assertFalse(runner.is_alive())

        self.addCleanup(stop_relay)
        return proxy, runner, client_user, upstream_target

    def test_stopping_an_idle_relay_does_not_require_peer_traffic(self):
        proxy, runner, client, target = self.relay_pair()
        target.settimeout(5)
        client.sendall(b"!")
        self.assertEqual(target.recv(1), b"!")
        proxy.stop()
        self.assertTrue(proxy.relays_closed.wait(5), "idle relay ignored server stop")
        runner.join(5)
        self.assertFalse(runner.is_alive())

    def test_upstream_end_of_stream_reaches_a_client_reader_that_is_blocked(self):
        proxy, runner, client_user, upstream_target = self.relay_pair()
        client_user.settimeout(5)
        upstream_target.settimeout(5)
        client_user.sendall(b"head")
        self.assertEqual(upstream_target.recv(16), b"head")
        upstream_target.sendall(b"tail")
        upstream_target.shutdown(socket.SHUT_RDWR)
        self.assertEqual(client_user.recv(16), b"tail")
        self.assertEqual(client_user.recv(16), b"")  # end of stream, not a read timeout
        self.assertTrue(proxy.relays_closed.wait(5))
        runner.join(5)
        self.assertFalse(runner.is_alive())
        self.assertEqual(proxy.captured, b"head")

    def test_client_end_of_stream_reaches_the_upstream_reader(self):
        proxy, runner, client_user, upstream_target = self.relay_pair()
        upstream_target.settimeout(5)
        client_user.sendall(b"last")
        client_user.shutdown(socket.SHUT_RDWR)
        self.assertEqual(upstream_target.recv(16), b"last")
        self.assertEqual(upstream_target.recv(16), b"")
        self.assertTrue(proxy.relays_closed.wait(5))

    def test_bulk_data_in_both_directions_at_once_does_not_deadlock(self):
        proxy, runner, client_user, upstream_target = self.relay_pair()
        payload = bytes(range(256)) * 4096  # 1 MiB each way, more than socket buffers hold
        received: dict[str, bytes] = {}

        def pump(name: str, source: socket.socket, sink: socket.socket) -> None:
            sink.settimeout(10)
            source.settimeout(10)
            writer = threading.Thread(target=source.sendall, args=(payload,), daemon=True)
            writer.start()
            data = b""
            while len(data) < len(payload):
                chunk = sink.recv(65536)
                if not chunk:
                    break
                data += chunk
            writer.join(10)
            received[name] = data

        up = threading.Thread(target=pump, args=("up", client_user, upstream_target), daemon=True)
        down = threading.Thread(target=pump, args=("down", upstream_target, client_user), daemon=True)
        up.start()
        down.start()
        up.join(15)
        down.join(15)
        self.assertEqual(received.get("up"), payload)
        self.assertEqual(received.get("down"), payload)


if __name__ == "__main__":
    unittest.main()
