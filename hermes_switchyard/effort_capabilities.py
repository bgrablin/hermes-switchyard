"""Single capability resolver for wire-safe reasoning-effort levels.

Instead of maintaining hardcoded provider/model effort tables in the plugin,
Switchyard resolves what a ``(provider, model, api_mode, base_url)`` route can
accept from one ordered pipeline:

1. User-declared / managed local efforts via Hermes
   (``declared_route_efforts`` / ``explicit_route_efforts``).
2. The host's cached Nous Portal or OpenRouter catalog
   (``nous_model_reasoning_capabilities`` /
   ``openrouter_model_reasoning_capabilities``), cache-only (``allow_fetch=False``).
3. ``codex_supported_efforts`` for Codex / OpenAI Responses routes.
4. ``route_supported_efforts`` when the host returns a route-specific set
   narrower than its generic OpenAI-compatible catch-all.
5. A conservative offline default ``("low", "medium", "high", "xhigh", "max")``
   that never invents ``minimal`` or ``none`` and never offers ``ultra`` in
   adaptive ladders.

Clamping uses Hermes's monotonic nearest-weaker policy (never stepping upward
above a requested level when a weaker supported level exists). All host
lookups sit behind :class:`EffortLookupPort` so unit tests inject catalog
snapshots directly without touching the network or patching ``sys.modules``.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# Canonical low -> high ordering matching agent.reasoning_effort.EFFORT_LADDER.
HERMES_REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
)
ALLOWED_EFFORTS: frozenset[str] = frozenset(HERMES_REASONING_EFFORTS)
_EFFORT_ORDER: dict[str, int] = {
    level: index for index, level in enumerate(HERMES_REASONING_EFFORTS)
}

# Generic wide fallback returned by Hermes route_supported_efforts when the
# host has no model- or route-specific constraint. Treated as unanswered so
# Switchyard does not invent minimal/none on strict relays or cold caches.
OPENAI_COMPAT_WIDE_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

# Conservative fallback when no authoritative source narrows the route:
# never invent minimal or none, and never emit Hermes-internal ultra.
CONSERVATIVE_DEFAULT_EFFORTS: tuple[str, ...] = (
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

_NOUS_PROVIDERS: frozenset[str] = frozenset({"nous", "nous-portal", "nousresearch"})
_OPENROUTER_PROVIDERS: frozenset[str] = frozenset({"openrouter", "or"})
_CODEX_API_MODES: frozenset[str] = frozenset(
    {"codex_responses", "responses", "codex_app_server"}
)
_CODEX_ALLOWED_PROVIDERS: frozenset[str] = frozenset(
    {"", "openai", "openai-codex", "codex"}
)

DEFAULT_CAPABILITY_CACHE_TTL_SECONDS = 60.0
DEFAULT_CAPABILITY_CACHE_MAX_ENTRIES = 128


@dataclass(frozen=True)
class RouteEffortCapabilities:
    """Resolved reasoning-effort capabilities for one provider/model route."""

    supported_efforts: tuple[str, ...]
    supports_reasoning: bool = True
    mandatory: bool = False
    source: str = "offline_default"


@dataclass(frozen=True)
class EffortLookupPort:
    """Injectable host capability lookup port (offline-testable)."""

    declared_route_efforts: Callable[
        [str | None, str | None, str | None], Sequence[str] | None
    ] | None = None
    explicit_route_efforts: Callable[
        [str | None, str | None, str | None], Sequence[str] | None
    ] | None = None
    nous_model_caps: Callable[[str | None], Mapping[str, Any] | None] | None = None
    openrouter_model_caps: Callable[[str | None], Mapping[str, Any] | None] | None = None
    codex_supported_efforts: Callable[[str | None], Sequence[str] | None] | None = None
    route_supported_efforts: Callable[
        [str | None, str | None, str | None, str | None], Sequence[str] | None
    ] | None = None
    clamp_effort: Callable[[str, Sequence[str]], str | None] | None = None


def _host_declared_route_efforts(
    provider: str | None, model: str | None, base_url: str | None
) -> tuple[str, ...]:
    try:
        from agent.reasoning_effort import declared_route_efforts

        result = declared_route_efforts(provider, model, base_url)
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        return ()
    return tuple(result) if isinstance(result, (list, tuple)) else ()


def _host_explicit_route_efforts(
    provider: str | None, model: str | None, base_url: str | None
) -> tuple[str, ...]:
    try:
        from agent.reasoning_effort import explicit_route_efforts

        result = explicit_route_efforts(provider, model, base_url)
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        return ()
    return tuple(result) if isinstance(result, (list, tuple)) else ()


def _host_nous_model_caps(model: str | None) -> Mapping[str, Any] | None:
    if not model:
        return None
    try:
        from hermes_cli.models_reasoning_caps import nous_model_reasoning_capabilities

        result = nous_model_reasoning_capabilities(model, allow_fetch=False)
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        return None
    return result if isinstance(result, Mapping) else None


def _host_openrouter_model_caps(model: str | None) -> Mapping[str, Any] | None:
    if not model:
        return None
    try:
        from hermes_cli.models_reasoning_caps import (
            openrouter_model_reasoning_capabilities,
        )

        result = openrouter_model_reasoning_capabilities(model, allow_fetch=False)
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        return None
    return result if isinstance(result, Mapping) else None


def _host_codex_supported_efforts(model: str | None) -> tuple[str, ...]:
    try:
        from agent.reasoning_effort import codex_supported_efforts

        result = codex_supported_efforts(model)
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        return ()
    return tuple(result) if isinstance(result, (list, tuple)) else ()


def _host_route_supported_efforts(
    provider: str | None,
    model: str | None,
    api_mode: str | None,
    base_url: str | None,
) -> tuple[str, ...]:
    try:
        from agent.reasoning_effort import route_supported_efforts

        result = route_supported_efforts(provider, model, api_mode, base_url)
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        return ()
    return tuple(result) if isinstance(result, (list, tuple)) else ()


def _host_clamp_effort(level: str, supported: Sequence[str]) -> str | None:
    try:
        from agent.reasoning_effort import clamp_effort

        result = clamp_effort(level, supported)
    except (ImportError, AttributeError, TypeError, ValueError):
        return None
    return result if isinstance(result, str) else None


def default_host_lookup_port() -> EffortLookupPort:
    """Build the default lookup port backed by Hermes host modules (cache-only)."""
    return EffortLookupPort(
        declared_route_efforts=_host_declared_route_efforts,
        explicit_route_efforts=_host_explicit_route_efforts,
        nous_model_caps=_host_nous_model_caps,
        openrouter_model_caps=_host_openrouter_model_caps,
        codex_supported_efforts=_host_codex_supported_efforts,
        route_supported_efforts=_host_route_supported_efforts,
        clamp_effort=_host_clamp_effort,
    )


def normalize_supported_efforts(
    raw: Sequence[Any] | None,
    *,
    allow_ultra: bool = False,
    drop_none: bool = False,
) -> tuple[str, ...]:
    """Normalize a raw effort sequence onto canonical low -> high order."""
    if not isinstance(raw, (list, tuple)):
        return ()
    found: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        level = item.strip().lower()
        if level not in ALLOWED_EFFORTS:
            continue
        if level == "ultra" and not allow_ultra:
            continue
        if level == "none" and drop_none:
            continue
        found.add(level)
    return tuple(level for level in HERMES_REASONING_EFFORTS if level in found)


def clamp_to_supported(
    level: str,
    supported: Sequence[str],
    *,
    clamp_fn: Callable[[str, Sequence[str]], str | None] | None = None,
) -> str:
    """Clamp *level* onto *supported*, never stepping upward above *level*.

    Matches Hermes's ``agent.reasoning_effort.clamp_effort`` policy: verbatim
    when supported, else nearest weaker supported enabled level, else the
    weakest supported enabled level (the route's floor) when nothing weaker
    exists. Never degrades an enabled request to ``none``.
    """
    normalized = str(level or "").strip().lower()
    if normalized not in ALLOWED_EFFORTS:
        return normalized
    supported_norm = normalize_supported_efforts(supported, allow_ultra=True)
    if not supported_norm:
        return "max" if normalized == "ultra" else normalized
    if normalized in supported_norm:
        return normalized

    candidates = [item for item in supported_norm if item != "none"]
    if not candidates:
        return normalized
    requested_idx = _EFFORT_ORDER[normalized]
    below = [item for item in candidates if _EFFORT_ORDER[item] < requested_idx]
    expected = (
        max(below, key=_EFFORT_ORDER.__getitem__)
        if below
        else min(candidates, key=_EFFORT_ORDER.__getitem__)
    )

    if clamp_fn is not None:
        try:
            host_clamped = clamp_fn(normalized, supported_norm)
        except (ImportError, AttributeError, TypeError, ValueError):
            host_clamped = None
        if isinstance(host_clamped, str):
            candidate = host_clamped.strip().lower()
            # Guard the monotonic invariant: if a host helper ever steps above
            # the requested level when a weaker level exists, keep our weaker pick.
            if candidate in supported_norm and (
                not below or _EFFORT_ORDER[candidate] <= requested_idx
            ):
                return candidate
    return expected


def _is_codex_route(provider_s: str, api_mode_s: str) -> bool:
    if "codex" in provider_s:
        return True
    if api_mode_s in _CODEX_API_MODES and provider_s in _CODEX_ALLOWED_PROVIDERS:
        return True
    return False


class EffortCapabilitiesResolver:
    """Resolve and cache per-route reasoning-effort capabilities."""

    def __init__(
        self,
        *,
        lookup: EffortLookupPort | None = None,
        cache_ttl_seconds: float = DEFAULT_CAPABILITY_CACHE_TTL_SECONDS,
        max_cache_entries: int = DEFAULT_CAPABILITY_CACHE_MAX_ENTRIES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._lookup = lookup if lookup is not None else default_host_lookup_port()
        self._cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._max_cache_entries = max(1, int(max_cache_entries))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._generation = 0
        self._seq = 0
        self._cache: OrderedDict[
            tuple[str, str, str, str], tuple[float, int, RouteEffortCapabilities]
        ] = OrderedDict()

    @property
    def lookup(self) -> EffortLookupPort:
        return self._lookup

    def clear_cache(self) -> None:
        with self._lock:
            self._generation += 1
            self._cache.clear()

    def resolve(
        self,
        *,
        provider: Any = None,
        model: Any = None,
        api_mode: Any = None,
        base_url: Any = None,
    ) -> RouteEffortCapabilities:
        """Resolve capabilities for one route from the ordered capability pipeline."""
        provider_s = str(provider or "").strip().lower()
        model_s = str(model or "").strip()
        api_mode_s = str(api_mode or "").strip().lower()
        base_url_s = str(base_url or "").strip()
        # Preserve exact case for model IDs and base URLs (paths can be case-sensitive).
        cache_key = (provider_s, base_url_s, model_s, api_mode_s)

        lookup_started = 0.0
        lookup_generation = 0
        lookup_seq = 0
        if self._cache_ttl_seconds > 0.0:
            with self._lock:
                now = self._clock()
                cached = self._cache.get(cache_key)
                if cached is not None and (now - cached[0]) < self._cache_ttl_seconds:
                    self._cache.move_to_end(cache_key)
                    return cached[2]
                self._seq += 1
                lookup_started = now
                lookup_generation = self._generation
                lookup_seq = self._seq

        caps = self._resolve_uncached(
            provider_s=provider_s,
            model_s=model_s,
            api_mode_s=api_mode_s,
            base_url_s=base_url_s,
        )

        if self._cache_ttl_seconds > 0.0:
            with self._lock:
                if self._generation == lookup_generation:
                    existing = self._cache.get(cache_key)
                    if existing is None or existing[1] < lookup_seq:
                        self._cache[cache_key] = (lookup_started, lookup_seq, caps)
                        self._cache.move_to_end(cache_key)
                        while len(self._cache) > self._max_cache_entries:
                            self._cache.popitem(last=False)
        return caps

    def _resolve_uncached(
        self,
        *,
        provider_s: str,
        model_s: str,
        api_mode_s: str,
        base_url_s: str,
    ) -> RouteEffortCapabilities:
        provider_arg = provider_s or None
        model_arg = model_s or None
        api_mode_arg = api_mode_s or None
        base_url_arg = base_url_s or None

        # 1. User-declared / managed local efforts.
        for fn in (
            self._lookup.declared_route_efforts,
            self._lookup.explicit_route_efforts,
        ):
            if fn is None:
                continue
            try:
                raw = fn(provider_arg, model_arg, base_url_arg)
            except (ImportError, AttributeError, TypeError, ValueError, OSError):
                raw = None
            levels = normalize_supported_efforts(raw, allow_ultra=False)
            if levels:
                return RouteEffortCapabilities(
                    supported_efforts=levels,
                    supports_reasoning=True,
                    mandatory=("none" not in levels),
                    source="declared",
                )

        # 2. Host's cached Nous Portal or OpenRouter catalog (cache-only).
        catalog_mandatory = False
        catalog_entry: Mapping[str, Any] | None = None
        if provider_s in _NOUS_PROVIDERS and model_s and self._lookup.nous_model_caps is not None:
            try:
                catalog_entry = self._lookup.nous_model_caps(model_s)
            except (ImportError, AttributeError, TypeError, ValueError, OSError):
                catalog_entry = None
        elif (
            provider_s in _OPENROUTER_PROVIDERS
            and model_s
            and self._lookup.openrouter_model_caps is not None
        ):
            try:
                catalog_entry = self._lookup.openrouter_model_caps(model_s)
            except (ImportError, AttributeError, TypeError, ValueError, OSError):
                catalog_entry = None

        if isinstance(catalog_entry, Mapping):
            if catalog_entry.get("supports_reasoning") is False:
                return RouteEffortCapabilities(
                    supported_efforts=(),
                    supports_reasoning=False,
                    mandatory=False,
                    source="host_catalog",
                )
            if catalog_entry.get("supports_reasoning") is not False:
                mandatory = catalog_entry.get("mandatory") is True
                catalog_mandatory = mandatory
                raw_efforts = catalog_entry.get("supported_efforts")
                levels = normalize_supported_efforts(
                    raw_efforts, allow_ultra=False, drop_none=mandatory
                )
                if levels:
                    return RouteEffortCapabilities(
                        supported_efforts=levels,
                        supports_reasoning=True,
                        mandatory=mandatory,
                        source="host_catalog",
                    )

        # 3. Codex / OpenAI Responses routes.
        if _is_codex_route(provider_s, api_mode_s) and self._lookup.codex_supported_efforts is not None:
            try:
                raw = self._lookup.codex_supported_efforts(model_arg)
            except (ImportError, AttributeError, TypeError, ValueError, OSError):
                raw = None
            levels = normalize_supported_efforts(
                raw, allow_ultra=True, drop_none=catalog_mandatory
            )
            if levels:
                return RouteEffortCapabilities(
                    supported_efforts=levels,
                    supports_reasoning=True,
                    mandatory=("none" not in levels),
                    source="codex",
                )

        # 4. Host route_supported_efforts (only when narrower than the wide catch-all).
        if self._lookup.route_supported_efforts is not None:
            try:
                raw = self._lookup.route_supported_efforts(
                    provider_arg, model_arg, api_mode_arg, base_url_arg
                )
            except (ImportError, AttributeError, TypeError, ValueError, OSError):
                raw = None
            raw_levels = normalize_supported_efforts(raw, allow_ultra=True)
            if raw_levels and raw_levels != OPENAI_COMPAT_WIDE_EFFORTS:
                levels = (
                    tuple(level for level in raw_levels if level != "none")
                    if catalog_mandatory
                    else raw_levels
                )
                if levels:
                    return RouteEffortCapabilities(
                        supported_efforts=levels,
                        supports_reasoning=True,
                        mandatory=("none" not in levels),
                        source="host_route",
                    )

        # 5. Conservative offline default: never invent minimal or none.
        return RouteEffortCapabilities(
            supported_efforts=CONSERVATIVE_DEFAULT_EFFORTS,
            supports_reasoning=True,
            mandatory=True,
            source="offline_default",
        )

    def clamp(
        self,
        effort: str,
        *,
        provider: Any = None,
        model: Any = None,
        api_mode: Any = None,
        base_url: Any = None,
        capabilities: RouteEffortCapabilities | None = None,
    ) -> str:
        """Clamp *effort* onto the route's supported levels (never stepping upward)."""
        caps = (
            capabilities
            if capabilities is not None
            else self.resolve(
                provider=provider, model=model, api_mode=api_mode, base_url=base_url
            )
        )
        return clamp_to_supported(
            effort, caps.supported_efforts, clamp_fn=self._lookup.clamp_effort
        )


def resolve_effort_capabilities(
    *,
    provider: Any = None,
    model: Any = None,
    api_mode: Any = None,
    base_url: Any = None,
    resolver: EffortCapabilitiesResolver | None = None,
    lookup: EffortLookupPort | None = None,
) -> RouteEffortCapabilities:
    """Stateless convenience entry point for one-off capability lookups."""
    active = (
        resolver
        if resolver is not None
        else EffortCapabilitiesResolver(lookup=lookup, cache_ttl_seconds=0.0)
    )
    return active.resolve(
        provider=provider, model=model, api_mode=api_mode, base_url=base_url
    )
