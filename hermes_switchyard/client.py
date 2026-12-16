"""Fixed-route OpenRouter Decisions API client for Jev."""
from __future__ import annotations

import email.utils
import hmac
import http.client
import inspect
import json
import logging
import math
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from collections.abc import Callable
from types import MappingProxyType
from typing import Any, cast

from . import jev_proxy, receipt_state

logger = logging.getLogger(__name__)

DEFAULT_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
TYPESAFE_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
OPENROUTER_APP_HEADERS = {
    "HTTP-Referer": "https://github.com/bgrablin/hermes-switchyard",
    "X-Title": "Hermes-Switchyard",
    "X-OpenRouter-Title": "Hermes-Switchyard",
    "X-OpenRouter-Categories": "personal-agent,cli-agent",
}
# OpenRouter requested alias -> resolved slugs the provider may report for it.
# A version alias may resolve to itself or to its own dated checkpoint.
# A dated checkpoint resolves only to itself. Nothing resolves across versions.
_OPENROUTER_RESOLUTIONS = MappingProxyType(
    {
        "typesafe/jev-1.13": frozenset(
            {"typesafe/jev-1.13", "typesafe/jev-1.13-20260917"}
        ),
        "typesafe/jev-1.13-20260917": frozenset({"typesafe/jev-1.13-20260917"}),
        "typesafe/jev-1.14": frozenset(
            {"typesafe/jev-1.14", "typesafe/jev-1.14-20261014"}
        ),
        "typesafe/jev-1.14-20261014": frozenset({"typesafe/jev-1.14-20261014"}),
    }
)
# TypeSafe: jev-latest may resolve to any admitted concrete TypeSafe slug;
# concrete pins resolve only to themselves.
_TYPESAFE_CONCRETE = frozenset({"jev-1.13", "jev-1.13.0", "jev-1.14", "jev-1.14.0"})
_TYPESAFE_RESOLUTIONS = MappingProxyType(
    {
        "jev-latest": _TYPESAFE_CONCRETE | {"jev-latest"},
        **{slug: frozenset({slug}) for slug in _TYPESAFE_CONCRETE},
    }
)
_RESOLUTIONS = MappingProxyType(
    {
        DEFAULT_ENDPOINT: _OPENROUTER_RESOLUTIONS,
        TYPESAFE_ENDPOINT: _TYPESAFE_RESOLUTIONS,
    }
)
OPENROUTER_MODELS = frozenset(_OPENROUTER_RESOLUTIONS)
TYPESAFE_MODELS = frozenset(_TYPESAFE_RESOLUTIONS)
ALLOWED_ENDPOINTS = frozenset({DEFAULT_ENDPOINT, TYPESAFE_ENDPOINT})
ALLOWED_MODELS = OPENROUTER_MODELS | TYPESAFE_MODELS
# Credential and default model for each fixed endpoint, shared by every Jev route.
CREDENTIAL_ENV_VARS = MappingProxyType(
    {TYPESAFE_ENDPOINT: "TYPESAFE_API_KEY", DEFAULT_ENDPOINT: "OPENROUTER_API_KEY"}
)
# Default OpenRouter alias, held at the frozen baseline measured by
# evaluation/evaluate.py and docs/BENCHMARKS.md (not necessarily the newest
# admitted model). Newer OpenRouter aliases such as typesafe/jev-1.14 are
# opt-in through jev_model until a frozen comparison justifies moving it.
EXPECTED_MODEL = "typesafe/jev-1.13"
DEFAULT_MODELS = MappingProxyType(
    {DEFAULT_ENDPOINT: EXPECTED_MODEL, TYPESAFE_ENDPOINT: "jev-latest"}
)
MAX_QUESTIONS_PER_REQUEST = 255
MAX_REQUEST_BYTES = 96_000
MAX_RESPONSE_BYTES = 1_048_576
MAX_ERROR_BYTES = 16_384
MAX_DECISION_REQUESTS = 64
MAX_TOTAL_QUESTIONS = MAX_QUESTIONS_PER_REQUEST * MAX_DECISION_REQUESTS
MAX_OPERATION_REQUESTS = 256
DEFAULT_OPERATION_DEADLINE_SECONDS = 60.0
MAX_OPERATION_DEADLINE_SECONDS = 600
# Automatic pre_llm_call advice must finish before a typical Hermes plugin
# callback budget (~30s). Keep this comfortably below that host timeout and
# separate from explicit decision / computer-use deadlines (60s).
DEFAULT_AUTOMATIC_ROUTING_DEADLINE_SECONDS = 20.0
# Replace a pooled connection after 300 s idle. A socket the server closed
# sooner fails before any response byte and is replayed once on a new
# connection (issue #92).
MAX_CONNECTION_IDLE_SECONDS = 300.0
# Idle keep-alive connections kept per route in the process-wide pool.
MAX_IDLE_CONNECTIONS_PER_ROUTE = 4
# Errors that mean the server closed a reused keep-alive connection before it
# sent any response. RemoteDisconnected is a ConnectionResetError; it is listed
# for clarity. Timeouts are not in this set and are never replayed.
_STALE_CONNECTION_ERRORS = (
    http.client.RemoteDisconnected,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    ssl.SSLEOFError,
)
# HTTP 429 (rate limited) and 529 (overloaded) mean the provider did not run
# the request. A decision request is a pure function of its inputs, so a
# bounded replay is safe. Each retry waits for the larger of the exponential
# backoff and a numeric or HTTP-date ``Retry-After`` value. A retry is not
# started when the wait exceeds MAX_RETRY_AFTER_SECONDS or would leave less
# than MIN_RETRY_REMAINING_SECONDS of the operation deadline.
RETRYABLE_HTTP_STATUSES = frozenset({429, 529})
MAX_RATE_LIMIT_RETRIES = 2
RATE_LIMIT_BACKOFF_BASE_SECONDS = 0.5
MAX_RETRY_AFTER_SECONDS = 8.0
MIN_RETRY_REMAINING_SECONDS = 1.0
_RETRY_SLEEP_SLICE_SECONDS = 0.25
# Transport retries (stale connection plus 429/529) across one bounded
# operation scope. Each logical request also has its own per-request bound.
MAX_OPERATION_RETRIES = 4
# Closed set of safe diagnostic sub-codes for a hosted request failure. No
# provider text, header value, URL, or payload data is ever part of a code.
HOSTED_ERROR_DETAILS = receipt_state.HOSTED_ERROR_DETAILS
# Closed set of retry reasons recorded in call metadata.
TRANSPORT_RETRY_REASONS = frozenset({"stale_connection", "http_429", "http_529"})
# Closed set of local checks behind a ``validation_failure``. A reason names the
# check that failed, never provider text; it is logged and never written to a receipt.
VALIDATION_FAILURE_REASONS = frozenset(
    {
        "request_budget_bytes",
        "request_not_json",
        "response_nonfinite_number",
        "response_identifier_invalid",
        "resolved_model_invalid",
        "resolved_model_mismatch",
        "answer_keys_mismatch",
        "answer_type_mismatch",
        "choice_unexpected_fields",
        "choice_criteria_invalid",
        "choice_outside_criteria",
        "choice_probabilities_invalid",
        "choice_confidence_invalid",
        "choice_not_most_probable",
        "score_unexpected_fields",
        "score_criteria_invalid",
        "score_value_invalid",
        "score_legend_mismatch",
        "score_probabilities_invalid",
        "score_weighted_mismatch",
        "score_confidence_invalid",
        "noul_unexpected_fields",
        "noul_value_invalid",
        "usage_cost_invalid",
        "latency_invalid",
    }
)
# Response fields a score answer may carry. Only ``score`` is required.
_SCORE_FIELDS = frozenset({"score", "legend", "probabilities", "confidence"})
# A default log shows at most one WARNING per failure sub-code per interval.
HOSTED_FAILURE_WARNING_INTERVAL_SECONDS = 300.0
_WARNING_LOCK = threading.Lock()
_WARNING_LAST: dict[str, float] = {}
_WARNING_SUPPRESSED: dict[str, int] = {}

_RESPONSE_FIELDS = frozenset({"model", "answers", "usage", "latency_ms", "request_id"})
_OPERATION_DEADLINE: ContextVar[float | None] = ContextVar(
    "jev_operation_deadline", default=None
)
_HOST_CANCEL_CHECK: ContextVar[Any] = ContextVar(
    "jev_host_cancel_check", default=None
)
_DEFER_HOSTED_WARNING: ContextVar[bool] = ContextVar(
    "jev_defer_hosted_warning", default=False
)


class DeadlineExceeded(TimeoutError):
    """Aggregate operation wall-clock deadline expired before or between requests."""


class LateResultDiscarded(TimeoutError):
    """Provider work finished after the consumer deadline; the result must not be used."""


class HostCancelled(TimeoutError):
    """Host abandoned the plugin callback; stop further requests."""


class JevRequestError(RuntimeError):
    """A hosted request failure with a closed-set diagnostic sub-code.

    The message keeps the stable local wording used before. ``detail`` is one
    member of HOSTED_ERROR_DETAILS and never carries provider text.
    """

    def __init__(self, message: str, *, detail: str) -> None:
        super().__init__(message)
        self.detail = detail if detail in HOSTED_ERROR_DETAILS else "unknown"


class _JevValidationError(ValueError):
    """A local Jev request or response check failed.

    It is still a ``ValueError`` and still maps to ``validation_failure``.
    ``reason`` is one member of VALIDATION_FAILURE_REASONS, or None, and never
    carries provider text.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason if reason in VALIDATION_FAILURE_REASONS else None


def _finite_number(value: Any) -> bool:
    """True for a finite int or float that is not a bool."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _unit_number(value: Any) -> bool:
    return _finite_number(value) and 0 <= value <= 1


def endpoint_for_model(model: Any) -> str | None:
    """Return the fixed endpoint that admits ``model``; the alias sets are disjoint."""
    for endpoint, resolutions in _RESOLUTIONS.items():
        if type(model) is str and model in resolutions:
            return endpoint
    return None


# HTTP 403 sub-codes, in match order. Provider error text is tokenized and matched
# only against these closed words; it is never kept, logged, or written to a receipt.
_HTTP_403_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HTTP_403_RULES = (
    ("http_403_moderation", frozenset({"moderation", "flagged"})),
    (
        "http_403_spend_limit",
        frozenset({"limit", "credit", "credits", "spend", "budget", "quota", "funds", "balance"}),
    ),
    ("http_403_policy", frozenset({"policy", "terms", "region", "country", "blocked"})),
    ("http_403_auth", frozenset({"auth", "authentication", "unauthorized", "key", "token", "account"})),
    ("http_403_model_permission", frozenset({"model"})),
)


def _http_403_detail(envelope: Any) -> str:
    """Classify a structured 403 error envelope into a closed-set sub-code."""
    words: list[str] = []
    for part in (envelope, envelope.get("error") if isinstance(envelope, dict) else None):
        if not isinstance(part, dict):
            continue
        for key in ("code", "type", "message", "detail", "reason", "error"):
            value = part.get(key)
            if type(value) is str:
                words.append(value[:256].casefold())
        metadata = part.get("metadata")
        if isinstance(metadata, dict):
            words.extend(str(key)[:64].casefold() for key in metadata)
    tokens = frozenset(_HTTP_403_TOKEN_RE.findall(" ".join(words)))
    for code, needles in _HTTP_403_RULES:
        if tokens & needles:
            return code
    return "http_403"


def _http_status_detail(status: int) -> str:
    if status in (401, 403, 404, 429, 529):
        return f"http_{status}"
    if 300 <= status < 400:
        return "redirect"
    if 400 <= status < 500:
        return "http_4xx"
    return "http_5xx"


def hosted_error_detail(exc: BaseException | None) -> str:
    """Map a hosted failure to one closed-set diagnostic sub-code.

    This is a pure function of the exception type and of the typed ``detail``
    set by this module. It never reads provider text.
    """
    seen = 0
    while exc is not None and seen < 8:
        seen += 1
        if isinstance(exc, PartialAccountingError) and exc.__cause__ is not None:
            exc = exc.__cause__
            continue
        if isinstance(exc, JevRequestError):
            return exc.detail
        if isinstance(exc, (jev_proxy.ProxyConfigError, jev_proxy.ProxyTransportError)):
            return exc.detail
        if isinstance(exc, HostCancelled):
            return "host_cancelled"
        if isinstance(exc, LateResultDiscarded):
            return "late_result_discarded"
        if isinstance(exc, DeadlineExceeded):
            return "deadline_exceeded"
        if isinstance(exc, PermissionError):
            return "ack_required"
        if isinstance(exc, TimeoutError):
            return "timeout"
        if isinstance(exc, ValueError):
            if "budget exceeded" in str(exc):
                return "request_budget_exhausted"
            return "validation_failure"
        if isinstance(exc, TypeError):
            return "invalid_response"
        if isinstance(exc, (ConnectionError, ssl.SSLError)):
            return "connect_failed"
        return "unknown"
    return "unknown"


def hosted_error_reason(exc: BaseException | None) -> str | None:
    """Return the closed-set check behind a ``validation_failure``, or None.

    Like ``hosted_error_detail`` this reads only the typed ``reason`` set by
    this module, never exception or provider text.
    """
    seen = 0
    while exc is not None and seen < 8:
        seen += 1
        if isinstance(exc, PartialAccountingError) and exc.__cause__ is not None:
            exc = exc.__cause__
            continue
        if isinstance(exc, _JevValidationError) and exc.reason in VALIDATION_FAILURE_REASONS:
            return exc.reason
        return None
    return None


def _warn_hosted_failure(detail: str, reason: str | None = None) -> None:
    """Log one WARNING per sub-code (and reason) per interval; count the suppressed ones.

    A ``reason`` is logged only when it is a member of VALIDATION_FAILURE_REASONS,
    so exception and provider text never reach the log.
    """
    if detail == "host_cancelled":
        return
    safe_reason = reason if type(reason) is str and reason in VALIDATION_FAILURE_REASONS else None
    key = detail if safe_reason is None else f"{detail}:{safe_reason}"
    now = time.monotonic()
    with _WARNING_LOCK:
        last = _WARNING_LAST.get(key)
        if last is not None and now - last < HOSTED_FAILURE_WARNING_INTERVAL_SECONDS:
            _WARNING_SUPPRESSED[key] = _WARNING_SUPPRESSED.get(key, 0) + 1
            return
        suppressed = _WARNING_SUPPRESSED.pop(key, 0)
        _WARNING_LAST[key] = now
    if safe_reason is None:
        logger.warning(
            "Jev hosted request failed (%s); %d similar failures suppressed since the last warning.",
            detail,
            suppressed,
        )
    else:
        logger.warning(
            "Jev hosted request failed (%s:%s); %d similar failures suppressed since the last warning.",
            detail,
            safe_reason,
            suppressed,
        )


def _reset_warning_rate_limit() -> None:
    """Clear warning rate-limit state (tests only)."""
    with _WARNING_LOCK:
        _WARNING_LAST.clear()
        _WARNING_SUPPRESSED.clear()


@contextmanager
def _defer_hosted_warning():
    """Let an enclosing automatic turn warn once, including pre-decision failures."""
    token = _DEFER_HOSTED_WARNING.set(True)
    try:
        yield
    finally:
        _DEFER_HOSTED_WARNING.reset(token)


def parse_retry_after(value: Any, *, now: float | None = None) -> float | None:
    """Return a non-negative Retry-After delay in seconds, or None if invalid.

    Accepts delta-seconds or an HTTP-date. The value is parsed locally and is
    never logged or stored.
    """
    if type(value) is not str:
        return None
    text = value.strip()
    if not text or len(text) > 64:
        return None
    if text.isascii() and text.isdigit():
        return float(int(text))
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None or when.tzinfo is None:
        return None
    current = time.time() if now is None else now
    return max(0.0, when.timestamp() - current)


def merge_transport_retries(total: dict[str, int], retries: Any) -> None:
    """Add closed-set retry counts from ``retries`` into ``total``."""
    if not isinstance(retries, dict):
        return
    for reason, count in retries.items():
        if reason in TRANSPORT_RETRY_REASONS and type(count) is int and 0 < count <= MAX_OPERATION_RETRIES * 1024:
            total[reason] = total.get(reason, 0) + count


def _validate_deadline_seconds(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("deadline_seconds must be a finite positive number")
    return float(value)


@contextmanager
def operation_deadline_scope(deadline_seconds: float | None):
    """Install one monotonic deadline for every bounded operation layer."""
    if deadline_seconds is None:
        yield
        return
    duration = _validate_deadline_seconds(deadline_seconds)
    current = _OPERATION_DEADLINE.get()
    candidate = time.monotonic() + duration
    effective = candidate if current is None else min(current, candidate)
    token = _OPERATION_DEADLINE.set(effective)
    try:
        yield
    finally:
        _OPERATION_DEADLINE.reset(token)


@contextmanager
def host_cancel_scope(cancel_check: Callable[[], bool] | None):
    """Install an optional host-cancel predicate for cooperative abort."""
    if cancel_check is None:
        yield
        return
    token = _HOST_CANCEL_CHECK.set(cancel_check)
    try:
        yield
    finally:
        _HOST_CANCEL_CHECK.reset(token)


def operation_remaining_deadline() -> float | None:
    """Return remaining aggregate time, or raise once the operation expires.

    Also raises ``HostCancelled`` when an installed host-cancel check reports
    that the consumer abandoned the callback.
    """
    cancel_check = _HOST_CANCEL_CHECK.get()
    if callable(cancel_check):
        try:
            cancelled = bool(cancel_check())
        except Exception:  # noqa: BLE001 -- cancel probes must not mask deadlines
            cancelled = False
        if cancelled:
            raise HostCancelled("host cancelled the plugin callback")
    deadline = _OPERATION_DEADLINE.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeadlineExceeded("Jev aggregate deadline exceeded")
    return remaining


def _request_budget_context(
    factory: Callable[..., Any], max_requests: int, deadline_seconds: float | None
):
    if deadline_seconds is None:
        return factory(max_requests)
    try:
        parameters = inspect.signature(factory).parameters.values()
    except (TypeError, ValueError):
        parameters = ()
    supports_deadline = any(
        parameter.name == "deadline_seconds"
        or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )
    if supports_deadline:
        return factory(max_requests, deadline_seconds=deadline_seconds)
    return factory(max_requests)


def request_budget_scope(
    client: Any,
    max_requests: int = MAX_DECISION_REQUESTS,
    *,
    deadline_seconds: float | None = None,
) -> AbstractContextManager[None]:
    @contextmanager
    def scoped_operation():
        with operation_deadline_scope(deadline_seconds):
            factory = getattr(client, "request_budget", None)
            if not callable(factory):
                with nullcontext():
                    yield
                return
            scoped = _request_budget_context(factory, max_requests, deadline_seconds)
            with cast(AbstractContextManager[None], scoped):
                yield

    return scoped_operation()


_PROXY_FROM_SCOPE = object()
_SSL_LOCK = threading.Lock()
_SSL_CONTEXT: tuple[tuple[Any, ...], ssl.SSLContext] | None = None
_SSL_CONTEXT_TYPES = (
    (ssl.SSLContext, ssl._SSLContext) if hasattr(ssl, "_SSLContext") else (ssl.SSLContext,)
)
_POOL_LOCK = threading.Lock()
_POOL_CONNECTION_CLASS: Any = None
_IDLE_CONNECTIONS: dict[tuple[Any, ...], list[tuple[Any, float]]] = {}
_POOL_CREDENTIAL_SLOTS: list[str] = []
_MAX_POOL_CREDENTIAL_SLOTS = 64


def _credential_slot(api_key: str) -> int | None:
    """Map an API key to a bounded process-local slot index without hashing or exposing it."""
    with _POOL_LOCK:
        for index, existing in enumerate(_POOL_CREDENTIAL_SLOTS):
            if hmac.compare_digest(existing, api_key):
                return index
        if len(_POOL_CREDENTIAL_SLOTS) >= _MAX_POOL_CREDENTIAL_SLOTS:
            return None
        _POOL_CREDENTIAL_SLOTS.append(api_key)
        return len(_POOL_CREDENTIAL_SLOTS) - 1


def _is_verifying_ssl_context(value: Any) -> bool:
    return (
        isinstance(value, _SSL_CONTEXT_TYPES)
        and getattr(value, "verify_mode", None) == ssl.CERT_REQUIRED
        and getattr(value, "check_hostname", False) is True
    )


def _ssl_env_key() -> tuple[Any, ...]:
    cert_file = os.environ.get("SSL_CERT_FILE", "")
    cert_dir = os.environ.get("SSL_CERT_DIR", "")
    cert_stat: tuple[int, int] | None = None
    if cert_file:
        try:
            info = os.stat(cert_file)
            cert_stat = (info.st_mtime_ns, info.st_size)
        except OSError:
            cert_stat = None
    return (cert_file, cert_dir, cert_stat)


def _ssl_context() -> ssl.SSLContext:
    """Build one verifying TLS context per CA-env key so new sockets do not reload CA stores.

    Hermes' resolver keeps custom CA bundles and the OS trust store (truststore); without
    it, or when it returns a non-verifying value, the platform default is used.
    """
    global _SSL_CONTEXT
    env_key = _ssl_env_key()
    with _SSL_LOCK:
        if _SSL_CONTEXT is not None and _SSL_CONTEXT[0] == env_key:
            return _SSL_CONTEXT[1]
        context = None
        try:
            from .host_compat import require_host_attr

            resolve_httpx_verify = require_host_attr("agent.ssl_verify", "resolve_httpx_verify")
            resolved = resolve_httpx_verify()
            if _is_verifying_ssl_context(resolved):
                context = resolved
            elif isinstance(resolved, (str, os.PathLike)):
                context = ssl.create_default_context(cafile=os.fspath(resolved))
        except Exception:  # noqa: BLE001 -- fall back to the platform default
            context = None
        built = context or ssl.create_default_context()
        _SSL_CONTEXT = (env_key, built)
        return built


def _close_quietly(connections: list[Any]) -> None:
    for connection in connections:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 -- closing an idle socket never breaks a request
            pass


def _pool_checkout(key: tuple[Any, ...], max_idle_seconds: float) -> Any | None:
    """Take a warm keep-alive connection for ``key``, reaping expired sockets across routes."""
    global _POOL_CONNECTION_CLASS
    stale: list[Any] = []
    found = None
    with _POOL_LOCK:
        # A replaced connection class (a test double) never reuses older sockets.
        if _POOL_CONNECTION_CLASS is not http.client.HTTPSConnection:
            stale = [item for idle in _IDLE_CONNECTIONS.values() for item, _ in idle]
            _IDLE_CONNECTIONS.clear()
            _POOL_CONNECTION_CLASS = http.client.HTTPSConnection
        now = time.monotonic()
        # Reap expired idle sockets across all routes so inactive routes do not hold FDs.
        empty_keys: list[tuple[Any, ...]] = []
        for route_key, route_idle in _IDLE_CONNECTIONS.items():
            limit = max_idle_seconds if route_key == key else MAX_CONNECTION_IDLE_SECONDS
            fresh: list[tuple[Any, float]] = []
            for conn, last_used in route_idle:
                if now - last_used > limit:
                    stale.append(conn)
                else:
                    fresh.append((conn, last_used))
            if fresh:
                _IDLE_CONNECTIONS[route_key] = fresh
            else:
                empty_keys.append(route_key)
        for route_key in empty_keys:
            _IDLE_CONNECTIONS.pop(route_key, None)
        idle = _IDLE_CONNECTIONS.get(key)
        if idle:
            found = idle.pop()[0]
            if not idle:
                _IDLE_CONNECTIONS.pop(key, None)
    _close_quietly(stale)
    return found


def _pool_checkin(key: tuple[Any, ...], connection: Any) -> None:
    with _POOL_LOCK:
        idle = _IDLE_CONNECTIONS.get(key, [])
        if _POOL_CONNECTION_CLASS is http.client.HTTPSConnection and len(idle) < MAX_IDLE_CONNECTIONS_PER_ROUTE:
            idle.append((connection, time.monotonic()))
            _IDLE_CONNECTIONS[key] = idle
            return
    _close_quietly([connection])


def close_idle_connections() -> None:
    """Close every idle pooled Jev connection and clear the memoized TLS context."""
    global _SSL_CONTEXT
    with _POOL_LOCK:
        stale = [item for idle in _IDLE_CONNECTIONS.values() for item, _ in idle]
        _IDLE_CONNECTIONS.clear()
        _POOL_CREDENTIAL_SLOTS.clear()
    with _SSL_LOCK:
        _SSL_CONTEXT = None
    _close_quietly(stale)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant {value!r} is not allowed")


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _strict_json_loads(raw: bytes) -> Any:
    return json.loads(
        raw,
        object_pairs_hook=_reject_duplicate_pairs,
        parse_constant=_reject_json_constant,
    )


def _parse_error_body(raw: bytes) -> dict[str, Any] | None:
    """Validate a JSON error envelope; the caller only classifies it, never keeps text."""
    if not raw or not raw.strip():
        return None
    try:
        parsed = _strict_json_loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        # Plain-text HTTP errors are tolerated, but JSON-looking error bodies
        # must satisfy the same duplicate/non-finite boundary as success data.
        if raw.lstrip().startswith((b"{", b"[")):
            raise RuntimeError("Jev provider returned invalid error JSON") from None
        return None
    if not isinstance(parsed, dict):
        raise RuntimeError("Jev provider returned an invalid error envelope")
    _reject_nonfinite_values(parsed)
    return parsed


def _reject_nonfinite_values(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise _JevValidationError(
            "non-finite JSON number is not allowed", reason="response_nonfinite_number"
        )
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError("JSON object keys must be strings")
            _reject_nonfinite_values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_nonfinite_values(item)


def _strip_response_controls(result: dict[str, Any]) -> dict[str, Any]:
    """Keep only the typed response envelope; provider controls stay local."""
    _reject_nonfinite_values(result)
    # OpenRouter's documented Decisions response carries its request identifier
    # as `id`; older fixtures use `request_id`. Normalize to the canonical
    # internal field before the allowlist drops unknown wire fields. Exactly one
    # identifier may be present; contradictory dual identifiers are rejected
    # rather than resolved silently.
    wire_id = result.get("id")
    canonical_id = result.get("request_id")
    if wire_id is not None:
        if type(wire_id) is not str or not 0 < len(wire_id) <= 128 or not wire_id.isprintable():
            raise _JevValidationError(
                "Jev response identifier is not a bounded printable string",
                reason="response_identifier_invalid",
            )
        if canonical_id is not None and canonical_id != wire_id:
            raise _JevValidationError(
                "Jev response carries contradictory identifiers", reason="response_identifier_invalid"
            )
        canonical_id = wire_id
    stripped = {key: result[key] for key in _RESPONSE_FIELDS if key in result}
    if canonical_id is not None:
        stripped["request_id"] = canonical_id
    return stripped


def _require_public_data_ack(acknowledged: bool = True) -> None:
    if acknowledged is not True:
        raise PermissionError(
            "public_or_sanitized_data_ack is false; this call was refused"
        )


def _valid_model_slug(model: Any, endpoint: str | None = None) -> bool:
    if type(model) is not str:
        return False
    if endpoint == DEFAULT_ENDPOINT:
        return model in OPENROUTER_MODELS
    if endpoint == TYPESAFE_ENDPOINT:
        return model in TYPESAFE_MODELS
    return model in ALLOWED_MODELS


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all redirects so a bearer token cannot be forwarded elsewhere."""

    @staticmethod
    def _reject(request, _fp, code, _message, headers):
        raise urllib.error.HTTPError(request.full_url, code, "redirects disabled", headers, None)

    http_error_301 = _reject
    http_error_302 = _reject
    http_error_303 = _reject
    http_error_307 = _reject
    http_error_308 = _reject


class PartialAccountingError(RuntimeError):
    """Raised when a later request fails after earlier responses were recorded.

    Carries the bounded ledger of responses observed before the failure so the
    caller can surface honest accounting (request IDs, usage, timing) at the
    terminal boundary instead of discarding earlier successful attempts.
    """

    def __init__(self, message: str, *, partial: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.partial = list(partial)


class DecisionClient:
    """Call one of the fixed Jev endpoints and require exact model resolution."""

    def __init__(
        self,
        *,
        api_key: str,
        endpoint: str = DEFAULT_ENDPOINT,
        model: str = EXPECTED_MODEL,
        timeout: float = 25,
        transport: Callable[[dict], dict] | None = None,
        max_connection_idle_seconds: float = MAX_CONNECTION_IDLE_SECONDS,
        proxy: jev_proxy.ProxySettings | None | object = _PROXY_FROM_SCOPE,
    ):
        if type(api_key) is not str or not api_key.strip():
            raise ValueError("Jev API key is required")
        if endpoint not in ALLOWED_ENDPOINTS:
            raise ValueError("Jev endpoint is not an evidence-backed fixed endpoint")
        if not _valid_model_slug(model, endpoint):
            endpoint_label = "OpenRouter" if endpoint == DEFAULT_ENDPOINT else "TypeSafe"
            allowed = ", ".join(sorted(_RESOLUTIONS[endpoint]))
            raise ValueError(
                f"Jev model is not an allowed alias for the {endpoint_label} endpoint; "
                f"allowed: {allowed}"
            )
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a finite positive number")
        if (
            type(max_connection_idle_seconds) not in (int, float)
            or not math.isfinite(max_connection_idle_seconds)
            or not 0 < max_connection_idle_seconds <= 3600
        ):
            raise ValueError("max_connection_idle_seconds must be between 0 and 3600")
        self.api_key = api_key
        self.endpoint = endpoint
        self.model = model
        self.timeout = float(timeout)
        self.max_connection_idle_seconds = float(max_connection_idle_seconds)
        self.transport = transport
        self._url = urllib.parse.urlsplit(endpoint)
        # Proxy use is the operator's opt-in, read from the active profile scope here
        # and never from a caller or tool argument. ``proxy=None`` forces a direct
        # connection; an injected transport makes no network connection at all.
        self._proxy: jev_proxy.ProxySettings | None = None
        if transport is None:
            if proxy is _PROXY_FROM_SCOPE:
                proxy = jev_proxy.proxy_from_scope(self._url.hostname or "", self._url.port or 443)
            if proxy is not None and not isinstance(proxy, jev_proxy.ProxySettings):
                raise jev_proxy.ProxyConfigError()
            self._proxy = cast("jev_proxy.ProxySettings | None", proxy)
        proxy_slot = None
        if self._proxy is not None and self._proxy.authorization is not None:
            proxy_slot = _credential_slot("jev-proxy\0" + self._proxy.authorization)
            if proxy_slot is None:
                proxy_slot = id(self)
        # Instances of one route share idle keep-alive sockets via a bounded process-local
        # slot index so raw credentials are never stored in the shared pool dict.
        credential_slot = _credential_slot(api_key)
        self._pool_key = (
            self._url.hostname,
            self._url.port,
            credential_slot if credential_slot is not None else id(self),
            # Direct and proxied sockets, and sockets of different proxies or proxy
            # credentials, are never exchanged through the pool.
            jev_proxy.pool_route(self._proxy, proxy_slot),
        )
        # The connection in use by the current request; idle ones live in the pool.
        self._connection: http.client.HTTPSConnection | None = None
        self._active_pool_key: tuple[Any, ...] | None = None
        # Count of requests replayed after a pooled connection was found closed.
        self.stale_connection_retries = 0
        # Count of requests replayed after HTTP 429 or 529.
        self.rate_limit_retries = 0
        self._connection_lock = threading.RLock()
        self._request_budget: ContextVar[int | None] = ContextVar(
            f"jev_request_budget_{id(self)}", default=None
        )
        # Transport retries left in the current bounded operation scope.
        self._retry_budget: ContextVar[list[int] | None] = ContextVar(
            f"jev_retry_budget_{id(self)}", default=None
        )
        # Closed-set retry counts for the logical request in progress.
        self._call_retries: ContextVar[dict[str, int] | None] = ContextVar(
            f"jev_call_retries_{id(self)}", default=None
        )
        self._operation_deadline: ContextVar[float | None] = ContextVar(
            f"jev_operation_deadline_{id(self)}", default=None
        )

    @contextmanager
    def request_budget(
        self,
        max_requests: int = MAX_DECISION_REQUESTS,
        *,
        deadline_seconds: float | None = None,
    ):
        if type(max_requests) is not int or not 1 <= max_requests <= MAX_OPERATION_REQUESTS:
            raise ValueError("max_requests is outside the bounded operation budget")
        if deadline_seconds is not None and (
            type(deadline_seconds) not in (int, float)
            or not math.isfinite(deadline_seconds)
            or deadline_seconds <= 0
        ):
            raise ValueError("deadline_seconds must be a finite positive number")
        current = self._request_budget.get()
        if current is not None:
            yield
            return
        token = self._request_budget.set(max_requests)
        retry_token = self._retry_budget.set([MAX_OPERATION_RETRIES])
        deadline_token = self._operation_deadline.set(
            time.monotonic() + float(deadline_seconds)
            if deadline_seconds is not None
            else None
        )
        try:
            yield
        finally:
            self._request_budget.reset(token)
            self._retry_budget.reset(retry_token)
            self._operation_deadline.reset(deadline_token)

    def _remaining_deadline(self) -> float | None:
        remaining = operation_remaining_deadline()
        deadline = self._operation_deadline.get()
        if deadline is not None:
            local_remaining = deadline - time.monotonic()
            if local_remaining <= 0:
                raise DeadlineExceeded("Jev aggregate deadline exceeded")
            remaining = local_remaining if remaining is None else min(remaining, local_remaining)
        return remaining

    def _close_connection(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            finally:
                self._connection = None
                self._active_pool_key = None

    def _take_retry(self, reason: str) -> bool:
        """Reserve one transport retry from the operation budget and record it."""
        budget = self._retry_budget.get()
        if budget is not None:
            if budget[0] <= 0:
                return False
            budget[0] -= 1
        call_retries = self._call_retries.get()
        if call_retries is not None:
            call_retries[reason] = call_retries.get(reason, 0) + 1
        return True

    def _send_request(
        self,
        path: str,
        body: bytes,
        headers: dict[str, str],
        *,
        allow_stale_retry: bool = True,
    ) -> tuple[Any, bool]:
        """Send one POST; return the response and whether a stale retry ran.

        Call with the connection lock held. A pooled keep-alive connection
        that the server closed while idle fails before any response byte
        arrives. Only that case is retried, once, on a new connection. A
        decision request changes no provider state, so the replay is safe. A
        failure on a new connection, a timeout, and any failure after the
        response started are raised unchanged.
        """
        stale_retried = False
        for attempt in range(2):
            remaining = self._remaining_deadline()
            timeout = self.timeout if remaining is None else min(self.timeout, remaining)
            ssl_ctx = _ssl_context()
            pool_key = (*self._pool_key, id(ssl_ctx))
            self._active_pool_key = pool_key
            if self._connection is None and not attempt:
                self._connection = _pool_checkout(pool_key, self.max_connection_idle_seconds)
            reused = self._connection is not None
            if self._connection is None:
                host = self._url.hostname
                if not host:
                    raise JevRequestError("Jev endpoint has no host", detail="transport_failed")
                if self._proxy is not None:
                    self._connection = jev_proxy.ProxiedHTTPSConnection(
                        host,
                        self._url.port,
                        proxy=self._proxy,
                        timeout=timeout,
                        context=ssl_ctx,
                    )
                else:
                    self._connection = http.client.HTTPSConnection(
                        host,
                        self._url.port,
                        timeout=timeout,
                        context=ssl_ctx,
                    )
            elif getattr(self._connection, "sock", None) is not None:
                self._connection.sock.settimeout(timeout)
            try:
                self._connection.request("POST", path, body=body, headers=headers)
                return self._connection.getresponse(), stale_retried
            except jev_proxy.ProxyTransportError as exc:
                # Never retried and never replaced by a direct connection.
                self._close_connection()
                raise JevRequestError(str(exc), detail=exc.detail) from None
            except _STALE_CONNECTION_ERRORS as exc:
                self._close_connection()
                if stale_retried:
                    raise JevRequestError(
                        f"Jev connection failed: {type(exc).__name__}", detail="stale_connection"
                    ) from None
                if not reused or not allow_stale_retry or attempt or not self._take_retry("stale_connection"):
                    raise JevRequestError(
                        f"Jev connection failed: {type(exc).__name__}", detail="connect_failed"
                    ) from None
                stale_retried = True
                self.stale_connection_retries += 1
                logger.info(
                    "Jev pooled connection was closed by the server (%s); retrying once on a new connection.",
                    type(exc).__name__,
                )
        raise JevRequestError("Jev connection retry did not complete", detail="stale_connection")

    @staticmethod
    def _read_bounded(response: Any, limit: int) -> bytes:
        headers = getattr(response, "headers", None)
        content_length = None
        if headers is not None:
            try:
                content_length = headers.get("Content-Length")
            except AttributeError:
                content_length = None
        if content_length is not None:
            try:
                declared = int(content_length)
            except (TypeError, ValueError):
                raise RuntimeError("Jev provider returned an invalid response length") from None
            if declared < 0 or declared > limit:
                raise RuntimeError("Jev provider response exceeded the bounded body limit")
        try:
            raw = response.read(limit + 1)
        except TypeError:
            # Test transports and old HTTPResponse shims may only expose read().
            raw = response.read()
        if not isinstance(raw, (bytes, bytearray)):
            raise RuntimeError("Jev provider returned an invalid response body")
        if len(raw) > limit:
            raise RuntimeError("Jev provider response exceeded the bounded body limit")
        return bytes(raw)

    def _retry_delay(self, status: int, retry_after: Any, retries_done: int) -> float | None:
        """Return a bounded wait before a 429/529 retry, or None to stop."""
        if retries_done >= MAX_RATE_LIMIT_RETRIES:
            return None
        delay = RATE_LIMIT_BACKOFF_BASE_SECONDS * (2 ** retries_done)
        parsed = parse_retry_after(retry_after)
        if parsed is not None:
            if parsed > MAX_RETRY_AFTER_SECONDS:
                return None
            delay = max(delay, parsed)
        delay = min(delay, MAX_RETRY_AFTER_SECONDS)
        remaining = self._remaining_deadline()
        if remaining is not None and delay + MIN_RETRY_REMAINING_SECONDS > remaining:
            return None
        return delay

    def _sleep_before_retry(self, delay: float) -> None:
        """Sleep in short slices so a deadline or host cancel stops the wait."""
        end = time.monotonic() + delay
        while True:
            self._remaining_deadline()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(_RETRY_SLEEP_SLICE_SECONDS, left))

    def _post_attempt(
        self, path: str, body: bytes, headers: dict[str, str], *, allow_stale_retry: bool
    ) -> tuple[bytes | None, int | None, Any, bool]:
        """Run one HTTP exchange under the connection lock.

        Returns ``(raw, None, None, stale_retried)`` on success, or
        ``(None, status, retry_after, stale_retried)`` for a retryable 429/529.
        """
        with self._connection_lock:
            stale_retried = False
            try:
                response, stale_retried = self._send_request(
                    path, body, headers, allow_stale_retry=allow_stale_retry
                )
                status = response.status
                if 300 <= status < 400:
                    _parse_error_body(self._read_bounded(response, MAX_ERROR_BYTES))
                    raise JevRequestError(
                        "Jev provider returned an unexpected redirect", detail="redirect"
                    )
                if status >= 400:
                    if status in RETRYABLE_HTTP_STATUSES:
                        retry_after = None
                        response_headers = getattr(response, "headers", None)
                        if response_headers is not None:
                            try:
                                retry_after = response_headers.get("Retry-After")
                            except AttributeError:
                                retry_after = None
                        # Status and headers suffice. Do not parse an untrusted
                        # error body before a bounded 429/529 retry.
                        close_response = getattr(response, "close", None)
                        if callable(close_response):
                            close_response()
                        return None, status, retry_after, stale_retried
                    envelope = _parse_error_body(self._read_bounded(response, MAX_ERROR_BYTES))
                    raise JevRequestError(
                        f"Jev provider returned HTTP {status}",
                        detail=_http_403_detail(envelope) if status == 403 else _http_status_detail(status),
                    )
                raw = self._read_bounded(response, MAX_RESPONSE_BYTES)
                if getattr(response, "will_close", False):
                    self._close_connection()
                close_response = getattr(response, "close", None)
                if callable(close_response):
                    close_response()
                if self._connection is not None:
                    pool_key = self._active_pool_key or self._pool_key
                    _pool_checkin(pool_key, self._connection)
                    self._connection = None
                    self._active_pool_key = None
                return raw, None, None, stale_retried
            except JevRequestError:
                raise
            except RuntimeError as exc:
                raise JevRequestError(str(exc), detail="invalid_response") from None
            except TimeoutError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                detail = "invalid_response" if isinstance(exc, http.client.HTTPException) else "connect_failed"
                raise JevRequestError(
                    f"Jev connection failed: {type(exc).__name__}", detail=detail
                ) from None
            finally:
                self._close_connection()

    def _post(self, payload: dict) -> dict:
        self._remaining_deadline()
        if self.transport is not None:
            try:
                result = self.transport(payload)
            except (DeadlineExceeded, LateResultDiscarded, HostCancelled):
                raise
            except TimeoutError:
                raise
            except Exception as exc:  # noqa: BLE001 - never expose transport/payload details
                raise JevRequestError(
                    f"Jev transport failed: {type(exc).__name__}", detail="transport_failed"
                ) from None
            try:
                self._remaining_deadline()
            except DeadlineExceeded as exc:
                # The consumer can no longer use this response. Discard it and
                # record a distinct late-result outcome rather than publishing.
                raise LateResultDiscarded(
                    "Jev late result discarded after aggregate deadline"
                ) from exc
            if not isinstance(result, dict):
                raise TypeError("Jev transport returned a non-object response")
            return _strip_response_controls(result)
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise _JevValidationError(
                "Jev request contains a non-JSON value", reason="request_not_json"
            ) from None
        path = self._url.path or "/"
        if self._url.query:
            path += f"?{self._url.query}"
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        if self.endpoint == DEFAULT_ENDPOINT:
            headers.update(OPENROUTER_APP_HEADERS)
        allow_stale_retry = True
        rate_retries = 0
        while True:
            raw, status, retry_after, stale_retried = self._post_attempt(
                path, body, headers, allow_stale_retry=allow_stale_retry
            )
            if stale_retried:
                # At most one stale-connection replay per logical request.
                allow_stale_retry = False
            if raw is not None:
                break
            assert status is not None
            detail = _http_status_detail(status)
            delay = self._retry_delay(status, retry_after, rate_retries)
            if delay is None:
                raise JevRequestError(f"Jev provider returned HTTP {status}", detail=detail)
            if not self._take_retry(detail):
                raise JevRequestError(
                    f"Jev provider returned HTTP {status}", detail="retry_budget_exhausted"
                )
            rate_retries += 1
            self.rate_limit_retries += 1
            logger.info(
                "Jev provider returned HTTP %d; retry %d of %d after %.2f s.",
                status,
                rate_retries,
                MAX_RATE_LIMIT_RETRIES,
                delay,
            )
            self._sleep_before_retry(delay)
        try:
            self._remaining_deadline()
        except DeadlineExceeded as exc:
            raise LateResultDiscarded(
                "Jev late result discarded after aggregate deadline"
            ) from exc
        try:
            result = _strict_json_loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise JevRequestError(
                "Jev provider returned invalid JSON", detail="invalid_response"
            ) from None
        if not isinstance(result, dict):
            raise TypeError("Jev provider returned a non-object response")
        return _strip_response_controls(result)

    def _validate_resolved_model(self, resolved: Any) -> str:
        if not _valid_model_slug(resolved, self.endpoint):
            raise _JevValidationError(
                "Jev provider resolved a model outside the allowed aliases",
                reason="resolved_model_invalid",
            )
        if resolved not in _RESOLUTIONS[self.endpoint][self.model]:
            raise _JevValidationError(
                "Jev provider resolved a different allowed alias", reason="resolved_model_mismatch"
            )
        return resolved

    @staticmethod
    def _validate_usage(usage: Any) -> dict[str, Any]:
        if not isinstance(usage, dict):
            raise TypeError("Jev response usage must be an object")
        if "cost" in usage:
            cost = usage["cost"]
            if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
                raise _JevValidationError("Invalid Jev usage cost", reason="usage_cost_invalid")
        return receipt_state.safe_usage(usage)

    @staticmethod
    def _validate_questions(questions: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(questions, dict) or not questions:
            raise ValueError("questions must be a non-empty object")
        if len(questions) > MAX_TOTAL_QUESTIONS:
            raise ValueError("question count exceeds the bounded provider-request budget")
        validated: dict[str, dict[str, Any]] = {}
        for name, question in questions.items():
            if type(name) is not str or not name or name != name.strip():
                raise ValueError("question names must be non-empty exact strings")
            if not isinstance(question, dict) or set(question) - {"type", "instructions", "criteria"}:
                raise ValueError(f"Invalid question {name}")
            question_type = question.get("type")
            instructions = question.get("instructions")
            criteria = question.get("criteria")
            if type(instructions) is not str or not instructions.strip():
                raise ValueError(f"Invalid question instructions {name}")
            if question_type == "choice":
                if not isinstance(criteria, dict) or not 1 <= len(criteria) <= 255:
                    raise ValueError(f"Invalid choice criteria {name}")
                if any(type(key) is not str or not key or type(value) is not str for key, value in criteria.items()):
                    raise ValueError(f"Invalid choice criteria {name}")
            elif question_type == "score":
                if not isinstance(criteria, list) or not 2 <= len(criteria) <= 10 or any(type(item) is not str for item in criteria):
                    raise ValueError(f"Invalid score criteria {name}")
            elif question_type == "noul":
                if criteria is not None and (
                    not isinstance(criteria, dict)
                    or any(type(key) is not str or type(value) is not str for key, value in criteria.items())
                ):
                    raise ValueError(f"Invalid noul criteria {name}")
            else:
                raise ValueError(f"Unsupported Jev question type {question_type!r}")
            validated[name] = dict(question)
        return validated

    @staticmethod
    def _merge_usage(total: dict[str, Any], usage: dict[str, Any]) -> None:
        receipt_state.merge_usage(total, usage)

    def _payload(self, state: Any, questions: dict[str, Any]) -> dict[str, Any]:
        payload = {"model": self.model, "state": state, "questions": questions}
        if self.endpoint == DEFAULT_ENDPOINT:
            payload["provider"] = {"allow_fallbacks": False}
        if len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_REQUEST_BYTES:
            raise _JevValidationError(
                "Jev request exceeds the bounded serialized request budget", reason="request_budget_bytes"
            )
        return payload

    def _decide_single(self, state: Any, questions: dict[str, dict[str, Any]]) -> dict:
        started = time.perf_counter()
        call_retries: dict[str, int] = {}
        retries_token = self._call_retries.set(call_retries)
        try:
            result = self._post(self._payload(state, questions))
        finally:
            self._call_retries.reset(retries_token)
        if not isinstance(result, dict):
            raise TypeError("Jev response must be an object")
        result["model"] = self._validate_resolved_model(result.get("model"))
        answers = result.get("answers")
        if not isinstance(answers, dict):
            raise TypeError("Jev response has no answers object")
        if any(type(key) is not str for key in answers) or set(answers) != set(questions):
            raise _JevValidationError(
                "Jev response answer keys do not exactly match the requested questions",
                reason="answer_keys_mismatch",
            )
        validated_answers: dict[str, dict[str, Any]] = {}
        for name, question in questions.items():
            answer = answers.get(name)
            if not isinstance(answer, dict):
                raise TypeError(f"Jev response is missing answer {name}")
            question_type = question["type"]
            answer_type = answer.get("type")
            if answer_type is not None:
                if answer_type != question_type:
                    raise _JevValidationError(
                        f"Jev answer {name} type does not match the requested question",
                        reason="answer_type_mismatch",
                    )
                answer = {key: value for key, value in answer.items() if key != "type"}
            if question_type == "choice":
                if set(answer) != {"choice", "probabilities", "confidence"}:
                    raise _JevValidationError(
                        f"Jev choice {name} has unexpected response fields", reason="choice_unexpected_fields"
                    )
                self._validate_choice(name, answer, question["criteria"])
                validated_answers[name] = {
                    key: answer[key] for key in ("choice", "probabilities", "confidence")
                }
            elif question_type == "score":
                if set(answer) - _SCORE_FIELDS:
                    raise _JevValidationError(
                        f"Jev score {name} has unexpected response fields", reason="score_unexpected_fields"
                    )
                validated_answers[name] = self._validate_score(name, answer, question["criteria"])
            else:
                if set(answer) != {"noul"}:
                    raise _JevValidationError(
                        f"Jev noul {name} has unexpected response fields", reason="noul_unexpected_fields"
                    )
                value = answer.get("noul")
                if not _unit_number(value):
                    raise _JevValidationError(f"Invalid noul answer {name}", reason="noul_value_invalid")
                validated_answers[name] = {"noul": value}
        result["answers"] = validated_answers
        result["usage"] = self._validate_usage(result.get("usage", {}))
        latency = result.get("latency_ms")
        if latency is None:
            latency = round((time.perf_counter() - started) * 1000, 1)
        elif type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0:
            raise _JevValidationError("Invalid Jev latency", reason="latency_invalid")
        result["latency_ms"] = float(latency)
        if call_retries:
            result["transport_retries"] = dict(call_retries)
        return result

    def _question_batches(self, state: Any, validated: dict[str, dict[str, Any]]) -> list[dict[str, dict[str, Any]]]:
        """Preserve exact batch boundaries while sizing growing payloads once."""
        if len(validated) <= MAX_QUESTIONS_PER_REQUEST:
            try:
                self._payload(state, validated)
            except ValueError:
                pass  # A valid multi-question request may need byte-sized batches.
            else:
                return [validated]
        batches: list[dict[str, dict[str, Any]]] = []
        current: dict[str, dict[str, Any]] = {}
        # The state is constant across batches. JSON's default ", " separator
        # lets us size each additional question exactly without reserializing
        # the entire state and every preceding question. _decide_single still
        # validates the complete payload immediately before transport.
        base_size = len(json.dumps(self._payload(state, {}), ensure_ascii=False, allow_nan=False).encode("utf-8"))
        current_size = base_size
        for name, question in validated.items():
            entry_size = len(json.dumps({name: question}, ensure_ascii=False, allow_nan=False).encode("utf-8")) - 2
            trial_size = current_size + entry_size + (2 if current else 0)
            if current and (trial_size > MAX_REQUEST_BYTES or len(current) >= MAX_QUESTIONS_PER_REQUEST):
                batches.append(current)
                current = {}
                trial_size = base_size + entry_size
            if trial_size > MAX_REQUEST_BYTES:
                raise _JevValidationError(
                    "Jev request exceeds the bounded serialized request budget", reason="request_budget_bytes"
                )
            current[name] = question
            current_size = trial_size
        if current:
            batches.append(current)
        return batches

    def decide(
        self,
        state: Any,
        questions: dict,
        *,
        public_or_sanitized_data_ack: bool = True,
    ) -> dict:
        """Return a validated typed response. Omit ack to use the standing default (on)."""
        _require_public_data_ack(public_or_sanitized_data_ack)
        validated = self._validate_questions(questions)
        try:
            batches = self._question_batches(state, validated)
        except _JevValidationError as exc:
            if not _DEFER_HOSTED_WARNING.get():
                _warn_hosted_failure(hosted_error_detail(exc), hosted_error_reason(exc))
            raise
        remaining = self._request_budget.get()
        allowed = MAX_DECISION_REQUESTS if remaining is None else remaining
        if len(batches) > allowed:
            raise ValueError("Jev provider-request budget exceeded")
        if remaining is not None:
            self._request_budget.set(remaining - len(batches))
        # Record each validated response as it succeeds so a later failed
        # request cannot discard earlier accounting. When a later batch fails,
        # surface the earlier observed accounting through a typed exception at
        # the terminal boundary; when the very first batch fails, preserve the
        # original exception exactly as before.
        partial: list[dict[str, Any]] = []
        calls: list[dict[str, Any]] = []
        for batch in batches:
            try:
                call = self._decide_single(state, batch)
            except Exception as exc:
                if not _DEFER_HOSTED_WARNING.get():
                    _warn_hosted_failure(hosted_error_detail(exc), hosted_error_reason(exc))
                if partial:
                    raise PartialAccountingError(
                        "Jev provider request failed after "
                        f"{len(calls)} successful batch(es)",
                        partial=partial,
                    ) from exc
                raise
            calls.append(call)
            partial.append(
                {
                    "latency_ms": call.get("latency_ms"),
                    "model": call.get("model"),
                    "request_id": call.get("request_id"),
                    "request_count": int(call.get("request_count") or 1),
                    "total_latency_ms": call.get("total_latency_ms", call.get("latency_ms")),
                    "total_usage": call.get("total_usage", call.get("usage") or {}),
                    "usage": call.get("usage") or {},
                    **(
                        {"transport_retries": dict(call["transport_retries"])}
                        if call.get("transport_retries")
                        else {}
                    ),
                }
            )
        if len(calls) == 1:
            calls[0]["request_count"] = 1
            calls[0]["total_latency_ms"] = calls[0]["latency_ms"]
            calls[0]["total_usage"] = dict(calls[0]["usage"])
            return calls[0]
        answers: dict[str, Any] = {}
        usage: dict[str, Any] = {}
        latency = 0.0
        retries: dict[str, int] = {}
        for call in calls:
            answers.update(call["answers"])
            self._merge_usage(usage, call["usage"])
            latency += call["latency_ms"]
            merge_transport_retries(retries, call.get("transport_retries"))
        combined = {
            "model": calls[-1]["model"],
            "answers": answers,
            "usage": usage,
            "latency_ms": latency,
            "request_count": len(calls),
            "total_latency_ms": latency,
            "total_usage": usage,
        }
        if retries:
            combined["transport_retries"] = retries
        return combined

    @staticmethod
    def _validate_choice(name: str, answer: dict, criteria: dict) -> None:
        if not isinstance(criteria, dict) or not criteria:
            raise _JevValidationError(
                f"Jev choice {name} has no offered criteria", reason="choice_criteria_invalid"
            )
        choice = answer.get("choice")
        probabilities = answer.get("probabilities")
        if choice not in criteria:
            raise _JevValidationError(
                f"Jev choice {name} is outside the offered criteria", reason="choice_outside_criteria"
            )
        if not (
            isinstance(probabilities, dict)
            and set(probabilities) == set(criteria)
            and all(_unit_number(value) for value in probabilities.values())
            and abs(sum(probabilities.values()) - 1) < 0.02
        ):
            raise _JevValidationError(
                f"Jev choice {name} has an invalid probability distribution",
                reason="choice_probabilities_invalid",
            )
        if not _unit_number(answer.get("confidence")):
            raise _JevValidationError(
                f"Invalid Jev choice confidence {name}", reason="choice_confidence_invalid"
            )
        if probabilities[choice] < max(probabilities.values()) - 1e-6:
            raise _JevValidationError(
                f"Jev choice {name} is not its most probable criterion", reason="choice_not_most_probable"
            )

    @staticmethod
    def _validate_score(name: str, answer: dict, criteria: list) -> dict[str, Any]:
        """Validate a score answer and return the fields it carries, in canonical order.

        Only ``score`` is required. ``legend``, ``probabilities`` and ``confidence``
        are optional in the Decisions API, but each one present must still match
        the offered criteria, so a relabeled legend or an inconsistent distribution
        fails. A list legend is normalized to the ``{"0": ..., "1": ...}`` form.
        Rounding a distribution to two decimals moves each bucket by up to 0.005,
        so the sum and weighted-score checks allow that error on an N-level scale.
        """
        if not isinstance(criteria, list) or not 2 <= len(criteria) <= 10:
            raise _JevValidationError(
                f"Jev score {name} has invalid ordered criteria", reason="score_criteria_invalid"
            )
        levels = len(criteria)
        expected_keys = {str(index) for index in range(levels)}
        score = answer.get("score")
        if not _finite_number(score):
            raise _JevValidationError(f"Invalid Jev score answer {name}", reason="score_value_invalid")
        score_value = float(score)
        if not 0 <= score_value <= levels - 1:
            raise _JevValidationError(
                f"Jev score {name} is outside the offered criteria", reason="score_value_invalid"
            )
        validated: dict[str, Any] = {"score": score}
        legend = answer.get("legend")
        if legend is not None:
            if isinstance(legend, list):
                legend = {str(index): label for index, label in enumerate(legend)}
            if not (
                isinstance(legend, dict)
                and set(legend) == expected_keys
                and all(legend[str(index)] == criterion for index, criterion in enumerate(criteria))
            ):
                raise _JevValidationError(
                    f"Jev score {name} legend does not match the offered criteria",
                    reason="score_legend_mismatch",
                )
            validated["legend"] = legend
        probabilities = answer.get("probabilities")
        if probabilities is not None:
            if not (
                isinstance(probabilities, dict)
                and set(probabilities) == expected_keys
                and all(_unit_number(value) for value in probabilities.values())
                and abs(math.fsum(probabilities.values()) - 1) <= max(0.02, 0.005 * levels + 0.01)
            ):
                raise _JevValidationError(
                    f"Jev score {name} has an invalid probability distribution",
                    reason="score_probabilities_invalid",
                )
            weighted = math.fsum(index * probabilities[str(index)] for index in range(levels))
            if abs(score_value - weighted) > max(0.02, 0.005 * (levels * (levels - 1) / 2.0) + 0.01):
                raise _JevValidationError(
                    f"Jev score {name} is inconsistent with its probability distribution",
                    reason="score_weighted_mismatch",
                )
            validated["probabilities"] = probabilities
        confidence = answer.get("confidence")
        if confidence is not None:
            if not _unit_number(confidence):
                raise _JevValidationError(
                    f"Invalid Jev score confidence {name}", reason="score_confidence_invalid"
                )
            validated["confidence"] = confidence
        return validated

    def close(self) -> None:
        """Close a connection this client holds; shared idle connections stay pooled."""
        with self._connection_lock:
            self._close_connection()

    def __enter__(self) -> "DecisionClient":
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        self.close()
