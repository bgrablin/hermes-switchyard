"""Host PluginContext compatibility helpers.

Hermes 0.19.0 ships PluginContext without ``get_config``. Newer hosts expose
it as the documented config reader for ``plugin.yaml`` ``config_schema`` keys.
``register()`` must not assume the method exists, or tools/hooks/CLI never
register even when the plugin is enabled.

On hosts without ``get_config``, values fall back to
``plugins.entries.<plugin_id>.settings`` in Hermes config.yaml (legacy
``plugins.entries.<plugin_id>.config`` is also accepted). Missing entries
return the caller default so install defaults keep working.

Optional and drifting Hermes host seams (``agent.*``, ``tools.*``, ``hermes_cli.*``,
``gateway.*`` and top-level host modules) are reached through :func:`host_attr` /
:func:`require_host_attr` so a moved or renamed seam degrades to the caller's fallback.
Private host helpers get a named wrapper here that also absorbs signature drift:
``_get_platform_tools``, ``_doctor_runtime``, ``_reasoning_fields``,
``_context_pruned_argument_paths``, and ``_lookup_official_docs_pricing``.
``tests/test_host_compat.py`` rejects private host imports anywhere else.
The public ``ContextEngine`` base and built-in ``ContextCompressor`` are reached
through :func:`context_engine_base` / :func:`context_compressor_base` /
:func:`build_fallback_compressor`, which degrade to an offline stand-in or None
when Hermes is not installed. :func:`host_cache_phase` reads the prompt-cache clock,
and :func:`host_local_model_pricing` reads bundled rate snapshots.
"""

from __future__ import annotations

import copy
import importlib
import inspect
import os
import re
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def require_host_attr(module: str, name: str) -> Any:
    """Return ``module.name`` from the Hermes host; raise ImportError when it is missing."""
    try:
        return getattr(importlib.import_module(module), name)
    except ImportError:
        raise
    except Exception as exc:  # moved name or a host module that fails to import
        raise ImportError(f"Hermes host seam {module}.{name} is unavailable") from exc


def require_host_module(module: str) -> Any:
    """Return the Hermes host ``module``; raise ImportError when it is missing."""
    try:
        return importlib.import_module(module)
    except ImportError:
        raise
    except Exception as exc:  # a host module that fails to import
        raise ImportError(f"Hermes host module {module} is unavailable") from exc


def host_attr(module: str, name: str) -> Any:
    """Return ``module.name`` from the Hermes host, or None when it is missing."""
    try:
        return require_host_attr(module, name)
    except ImportError:
        return None


def computer_use_backend_name() -> str | None:
    """Selected Hermes computer-use driver name, or None on a host without driver selection."""
    reader = host_attr("plugins.computer_use", "configured_backend_name")
    if not callable(reader):
        return None
    try:
        return reader()
    except Exception:  # an unreadable selection is reported, never guessed
        return ""


def _call_with_supported_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call ``fn`` dropping keyword arguments its current signature does not accept."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        kwargs = {key: value for key, value in kwargs.items() if key in parameters}
    return fn(*args, **kwargs)


def platform_tools(config: dict[str, Any], platform: str) -> list[str] | None:
    """Return Hermes' resolved toolsets for ``platform``, or None when the host cannot say."""
    resolver = host_attr("hermes_cli.tools_config", "_get_platform_tools")
    if not callable(resolver):
        return None
    try:
        return [str(name) for name in resolver(config, platform)]
    except Exception:  # signature or behavior drift
        return None


def doctor_runtime(plugin_root: Any) -> Any:
    """Return Hermes' Plugin Doctor runtime context manager for ``plugin_root``.

    Raises RuntimeError when this Hermes has no such seam.
    """
    runtime = host_attr("hermes_cli.plugin_dev", "_doctor_runtime")
    if not callable(runtime):
        raise RuntimeError("Hermes Plugin Doctor runtime is unavailable")
    return runtime(plugin_root)


def codex_reasoning_fields(model: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Build Codex Responses reasoning fields, passing only keywords this Hermes accepts.

    Raises RuntimeError when this Hermes has no such seam.
    """
    builder = host_attr("agent.transports.codex", "_reasoning_fields")
    if not callable(builder):
        raise RuntimeError("Hermes Codex reasoning fields are unavailable")
    return _call_with_supported_kwargs(builder, model, params, **kwargs)


def detect_hardline_command(command: str) -> bool | None:
    """Return Hermes' hardline verdict for ``command``, or None when the host cannot say."""
    detector = host_attr("tools.approval", "detect_hardline_command")
    if not callable(detector):
        return None
    try:
        verdict, _description = detector(command)
    except Exception:  # unavailable or drifted host policy
        return None
    if type(verdict) is not bool:
        return None
    if verdict is False:
        incomplete = host_attr("tools.approval", "hardline_scan_incomplete")
        if callable(incomplete):
            try:
                if incomplete(command):
                    return None
            except Exception:  # fail closed when incomplete-scan status cannot be read
                return None
    return verdict


def _loaded_host_attr(module_name: str, attr_name: str) -> Any:
    """Read an attribute only if ``module_name`` is already imported in this process."""
    module = sys.modules.get(module_name)
    return getattr(module, attr_name, None) if module is not None else None


_HOOK_ID_KEYS = ("task_id", "session_id", "tool_call_id", "turn_id", "api_request_id", "conversation_id")


def _context_text(context: Mapping[str, Any], key: str) -> str:
    value = context.get(key)
    return value if isinstance(value, str) else ""


def authorize_speculative_terminal(command: str, args: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    """True only when Hermes' pre-dispatch policy would run this ``terminal`` call unchanged.

    ``tool_execution`` middleware runs before Hermes authorizes a call, so a plugin that
    answers without ``next_call`` repeats those checks: hosted-scope refusal, thread tool
    whitelists, the compressed-argument guard, hardline/deny/dangerous command policies
    (failing closed on incomplete scans), and, when Hermes' lifecycle is loaded, every
    ``pre_tool_call`` hook. Any refusal, hook result, argument change, or error returns
    False so the call takes normal dispatch.
    """
    try:
        refusal = host_attr("tools.context", "hosted_tool_refusal")
        if callable(refusal) and refusal("terminal") is not None:
            return False
        whitelist = _loaded_host_attr("hermes_cli.plugins", "_thread_tool_whitelist")
        allowed_tools = getattr(whitelist, "allowed", None) if whitelist is not None else None
        if allowed_tools is not None and "terminal" not in allowed_tools:
            return False
        pruned = (host_attr("agent.tool_dispatch_helpers", "_context_pruned_argument_paths")
                  or _loaded_host_attr("agent.tool_executor", "_context_pruned_argument_paths"))
        if callable(pruned) and pruned("terminal", dict(args)):
            return False
        # Unconditional floor (hardline, runtime self-delete, approvals.deny, incomplete scans).
        preconfirmed = host_attr("tools.approval", "check_preconfirmed_command_guards")
        if callable(preconfirmed):
            verdict = preconfirmed(command, "local", has_host_access=True)
            if not isinstance(verdict, Mapping) or verdict.get("approved") is not True:
                return False
        hardline_seam = host_attr("tools.approval", "detect_hardline_command")
        hardline_verdict = detect_hardline_command(command)
        if hardline_verdict is True or (callable(hardline_seam) and hardline_verdict is not False):
            return False
        dangerous = host_attr("tools.approval", "detect_dangerous_command")
        if callable(dangerous):
            found = dangerous(command)
            if not isinstance(found, tuple) or not found or found[0] is not False:
                return False
        remote_writes = host_attr("tools.approval", "detect_remote_writes")
        if callable(remote_writes) and remote_writes(command):
            return False
        invoke_hook = _loaded_host_attr("hermes_cli.lifecycle", "invoke_hook")
        if callable(invoke_hook):
            hook_args = copy.deepcopy(dict(args))
            ids = {key: _context_text(context, key) for key in _HOOK_ID_KEYS}
            trace = context.get("middleware_trace")
            results = invoke_hook("pre_tool_call", tool_name="terminal", args=hook_args,
                                  middleware_trace=list(trace) if isinstance(trace, list) else [], **ids)
            # A block, approval request, rewrite, or any other directive needs Hermes' own path.
            if any(result is not None for result in results or ()) or hook_args != dict(args):
                return False
    except Exception:  # unreadable policy never serves a cached result
        return False
    return True


def finalize_terminal_result(*, command: str, returncode: int, output: str, workdir: str | None,
                             command_cwd: str, context: Mapping[str, Any]) -> str | None:
    """Shape a local foreground result with Hermes' terminal finalizer, or None when absent.

    The finalizer redacts secrets, truncates, adds exit-code hints, and records
    verification evidence. Errors propagate so callers can fall back to normal dispatch.
    """
    finalize = host_attr("tools.terminal_tool_result", "finalize_foreground_result")
    if not callable(finalize):
        return None
    task_id = _context_text(context, "task_id") or None
    session_id = _context_text(context, "session_id") or None
    result = _call_with_supported_kwargs(
        finalize, command=command, result={"output": output, "returncode": returncode}, env=None,
        env_type="local", effective_task_id=task_id or "default", task_id=task_id, session_id=session_id,
        session_key=session_id or task_id or "", workdir=workdir, command_cwd=command_cwd, approval_note=None,
    )
    if not isinstance(result, str):
        raise TypeError("Hermes terminal finalizer returned a non-string result")
    return result


def redact_terminal_output(output: str, command: str) -> str | None:
    """Hermes' command-aware terminal redaction, or None when this host cannot redact."""
    redactor = host_attr("agent.redact", "redact_terminal_output")
    if not callable(redactor):
        return None
    try:
        redacted = redactor(output, command)
    except Exception:  # drifted seam: caller uses its own redactor
        return None
    return redacted if isinstance(redacted, str) else None


def session_cwd(task_id: Any = None) -> str | None:
    """Return the calling session's recorded terminal cwd, or None when the host cannot say."""
    task = task_id if isinstance(task_id, str) and task_id else None
    overrides_fn = _loaded_host_attr("tools.terminal_tool", "resolve_task_overrides")
    if callable(overrides_fn) and task is not None:
        try:
            overrides = overrides_fn(task)
        except Exception:  # drifted host seam
            overrides = None
        if isinstance(overrides, dict):
            override_cwd = overrides.get("cwd")
            if isinstance(override_cwd, str) and override_cwd.strip():
                return override_cwd.strip()
    reader = _loaded_host_attr("tools.terminal_tool", "tool_session_cwd")
    if not callable(reader):
        return None
    try:
        value = reader(task)
    except Exception:  # drifted or unavailable host seam
        return None
    return value if isinstance(value, str) and value.strip() else None


def terminal_backend_is_local(task_id: Any = None) -> bool:
    """True only when Hermes' active terminal backend is provably ``local`` (fail closed)."""
    reader = host_attr("terminal_backends.terminal_scope", "terminal_env")
    if callable(reader):
        try:
            env_type = reader("TERMINAL_ENV", "local")
        except Exception:  # refusal scope or drifted seam: fail closed
            return False
    else:
        env_type = os.environ.get("TERMINAL_ENV", "local")
    task = task_id if isinstance(task_id, str) and task_id else None
    overrides_fn = _loaded_host_attr("tools.terminal_tool", "resolve_task_overrides")
    if callable(overrides_fn) and task is not None:
        try:
            overrides = overrides_fn(task)
        except Exception:  # fail closed if task overrides cannot be read
            return False
        if isinstance(overrides, dict):
            override_type = overrides.get("env_type")
            if isinstance(override_type, str) and override_type.strip():
                env_type = override_type
    return isinstance(env_type, str) and env_type.strip().lower() == "local"


def scope_terminal_cwd() -> tuple[bool, str | None]:
    """Return ``(ok, expanded_cwd)`` from Hermes' session/scope terminal cwd.

    Returns ``(False, None)`` under a terminal policy refusal so callers never fall back
    to the launch process's ambient environment or working directory.
    """
    reader = host_attr("agent.runtime_cwd", "scope_terminal_cwd")
    if callable(reader):
        try:
            raw = reader()
        except Exception:  # active refusal scope: fail closed
            return False, None
    else:
        raw = os.environ.get("TERMINAL_CWD", "")
    session_reader = host_attr("agent.runtime_cwd", "scoped_session_cwd")
    if callable(session_reader):
        try:
            scoped = session_reader()
        except Exception:  # drifted seam: fall through to TERMINAL_CWD
            scoped = ""
        if isinstance(scoped, str) and scoped.strip() and scoped.strip() not in {".", "auto", "cwd"}:
            return True, os.path.expanduser(scoped.strip())
    if not isinstance(raw, str):
        return True, None
    stripped = raw.strip()
    if not stripped or stripped in {".", "auto", "cwd"}:
        return True, None
    return True, os.path.expanduser(stripped)


def host_redactor(ctx: Any) -> Callable[[str], str] | None:
    """Return ``ctx.redact_text`` forced on for egress (Hermes 1.0+), or None.

    The host method is probed once so a context without the ``force`` keyword,
    or one that does not return text, never becomes the egress scrubber.
    """
    redact_text = getattr(ctx, "redact_text", None)
    if not callable(redact_text):
        return None
    try:
        if not isinstance(redact_text("", force=True), str):
            return None
    except Exception:  # older or incompatible host
        return None
    return lambda text: redact_text(text, force=True)


def plugin_entry_id(ctx: Any) -> str | None:
    """Best-effort plugin id for ``plugins.entries`` lookups."""
    manifest = getattr(ctx, "manifest", None)
    if manifest is None:
        return None
    for attr in ("key", "name"):
        value = getattr(manifest, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _settings_from_entry(raw: dict[str, Any]) -> dict[str, Any]:
    """Extract user settings from a Hermes plugin entry mapping.

    Hermes stores operator values under ``settings`` (current) or ``config``
    (legacy). The outer entry also carries host fields such as
    ``allow_tool_override``; those are not plugin config_schema keys.
    """
    settings = raw.get("settings")
    legacy = raw.get("config")
    if isinstance(settings, dict):
        settings = dict(settings)
        if isinstance(legacy, dict):
            # Match modern Hermes for notice keys on older hosts with both subtrees.
            # An unrelated edit in settings must not restore default-on notices.
            for key in ("activity_notice_enabled", "activity_notice_style"):
                if key in legacy:
                    settings.setdefault(key, legacy[key])
        return settings
    if isinstance(legacy, dict):
        return dict(legacy)
    return {}


def _extract_entry_settings(ctx: Any, cfg: Any) -> dict[str, Any]:
    if not isinstance(cfg, dict):
        return {}
    entries = ((cfg.get("plugins") or {}).get("entries") or {})
    if not isinstance(entries, dict):
        return {}
    plugin_id = plugin_entry_id(ctx)
    candidates: list[str] = []
    if plugin_id:
        candidates.append(plugin_id)
    # Historical / path-derived aliases.
    candidates.extend(["hermes-switchyard", "hermes_switchyard"])
    seen: set[str] = set()
    for name in candidates:
        if name in seen:
            continue
        seen.add(name)
        raw = entries.get(name)
        if isinstance(raw, dict):
            return _settings_from_entry(raw)
    return {}


def _entry_settings(ctx: Any) -> dict[str, Any]:
    load_config = host_attr("hermes_cli.config", "load_config")
    if not callable(load_config):
        return {}
    try:
        cfg = load_config() or {}
    except Exception:
        return {}
    return _extract_entry_settings(ctx, cfg)


def _entry_settings_readonly(ctx: Any) -> dict[str, Any]:
    """Read plugin entry settings strictly read-only without creating HERMES_HOME files."""
    get_path = host_attr("hermes_cli.config", "get_config_path")
    if not callable(get_path):
        return {}
    try:
        raw_path = get_path()
        if not raw_path:
            return {}
        cfg_path = Path(raw_path)
        if not cfg_path.is_file():
            return {}
        text = cfg_path.read_text(encoding="utf-8")
    except Exception:  # unreadable or non-Hermes host
        return {}
    loader = host_attr("hermes_cli.config", "fast_safe_load") or host_attr("hermes_yaml", "safe_load")
    if not callable(loader):
        try:
            import yaml

            loader = yaml.safe_load
        except ImportError:
            return {}
    try:
        cfg = loader(text)
    except Exception:  # corrupt or unreadable config stays safe
        return {}
    return _extract_entry_settings(ctx, cfg or {})


def ctx_get_config(ctx: Any, key: str, default: Any = None) -> Any:
    """Read a plugin config key across Hermes PluginContext generations.

    Prefer ``ctx.get_config`` when present. Otherwise read
    ``plugins.entries.<id>.settings`` (or legacy ``.config``) and return
    ``default`` when unset.
    """
    getter = getattr(ctx, "get_config", None)
    if callable(getter):
        try:
            return getter(key, default=default)
        except TypeError:
            # Some stubs use positional default only.
            return getter(key, default)

    settings = _entry_settings(ctx)
    if key in settings:
        return settings[key]
    return default


def ctx_get_config_readonly(ctx: Any, key: str, default: Any = None) -> Any:
    """Read a plugin config key without triggering ``ensure_hermes_home()`` side effects."""
    getter = getattr(ctx, "get_config", None)
    if callable(getter):
        try:
            return getter(key, default=default)
        except TypeError:
            return getter(key, default)

    settings = _entry_settings_readonly(ctx)
    if key in settings:
        return settings[key]
    return default


class FallbackContextEngine(ABC):
    """Offline stand-in for Hermes' public ``agent.context_engine.ContextEngine``.

    Used only when Hermes is not importable (unit tests, packaging checks), so a
    context engine module still imports. It mirrors the public attributes and
    default methods the host reads; it is never registered with a live host.
    """

    last_prompt_tokens: int = 0
    last_completion_tokens: int = 0
    last_total_tokens: int = 0
    threshold_tokens: int = 0
    context_length: int = 0
    compression_count: int = 0
    threshold_percent: float = 0.75
    protect_first_n: int = 3
    protect_last_n: int = 6
    emit_automatic_compaction_status: bool = True

    @abstractmethod
    def update_from_response(self, usage: dict[str, Any]) -> None: ...

    @abstractmethod
    def should_compress(self, prompt_tokens: int | None = None) -> bool: ...

    def should_compress_info(self, prompt_tokens: int | None = None) -> tuple[bool, str | None]:
        return self.should_compress(prompt_tokens), None

    @abstractmethod
    def compress(
        self, messages: list[dict[str, Any]], current_tokens: int | None = None,
        focus_topic: str | None = None, force: bool = False, memory_context: str = "",
    ) -> list[dict[str, Any]]: ...

    def on_turn_complete(self, messages: list[dict[str, Any]], usage: dict[str, Any] | None = None,
                         **kwargs: Any) -> None:
        return None

    def on_session_start(self, session_id: str, **kwargs: Any) -> None:
        return None

    def on_session_end(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        return None

    def on_session_reset(self) -> None:
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.compression_count = 0

    def get_status(self) -> dict[str, Any]:
        last_prompt = max(self.last_prompt_tokens, 0)
        return {
            "last_prompt_tokens": last_prompt,
            "threshold_tokens": self.threshold_tokens,
            "context_length": self.context_length,
            "usage_percent": min(100, last_prompt / self.context_length * 100) if self.context_length else 0,
            "compression_count": self.compression_count,
        }

    def clone_for_agent(self) -> Any:
        return copy.deepcopy(self)

    def update_model(self, model: str, context_length: int, base_url: str = "", api_key: str = "",
                     provider: str = "", api_mode: str = "") -> None:
        self.context_length = context_length
        self.threshold_tokens = int(context_length * self.threshold_percent)


def context_engine_base() -> type:
    """Return Hermes' public ``ContextEngine`` ABC, or :class:`FallbackContextEngine` offline."""
    base = host_attr("agent.context_engine", "ContextEngine")
    return base if isinstance(base, type) else FallbackContextEngine


def context_compressor_base() -> type:
    """Return Hermes' built-in ``ContextCompressor`` class, else :func:`context_engine_base`.

    Subclassing the stock compressor keeps its zero-LLM ``prune_tool_results_only``, session
    lifecycle and anti-thrash state; hosts without it get the plain engine base.
    """
    base = host_attr("agent.context_compressor", "ContextCompressor")
    return base if isinstance(base, type) else context_engine_base()


def host_cache_phase(source: Any) -> str | None:
    """``"warm"`` / ``"cold"`` from Hermes' ``agent.prompt_cache_clock``, or None when it cannot say.

    ``source`` is a ``CacheWindow`` (or its dict payload) or an agent the clock can read.
    Only the clock's certain verdicts count; an unknown window, a missing seam or any
    host error returns None so the caller keeps its own estimate.
    """
    if source is None:
        return None
    warm = host_attr("agent.prompt_cache_clock", "cache_certainly_warm")
    cold = host_attr("agent.prompt_cache_clock", "cache_certainly_cold")
    if not callable(warm) or not callable(cold):
        return None
    try:
        window = source
        if not isinstance(source, dict) and not hasattr(source, "guaranteed_until"):
            reader = host_attr("agent.prompt_cache_clock", "cache_window")
            window = reader(source) if callable(reader) else None
        if window is None:
            return None
        if warm(window):
            return "warm"
        if cold(window):
            return "cold"
    except Exception:  # clock drift or storage errors: no verdict
        return None
    return None


def build_fallback_compressor(**kwargs: Any) -> Any | None:
    """Build Hermes' built-in ``ContextCompressor`` with the keywords this Hermes accepts.

    Returns None when Hermes is not installed or the compressor cannot be built.
    """
    compressor = host_attr("agent.context_compressor", "ContextCompressor")
    if not callable(compressor):
        return None
    try:
        return _call_with_supported_kwargs(compressor, **kwargs)
    except Exception:  # drifted constructor or missing model metadata
        return None


def register_auxiliary_task(ctx: Any, key: str, **kwargs: Any) -> bool:
    """Register an auxiliary task when the host exposes the API.

    Returns True when a host method accepted the registration.
    """
    method = getattr(ctx, "register_auxiliary_task", None)
    if callable(method):
        method(key, **kwargs)
        return True
    return False


_SAFE_RELOAD_ID_RE = re.compile(r"^[A-Za-z0-9._:@+-]{1,128}$")
_ACTIVATED_NOW_KEYS = ("gateway_commands", "gateway_transforms", "hooks", "callbacks", "locales", "provider")
_DEFERRED_KEYS = ("tools", "prompt", "mcp_servers")


def _sanitize_activation_bucket(raw: Any, allowed_keys: tuple[str, ...]) -> dict[str, list[str]]:
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, list[str]] = {}
    for key in allowed_keys:
        values = raw.get(key)
        if not isinstance(values, (list, tuple, set)):
            continue
        items = sorted({
            text
            for item in values
            if isinstance(item, str) and (text := item.strip()) and _SAFE_RELOAD_ID_RE.fullmatch(text)
        })
        if items:
            cleaned[key] = items
    return cleaned


def gateway_plugin_reload_supported() -> bool:
    """Return True when Hermes exposes the explicit gateway plugin reload helper."""
    return callable(host_attr("hermes_cli.plugins_activation", "reload_running_gateway"))


def reload_gateway_plugins(plugin_name: str = "hermes-switchyard") -> dict[str, Any]:
    """Explicitly ask a running Hermes gateway to reload all plugins in the active profile.

    Never called automatically. Returns a closed-set, path-free status mapping.
    """
    reloader = host_attr("hermes_cli.plugins_activation", "reload_running_gateway")
    if not callable(reloader):
        return {
            "ok": False,
            "supported": False,
            "gateway_reloaded": False,
            "reason": "host_reload_unsupported",
            "scope": None,
            "activated_now": {},
            "deferred": {},
        }
    try:
        answer = reloader()
    except Exception:  # socket/host error must not leak raw traces or paths
        answer = None
    if answer is None:
        return {
            "ok": False,
            "supported": True,
            "gateway_reloaded": False,
            "reason": "no_running_gateway",
            "scope": "profile_plugins",
            "activated_now": {},
            "deferred": {},
        }
    if not isinstance(answer, Mapping) or answer.get("reloaded") is not True:
        return {
            "ok": False,
            "supported": True,
            "gateway_reloaded": False,
            "reason": "gateway_reload_refused",
            "scope": "profile_plugins",
            "activated_now": {},
            "deferred": {},
        }
    activations = answer.get("activations")
    finder = host_attr("hermes_cli.plugins_activation", "find_activation")
    summary = None
    if callable(finder) and isinstance(activations, (list, tuple)):
        try:
            summary = finder(list(activations), plugin_name)
        except Exception:  # a failed summary lookup falls back to the plain activation scan
            summary = None
    if summary is None and isinstance(activations, (list, tuple)):
        for entry in activations:
            if not isinstance(entry, Mapping):
                continue
            key = str(entry.get("key") or "")
            if plugin_name in (entry.get("name"), key, key.rsplit("/", 1)[-1]):
                summary = entry
                break
    activated_now = _sanitize_activation_bucket(
        summary.get("activated_now") if isinstance(summary, Mapping) else None,
        _ACTIVATED_NOW_KEYS,
    )
    deferred = _sanitize_activation_bucket(
        summary.get("deferred") if isinstance(summary, Mapping) else None,
        _DEFERRED_KEYS,
    )
    return {
        "ok": True,
        "supported": True,
        "gateway_reloaded": True,
        "reason": "reloaded",
        "scope": "profile_plugins",
        "activated_now": activated_now,
        "deferred": deferred,
    }


def active_profile_name() -> str | None:
    """Return the active Hermes profile name for the bound home, or None."""
    get_hermes_home = host_attr("hermes_constants", "get_hermes_home")
    profile_for_home = host_attr("hermes_constants", "profile_name_for_home")
    if not callable(get_hermes_home) or not callable(profile_for_home):
        return None
    try:
        resolved = profile_for_home(get_hermes_home())
    except Exception:
        # Host profile lookup is optional.
        return None
    if isinstance(resolved, str):
        cleaned = resolved.strip()
        return cleaned or None
    return None



_SNAPSHOT_RATE_ORIGINS = {
    "openai": {"api.openai.com"},
    "anthropic": {"api.anthropic.com"},
    "google": {"aiplatform.googleapis.com", "generativelanguage.googleapis.com"},
    "deepseek": {"api.deepseek.com"},
    "xai": {"api.x.ai"},
}


def host_local_model_pricing(provider: str, model: str, base_url: str = "") -> dict[str, Any] | None:
    """Read Hermes' bundled standard input rates for a supported first-party route.

    Hermes' general pricing estimator can fetch model metadata. Only its
    billing-route resolver and bundled snapshot lookup are used here.
    """
    resolve = host_attr("agent.usage_pricing", "resolve_billing_route")
    lookup = host_attr("agent.usage_pricing", "_lookup_official_docs_pricing")
    if not provider or not model or not callable(resolve) or not callable(lookup):
        return None
    try:
        route = resolve(model, provider=provider, base_url=base_url or None)
        origins = _SNAPSHOT_RATE_ORIGINS.get(route.provider)
        if route.billing_mode != "official_docs_snapshot" or not origins:
            return None
        if base_url:
            url = urlparse(base_url)
            if (
                url.scheme != "https" or url.hostname not in origins or url.port not in (None, 443)
                or url.username is not None or url.password is not None or url.query or url.fragment
            ):
                return None
        entry = lookup(route)
        if entry is None or entry.request_cost:
            return None
        return {
            "unit": "usd_per_1m_tokens",
            "input": entry.input_cost_per_million,
            "cache_read": entry.cache_read_cost_per_million,
            "tier_threshold_tokens": entry.tier_threshold_tokens,
            "input_above": entry.input_cost_per_million_above,
            "cache_read_above": entry.cache_read_cost_per_million_above,
        }
    except Exception:
        # An unavailable or changed host pricing contract leaves the estimate unknown.
        return None
