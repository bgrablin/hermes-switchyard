"""Profile-owned approved model registry for explicit Jev recommendations."""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Callable

from .client import DEFAULT_OPERATION_DEADLINE_SECONDS, MAX_OPERATION_DEADLINE_SECONDS, PartialAccountingError
from .routing import DEFAULT_MODEL_CAPABILITY_FIT_THRESHOLD, route_model

_ALLOWED_KEYS = frozenset({
    "id", "provider", "model", "account", "approved", "data_classes_allowed",
    "tool_capabilities", "context_limit", "cost", "description",
})
# Request, latency, and usage totals route_model reports. Every result built
# from a routed answer carries them so explicit-tool history keeps the spend.
_ACCOUNTING_FIELDS = ("request_count", "latency_ms", "total_latency_ms", "usage", "total_usage")


def _base(status: str, registry_version: str, reason: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": status,
        "selected": None,
        "recommendation": None,
        "applied": False,
        "registry_version": registry_version,
        "abstention_reason": reason,
        "selection_policy": "advisory recommendation only; active Hermes route is unchanged",
    }


def _routed_accounting(routed: dict[str, Any]) -> dict[str, Any]:
    """Copy the request count, latency, and usage that route_model reported."""
    return {field: routed[field] for field in _ACCOUNTING_FIELDS if field in routed}


def _parse_deadline(value: Any) -> datetime | None:
    if type(value) is not str or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _validate_registry(registry: Any) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    if not isinstance(registry, list) or not registry:
        raise ValueError("approved model registry must be a non-empty list")
    projected: list[dict[str, Any]] = []
    metadata: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    for item in registry:
        if not isinstance(item, dict) or set(item) - _ALLOWED_KEYS:
            raise ValueError("registry entry has unknown fields")
        identifier = item.get("id")
        provider = item.get("provider")
        model = item.get("model")
        account = item.get("account")
        if any(type(value) is not str or not value.strip() for value in (identifier, provider, model, account)):
            raise ValueError("registry identity fields must be non-empty strings")
        assert isinstance(identifier, str)
        if identifier in seen:
            raise ValueError("registry identifiers must be unique")
        seen.add(identifier)
        approved = item.get("approved")
        if type(approved) is not bool:
            raise ValueError("registry entries require an explicit approved boolean")
        description = item.get("description", "")
        if type(description) is not str:
            raise ValueError("registry descriptions must be strings")
        cost = item.get("cost")
        if not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost < 0:
            raise ValueError("registry entries require a non-negative cost")
        candidate: dict[str, Any] = {
            "id": identifier,
            "description": description,
            "approved": approved,
            "cost": float(cost),
        }
        for key in ("data_classes_allowed", "tool_capabilities"):
            if key in item:
                values = item[key]
                if not isinstance(values, list) or any(type(v) is not str or not v for v in values):
                    raise ValueError(f"registry {key} must be a list of non-empty strings")
                if len(set(values)) != len(values):
                    raise ValueError(f"registry {key} must not contain duplicate values")
                candidate[key] = list(values)
        if "context_limit" in item:
            context_limit = item["context_limit"]
            if type(context_limit) is not int or context_limit <= 0 or isinstance(context_limit, bool):
                raise ValueError("registry context_limit must be a positive integer")
            candidate["context_limit"] = context_limit
        if not math.isfinite(float(candidate["cost"])):
            raise ValueError("registry cost must be finite")
        projected.append(candidate)
        metadata[identifier] = {
            "provider": str(provider),
            "model": str(model),
            "account": str(account),
        }
    if not any(candidate["approved"] for candidate in projected):
        raise ValueError("registry has no approved candidates")
    return projected, metadata


def recommend_approved_model(
    *,
    task: str,
    requirements: dict,
    registry: Any,
    registry_version: Any,
    valid_until: Any,
    client: Any = None,
    client_factory: Callable[[], Any] | None = None,
    public_or_sanitized_data_ack: bool = False,
    deadline_seconds: float = DEFAULT_OPERATION_DEADLINE_SECONDS,
    capability_fit_threshold: float = DEFAULT_MODEL_CAPABILITY_FIT_THRESHOLD,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return a typed recommendation without changing the active Hermes route.

    Pass ``client`` to reuse a caller-owned client, or ``client_factory`` to have
    this function build one only after the registry checks pass and close it after
    the route call. A factory error propagates unchanged to the caller.
    """
    if type(deadline_seconds) not in (int, float) or not 0 < deadline_seconds <= MAX_OPERATION_DEADLINE_SECONDS:
        raise ValueError("deadline_seconds is outside the allowed range")
    version = registry_version if type(registry_version) is str else ""
    if not version.strip():
        return _base("invalid_registry", version, "registry_version_missing")
    deadline = _parse_deadline(valid_until)
    if deadline is None:
        return _base("invalid_registry", version, "registry_valid_until_invalid")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if deadline <= current:
        return _base("stale_registry", version, "registry_expired")
    try:
        candidates, metadata = _validate_registry(registry)
    except (TypeError, ValueError):
        return _base("invalid_registry", version, "registry_validation_failed")
    owned_client = None
    if client is None and callable(client_factory):
        owned_client = client = client_factory()
    try:
        routed = route_model(
            task=task,
            candidates=candidates,
            requirements=requirements,
            client=client,
            deadline_seconds=deadline_seconds,
            capability_fit_threshold=capability_fit_threshold,
            public_or_sanitized_data_ack=public_or_sanitized_data_ack,
        )
    except PartialAccountingError as exc:
        # A later Jev batch failed after earlier batches were billed. Keep that
        # known subtotal, redacted exactly like the explicit-tool error envelope.
        from . import _copy_redacted_jev_metadata_from_partial

        result = _base("provider_unavailable", version, "jev_provider_unavailable")
        partial = _copy_redacted_jev_metadata_from_partial(exc.partial)
        if partial:
            result["partial_accounting"] = partial
            result["total_usage_incomplete"] = True
        return result
    except (RuntimeError, TimeoutError):
        return _base("provider_unavailable", version, "jev_provider_unavailable")
    except (TypeError, ValueError):
        # A syntactically valid but malformed Jev response is a provider-response
        # failure, not a caller request error. Fail closed to the typed contract.
        return _base("provider_unavailable", version, "invalid_response")
    finally:
        close = getattr(owned_client, "close", None)
        if callable(close):
            close()
    if routed.get("status") != "selected":
        eligible = routed.get("eligible_candidates") or []
        excluded = routed.get("excluded_candidates") or []
        reasons = {
            reason
            for entry in excluded if isinstance(entry, dict)
            for reason in entry.get("reasons", []) if isinstance(reason, str)
        }
        only_over_budget = bool(eligible) is False and reasons == {"over_budget"}
        status = "budget_exhausted" if only_over_budget else "abstained"
        result = _base(status, version, routed.get("abstention_reason") or "no_approved_route")
        result["candidate_count"] = len(candidates)
        result["eligible_count"] = len(eligible)
        # Jev may have scored every eligible model before none met the fit
        # threshold; those requests were billed even though nothing was selected.
        result.update(_routed_accounting(routed))
        return result
    selected = routed.get("selected")
    if selected not in metadata:
        result = _base("invalid_response", version, "selected_identifier_not_in_registry")
        result.update(_routed_accounting(routed))
        return result
    result = _base("selected", version)
    result.update({
        "selected": selected,
        "recommendation": {"id": selected, **metadata[selected]},
        "candidate_count": len(candidates),
        "eligible_count": len(routed.get("eligible_candidates") or []),
        "capability_fit_scores": routed.get("capability_fit_scores") or {},
        "model": routed.get("model"),
        # usage/latency_ms describe the last batch; the totals cover every batch.
        "latency_ms": routed.get("latency_ms"),
        "total_latency_ms": routed.get("total_latency_ms"),
        "usage": routed.get("usage") or {},
        "total_usage": routed.get("total_usage") or {},
        "request_count": routed.get("request_count"),
        "abstention_reason": None,
    })
    return result
