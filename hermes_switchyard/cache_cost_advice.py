"""Local input-cost estimates for model advice and adaptive reasoning effort."""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .host_compat import host_local_model_pricing

DEFAULT_MIN_INCREMENTAL_COST = 0.002
CACHE_EVIDENCE_MAX_AGE_SECONDS = 300
MAX_TOKEN_COUNT = 2**31 - 1

_PRICE_SCALES = {"token": 1_000_000, "1k_tokens": 1_000, "1m_tokens": 1}
PRICE_UNITS = {
    f"{currency}_per_{unit}": (label, scale)
    for currency, label in (("usd", "USD"), ("credits", "credits"))
    for unit, scale in _PRICE_SCALES.items()
}
_RATE_FIELDS = ("input", "cache_read", "input_above", "cache_read_above")
_PRICING_KEYS = frozenset({"unit", "tier_threshold_tokens", *_RATE_FIELDS})
_CACHE_CONTEXT_KEYS = frozenset({
    "current_candidate_id", "cached_tokens", "uncached_input_tokens",
    "cache_phase", "age_seconds", "ttl_seconds",
})
_MILLION = Decimal(1_000_000)
_MAX_RATE_PER_MILLION = Decimal(1_000_000)
_NOUS_ENDPOINT = "https://inference-api.nousresearch.com/v1"
_PREFIX_KEY = os.urandom(16)
_MAX_PREFIX_CHARS = 256 * 1024


@dataclass(frozen=True)
class ModelPricing:
    """Input and cache-read rates normalized to the stated currency per million tokens."""

    currency: str
    source: str
    input: Decimal | None
    cache_read: Decimal | None
    tier_threshold_tokens: int | None
    input_above: Decimal | None
    cache_read_above: Decimal | None

    def rates(self, prompt_tokens: int | None) -> tuple[Decimal | None, Decimal | None]:
        if self.tier_threshold_tokens is not None:
            if prompt_tokens is None:
                return None, None
            # Hermes' bundled rates apply the higher tier to the entire prompt.
            if prompt_tokens > self.tier_threshold_tokens:
                return (
                    self.input_above if self.input_above is not None else self.input,
                    self.cache_read_above if self.cache_read_above is not None else self.cache_read,
                )
        return self.input, self.cache_read


@dataclass(frozen=True)
class CacheEvidence:
    current_candidate_id: str | None
    cached_tokens: int | None
    uncached_input_tokens: int | None
    unavailable_reason: str | None
    expires_at: float | None


def _token_count(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= MAX_TOKEN_COUNT:
        raise ValueError("cache token counts must be bounded non-negative integers")
    return value


def _decimal(value: Any, *, maximum: Decimal) -> Decimal:
    if not isinstance(value, (int, float, str, Decimal)) or isinstance(value, bool):
        raise ValueError("expected a finite non-negative number")
    # Bound parsing and reject exponents that could overflow Decimal arithmetic.
    number = str(value)
    if len(number) > 128:
        raise ValueError("number is too long")
    try:
        amount = Decimal(number)
    except InvalidOperation:
        raise ValueError("expected a finite non-negative number") from None
    if not amount.is_finite() or not 0 <= amount <= maximum or amount.as_tuple().exponent < -30:
        raise ValueError("number is out of range")
    return amount


def parse_model_pricing(raw: Any, *, source: str = "caller_supplied_pricing") -> ModelPricing:
    if isinstance(raw, ModelPricing):
        return raw
    if not isinstance(raw, Mapping) or set(raw) - _PRICING_KEYS:
        raise ValueError("invalid input pricing object")
    unit = raw.get("unit")
    if not isinstance(unit, str) or unit not in PRICE_UNITS:
        raise ValueError("unknown input pricing unit")
    currency, scale = PRICE_UNITS[unit]
    maximum = _MAX_RATE_PER_MILLION / scale
    rates = {
        name: _decimal(raw[name], maximum=maximum) * scale if raw.get(name) is not None else None
        for name in _RATE_FIELDS
    }
    threshold = raw.get("tier_threshold_tokens")
    if threshold is not None:
        if _token_count(threshold) == 0:
            raise ValueError("pricing tier threshold must be positive")
    elif rates["input_above"] is not None or rates["cache_read_above"] is not None:
        raise ValueError("above-tier pricing requires a tier threshold")
    return ModelPricing(currency=currency, source=source, tier_threshold_tokens=threshold, **rates)


def parse_cache_context(raw: Any) -> CacheEvidence:
    """Validate a caller's explicitly described warm prefix. Missing facts stay unknown."""
    if not isinstance(raw, Mapping) or set(raw) - _CACHE_CONTEXT_KEYS:
        raise ValueError("invalid cache_context object")
    identifier = raw.get("current_candidate_id")
    if identifier is not None and (type(identifier) is not str or not identifier.strip()):
        raise ValueError("cache_context.current_candidate_id must be a non-empty string")
    cached = _token_count(raw["cached_tokens"]) if "cached_tokens" in raw else None
    uncached = _token_count(raw["uncached_input_tokens"]) if "uncached_input_tokens" in raw else None
    phase = raw.get("cache_phase")
    if phase is not None and phase not in ("warm", "cold", "unknown"):
        raise ValueError("invalid cache_context.cache_phase")

    age, ttl = raw.get("age_seconds"), raw.get("ttl_seconds")
    for value in (age, ttl):
        if value is not None and (
            type(value) not in (int, float) or value < 0 or value > MAX_TOKEN_COUNT or not math.isfinite(value)
        ):
            raise ValueError("invalid cache_context age or TTL")
    if ttl == 0:
        raise ValueError("cache_context.ttl_seconds must be positive")

    lifetime = min(ttl, CACHE_EVIDENCE_MAX_AGE_SECONDS) if ttl is not None else CACHE_EVIDENCE_MAX_AGE_SECONDS
    expires_at = None
    reason = None
    if phase != "warm" or age is None or cached is None:
        reason = "cache_context_incomplete" if phase in (None, "warm") else f"cache_phase_{phase}"
    elif age >= lifetime:
        reason = "stale_cache_context"
    elif cached == 0:
        reason = "zero_cached_tokens"
    else:
        expires_at = time.monotonic() + (lifetime - age)
    return CacheEvidence(identifier, cached, uncached, reason, expires_at)


PricingLookup = Callable[[str, str, str], ModelPricing | None]


def _route_pricing(candidate: Mapping[str, Any]) -> ModelPricing | None:
    provider, model = candidate.get("provider"), candidate.get("model")
    if provider and provider.lower() in {"openai-codex", "codex"}:
        # Included subscription usage has no comparable token rates.
        return None
    if "pricing" in candidate:
        return candidate["pricing"]
    if not provider or not model:
        return None
    snapshot = host_local_model_pricing(provider, model, candidate.get("base_url") or "")
    if snapshot is not None:
        try:
            return parse_model_pricing(snapshot, source="host_official_docs_snapshot")
        except ValueError:
            pass
    return None


def _receipt(
    *, evidence_source: str, cached: int | None, uncached: int | None, minimum: float
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "estimate_only": True,
        "evidence_source": evidence_source,
        "status": "skipped",
        "protected": False,
        "cached_prefix_tokens": cached,
        "uncached_input_tokens": uncached,
        "min_incremental_cost": minimum,
    }


def _input_tradeoff(
    advice: dict[str, Any], cached: int, uncached: int | None, current: ModelPricing, target: ModelPricing
) -> tuple[Decimal | None, Decimal | None]:
    advice["rate_sources"] = {"current": current.source, "candidate": target.source}
    if current.currency != target.currency:
        advice["reason"] = "incompatible_price_units"
        return None, None
    total = None if uncached is None else cached + uncached
    current_input, read = current.rates(total)
    cold_input, _ = target.rates(total)
    if read is None or cold_input is None:
        advice["reason"] = "insufficient_rate_data"
        return None, None

    warm = cached * read / _MILLION
    cold = cached * cold_input / _MILLION
    incremental = cold - warm
    advice.update(
        status="evaluated",
        currency=current.currency,
        warm_prefix_cost=float(warm),
        cold_prefix_cost=float(cold),
        incremental_cold_input_cost=float(incremental),
    )
    net = None
    if uncached == 0 or (uncached is not None and current_input is not None):
        suffix = uncached or 0
        warm_turn = warm + suffix * (current_input or 0) / _MILLION
        cold_turn = cold + suffix * cold_input / _MILLION
        net = cold_turn - warm_turn
        advice.update(
            warm_turn_input_cost=float(warm_turn),
            cold_turn_input_cost=float(cold_turn),
            net_input_cost_delta=float(net),
        )
    return incremental, net


def evaluate_model_route_cache_advice(
    evidence: CacheEvidence | None,
    *,
    qualified: list[dict[str, Any]],
    alternative: dict[str, Any],
    trusted: bool,
    minimum: float,
) -> dict[str, Any]:
    source = "trusted_caller_cache_context" if trusted else "caller_supplied_cache_context"
    advice = _receipt(
        evidence_source=source if evidence is not None else "none",
        cached=evidence.cached_tokens if evidence else None,
        uncached=evidence.uncached_input_tokens if evidence else None,
        minimum=minimum,
    )
    if evidence is None or evidence.unavailable_reason is not None:
        advice["reason"] = evidence.unavailable_reason if evidence else "no_cache_evidence"
        return advice
    current = next((record for record in qualified if record["id"] == evidence.current_candidate_id), None)
    if current is None:
        advice["reason"] = "current_not_qualified"
        return advice
    if current is alternative:
        advice["reason"] = "already_cheapest_qualified"
        return advice

    advice.update(current_candidate_id=current["id"], candidate_id=alternative["id"])
    # Two registry IDs can denote one upstream model or aliases. Only a distinct
    # model slug supports the cold-candidate scenario, regardless of account.
    current_model, candidate_model = current.get("model"), alternative.get("model")
    if not (current_model and candidate_model) or (
        current_model.rsplit("/", 1)[-1].lower() == candidate_model.rsplit("/", 1)[-1].lower()
    ):
        advice["reason"] = "cache_reuse_unknown"
        return advice
    assert evidence.cached_tokens is not None
    uncached = evidence.uncached_input_tokens
    for record in (current, alternative):
        limit = record.get("context_limit")
        if limit is not None and evidence.cached_tokens + (uncached or 0) > limit:
            advice["reason"] = "prefix_exceeds_context_limit"
            return advice
    current_price = _route_pricing(current)
    alternative_price = _route_pricing(alternative)
    # Scoring and local rate lookup both consume the remaining cache lifetime.
    if evidence.expires_at is None or time.monotonic() >= evidence.expires_at:
        advice["reason"] = "stale_cache_context"
        return advice
    if current_price is None or alternative_price is None:
        advice["reason"] = "missing_model_rate"
        return advice

    incremental, net = _input_tradeoff(advice, evidence.cached_tokens, uncached, current_price, alternative_price)
    if incremental is None:
        return advice
    if net is None:
        advice["reason"] = "prefix_estimate_only"
    elif incremental <= 0 or net <= 0:
        advice["reason"] = "no_cold_input_penalty"
    elif net < Decimal(str(minimum)):
        advice["reason"] = "below_min_incremental_cost"
    elif not trusted:
        advice["reason"] = "caller_estimate_only"
    else:
        advice.update(protected=True, reason="warm_prefix_cost_protected")
    return advice


def effort_cache_route(
    provider: Any, model: Any, api_mode: Any, base_url: Any, request: Mapping[str, Any]
) -> tuple[str, str, str, str] | None:
    # The sub-16K replay in BENCHMARKS.md observed this route losing cache reads
    # on high-to-low transitions. A wire style or family name alone is insufficient.
    extra_body = request.get("extra_body")
    if not isinstance(extra_body, Mapping):
        return None
    reasoning = extra_body.get("reasoning")
    affinity = extra_body.get("session_id")
    if (
        provider == "nous" and model == "openai/gpt-6.2-sol" and api_mode == "chat_completions"
        and base_url in (_NOUS_ENDPOINT, _NOUS_ENDPOINT + "/") and request.get("model") == model
        and isinstance(affinity, str) and affinity
        and isinstance(reasoning, Mapping) and reasoning.get("enabled") is True
        and reasoning.get("effort") == "high"
        and request.get("service_tier") in (None, "default")
        and extra_body.get("service_tier") in (None, "default")
    ):
        return (provider, model, api_mode, _NOUS_ENDPOINT)
    return None


@dataclass(frozen=True)
class PromptPrefix:
    message_count: int
    fingerprint: bytes


def prompt_prefix(request: Mapping[str, Any], message_count: int | None = None) -> PromptPrefix | None:
    """Fingerprint the preceding chat payload and check that a new request only appended messages."""
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages or request.get("previous_response_id"):
        return None
    count = len(messages) if message_count is None else message_count
    if count > len(messages) or count > 512:
        return None
    header = {key: value for key, value in request.items() if key != "messages"}
    fingerprint = hashlib.blake2b(key=_PREFIX_KEY, digest_size=16)
    size = 0
    try:
        for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode((header, messages[:count])):
            size += len(part)
            if size > _MAX_PREFIX_CHARS:
                return None
            fingerprint.update(part.encode("utf-8"))
    except (ValueError, TypeError, RecursionError):
        return None
    return PromptPrefix(count, fingerprint.digest())


def evaluate_effort_cache_advice(
    *,
    route: tuple[str, str, str, str],
    cached: int,
    prior_effort: str,
    candidate_effort: str,
    minimum: float,
    pricing_lookup: PricingLookup | None,
) -> dict[str, Any]:
    advice = _receipt(
        evidence_source="matched_post_api_request_cache_read", cached=cached, uncached=None, minimum=minimum
    )
    advice.update(current_effort=prior_effort, candidate_effort=candidate_effort)
    provider, model, _, base_url = route
    price = pricing_lookup(provider, model, base_url) if pricing_lookup is not None else None
    if price is None:
        advice["reason"] = "missing_model_rate"
        return advice
    incremental, _ = _input_tradeoff(advice, cached, None, price, price)
    if incremental is not None:
        protected = incremental > 0 and incremental >= Decimal(str(minimum))
        advice.update(
            protected=protected,
            reason="warm_prefix_cost_protected" if protected else "below_min_incremental_cost",
        )
    return advice
