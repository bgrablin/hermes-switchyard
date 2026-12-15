"""Scripted localhost OpenAI Chat Completions HTTP server and synthetic Jev transport.

- ``ScriptedChatCompletionsServer`` runs a real stdlib ``ThreadingHTTPServer`` bound to
  ``127.0.0.1`` on an ephemeral port. It speaks real HTTP/1.1 for OpenAI Chat Completions
  (both JSON and SSE streaming) and records every incoming request body in memory.
- ``SyntheticJevConnectionFactory`` plugs into Switchyard's existing test transport seam
  (``http.client.HTTPSConnection``), enforcing the fixed two-host Jev allowlist
  (``openrouter.ai`` / ``api.typesafe.ai``) and returning deterministic schema-valid Jev
  verdicts without touching the network.

Standard library only; zero sleeps; zero raw disk captures.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tests.e2e.isolation import IsolationViolationError

ALLOWED_JEV_HOSTS = frozenset({"openrouter.ai", "api.typesafe.ai"})


def _chat_completion_json(model: str, content: str, index: int) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-synthetic-{index}",
        "object": "chat.completion",
        "created": 1_700_000_000 + index,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 32,
            "completion_tokens": 12,
            "total_tokens": 44,
        },
    }


def _chat_completion_sse(model: str, content: str, index: int) -> bytes:
    chunk_role = {
        "id": f"chatcmpl-synthetic-{index}",
        "object": "chat.completion.chunk",
        "created": 1_700_000_000 + index,
        "model": model,
        "choices": [
            {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}
        ],
    }
    chunk_done = {
        "id": f"chatcmpl-synthetic-{index}",
        "object": "chat.completion.chunk",
        "created": 1_700_000_000 + index,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 32, "completion_tokens": 12, "total_tokens": 44},
    }
    frames = [
        f"data: {json.dumps(chunk_role)}\n\n",
        f"data: {json.dumps(chunk_done)}\n\n",
        "data: [DONE]\n\n",
    ]
    return "".join(frames).encode("utf-8")


class ScriptedChatCompletionsServer:
    """Deterministic loopback OpenAI Chat Completions HTTP server."""

    def __init__(
        self,
        scripted_replies: list[str],
        *,
        expected_marker: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._replies = list(scripted_replies)
        self._expected_auth = f"Bearer {expected_marker}" if expected_marker else None
        self._requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("server is not started")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def recorded_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return [json.loads(json.dumps(item)) for item in self._requests]

    def enqueue_reply(self, reply: str) -> None:
        with self._lock:
            self._replies.append(reply)

    def start(self) -> None:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 -- BaseHTTPRequestHandler API
                return

            def do_GET(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
                if self.path.rstrip("/") == "/v1/models":
                    payload = json.dumps(
                        {"object": "list", "data": [{"id": "synthetic-http-model", "object": "model"}]}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_error(404, "not found")

            def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self.send_error(404, "unexpected path")
                    return
                raw_length = self.headers.get("Content-Length", "0")
                try:
                    length = int(raw_length)
                except (TypeError, ValueError):
                    self.send_error(400, "invalid content-length")
                    return
                if length < 0:
                    self.send_error(400, "invalid content-length")
                    return
                raw_body = self.rfile.read(length)
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.send_error(400, "invalid json")
                    return
                if not isinstance(parsed, dict):
                    self.send_error(400, "expected json object")
                    return

                auth_header = self.headers.get("Authorization")
                expected_auth_seen = (
                    auth_header == parent._expected_auth if parent._expected_auth is not None else bool(auth_header)
                )
                with parent._lock:
                    turn_index = len(parent._requests) + 1
                    parent._requests.append(
                        {
                            "index": turn_index,
                            "method": "POST",
                            "path": self.path,
                            "body": parsed,
                            "body_bytes": len(raw_body),
                            "stream": bool(parsed.get("stream")),
                            "expected_auth_header_seen": expected_auth_seen,
                            "received_monotonic": time.monotonic(),
                        }
                    )
                    if not parent._replies:
                        reply = None
                    else:
                        reply = parent._replies.pop(0)

                if reply is None:
                    error = json.dumps({"error": {"message": "no scripted reply remaining"}}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(error)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(error)
                    return

                model = str(parsed.get("model") or "synthetic-http-model")
                if parsed.get("stream"):
                    payload = _chat_completion_sse(model, reply, turn_index)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    payload = json.dumps(_chat_completion_json(model, reply, turn_index)).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, name="switchyard-e2e-http", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> ScriptedChatCompletionsServer:
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


class _SyntheticHTTPResponse:
    """Minimal ``http.client.HTTPResponse`` stand-in for Switchyard's Jev transport seam."""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status
        self.reason = "OK" if status == 200 else "ERROR"
        self.headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        self.will_close = False

    def read(self, size: int | None = None) -> bytes:
        return self._body if size is None else self._body[:size]

    def close(self) -> None:
        return


class SyntheticJevTransport:
    """Intercepts ``http.client.HTTPSConnection`` at Switchyard's existing Jev test seam.

    Disallowed destinations are counted outside any plugin exception boundary so a swallowed
    stub refusal still fails the run when asserted via ``assert_no_disallowed_jev_destinations``.
    """

    def __init__(
        self,
        *,
        preferred_skill: str,
        trigger_substring: str,
        expected_marker: str | None = None,
    ) -> None:
        self.preferred_skill = preferred_skill
        self.trigger_substring = trigger_substring.lower()
        self._expected_auth = f"Bearer {expected_marker}" if expected_marker else None
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.disallowed_destinations: list[str] = []

    def _build_answers(self, payload: dict[str, Any]) -> dict[str, Any]:
        state = payload.get("state")
        state_text = json.dumps(state, ensure_ascii=False).lower() if state is not None else ""
        matched = self.trigger_substring in state_text
        questions = payload.get("questions", {})
        answers: dict[str, Any] = {}
        for name, question in questions.items():
            q_type = question.get("type")
            criteria = question.get("criteria")
            if q_type == "choice" and isinstance(criteria, dict) and criteria:
                if matched and self.preferred_skill in criteria:
                    choice = self.preferred_skill
                elif "__jev_none_of_these__" in criteria:
                    choice = "__jev_none_of_these__"
                elif "none" in criteria:
                    choice = "none"
                else:
                    choice = next(iter(criteria))
                others = [key for key in criteria if key != choice]
                if others:
                    probs = {choice: 0.96}
                    rem = 0.04 / len(others)
                    for key in others:
                        probs[key] = rem
                else:
                    probs = {choice: 1.0}
                answers[name] = {"choice": choice, "probabilities": probs, "confidence": 0.96}
            elif q_type == "score":
                length = len(criteria) if isinstance(criteria, list) and criteria else 2
                legend = {str(i): (criteria[i] if isinstance(criteria, list) else str(i)) for i in range(length)}
                probs = {str(i): (1.0 if i == 0 else 0.0) for i in range(length)}
                answers[name] = {"score": 0.0, "legend": legend, "probabilities": probs, "confidence": 0.95}
            else:
                answers[name] = {"noul": 0.95 if matched else 0.05}
        return answers

    def connection_factory(self, host: str, port: int | None = None, **kwargs: Any) -> Any:
        normalized_host = str(host or "").strip().lower()
        if normalized_host not in ALLOWED_JEV_HOSTS:
            with self._lock:
                self.disallowed_destinations.append(normalized_host)
            raise IsolationViolationError(f"unexpected_https_host:{normalized_host}")

        transport = self

        class _Connection:
            def __init__(self) -> None:
                self.host = normalized_host
                self.port = port
                self.timeout = kwargs.get("timeout")
                self.sock = None
                self._response: _SyntheticHTTPResponse | None = None

            def request(
                self,
                method: str,
                path: str,
                body: bytes | None = None,
                headers: dict[str, str] | None = None,
            ) -> None:
                payload = json.loads(body.decode("utf-8")) if body else {}
                answers = transport._build_answers(payload)
                response_obj = {
                    "model": payload.get("model", "typesafe/jev-1.13"),
                    "answers": answers,
                    "usage": {"cost": 0.0001},
                    "latency_ms": 1.0,
                }
                response_bytes = json.dumps(response_obj).encode("utf-8")
                auth_value = None
                if isinstance(headers, dict):
                    for key, value in headers.items():
                        if str(key).lower() == "authorization":
                            auth_value = value
                            break
                expected_auth_seen = (
                    auth_value == transport._expected_auth
                    if transport._expected_auth is not None
                    else bool(auth_value)
                )
                with transport._lock:
                    transport.requests.append(
                        {
                            "host": self.host,
                            "method": method,
                            "path": path,
                            "question_names": sorted(payload.get("questions", {}).keys()),
                            "answers": answers,
                            "expected_auth_header_seen": expected_auth_seen,
                            "payload": payload,
                        }
                    )
                self._response = _SyntheticHTTPResponse(response_bytes)

            def getresponse(self) -> _SyntheticHTTPResponse:
                if self._response is None:
                    raise RuntimeError("getresponse called before request")
                return self._response

            def close(self) -> None:
                return

        return _Connection()


def assert_no_disallowed_jev_destinations(transport: SyntheticJevTransport) -> None:
    """Fail closed if any disallowed Jev host was attempted, even if the plugin caught the error."""
    with transport._lock:
        disallowed = list(transport.disallowed_destinations)
    if disallowed:
        raise AssertionError(
            f"disallowed Jev destination(s) attempted ({len(disallowed)}): {disallowed}"
        )


def verify_disallowed_jev_destination_control() -> dict[str, bool]:
    """Synthetic control proving a swallowed stub refusal is still counted and fails closed."""
    probe = SyntheticJevTransport(preferred_skill="synthetic-skill", trigger_substring="synthetic")
    raised = False
    try:
        probe.connection_factory("disallowed.example.invalid", 443)
    except IsolationViolationError:
        # Simulate a fail-open plugin catching and swallowing the transport refusal.
        raised = True
    if not raised:
        raise AssertionError("disallowed Jev destination control did not raise IsolationViolationError")
    try:
        assert_no_disallowed_jev_destinations(probe)
    except AssertionError:
        return {
            "refusal_raised": True,
            "counted_after_swallowed_exception": True,
        }
    raise AssertionError("assert_no_disallowed_jev_destinations did not fail after swallowed refusal")
