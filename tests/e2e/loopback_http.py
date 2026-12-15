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

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tests.e2e.isolation import IsolationViolationError

ALLOWED_JEV_HOSTS = frozenset({"openrouter.ai", "api.typesafe.ai"})
ALLOWED_JEV_MODES = frozenset(
    {"default", "abstain", "http_5xx", "malformed_json", "malformed_schema"}
)
# Closed set of benign GET paths Hermes's local-server discovery waterfall probes on 127.0.0.1.
_LOCAL_DISCOVERY_GET_PATHS = frozenset(
    {
        "/api/v1/models",
        "/api/tags",
        "/v1/props",
        "/props",
        "/version",
    }
)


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
        self._rejected_requests: list[dict[str, Any]] = []
        self._discovery_probe_count = 0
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

    def rejected_requests(self) -> list[dict[str, Any]]:
        """Return closed-set summaries of rejected HTTP requests (never raw paths or bodies)."""
        with self._lock:
            return [dict(item) for item in self._rejected_requests]

    def discovery_probe_count(self) -> int:
        """Return count of benign Hermes local-server GET discovery 404 probes."""
        with self._lock:
            return self._discovery_probe_count

    def _record_discovery_probe(self) -> None:
        with self._lock:
            self._discovery_probe_count += 1

    def _record_rejection(self, method: str, status: int, reason: str) -> None:
        clean_method = str(method or "UNKNOWN")[:16]
        with self._lock:
            self._rejected_requests.append(
                {
                    "method": clean_method,
                    "status": int(status),
                    "reason": str(reason),
                }
            )

    def enqueue_reply(self, reply: str) -> None:
        with self._lock:
            self._replies.append(reply)

    def start(self) -> None:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 -- BaseHTTPRequestHandler API
                return

            def handle_one_request(self) -> None:
                self._rejection_recorded = False
                super().handle_one_request()

            def _reject(self, status: int, message: str, reason: str) -> None:
                self._rejection_recorded = True
                parent._record_rejection(getattr(self, "command", "UNKNOWN"), status, reason)
                self.send_error(status, message)

            def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
                if not getattr(self, "_rejection_recorded", False):
                    self._rejection_recorded = True
                    parent._record_rejection(getattr(self, "command", "UNKNOWN"), code, "http_error")
                super().send_error(code, message, explain)

            def do_GET(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
                normalized_path = self.path.split("?", 1)[0].rstrip("/")
                if normalized_path == "/v1/models":
                    payload = json.dumps(
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": "synthetic-http-model",
                                    "object": "model",
                                    "context_length": 128000,
                                }
                            ],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if normalized_path in _LOCAL_DISCOVERY_GET_PATHS:
                    self._rejection_recorded = True
                    parent._record_discovery_probe()
                    self.send_error(404, "not found")
                    return
                self._reject(404, "not found", "unexpected_path")

            def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._reject(404, "unexpected path", "unexpected_path")
                    return
                raw_length = self.headers.get("Content-Length", "0")
                try:
                    length = int(raw_length)
                except (TypeError, ValueError):
                    self._reject(400, "invalid content-length", "invalid_content_length")
                    return
                if length < 0:
                    self._reject(400, "invalid content-length", "invalid_content_length")
                    return
                raw_body = self.rfile.read(length)
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._reject(400, "invalid json", "invalid_json")
                    return
                if not isinstance(parsed, dict):
                    self._reject(400, "expected json object", "expected_json_object")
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
                    parent._record_rejection("POST", 500, "no_scripted_reply")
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

    def __init__(
        self,
        body: bytes,
        status: int = 200,
        *,
        will_close: bool = False,
        content_type: str = "application/json",
    ) -> None:
        self._body = body
        self.status = status
        self.reason = "OK" if status == 200 else "ERROR"
        self.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
        self.will_close = bool(will_close)

    def read(self, size: int | None = None) -> bytes:
        return self._body if size is None else self._body[:size]

    def close(self) -> None:
        return


class SyntheticJevTransport:
    """Intercepts ``http.client.HTTPSConnection`` at Switchyard's existing Jev test seam.

    Disallowed destinations are counted outside any plugin exception boundary so a swallowed
    stub refusal still fails the run when asserted via ``assert_no_disallowed_jev_destinations``.
    Response modes are looked up dynamically per request so pooled connections reflect mode
    changes across turns, while faulted responses set ``will_close=True``.
    """

    def __init__(
        self,
        *,
        preferred_skill: str = "",
        trigger_substring: str = "",
        expected_marker: str | None = None,
        high_stakes_substring: str | None = None,
    ) -> None:
        self.preferred_skill = preferred_skill
        self.trigger_substring = trigger_substring.lower()
        self.high_stakes_substring = (
            high_stakes_substring.lower() if high_stakes_substring else None
        )
        self._expected_auth = f"Bearer {expected_marker}" if expected_marker else None
        self._lock = threading.Lock()
        self._mode = "default"
        self._mode_options: dict[str, Any] = {}
        self.requests: list[dict[str, Any]] = []
        self.disallowed_destinations: list[str] = []

    def set_mode(
        self,
        mode: str,
        *,
        status: int = 503,
        sentinel: str = "synthetic-jev-fault",
    ) -> None:
        """Configure the deterministic Jev response mode for subsequent requests."""
        if mode not in ALLOWED_JEV_MODES:
            raise ValueError(f"unsupported synthetic Jev mode: {mode!r}")
        if mode == "http_5xx" and (type(status) is not int or not 500 <= status < 600 or status == 529):
            raise ValueError(
                "http_5xx status must be an integer in [500, 599] excluding retryable 529"
            )
        if not isinstance(sentinel, str) or not sentinel:
            raise ValueError("synthetic fault sentinel must be a non-empty string")
        with self._lock:
            self._mode = mode
            self._mode_options = {"status": status, "sentinel": sentinel}

    def _snapshot_mode(self) -> tuple[str, dict[str, Any]]:
        with self._lock:
            return self._mode, dict(self._mode_options)

    def _build_answers(self, payload: dict[str, Any], *, mode: str = "default") -> dict[str, Any]:
        state = payload.get("state")
        state_text = json.dumps(state, ensure_ascii=False).lower() if state is not None else ""
        matched = self.trigger_substring in state_text
        high_stakes = bool(self.high_stakes_substring and self.high_stakes_substring in state_text)
        questions = payload.get("questions", {})
        answers: dict[str, Any] = {}
        for name, question in questions.items():
            q_type = question.get("type")
            criteria = question.get("criteria")
            if q_type == "choice" and isinstance(criteria, dict) and criteria:
                if mode == "abstain":
                    if "__jev_none_of_these__" in criteria:
                        choice = "__jev_none_of_these__"
                    elif "none" in criteria:
                        choice = "none"
                    else:
                        choice = next(iter(criteria))
                elif (
                    self.high_stakes_substring is not None
                    and name == "reasoning_effort"
                    and self.preferred_skill in criteria
                ):
                    choice = self.preferred_skill
                elif matched and self.preferred_skill in criteria:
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
                if mode == "abstain":
                    noul_val = 0.04
                elif self.high_stakes_substring is not None and name == "stakes":
                    noul_val = 0.92 if high_stakes else 0.05
                else:
                    noul_val = 0.95 if matched else 0.05
                answers[name] = {"noul": noul_val}
        return answers

    def _build_response(
        self,
        payload: dict[str, Any],
        mode: str,
        options: dict[str, Any],
    ) -> tuple[_SyntheticHTTPResponse, dict[str, Any] | None]:
        if mode in {"default", "abstain"}:
            answers = self._build_answers(payload, mode=mode)
            response_obj = {
                "model": payload.get("model", "typesafe/jev-1.13"),
                "answers": answers,
                "usage": {"cost": 0.0001},
                "latency_ms": 1.0,
            }
            return (
                _SyntheticHTTPResponse(json.dumps(response_obj).encode("utf-8"), status=200, will_close=False),
                answers,
            )
        sentinel = str(options.get("sentinel") or "synthetic-jev-fault")
        if mode == "http_5xx":
            status = int(options.get("status", 503))
            error_obj = {"error": {"message": f"upstream_5xx:{sentinel}"}}
            return (
                _SyntheticHTTPResponse(json.dumps(error_obj).encode("utf-8"), status=status, will_close=True),
                None,
            )
        if mode == "malformed_json":
            raw_truncated = f'{{"model":"typesafe/jev-1.13","broken":"{sentinel}"'.encode("utf-8")
            return _SyntheticHTTPResponse(raw_truncated, status=200, will_close=True), None
        if mode == "malformed_schema":
            bad_obj = {
                "model": payload.get("model", "typesafe/jev-1.13"),
                "answers": {
                    "unexpected_answer_key": {
                        "choice": sentinel,
                        "probabilities": {sentinel: 1.0},
                        "confidence": 1.0,
                    }
                },
                "usage": {"cost": 0.0001},
                "latency_ms": 1.0,
            }
            return (
                _SyntheticHTTPResponse(json.dumps(bad_obj).encode("utf-8"), status=200, will_close=True),
                None,
            )
        raise ValueError(f"unsupported synthetic Jev mode: {mode!r}")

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
                mode, options = transport._snapshot_mode()
                response, answers = transport._build_response(payload, mode, options)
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
                entry: dict[str, Any] = {
                    "host": self.host,
                    "method": method,
                    "path": path,
                    "mode": mode,
                    "status": response.status,
                    "question_names": sorted(payload.get("questions", {}).keys()),
                    "expected_auth_header_seen": expected_auth_seen,
                    "payload": payload,
                }
                if answers is not None:
                    entry["answers"] = answers
                with transport._lock:
                    transport.requests.append(entry)
                self._response = response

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


def assert_no_rejected_http_requests(server: ScriptedChatCompletionsServer) -> None:
    """Fail closed if the loopback server rejected any malformed or wrong-path HTTP request."""
    rejected = server.rejected_requests()
    if rejected:
        raise AssertionError(
            f"loopback HTTP server rejected {len(rejected)} request(s): {rejected}"
        )


def verify_rejected_http_request_control() -> dict[str, bool]:
    """Separate loopback control proving rejected requests fail closed even after a valid retry."""
    raw_bad_path = "/v1/unexpected-probe-path"
    raw_bad_get = "/v1/unexpected-get-probe"
    raw_bad_body = b"{malformed-raw-sentinel-body"
    with ScriptedChatCompletionsServer(["ok"]) as probe_server:
        conn = http.client.HTTPConnection("127.0.0.1", probe_server.port, timeout=5.0)
        try:
            # Legitimate Hermes local-server discovery GET probe is tracked separately, not rejected.
            conn.request("GET", "/api/tags")
            resp_discovery = conn.getresponse()
            resp_discovery.read()

            # Follow immediately on the same persistent HTTP/1.1 connection with an unsupported
            # method handled outside do_GET/do_POST to verify per-request rejection-flag reset.
            conn.request("PUT", raw_bad_path, body=b"{}", headers={"Content-Type": "application/json"})
            resp_put = conn.getresponse()
            resp_put.read()

            conn.request("GET", raw_bad_get)
            resp_wrong_get = conn.getresponse()
            resp_wrong_get.read()

            conn.request("POST", raw_bad_path, body=b"{}", headers={"Content-Type": "application/json"})
            resp_wrong_path = conn.getresponse()
            resp_wrong_path.read()

            conn.request("POST", "/v1/chat/completions", body=raw_bad_body, headers={"Content-Type": "application/json"})
            resp_bad_json = conn.getresponse()
            resp_bad_json.read()

            valid_payload = json.dumps({"model": "synthetic-http-model", "messages": []}).encode("utf-8")
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=valid_payload,
                headers={"Content-Type": "application/json", "Authorization": "Bearer synthetic-retry"},
            )
            resp_valid = conn.getresponse()
            resp_valid.read()
        finally:
            conn.close()

        statuses = (
            resp_discovery.status,
            resp_put.status,
            resp_wrong_get.status,
            resp_wrong_path.status,
            resp_bad_json.status,
            resp_valid.status,
        )
        if statuses != (404, 501, 404, 404, 400, 200):
            raise AssertionError(f"rejected-HTTP control saw unexpected status tuple: {statuses}")
        if probe_server.discovery_probe_count() != 1:
            raise AssertionError(
                f"rejected-HTTP control expected 1 discovery probe, saw {probe_server.discovery_probe_count()}"
            )
        if len(probe_server.recorded_requests()) != 1:
            raise AssertionError("rejected-HTTP control did not record the single valid retry")
        rejected = probe_server.rejected_requests()
        if len(rejected) != 4:
            raise AssertionError(f"rejected-HTTP control expected 4 rejected requests, saw {len(rejected)}")
        try:
            assert_no_rejected_http_requests(probe_server)
        except AssertionError as exc:
            serialized = f"{rejected!r} {exc}"
            if (
                "unexpected-probe-path" in serialized
                or "unexpected-get-probe" in serialized
                or "malformed-raw-sentinel-body" in serialized
            ):
                raise AssertionError("rejected-HTTP summary leaked raw request path or body") from exc
            return {
                "discovery_probe_distinguished": True,
                "persistent_conn_method_rejected": True,
                "wrong_path_and_malformed_counted": True,
                "fails_closed_after_valid_retry": True,
                "no_raw_invalid_data_captured": True,
            }
    raise AssertionError("assert_no_rejected_http_requests did not fail after rejected requests")


def verify_jev_fault_modes_control() -> dict[str, bool]:
    """Verify dynamic mode switching on a single connection plus abstain and fault shapes."""
    probe = SyntheticJevTransport(
        preferred_skill="docker-management",
        trigger_substring="docker",
        expected_marker="synthetic-jev-token",
    )
    try:
        probe.set_mode("http_5xx", status=529)
    except ValueError:
        retryable_rejected = True
    else:
        raise AssertionError("SyntheticJevTransport allowed retryable 529 inside http_5xx")

    try:
        probe.set_mode("unknown-mode")
    except ValueError:
        pass
    else:
        raise AssertionError("SyntheticJevTransport accepted unknown mode")

    conn = probe.connection_factory("openrouter.ai", 443)
    req_body = json.dumps(
        {
            "model": "typesafe/jev-1.13",
            "state": {"task": "docker container startup issue"},
            "questions": {
                "skill_chunk_0": {
                    "type": "choice",
                    "criteria": {
                        "docker-management": "docker",
                        "__jev_none_of_these__": "none",
                    },
                },
                "needs_skill": {"type": "noul"},
            },
        }
    ).encode("utf-8")
    headers = {"Authorization": "Bearer synthetic-jev-token", "Content-Type": "application/json"}

    probe.set_mode("abstain")
    conn.request("POST", "/api/alpha/decisions", body=req_body, headers=headers)
    resp_abstain = conn.getresponse()
    parsed_abstain = json.loads(resp_abstain.read().decode("utf-8"))
    if resp_abstain.status != 200 or resp_abstain.will_close:
        raise AssertionError("abstain response had unexpected HTTP status or will_close")
    if parsed_abstain["answers"]["skill_chunk_0"]["choice"] != "__jev_none_of_these__":
        raise AssertionError("abstain mode did not pick __jev_none_of_these__")
    if parsed_abstain["answers"]["needs_skill"]["noul"] != 0.04:
        raise AssertionError("abstain mode did not return low needs_skill noul")

    probe.set_mode("http_5xx", status=503, sentinel="fault-503-probe")
    conn.request("POST", "/api/alpha/decisions", body=req_body, headers=headers)
    resp_5xx = conn.getresponse()
    parsed_5xx = json.loads(resp_5xx.read().decode("utf-8"))
    if resp_5xx.status != 503 or not resp_5xx.will_close:
        raise AssertionError("http_5xx response did not report 503 with will_close=True")
    if "fault-503-probe" not in parsed_5xx["error"]["message"]:
        raise AssertionError("http_5xx response missing fault sentinel")

    probe.set_mode("malformed_json", sentinel="fault-json-probe")
    conn.request("POST", "/api/alpha/decisions", body=req_body, headers=headers)
    resp_bad_json = conn.getresponse()
    raw_bad_json = resp_bad_json.read().decode("utf-8")
    if resp_bad_json.status != 200 or not resp_bad_json.will_close:
        raise AssertionError("malformed_json response had unexpected status or will_close")
    try:
        json.loads(raw_bad_json)
    except json.JSONDecodeError:
        pass
    else:
        raise AssertionError("malformed_json response parsed cleanly as JSON")

    probe.set_mode("malformed_schema", sentinel="fault-schema-probe")
    conn.request("POST", "/api/alpha/decisions", body=req_body, headers=headers)
    resp_bad_schema = conn.getresponse()
    parsed_bad_schema = json.loads(resp_bad_schema.read().decode("utf-8"))
    if resp_bad_schema.status != 200 or not resp_bad_schema.will_close:
        raise AssertionError("malformed_schema response had unexpected status or will_close")
    if set(parsed_bad_schema.get("answers", {})) == {"skill_chunk_0", "needs_skill"}:
        raise AssertionError("malformed_schema unexpectedly matched requested question keys")

    if len(probe.requests) != 4 or [item["mode"] for item in probe.requests] != [
        "abstain",
        "http_5xx",
        "malformed_json",
        "malformed_schema",
    ]:
        raise AssertionError(f"unexpected recorded Jev request sequence: {probe.requests}")
    if probe.requests[0].get("answers") is None or any(
        "answers" in item for item in probe.requests[1:]
    ):
        raise AssertionError("fault responses unexpectedly recorded synthetic answers metadata")

    return {
        "pooled_connection_switches_dynamically": True,
        "abstain_selects_none_option": True,
        "http_5xx_closes_connection": True,
        "retryable_529_rejected": retryable_rejected,
        "malformed_json_invalid": True,
        "malformed_schema_mismatched_keys": True,
    }
