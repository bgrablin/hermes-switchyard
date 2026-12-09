#!/usr/bin/env python3
"""Hermetic whole-turn A/B benchmark for native Hermes ``AIAgent`` runs.

Each arm runs in a fresh temporary ``HERMES_HOME`` that:

* disables lazy installs (``HERMES_DISABLE_LAZY_INSTALLS=1`` and
  ``security.allow_lazy_installs: false``), so start-up recovery cannot
  reinstall or reload plugins in the middle of a run;
* receives only the credentials the requested provider and arm need, never
  unrelated integration tokens from the operator environment;
* installs a file-backed ``e2e-observer`` plugin that appends one JSON line per
  hook event to ``<home>/observer-events.jsonl``. The log survives plugin
  reloads because no state lives in module memory.

Two suites are available. ``skills`` compares stock Hermes at two
``skills.index_desc_limit`` widths with Switchyard skill-routing arms on small,
large and scaled synthetic catalogs. ``effort-abba`` runs a multi-turn session
in ABBA order with adaptive reasoning effort off (A) and on (B) and reports
prompt-cache, token, wall-time and transition-latency figures.

``--dry-run`` replaces the agent with a deterministic in-process runner that
drives the real observer plugin, so the whole pipeline and its validity checks
run offline. Dry-run output is synthetic and never claimable.

``--live`` runs the real agent and is operator-initiated only, like
``benchmark.py --mode live``. It makes billed model requests and, for automatic
Switchyard arms, hosted Jev routing calls on public synthetic tasks. Nothing
else reaches it: ``evaluate.py --validate``, ``--dry-run`` and the unit tests
stay offline and never call the live Decisions service.
``--max-turns`` authorises the planned prompt turns; with ``--max-iterations``
it also sets a hard cap on model API requests, retries included.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import statistics
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FIXTURES = HERE / "fixtures.json"
FULL_CATALOG_CASES = HERE / "full_catalog_cases.json"

SCHEMA_VERSION = 1
OBSERVER_NAME = "e2e-observer"
OBSERVER_LOG_NAME = "observer-events.jsonl"
SWITCHYARD_NAME = "hermes-switchyard"
DESC_LIMITS = (60, 256)
CATALOG_SIZES = {"small-12": 12, "large-72": 72, "scaled-247": 247}
CWD_MODES = ("code", "general")
CODING_CONTEXT_MODES = ("auto", "focus", "on", "off")

# Copies of Hermes v1.0.0 agent/coding_context.py constants. Hermes treats a
# cwd as a code workspace when a project marker sits within seven levels
# (skipping $HOME and the temp root) or a git repository holds code. Under
# agent.coding_context "focus", a code workspace demotes these categories to
# "[names only]" in the skill index, whatever skills.index_desc_limit says.
PROJECT_MARKERS = (
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "package.json", "tsconfig.json", "deno.json",
    "Cargo.toml", "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile", "composer.json", "mix.exs",
    "pubspec.yaml", "CMakeLists.txt", "Makefile", "Dockerfile", "AGENTS.md", "CLAUDE.md", ".cursorrules",
)
NON_CODING_CATEGORIES = frozenset({
    "apple", "communication", "cooking", "creative", "email", "finance", "gaming", "gifs", "health", "media",
    "music", "note-taking", "productivity", "shopping", "smart-home", "social-media", "travel", "yuanbao",
})

NEUTRAL_SUFFIX = (
    "Answer concisely. Do not run commands, browse, edit files, control a device, "
    "or change any system."
)

# A short public synthetic conversation for the effort ABBA suite. Turns vary
# in difficulty so adaptive effort has something to adapt to.
EFFORT_TURNS = (
    "In two sentences, what does a Docker Compose health check do?",
    "List three read-only checks for a container that restarts in a loop.",
    "Compare restart: always with restart: on-failure for that service and give a short recommendation.",
    "Write a one-line commit message for adding the health check.",
)


class HarnessInvalid(RuntimeError):
    """The harness could not set up a valid measurement; nothing is scored."""


class ValidityError(AssertionError):
    """A run produced telemetry that cannot support a measurement."""


# ---------------------------------------------------------------------------
# Synthetic skill catalogs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Skill:
    name: str
    description: str


_FILLER_DOMAINS = (
    "invoice", "inventory", "shipping", "payroll", "survey", "recipe", "garden",
    "fitness", "travel", "podcast", "photo", "budget", "classroom", "library",
    "museum", "warehouse", "event", "volunteer", "fleet", "newsletter",
)
_FILLER_FACETS = (
    ("planning", "Plan upcoming"),
    ("reporting", "Summarize recent"),
    ("auditing", "Audit existing"),
    ("templates", "Draft reusable templates for"),
    ("checklists", "Build step-by-step checklists for"),
    ("forecasting", "Forecast demand and capacity for"),
    ("cleanup", "Find and remove stale records in"),
    ("migration", "Move data between tools for"),
    ("troubleshooting", "Diagnose common problems in"),
)


def _words(name: str) -> str:
    return name.replace("-", " ")


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def small_catalog() -> list[Skill]:
    """The frozen 12-skill public catalog from ``fixtures.json``."""
    rows = _load_json(FIXTURES)["candidate_catalog"]
    return [Skill(row["name"], row["description"]) for row in rows]


def _generated_description(name: str) -> str:
    words = _words(name)
    return (
        f"Handle {words} requests: gather the relevant inputs, apply the usual {words} "
        f"conventions, and report concrete findings with the files, settings, or steps involved."
    )


def large_catalog() -> list[Skill]:
    """The frozen 72-skill catalog from ``full_catalog_cases.json``.

    Names come from the fixture. A name shared with the 12-skill catalog keeps
    its frozen description; the rest get a deterministic synthetic description
    that is longer than 60 characters, so the index width matters.
    """
    names = _load_json(FULL_CATALOG_CASES)["catalog"]
    known = {skill.name: skill.description for skill in small_catalog()}
    return [Skill(name, known.get(name) or _generated_description(name)) for name in names]


def scaled_catalog() -> list[Skill]:
    """A deterministic 247-skill superset of the 72- and 12-skill catalogs."""
    skills = {skill.name: skill for skill in large_catalog()}
    for skill in small_catalog():
        skills.setdefault(skill.name, skill)
    fillers = []
    for domain in _FILLER_DOMAINS:
        for facet, verb in _FILLER_FACETS:
            name = f"{domain}-{facet}"
            if name not in skills:
                fillers.append(Skill(name, (
                    f"{verb} {domain} work: collect the inputs, follow the team's {domain} "
                    f"conventions, and return a short, checkable {facet} summary."
                )))
    need = CATALOG_SIZES["scaled-247"] - len(skills)
    if need > len(fillers):
        raise HarnessInvalid("not enough deterministic filler skills for the scaled catalog")
    for skill in sorted(fillers, key=lambda item: item.name)[:need]:
        skills[skill.name] = skill
    return sorted(skills.values(), key=lambda item: item.name)


CATALOGS = {"small-12": small_catalog, "large-72": large_catalog, "scaled-247": scaled_catalog}


def load_catalog(name: str) -> list[Skill]:
    if name not in CATALOGS:
        raise HarnessInvalid(f"unknown catalog {name!r}")
    skills = CATALOGS[name]()
    names = [skill.name for skill in skills]
    if len(names) != CATALOG_SIZES[name] or len(set(names)) != len(names):
        raise HarnessInvalid(f"catalog {name} must have {CATALOG_SIZES[name]} distinct skills")
    return skills


_CATEGORY_RULES = (
    (("git-", "github"), "github"),
    (("docker", "container", "kubernetes", "linux-", "windows-", "ci-", "build-", "http-", "network-",
      "log-"), "devops"),
    (("postgres", "sqlite", "database", "data-", "json-", "yaml-"), "data"),
    (("smart-home",), "smart-home"),
    (("travel-", "local-place"), "travel"),
    (("invoice-", "payroll-", "budget-"), "finance"),
    (("recipe-",), "cooking"),
    (("fitness-",), "health"),
    (("podcast-", "photo-", "image-"), "media"),
    (("newsletter-",), "communication"),
    (("meeting-notes",), "note-taking"),
    (("calendar-", "spreadsheet", "document-", "pdf-", "markdown-", "file-conversion"), "productivity"),
    (("literature-", "bibliography-"), "research"),
    (("hermes-",), "hermes"),
)


def skill_category(name: str) -> str:
    """Deterministic category directory, so some skills fall in Hermes' non-coding categories."""
    for prefixes, category in _CATEGORY_RULES:
        if name.startswith(prefixes):
            return category
    return "software-development"


def catalog_digest(skills: Sequence[Skill]) -> str:
    payload = [[skill_category(skill.name), skill.name, skill.description] for skill in skills]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


def catalog_categories(skills: Sequence[Skill]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for skill in skills:
        category = skill_category(skill.name)
        counts[category] = counts.get(category, 0) + 1
    return dict(sorted(counts.items()))


def render_skill_md(skill: Skill) -> str:
    title = _words(skill.name).capitalize()
    return (
        "---\n"
        f"name: {skill.name}\n"
        f"description: {json.dumps(skill.description)}\n"
        "---\n\n"
        f"# {title}\n\n"
        f"Public synthetic benchmark skill for {_words(skill.name)} requests. Give concise, "
        "read-only guidance. Do not run commands or change systems.\n"
    )


def write_skill_tree(skills_root: Path, skills: Iterable[Skill]) -> int:
    """Write ``<skills_root>/<category>/<name>/SKILL.md`` for every skill."""
    count = 0
    for skill in skills:
        target = skills_root / skill_category(skill.name) / skill.name
        target.mkdir(parents=True, exist_ok=False)
        (target / "SKILL.md").write_text(render_skill_md(skill), encoding="utf-8")
        count += 1
    return count


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


def skill_tasks(catalog_name: str, skills: Sequence[Skill]) -> list[dict[str, Any]]:
    """Frozen public tasks whose labels are answerable against this catalog.

    Heldout labels were frozen against the 12-skill catalog. Positive heldout
    tasks are kept on larger catalogs when every labelled skill is present.
    Heldout no-fit labels apply only to the 12-skill catalog; the larger
    catalogs use the no-fit case frozen with the 72-skill fixture instead.
    """
    names = {skill.name for skill in skills}
    tasks: list[dict[str, Any]] = []
    for case in _load_json(FIXTURES)["heldout_fixtures"]:
        expected = case["expected"]
        labels = set(expected.get("required_skills") or expected.get("acceptable_skills") or [])
        if expected["label_type"] == "no_fit":
            if catalog_name != "small-12":
                continue
        elif not labels <= names:
            continue
        tasks.append({
            "id": case["id"], "category": case["category"], "task": case["task"],
            "label_type": expected["label_type"],
            "expected": sorted(labels),
        })
    if catalog_name != "small-12":
        for case in _load_json(FULL_CATALOG_CASES)["cases"]:
            expected = case["expected"]
            if expected is not None and expected not in names:
                continue
            tasks.append({
                "id": f"full-catalog-{case['id']}",
                "category": "no_fit" if expected is None else "full_catalog",
                "task": case["task"],
                "label_type": "no_fit" if expected is None else "single",
                "expected": [] if expected is None else [expected],
            })
    return tasks


def neutral_prompt(task: str) -> str:
    """Frame a task without nudging the model toward or away from skill_view."""
    return f"{task}\n\n{NEUTRAL_SUFFIX}"


# ---------------------------------------------------------------------------
# Arms
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Arm:
    kind: str
    desc_limit: int
    switchyard: bool = False
    automatic_skill: bool = False
    hosted_detail: str | None = None
    adaptive_effort: bool = False
    cwd_mode: str = "general"
    coding_context: str = "auto"

    @property
    def id(self) -> str:
        return f"{self.kind}@{self.desc_limit}/{self.cwd_mode}"

    @property
    def demotes_non_coding(self) -> bool:
        """Whether Hermes v1.0.0 collapses non-coding categories to names only for this arm."""
        return self.cwd_mode == "code" and self.coding_context == "focus"


# Switchyard features that are on by default. Every Switchyard arm pins them
# off unless that arm measures one, so each arm isolates a single feature.
DEFAULT_ON_FEATURES_OFF = {
    "automatic_skill_recommendation": False,
    "predictive_skill_staging": False,
    "predictive_field_projection": False,
    "cache_locked_compaction": False,
}
SKILL_ARM_KINDS = {
    "stock": {},
    "switchyard-names": {"switchyard": True, "automatic_skill": True, "hosted_detail": "names"},
    "switchyard-descriptions": {"switchyard": True, "automatic_skill": True, "hosted_detail": "descriptions"},
    "switchyard-compact-descriptions": {
        "switchyard": True, "automatic_skill": True, "hosted_detail": "compact_descriptions",
    },
    "switchyard-excerpt": {"switchyard": True, "automatic_skill": True, "hosted_detail": "excerpt"},
}
# switchyard-excerpt is opt-in: pass it to --arms. The default matrix compares
# stock with the names and descriptions arms only.
DEFAULT_SKILL_ARM_KINDS = ("stock", "switchyard-names", "switchyard-descriptions")
ABBA_SLOTS = {
    "A": ("effort-off", False),
    "B": ("effort-on", True),
}
ABBA_PATTERN = ("A", "B", "B", "A")


def _check_workspace_options(cwd_mode: str, coding_context: str) -> None:
    if cwd_mode not in CWD_MODES:
        raise HarnessInvalid(f"unknown cwd mode {cwd_mode!r}")
    if coding_context not in CODING_CONTEXT_MODES:
        raise HarnessInvalid(f"unknown coding_context {coding_context!r}")


def skill_arms(kinds: Sequence[str], desc_limits: Sequence[int], cwd_modes: Sequence[str] = ("general",),
               coding_context: str = "auto") -> list[Arm]:
    arms = []
    for cwd_mode in cwd_modes:
        _check_workspace_options(cwd_mode, coding_context)
        for kind in kinds:
            if kind not in SKILL_ARM_KINDS:
                raise HarnessInvalid(f"unknown arm kind {kind!r}")
            for limit in desc_limits:
                arms.append(Arm(kind, int(limit), **SKILL_ARM_KINDS[kind], cwd_mode=cwd_mode,
                                coding_context=coding_context))
    return arms


def abba_arm(slot: str, cwd_mode: str = "general", coding_context: str = "auto") -> Arm:
    _check_workspace_options(cwd_mode, coding_context)
    kind, adaptive = ABBA_SLOTS[slot]
    return Arm(kind, 256, switchyard=True, adaptive_effort=adaptive, cwd_mode=cwd_mode,
               coding_context=coding_context)


def demoted_categories(arm: Arm, skills: Sequence[Skill]) -> list[str]:
    if not arm.demotes_non_coding:
        return []
    return sorted({skill_category(skill.name) for skill in skills} & NON_CODING_CATEGORIES)


# ---------------------------------------------------------------------------
# Hermetic home
# ---------------------------------------------------------------------------

PROVIDER_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "openrouter": ("OPENROUTER_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY",),
    "nous": ("NOUS_API_KEY",),
    # OAuth providers resolve their credential in memory through Hermes'
    # runtime provider; the harness passes it to AIAgent and writes nothing.
    "openai-codex": (),
}
JEV_CREDENTIALS = ("TYPESAFE_API_KEY", "OPENROUTER_API_KEY")
_SENSITIVE_NAME = re.compile(
    r"(?i)(TOKEN|SECRET|PASSW|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL|COOKIE|AUTH|WEBHOOK|SESSION)"
)
_SENSITIVE_PREFIXES = (
    "HERMES_", "HASS_", "HA_", "HOMEASSISTANT", "SLACK_", "TELEGRAM_", "DISCORD_", "MATRIX_",
    "SIGNAL_", "WHATSAPP_", "TWILIO_", "GITHUB_", "GH_", "AWS_", "AZURE_", "GOOGLE_", "GCP_",
    "OPENAI_", "ANTHROPIC_", "OPENROUTER_", "TYPESAFE_", "GEMINI_", "NOUS_", "MISTRAL_",
)


def is_sensitive_env_name(name: str) -> bool:
    upper = name.upper()
    return bool(_SENSITIVE_NAME.search(upper)) or upper.startswith(_SENSITIVE_PREFIXES)


def allowed_credential_names(provider: str, arm: Arm) -> tuple[str, ...]:
    if provider not in PROVIDER_CREDENTIALS:
        raise HarnessInvalid(f"no credential allowlist for provider {provider!r}")
    names = list(PROVIDER_CREDENTIALS[provider])
    if arm.switchyard:
        names.extend(name for name in JEV_CREDENTIALS if name not in names)
    return tuple(names)


def scoped_credentials(source: Mapping[str, str], provider: str, arm: Arm) -> dict[str, str]:
    """Copy only the allowlisted credentials this provider and arm need."""
    return {
        name: str(source[name]).strip()
        for name in allowed_credential_names(provider, arm)
        if str(source.get(name) or "").strip()
    }


def hermetic_environ(
    base: Mapping[str, str], *, home: Path, bundled_dir: Path, credentials: Mapping[str, str]
) -> dict[str, str]:
    """Return ``base`` without credential-like or Hermes variables, plus the arm's own."""
    env = {key: value for key, value in base.items() if not is_sensitive_env_name(key)}
    env.update(credentials)
    env["HERMES_HOME"] = str(home)
    env["HERMES_BUNDLED_PLUGINS"] = str(bundled_dir)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    return env


def render_config(arm: Arm, *, max_turns: int = 8) -> str:
    enabled = [OBSERVER_NAME] + ([SWITCHYARD_NAME] if arm.switchyard else [])
    lines = [
        "security:",
        "  allow_lazy_installs: false",
        "skills:",
        f"  index_desc_limit: {int(arm.desc_limit)}",
        "agent:",
        f"  max_turns: {int(max_turns)}",
        f"  coding_context: {arm.coding_context}",
        "plugins:",
        "  enabled:",
        *[f"    - {name}" for name in enabled],
    ]
    if arm.switchyard:
        settings = {
            **DEFAULT_ON_FEATURES_OFF,
            "automatic_skill_recommendation": arm.automatic_skill,
            "automatic_skill_consumer_mode": "load",
            "automatic_skill_routing_mode": "hosted_sanitized" if arm.automatic_skill else "off",
            "automatic_skill_public_or_sanitized_data_ack": arm.automatic_skill,
            "adaptive_reasoning_effort": arm.adaptive_effort,
            "public_or_sanitized_data_ack": arm.adaptive_effort or arm.automatic_skill,
        }
        if arm.automatic_skill:
            # The small-12 catalog sits below the default 40-skill routing floor.
            settings["automatic_skill_min_catalog_size"] = 0
        if arm.hosted_detail:
            settings["automatic_skill_hosted_detail"] = arm.hosted_detail
        lines += ["  entries:", f"    {SWITCHYARD_NAME}:", "      settings:"]
        for key, value in settings.items():
            rendered = json.dumps(value) if not isinstance(value, bool) else str(value).lower()
            lines.append(f"        {key}: {rendered}")
    return "\n".join(lines) + "\n"


OBSERVER_MANIFEST = (
    f"name: {OBSERVER_NAME}\n"
    "version: 0.0.1\n"
    "description: Benchmark-only observer that appends hook events to a JSONL file.\n"
    "provides_hooks:\n"
    "  - pre_llm_call\n"
    "  - pre_api_request\n"
    "  - post_api_request\n"
    "  - api_request_error\n"
    "  - post_tool_call\n"
)

# The observer keeps no state in memory. Every event is appended to a file
# next to the temporary home, so a forced plugin reload creates a new module
# instance that keeps writing to the same log.
OBSERVER_SOURCE = r'''"""Benchmark-only observer. Appends one JSON line per hook event."""
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

LOG_PATH = Path(__file__).resolve().parents[2] / "observer-events.jsonl"
INSTANCE = uuid.uuid4().hex[:12]
PRELOAD = re.compile(r'\[Switchyard pre-loaded skill: "([^"\\]+)"\]')
USAGE_KEYS = {
    "input_tokens": ("input_tokens",),
    "output_tokens": ("output_tokens",),
    "cache_read_input_tokens": ("cache_read_input_tokens", "cache_read_tokens"),
    "cache_creation_input_tokens": ("cache_creation_input_tokens", "cache_write_tokens"),
    "reasoning_tokens": ("reasoning_tokens",),
}


def _write(event, **fields):
    record = {"event": event, "ts": time.time(), "pid": os.getpid(), "instance": INSTANCE}
    record.update(fields)
    line = json.dumps(record, sort_keys=True, default=str) + "\n"
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()


def _strings(value, depth=0):
    if depth > 8:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item, depth + 1)


def preloaded_skills(messages):
    found = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        for text in _strings(message.get("content")):
            for name in PRELOAD.findall(text):
                if name not in found:
                    found.append(name)
    return found


def _dig(value, *path):
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def wire_effort(request):
    body = request.get("body") if isinstance(request, dict) and isinstance(request.get("body"), dict) else request
    for path in (("reasoning_effort",), ("reasoning", "effort"), ("extra_body", "reasoning_effort"),
                 ("extra_body", "reasoning", "effort"), ("output_config", "effort")):
        value = _dig(body, *path)
        if isinstance(value, str) and value:
            return value
    if _dig(body, "thinking", "type") == "disabled":
        return "none"
    return None


def normalize_usage(usage):
    usage = usage if isinstance(usage, dict) else {}
    out = {}
    for name, keys in USAGE_KEYS.items():
        value = next((usage[key] for key in keys if isinstance(usage.get(key), (int, float))), None)
        out[name] = int(value) if value is not None else None
    return out


def _skill_name(args):
    if not isinstance(args, dict):
        return None
    for key in ("name", "skill_name", "skill"):
        if isinstance(args.get(key), str) and args[key].strip():
            return args[key].strip()
    return None


def on_pre_llm_call(session_id="", user_message="", is_first_turn=None, task_id=None, **kwargs):
    text = user_message if isinstance(user_message, str) else json.dumps(user_message, default=str)
    _write("pre_llm_call", task_id=task_id or kwargs.get("turn_id"), session_id=session_id,
           is_first_turn=is_first_turn, user_message_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest())


def on_pre_api_request(task_id=None, session_id="", api_call_count=0, retry_count=0, message_count=0,
                       tool_count=0, request_messages=None, request=None, approx_input_tokens=None, **kwargs):
    _write("pre_api_request", task_id=task_id, session_id=session_id, api_call_count=api_call_count,
           retry_count=retry_count, message_count=message_count, tool_count=tool_count,
           approx_input_tokens=approx_input_tokens, wire_effort=wire_effort(request),
           preloaded_skills=preloaded_skills(request_messages))


def on_post_api_request(task_id=None, session_id="", api_call_count=0, api_duration=None,
                        finish_reason=None, usage=None, **kwargs):
    latency = round(float(api_duration) * 1000, 1) if isinstance(api_duration, (int, float)) else None
    _write("post_api_request", task_id=task_id, session_id=session_id, api_call_count=api_call_count,
           status="ok", latency_ms=latency, finish_reason=finish_reason, **normalize_usage(usage))


def on_api_request_error(task_id=None, session_id="", api_call_count=0, error=None, **kwargs):
    _write("api_request_error", task_id=task_id, session_id=session_id, api_call_count=api_call_count,
           status="error", error_type=type(error).__name__ if error is not None else None)


def on_post_tool_call(tool_name="", args=None, task_id=None, session_id="", duration_ms=None, **kwargs):
    skill = _skill_name(args) if tool_name == "skill_view" else None
    linked = bool(isinstance(args, dict) and args.get("file_path")) if tool_name == "skill_view" else False
    _write("post_tool_call", task_id=task_id, session_id=session_id, tool_name=tool_name,
           skill_name=skill, linked_file=linked, duration_ms=duration_ms)


def register(ctx):
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("pre_api_request", on_pre_api_request)
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("api_request_error", on_api_request_error)
    ctx.register_hook("post_tool_call", on_post_tool_call)
'''


@dataclass
class HermeticHome:
    root: Path
    home_dir: Path
    bundled_dir: Path
    observer_log: Path
    env: dict[str, str]
    credentials: dict[str, str]
    arm: Arm
    catalog: str
    skill_count: int
    cwd: Path
    workspace_kind: str


def _resolved(path_factory) -> Path | None:
    try:
        return Path(path_factory()).resolve()
    except (OSError, RuntimeError):
        return None


def workspace_kind(path: Path) -> str:
    """Classify ``path`` the way Hermes v1.0.0 would, erring toward ``code``.

    A project marker within seven levels counts, skipping $HOME and the temp
    root as Hermes does. Any git repository above the path also counts as code
    here; Hermes would also require source files, so this is stricter.
    """
    current = path.resolve()
    user_home = _resolved(lambda: Path.home())
    skip = {user_home, _resolved(tempfile.gettempdir)}
    chain = (current, *current.parents)
    for parent in chain[:7]:
        if parent not in skip and any((parent / marker).exists() for marker in PROJECT_MARKERS):
            return "code"
    if any((parent / ".git").exists() and parent != user_home for parent in chain):
        return "code"
    return "general"


def make_workspace(root: Path, mode: str) -> Path:
    """Create a synthetic code repository or a plain folder as the agent's cwd."""
    path = root / f"workspace-{mode}"
    path.mkdir(parents=True)
    if mode == "code":
        (path / "pyproject.toml").write_text(
            '[project]\nname = "synthetic-benchmark-app"\nversion = "0.0.0"\n', encoding="utf-8")
        package = path / "src" / "synthetic_app"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text('"""Public synthetic benchmark package."""\n', encoding="utf-8")
    else:
        (path / "notes.txt").write_text("Public synthetic benchmark workspace.\n", encoding="utf-8")
    kind = workspace_kind(path)
    if kind != mode:
        raise HarnessInvalid(
            f"{mode} workspace is detected as {kind}; run with a temporary directory outside any "
            "project or git repository"
        )
    return path


def _copy_switchyard(repo: Path, target: Path) -> None:
    target.mkdir(parents=True)
    for name in ("plugin.yaml", "__init__.py"):
        shutil.copy2(repo / name, target / name)
    shutil.copytree(repo / "hermes_switchyard", target / "hermes_switchyard",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def build_hermetic_home(
    root: Path,
    *,
    arm: Arm,
    catalog_name: str,
    skills: Sequence[Skill],
    provider: str,
    credential_source: Mapping[str, str],
    base_env: Mapping[str, str],
    repo: Path = REPO,
    max_turns: int = 8,
) -> HermeticHome:
    """Create one arm's isolated Hermes home under ``root``."""
    root.mkdir(parents=True, exist_ok=False)
    home = root / "hermes-home"
    bundled = root / "empty-bundled-plugins"
    for path in (home, bundled):
        path.mkdir(parents=True)
    cwd = make_workspace(root, arm.cwd_mode)
    credentials = scoped_credentials(credential_source, provider, arm)
    (home / "config.yaml").write_text(render_config(arm, max_turns=max_turns), encoding="utf-8")
    env_file = home / ".env"
    fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.writelines(f"{name}={value}\n" for name, value in sorted(credentials.items()))
    if os.name == "nt":
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        from hermes_switchyard import _win_acl

        _win_acl.set_private_dacl(env_file)
    count = write_skill_tree(home / "skills", skills)
    observer = home / "plugins" / OBSERVER_NAME
    observer.mkdir(parents=True)
    (observer / "plugin.yaml").write_text(OBSERVER_MANIFEST, encoding="utf-8")
    (observer / "__init__.py").write_text(OBSERVER_SOURCE, encoding="utf-8")
    if arm.switchyard:
        _copy_switchyard(repo, home / "plugins" / SWITCHYARD_NAME)
    env = hermetic_environ(base_env, home=home, bundled_dir=bundled, credentials=credentials)
    return HermeticHome(root, home, bundled, home / OBSERVER_LOG_NAME, env, credentials, arm,
                        catalog_name, count, cwd, workspace_kind(cwd))


def load_observer_module(home: Path, *, alias: str | None = None):
    """Import the installed observer as a fresh module instance (a simulated reload)."""
    path = home / "plugins" / OBSERVER_NAME / "__init__.py"
    name = alias or f"native_ab_observer_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise HarnessInvalid("observer plugin could not be imported")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Observer log and per-task metrics
# ---------------------------------------------------------------------------

USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens", "reasoning_tokens")


def read_observer_log(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise ValidityError(f"observer log line {number} is not JSON") from exc
        if not isinstance(record, dict) or "event" not in record:
            raise ValidityError(f"observer log line {number} has no event")
        events.append(record)
    return events


def _leaf(name: str) -> str:
    return re.split(r"[/:]", name.strip())[-1]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _sum(values: Iterable[Any]) -> int | None:
    """Total of ``values``, or ``None`` when there are none or any one is missing."""
    values = list(values)
    if not values or not all(_is_number(value) for value in values):
        return None
    return int(sum(values))


def cache_read_ratio(cache_read: int | None, total_input: int | None) -> float | None:
    if cache_read is None or not total_input:
        return None
    return round(cache_read / total_input, 4)


def task_metrics(events: Sequence[Mapping[str, Any]], task_id: str) -> dict[str, Any]:
    """Summarize one task's observer events. Pure; no validity judgement."""
    mine = [event for event in events if event.get("task_id") == task_id]
    pre = [event for event in mine if event["event"] == "pre_api_request"]
    post = [event for event in mine if event["event"] == "post_api_request"]
    errors = [event for event in mine if event["event"] == "api_request_error"]
    views = [event for event in mine if event["event"] == "post_tool_call" and event.get("tool_name") == "skill_view"]
    preloaded: list[str] = []
    for event in pre:
        for name in event.get("preloaded_skills") or []:
            if name not in preloaded:
                preloaded.append(name)
    preloaded_leaves = {_leaf(name) for name in preloaded}
    refetch, fresh, linked = [], [], []
    for event in views:
        name = event.get("skill_name") or ""
        if event.get("linked_file"):
            linked.append(name)
        elif _leaf(name) in preloaded_leaves:
            refetch.append(name)
        else:
            fresh.append(name)
    usage = {name: _sum(event.get(name) for event in post) for name in USAGE_FIELDS}
    total_input = _sum(usage[name] for name in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    total_tokens = _sum((total_input, usage["output_tokens"]))
    efforts = [event.get("wire_effort") for event in pre]
    transitions = sum(1 for prev, cur in zip(efforts, efforts[1:]) if prev != cur)
    # Pair each completed call with the effort its last attempt sent.
    sent = {event.get("api_call_count"): event.get("wire_effort") for event in pre}
    calls = [{"api_call_count": event.get("api_call_count"), "wire_effort": sent.get(event.get("api_call_count")),
              "latency_ms": event.get("latency_ms")} for event in post]
    return {
        "task_id": task_id,
        "pre_llm_calls": sum(1 for event in mine if event["event"] == "pre_llm_call"),
        "pre_api_requests": len(pre),
        "main_api_calls": len(post),
        "api_errors": len(errors),
        "tool_counts": sorted({event.get("tool_count") for event in pre if event.get("tool_count") is not None}),
        "message_counts": [event.get("message_count") for event in pre],
        "wire_efforts": efforts,
        "effort_transitions": transitions,
        "preloaded_skills": preloaded,
        "preloaded_context_seen": bool(preloaded),
        # Skill loads only; a linked-file read is counted in skill_view_linked_file.
        "skill_view_calls": len(fresh) + len(refetch),
        "skill_view_fresh": fresh,
        "skill_view_refetch": refetch,
        "skill_view_linked_file": linked,
        "usage": usage,
        "usage_complete": all(value is not None for value in usage.values()),
        "total_input_tokens": total_input,
        "total_tokens": total_tokens,
        "cache_read_ratio": cache_read_ratio(usage["cache_read_input_tokens"], total_input),
        "api_latency_ms": [event.get("latency_ms") for event in post],
        "calls": calls,
        "observer_instances": len({str(event.get("instance")) for event in mine}),
    }


def safe_error_type(name: Any) -> str:
    """The leading exception class name only; anything after it, such as provider text, is dropped."""
    match = re.match(r"[A-Za-z_][A-Za-z0-9_.]*", str(name).strip())
    return match.group(0)[:80] if match else "Exception"


def assert_task_valid(metrics: Mapping[str, Any], *, arm: Arm, switchyard: Mapping[str, Any] | None,
                      error_type: str | None = None) -> None:
    """Raise instead of letting a broken run look like a result.

    A turn that raised, or an automatic Switchyard turn with no receipt, is a
    harness failure (``HarnessInvalid``); telemetry that contradicts the arm is
    a ``ValidityError``.
    """
    task = metrics["task_id"]
    if error_type:
        raise HarnessInvalid(
            f"{arm.id} {task}: turn failed with {safe_error_type(error_type)} after "
            f"{metrics['main_api_calls']} completed main API request(s); the turn is not scored"
        )
    if metrics["main_api_calls"] < 1:
        raise ValidityError(
            f"{arm.id} {task}: main_api_calls == 0; the observer saw no completed main API request"
        )
    if not arm.switchyard and metrics["preloaded_context_seen"]:
        raise ValidityError(f"{arm.id} {task}: stock arm request carried Switchyard preload context")
    if arm.switchyard and arm.automatic_skill:
        if switchyard is None:
            raise HarnessInvalid(
                f"{arm.id} {task}: no Switchyard receipt for this turn; missing routing telemetry "
                "is not an abstention"
            )
        info = switchyard
        selected = info.get("selected")
        if selected and info.get("consumer_status") in (None, "loaded"):
            if not metrics["preloaded_context_seen"]:
                raise ValidityError(
                    f"{arm.id} {task}: Switchyard selected {selected!r} but preloaded_context_seen is False"
                )
            if _leaf(selected) not in {_leaf(name) for name in metrics["preloaded_skills"]}:
                raise ValidityError(f"{arm.id} {task}: preloaded skill does not match selection {selected!r}")


def skill_load_outcome(task: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    loaded = {_leaf(name) for name in metrics["preloaded_skills"]}
    loaded |= {_leaf(name) for name in metrics["skill_view_fresh"] + metrics["skill_view_refetch"]}
    expected = set(task["expected"])
    if task["label_type"] == "no_fit":
        correct = not loaded
    elif task["label_type"] == "ambiguous":
        correct = bool(loaded & expected)
    else:
        correct = expected <= loaded
    return {"loaded_skills": sorted(loaded), "skill_load_correct": correct}


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------


@dataclass
class TurnOutcome:
    task_id: str
    wall_ms: float
    error_type: str | None = None
    switchyard: dict[str, Any] | None = None


_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an and are as at be before by can do for from has have in is it of on or that the then this to "
    "with without your you i my me we our".split()
)


def _tokens(text: str) -> set[str]:
    return {token for token in _TOKEN.findall(text.lower()) if token not in _STOP and len(token) > 2}


def _overlap_choice(task: str, documents: Mapping[str, str], threshold: float) -> str | None:
    words = _tokens(task)
    best, best_score = None, 0.0
    for name in sorted(documents):
        doc = _tokens(documents[name])
        score = len(words & doc) / len(words) if words else 0.0
        if score > best_score:
            best, best_score = name, score
    return best if best_score >= threshold else None


def _stable_fraction(*parts: str) -> float:
    digest_hex = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return int(digest_hex[:8], 16) / 0xFFFFFFFF


class SyntheticRunner:
    """Deterministic offline runner that drives the real observer plugin.

    It loads the observer from the temporary home and calls its hook
    functions with payloads shaped like Hermes' own. Nothing calls a network
    or a model. ``faults`` injects failure modes for tests: ``zero_calls``,
    ``drop_preload``, ``reload_midturn``, ``stock_preload``, ``turn_error``
    (every turn raises after its requests complete), ``no_receipt`` (no
    Switchyard receipt is found) and ``no_usage`` (the last request of each
    turn reports no usage).
    """

    synthetic = True

    def __init__(self, *, faults: Iterable[str] = (), reasoning_effort: str = "high") -> None:
        self.faults = frozenset(faults)
        self.reasoning_effort = reasoning_effort
        self._home: HermeticHome | None = None
        self.observer = None
        self.skills: dict[str, str] = {}
        self.reloads = 0

    def open_arm(self, home: HermeticHome, skills: Sequence[Skill]) -> None:
        self._home = home
        self.skills = {skill.name: skill.description for skill in skills}
        self.observer = load_observer_module(home.home_dir)

    def close_arm(self) -> None:
        self._home = None
        self.observer = None

    def _reload(self) -> None:
        assert self._home is not None
        self.observer = load_observer_module(self._home.home_dir)
        self.reloads += 1

    def _index_rows(self, arm: Arm) -> dict[str, str]:
        """The description text each skill shows in the index (empty when demoted)."""
        demoted = set(demoted_categories(arm, [Skill(name, "") for name in self.skills]))
        return {name: "" if skill_category(name) in demoted else desc[:arm.desc_limit]
                for name, desc in self.skills.items()}

    def _index_tokens(self, arm: Arm) -> int:
        guidance = 400 if arm.cwd_mode == "code" and arm.coding_context != "off" else 0
        return guidance + sum((len(name) + len(desc)) // 4 + 3 for name, desc in self._index_rows(arm).items())

    def _effort(self, arm: Arm, session_id: str, turn: int, step: int) -> str:
        if not arm.adaptive_effort:
            return self.reasoning_effort
        levels = ("low", "medium", self.reasoning_effort)
        return levels[int(_stable_fraction(session_id, str(turn), str(step)) * 3) % 3]

    def run_session(self, session_id: str, turns: Sequence[tuple[str, str]]) -> list[TurnOutcome]:
        assert self._home is not None and self.observer is not None
        arm = self._home.arm
        system_tokens = 1200 + self._index_tokens(arm)
        history_tokens = 0
        outcomes = []
        cached_prefix = 0
        for turn_index, (task_id, prompt) in enumerate(turns):
            wall_ms = 0.0
            self.observer.on_pre_llm_call(session_id=session_id, user_message=prompt,
                                          is_first_turn=turn_index == 0, task_id=task_id)
            selected = None
            if arm.automatic_skill:
                fields = self.skills if arm.hosted_detail != "names" else {name: name for name in self.skills}
                docs = {name: f"{_words(name)} {desc}" for name, desc in fields.items()}
                selected = _overlap_choice(prompt, docs, 0.15)
            preload = selected is not None and "drop_preload" not in self.faults
            if "stock_preload" in self.faults and not arm.switchyard:
                selected, preload = sorted(self.skills)[0], True
            user_text = prompt
            if preload:
                user_text += f'\n\n[Switchyard pre-loaded skill: "{selected}"]\nbody'
            steps: list[str | None] = []
            if not arm.automatic_skill:
                docs = {name: f"{_words(name)} {desc}" for name, desc in self._index_rows(arm).items()}
                view = _overlap_choice(prompt, docs, 0.15)
                if view:
                    steps.append(view)
            elif preload and _stable_fraction(task_id, "refetch") < 0.25:
                steps.append(selected)
            steps.append(None)
            if "zero_calls" in self.faults:
                steps = []
            user_tokens = len(user_text) // 4 + (150 if preload else 0)
            for step, view in enumerate(steps):
                if step == 1 and "reload_midturn" in self.faults:
                    self._reload()
                prompt_tokens = system_tokens + history_tokens + user_tokens
                messages = [{"role": "system", "content": "system"},
                            {"role": "user", "content": [{"type": "text", "text": user_text}]}]
                effort = self._effort(arm, session_id, turn_index, step)
                self.observer.on_pre_api_request(
                    task_id=task_id, session_id=session_id, api_call_count=step + 1,
                    message_count=len(messages) + 2 * step, tool_count=3,
                    request_messages=messages, request={"reasoning": {"effort": effort}},
                    approx_input_tokens=prompt_tokens,
                )
                cache_read = min(cached_prefix, prompt_tokens)
                creation = system_tokens if cached_prefix == 0 else 0
                fresh = prompt_tokens - cache_read - creation
                output = 60 if view else 180
                reasoning = {"none": 0, "low": 40, "medium": 120}.get(effort, 300)
                duration = round(0.35 + prompt_tokens / 40000 + reasoning / 2000, 4)
                wall_ms += duration * 1000 + (3 if view else 0)
                usage = {"input_tokens": fresh, "output_tokens": output + reasoning,
                         "cache_read_tokens": cache_read, "cache_write_tokens": creation,
                         "reasoning_tokens": reasoning}
                if "no_usage" in self.faults and step == len(steps) - 1:
                    usage = None
                self.observer.on_post_api_request(
                    task_id=task_id, session_id=session_id, api_call_count=step + 1,
                    api_duration=duration,
                    finish_reason="tool_calls" if view else "stop",
                    usage=usage,
                )
                cached_prefix = prompt_tokens
                if view:
                    self.observer.on_post_tool_call(tool_name="skill_view", args={"name": view},
                                                    task_id=task_id, session_id=session_id, duration_ms=3)
                    user_tokens += 200
            history_tokens += user_tokens + 180
            sy = None
            if arm.switchyard and arm.automatic_skill and "no_receipt" not in self.faults:
                sy = {"selected": selected, "consumer_status": "loaded" if selected else None}
            error = "TimeoutError" if "turn_error" in self.faults else None
            # Simulated time, so dry-run reports are byte-for-byte deterministic.
            outcomes.append(TurnOutcome(task_id, round(wall_ms, 3), error, sy))
        return outcomes


# os.environ, the Hermes home override and the plugin manager are process-wide.
# A live arm holds this lock from open_arm to close_arm, so overlapping runs in
# one process wait instead of mixing homes, credentials or loaded plugins.
LIVE_RUN_LOCK = threading.RLock()


@contextlib.contextmanager
def _swapped_environ(env: Mapping[str, str]):
    with LIVE_RUN_LOCK:
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(saved)


class ApiRequestBudget:
    """Hard cap on model API requests across one live run, retries included."""

    def __init__(self, total: int, per_turn: int) -> None:
        if total < 1 or per_turn < 1:
            raise HarnessInvalid("the live API request budget and per-turn cap must be positive")
        self.total = int(total)
        self.per_turn = int(per_turn)
        self.used = 0

    def turn_cap(self) -> int:
        """Iterations the next turn may use; refuse the turn once the budget is spent."""
        remaining = self.total - self.used
        if remaining < 1:
            raise HarnessInvalid(f"live API request budget exhausted ({self.used}/{self.total})")
        return min(self.per_turn, remaining)

    def charge(self, requests: int) -> None:
        self.used += int(requests)
        if self.used > self.total:
            raise HarnessInvalid(f"live run made {self.used} API requests, over its budget of {self.total}")

    def as_dict(self) -> dict[str, int]:
        return {"max_api_requests": self.total, "max_iterations_per_turn": self.per_turn,
                "api_requests_used": self.used}


def count_api_requests(events: Sequence[Mapping[str, Any]], task_id: str) -> int:
    """Every request attempt the observer saw for ``task_id``, retries included."""
    return sum(1 for event in events if event.get("task_id") == task_id and event["event"] == "pre_api_request")


def _latest_switchyard_receipt(home: Path, session_id: str, seen: int) -> tuple[dict[str, Any] | None, int]:
    """Read Switchyard's file-backed receipt history instead of in-memory hook state."""
    records = []
    for path in sorted(home.rglob("receipt-history.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                record = json.loads(line)
                if isinstance(record, dict) and record.get("session_id") == session_id:
                    records.append(record)
    if len(records) <= seen:
        return None, len(records)
    receipt = records[-1].get("receipt") or {}
    return {"selected": receipt.get("selected"), "consumer_status": receipt.get("consumer_status")}, len(records)


class NativeRunner:
    """Run real ``AIAgent`` turns inside one hermetic home per arm.

    Import only under the Hermes interpreter. Switchyard selection is read
    from its receipt history file and observer events from the JSONL log, so
    neither depends on plugin module state surviving a reload. Each turn may
    use at most ``max_iterations`` model iterations, and every request
    attempt is charged to ``max_api_calls`` for the whole run.
    """

    synthetic = False

    def __init__(self, *, model: str, provider: str, runtime: Mapping[str, Any], max_api_calls: int,
                 reasoning_effort: str = "high", max_iterations: int = 8,
                 run_budget_seconds: int = 180, toolsets: Sequence[str] = ("skills",)) -> None:
        self.model = model
        self.provider = provider
        self.runtime = dict(runtime)
        self.reasoning_effort = reasoning_effort
        self.budget = ApiRequestBudget(max_api_calls, max_iterations)
        self.run_budget_seconds = run_budget_seconds
        self.toolsets = list(toolsets)
        self._stack: contextlib.ExitStack | None = None
        self._home: HermeticHome | None = None

    def open_arm(self, home: HermeticHome, skills: Sequence[Skill]) -> None:
        from agent.secret_scope import reset_secret_scope, set_secret_scope
        from hermes_cli.plugins import get_plugin_manager
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from hermes_state import SessionDB

        stack = contextlib.ExitStack()
        try:
            stack.enter_context(LIVE_RUN_LOCK)
            stack.enter_context(_swapped_environ(home.env))
            home_token = set_hermes_home_override(str(home.home_dir))
            stack.callback(reset_hermes_home_override, home_token)
            secret_token = set_secret_scope(dict(home.credentials))
            stack.callback(reset_secret_scope, secret_token)
            manager = get_plugin_manager()
            manager.discover_and_load(force=True)
            stack.callback(manager.unload)
            modules = [getattr(cb, "__module__", "") for cb in manager.iter_hook_callbacks("pre_api_request")]
            if not any("e2e_observer" in module or "e2e-observer" in module for module in modules):
                raise HarnessInvalid("file-backed e2e-observer did not load")
            if home.arm.switchyard:
                loaded = [
                    info for info in manager.list_plugins()
                    if info.get("name") == SWITCHYARD_NAME and info.get("enabled") and not info.get("error")
                ]
                if not loaded:
                    raise HarnessInvalid("Switchyard plugin did not load cleanly")
                if home.arm.automatic_skill or home.arm.adaptive_effort:
                    llm = [getattr(cb, "__module__", "") for cb in manager.iter_hook_callbacks("pre_llm_call")]
                    if not any("hermes_switchyard" in module for module in llm):
                        raise HarnessInvalid("Switchyard pre_llm_call hook did not load")
            db = SessionDB(home.home_dir / "state.db")
            stack.callback(db.close)
        except BaseException:
            stack.close()
            raise
        self._stack, self._db, self._home = stack, db, home

    def close_arm(self) -> None:
        if self._stack is not None:
            self._stack.close()
        self._stack, self._home = None, None

    def run_session(self, session_id: str, turns: Sequence[tuple[str, str]]) -> list[TurnOutcome]:
        from run_agent import AIAgent

        assert self._home is not None
        key = self.runtime.get("api_key")
        agent = AIAgent(
            model=self.model, max_iterations=self.budget.turn_cap(),
            provider=self.runtime.get("provider"), base_url=self.runtime.get("base_url"),
            api_key=key, api_mode=self.runtime.get("api_mode"),
            credential_pool=None, quiet_mode=True, verbose_logging=False,
            enabled_toolsets=self.toolsets, reasoning_config={"effort": self.reasoning_effort},
            platform="cli", session_id=session_id, session_db=self._db,
            skip_context_files=True, load_soul_identity=False, skip_memory=True,
            skip_background_review=True, cwd=str(self._home.cwd),
            run_budget_seconds=self.run_budget_seconds, requested_provider=self.provider,
        )
        outcomes, history, seen = [], [], 0
        try:
            for task_id, prompt in turns:
                # Hermes resets its per-turn iteration budget from max_iterations.
                agent.max_iterations = self.budget.turn_cap()
                started = time.perf_counter()
                error = None
                try:
                    result = agent.run_conversation(prompt, task_id=task_id, conversation_history=history)
                    history = list(result.get("messages") or []) if isinstance(result, dict) else history
                except Exception as exc:  # record the type only; never provider text
                    error = safe_error_type(type(exc).__name__)
                wall = round((time.perf_counter() - started) * 1000, 1)
                self.budget.charge(count_api_requests(read_observer_log(self._home.observer_log), task_id))
                receipt, seen = _latest_switchyard_receipt(self._home.home_dir, session_id, seen)
                outcomes.append(TurnOutcome(task_id, wall, error, receipt))
        finally:
            agent.close()
        return outcomes


# ---------------------------------------------------------------------------
# Suites and summaries
# ---------------------------------------------------------------------------


def median(values: Iterable[Any]) -> float | None:
    numbers = [value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]
    return round(float(statistics.median(numbers)), 4) if numbers else None


def summarize_skill_arm(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    preloaded = [row for row in rows if row["preloaded_context_seen"]]
    refetched = [row for row in preloaded if row["skill_view_refetch"]]
    cache_read = _sum(row["usage"]["cache_read_input_tokens"] for row in rows)
    total_input = _sum(row["total_input_tokens"] for row in rows)
    return {
        "tasks": len(rows),
        "main_api_calls_median": median(row["main_api_calls"] for row in rows),
        "main_api_calls_total": sum(row["main_api_calls"] for row in rows),
        "total_tokens_median": median(row["total_tokens"] for row in rows),
        "total_tokens_sum": _sum(row["total_tokens"] for row in rows),
        "wall_ms_median": median(row["wall_ms"] for row in rows),
        "cache_read_ratio": cache_read_ratio(cache_read, total_input),
        "preload_rate": round(len(preloaded) / len(rows), 4) if rows else None,
        "skill_view_calls_total": sum(row["skill_view_calls"] for row in rows),
        "skill_view_fresh_total": sum(len(row["skill_view_fresh"]) for row in rows),
        "skill_view_refetch_total": sum(len(row["skill_view_refetch"]) for row in rows),
        "refetch_rate": round(len(refetched) / len(preloaded), 4) if preloaded else None,
        "skill_load_correct_rate": (
            round(sum(1 for row in rows if row["skill_load_correct"]) / len(rows), 4) if rows else None
        ),
        "errors": sum(1 for row in rows if row.get("error_type")),
    }


def session_slug(text: str) -> str:
    """An id Switchyard's receipt sanitizer keeps, so receipts match their session."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:96]


def _run_arm(runner, *, root: Path, arm: Arm, catalog_name: str, skills: Sequence[Skill], provider: str,
             credential_source: Mapping[str, str], base_env: Mapping[str, str], repo: Path,
             sessions: Sequence[tuple[str, Sequence[tuple[str, str]]]]) -> tuple[HermeticHome, list[TurnOutcome]]:
    home = build_hermetic_home(root, arm=arm, catalog_name=catalog_name, skills=skills, provider=provider,
                               credential_source=credential_source, base_env=base_env, repo=repo)
    runner.open_arm(home, skills)
    try:
        outcomes = [outcome for session_id, turns in sessions for outcome in runner.run_session(session_id, turns)]
    finally:
        runner.close_arm()
    return home, outcomes


def run_skills_suite(runner, *, work_dir: Path, catalogs: Sequence[str], arms: Sequence[Arm],
                     provider: str, credential_source: Mapping[str, str], base_env: Mapping[str, str],
                     repo: Path = REPO, task_limit: int | None = None) -> dict[str, Any]:
    if not catalogs or not arms:
        raise HarnessInvalid("the skills suite needs at least one catalog and one arm")
    if task_limit is not None and task_limit < 1:
        raise HarnessInvalid("--task-limit must be positive")
    results = []
    for catalog_name in catalogs:
        skills = load_catalog(catalog_name)
        tasks = skill_tasks(catalog_name, skills)[:task_limit]
        for arm in arms:
            prefix = session_slug(f"{catalog_name}.{arm.id}")
            sessions = [(f"{prefix}.{task['id']}", [(f"{prefix}.{task['id']}", neutral_prompt(task["task"]))])
                        for task in tasks]
            home, outcomes = _run_arm(runner, root=work_dir / prefix, arm=arm,
                                      catalog_name=catalog_name, skills=skills, provider=provider,
                                      credential_source=credential_source, base_env=base_env,
                                      repo=repo, sessions=sessions)
            if len(outcomes) != len(tasks):
                raise HarnessInvalid(f"{arm.id}: runner returned {len(outcomes)} outcomes for {len(tasks)} tasks")
            events = read_observer_log(home.observer_log)
            rows = []
            for task, outcome in zip(tasks, outcomes):
                metrics = task_metrics(events, outcome.task_id)
                assert_task_valid(metrics, arm=arm, switchyard=outcome.switchyard, error_type=outcome.error_type)
                rows.append({
                    "id": task["id"], "category": task["category"], "label_type": task["label_type"],
                    "expected": task["expected"], "wall_ms": outcome.wall_ms,
                    "error_type": outcome.error_type, "switchyard": outcome.switchyard,
                    **metrics, **skill_load_outcome(task, metrics),
                })
            results.append({
                "catalog": catalog_name, "arm": arm.id, "arm_config": asdict(arm) | {"id": arm.id},
                "cwd_mode": arm.cwd_mode, "coding_context": arm.coding_context,
                "workspace_kind": home.workspace_kind, "demoted_categories": demoted_categories(arm, skills),
                "skill_count": home.skill_count, "credential_names": sorted(home.credentials),
                "observer_instances": len({str(event.get("instance")) for event in events}),
                "summary": {"cwd_mode": arm.cwd_mode, **summarize_skill_arm(rows)}, "rows": rows,
            })
    if not any(item["rows"] for item in results):
        raise HarnessInvalid("no tasks executed; refusing to write an empty report")
    return {"suite": "skills", "results": results}


def block_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    cache_read = _sum(row["usage"]["cache_read_input_tokens"] for row in rows)
    total_input = _sum(row["total_input_tokens"] for row in rows)
    transition_latency = []
    previous = None
    for row in rows:
        for call in row["calls"]:
            if previous is not None and call["wire_effort"] != previous:
                transition_latency.append(call["latency_ms"])
            previous = call["wire_effort"]
    return {
        "turns": len(rows),
        "usage_complete": bool(rows) and all(row.get("usage_complete") for row in rows),
        "main_api_calls": sum(row["main_api_calls"] for row in rows),
        "cache_read_input_tokens": cache_read,
        "total_input_tokens": total_input,
        "cache_read_ratio": cache_read_ratio(cache_read, total_input),
        "total_tokens": _sum(row["total_tokens"] for row in rows),
        "reasoning_tokens": _sum(row["usage"]["reasoning_tokens"] for row in rows),
        "wall_ms": round(sum(row["wall_ms"] for row in rows), 3),
        "effort_transitions": len(transition_latency),
        "transition_latency_ms_median": median(transition_latency),
        "wire_efforts": [call["wire_effort"] for row in rows for call in row["calls"]],
    }


def summarize_abba(blocks: Sequence[Mapping[str, Any]], *, max_cache_ratio_drop: float = 0.05,
                   max_token_increase: float = 0.0, max_wall_increase: float = 0.10) -> dict[str, Any]:
    """Aggregate ABBA blocks and compute an honest pass/fail/inconclusive gate.

    ``on`` must keep its median cache-read ratio within ``max_cache_ratio_drop``
    of ``off``, and its median total tokens and wall time within the given
    relative increases. Missing or incomplete usage, an unbalanced order, or
    no observed wire-effort change in ``on`` is inconclusive.
    """
    arms: dict[str, dict[str, Any]] = {}
    incomplete: dict[str, int] = {}
    efforts: dict[str, list[Any]] = {}
    for label, key in (("A", "off"), ("B", "on")):
        mine = [block["metrics"] for block in blocks if block["slot"] == label]
        incomplete[key] = sum(1 for block in mine if not block.get("usage_complete") or any(
            block.get(name) is None for name in ("cache_read_ratio", "total_tokens", "wall_ms")))
        efforts[key] = [effort for block in mine for effort in block.get("wire_efforts") or []]
        arms[key] = {
            "blocks": len(mine),
            "cache_read_ratio_median": median(block["cache_read_ratio"] for block in mine),
            "total_tokens_median": median(block["total_tokens"] for block in mine),
            "reasoning_tokens_median": median(block["reasoning_tokens"] for block in mine),
            "wall_ms_median": median(block["wall_ms"] for block in mine),
            "transition_latency_ms_median": median(block["transition_latency_ms_median"] for block in mine),
            "effort_transitions_total": sum(block["effort_transitions"] for block in mine),
        }
    order = [block["slot"] for block in blocks]
    balanced = len(order) >= 4 and len(order) % 4 == 0 and all(
        tuple(order[i:i + 4]) == ABBA_PATTERN for i in range(0, len(order), 4)
    )
    off, on = arms["off"], arms["on"]
    checks = []
    reasons = []
    if not balanced:
        reasons.append("order is not complete ABBA rounds")
    for name in ("cache_read_ratio_median", "total_tokens_median", "wall_ms_median"):
        if off[name] is None or on[name] is None:
            reasons.append(f"{name} unavailable")
    for key, count in incomplete.items():
        if count:
            reasons.append(f"{key}: {count} block(s) have incomplete token or cache usage")
    baseline = {effort for effort in efforts["off"] if effort is not None}
    adapted = [effort for effort in efforts["on"] if effort is not None and effort not in baseline]
    on["adapted_requests"] = len(adapted)
    if not baseline:
        reasons.append("off arm has no observed wire effort to compare against")
    elif not adapted:
        reasons.append(f"on arm never sent a wire effort other than the off baseline {sorted(baseline)}; "
                       "adaptive effort was not observed")
    if not reasons:
        checks = [
            {"check": "cache_read_ratio", "off": off["cache_read_ratio_median"], "on": on["cache_read_ratio_median"],
             "limit": f"on >= off - {max_cache_ratio_drop}",
             "passed": on["cache_read_ratio_median"] >= off["cache_read_ratio_median"] - max_cache_ratio_drop},
            {"check": "total_tokens", "off": off["total_tokens_median"], "on": on["total_tokens_median"],
             "limit": f"on <= off * {1 + max_token_increase}",
             "passed": on["total_tokens_median"] <= off["total_tokens_median"] * (1 + max_token_increase)},
            {"check": "wall_ms", "off": off["wall_ms_median"], "on": on["wall_ms_median"],
             "limit": f"on <= off * {1 + max_wall_increase}",
             "passed": on["wall_ms_median"] <= off["wall_ms_median"] * (1 + max_wall_increase)},
        ]
    status = "inconclusive" if reasons else ("pass" if all(c["passed"] for c in checks) else "fail")
    return {"order": order, "arms": arms, "gate": {"status": status, "checks": checks, "reasons": reasons}}


def run_effort_abba_suite(runner, *, work_dir: Path, rounds: int, provider: str,
                          credential_source: Mapping[str, str], base_env: Mapping[str, str],
                          repo: Path = REPO, catalog_name: str = "small-12",
                          cwd_modes: Sequence[str] = ("general",), coding_context: str = "auto",
                          turns: Sequence[str] = EFFORT_TURNS) -> dict[str, Any]:
    """Run complete ABBA rounds once per cwd mode; each mode has its own gate."""
    if rounds < 1:
        raise HarnessInvalid("effort-abba needs at least one ABBA round")
    if not cwd_modes or not turns:
        raise HarnessInvalid("effort-abba needs at least one cwd mode and one turn")
    skills = load_catalog(catalog_name)
    runs = []
    for cwd_mode in cwd_modes:
        blocks = []
        for index, slot in enumerate(ABBA_PATTERN * rounds):
            arm = abba_arm(slot, cwd_mode, coding_context)
            session_id = f"abba.{cwd_mode}.{index:02d}.{slot}"
            session_turns = [(f"{session_id}.t{n}", prompt) for n, prompt in enumerate(turns)]
            home, outcomes = _run_arm(runner, root=work_dir / session_id, arm=arm, catalog_name=catalog_name,
                                      skills=skills, provider=provider, credential_source=credential_source,
                                      base_env=base_env, repo=repo, sessions=[(session_id, session_turns)])
            events = read_observer_log(home.observer_log)
            rows = []
            if len(outcomes) != len(session_turns):
                raise HarnessInvalid(f"{session_id}: runner returned {len(outcomes)} outcomes "
                                     f"for {len(session_turns)} turns")
            for outcome in outcomes:
                metrics = task_metrics(events, outcome.task_id)
                assert_task_valid(metrics, arm=arm, switchyard=outcome.switchyard, error_type=outcome.error_type)
                rows.append({"wall_ms": outcome.wall_ms, "error_type": outcome.error_type, **metrics})
            blocks.append({"index": index, "slot": slot, "arm": arm.id, "metrics": block_metrics(rows),
                           "turns": rows})
        runs.append({"cwd_mode": cwd_mode, "coding_context": coding_context, "workspace_kind": home.workspace_kind,
                     "blocks": blocks, "summary": {"cwd_mode": cwd_mode, **summarize_abba(blocks)}})
    return {"suite": "effort-abba", "catalog": catalog_name, "runs": runs}


# ---------------------------------------------------------------------------
# Report and CLI
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plugin_source_hash(repo: Path = REPO) -> str:
    paths = [repo / "plugin.yaml", repo / "__init__.py", *sorted((repo / "hermes_switchyard").rglob("*.py"))]
    manifest = {path.relative_to(repo).as_posix(): _sha256(path) for path in paths
                if path.is_file() and "__pycache__" not in path.parts}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()


def build_report(result: Mapping[str, Any], *, synthetic: bool, catalogs: Sequence[str],
                 model: str | None, provider: str, repo: Path = REPO) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "synthetic" if synthetic else "live",
        "synthetic": synthetic,
        "evidence": "synthetic_pipeline_check" if synthetic else "live_measurement_unreviewed",
        "model": model, "provider": provider,
        "harness_sha256": _sha256(Path(__file__)),
        "fixture_sha256": {"fixtures.json": _sha256(FIXTURES),
                           "full_catalog_cases.json": _sha256(FULL_CATALOG_CASES)},
        "plugin_source_hash": plugin_source_hash(repo),
        "catalogs": {name: {"skills": CATALOG_SIZES[name], "sha256": catalog_digest(load_catalog(name)),
                            "categories": catalog_categories(load_catalog(name)),
                            "non_coding_skills": sum(1 for skill in load_catalog(name)
                                                     if skill_category(skill.name) in NON_CODING_CATEGORIES)}
                     for name in catalogs},
        **result,
    }


def write_report_atomic(path: Path, text: str) -> None:
    """Write ``text`` to a sibling temp file, then replace ``path`` in one step."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise


def cwd_modes(choice: str) -> tuple[str, ...]:
    return CWD_MODES if choice == "both" else (choice,)


def planned_turns(args: argparse.Namespace) -> int:
    modes = len(cwd_modes(args.cwd_mode))
    if args.suite == "effort-abba":
        return len(ABBA_PATTERN) * args.abba_rounds * len(EFFORT_TURNS) * modes
    total = 0
    arms = len(args.arms) * len(args.desc_limits) * modes
    for name in args.catalogs:
        total += len(skill_tasks(name, load_catalog(name))[:args.task_limit]) * arms
    return total


def _csv(kind):
    def parse(text: str):
        return [kind(item.strip()) for item in text.split(",") if item.strip()]
    return parse


def _live_runner(args: argparse.Namespace) -> tuple[NativeRunner, dict[str, str]]:
    """Resolve the provider in the operator profile, then keep only allowlisted names."""
    sys.path.insert(0, str(REPO))
    from evaluation.automatic_e2e.harness import ensure_hermes_runtime

    ensure_hermes_runtime()
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_constants import get_process_hermes_home

    # Read the operator profile's own .env scope only. Integration secret
    # sources are deliberately not hydrated.
    scope = build_profile_secret_scope(get_process_hermes_home())
    token = set_secret_scope(scope)
    try:
        runtime = resolve_runtime_provider(requested=args.provider, target_model=args.model)
    finally:
        reset_secret_scope(token)
    if not runtime.get("api_key"):
        raise HarnessInvalid("resolved runtime has no in-memory credential")
    wanted = set(PROVIDER_CREDENTIALS.get(args.provider, ())) | set(JEV_CREDENTIALS)
    source = {name: value for name in wanted if (value := scope.get(name) or os.environ.get(name))}
    runner = NativeRunner(model=args.model, provider=args.provider, runtime=runtime,
                          reasoning_effort=args.reasoning_effort, max_iterations=args.max_iterations,
                          max_api_calls=args.max_turns * args.max_iterations)
    return runner, source


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hermetic native whole-turn A/B benchmark.")
    parser.add_argument("--suite", choices=("skills", "effort-abba"), default="skills")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", "--synthetic", dest="dry_run", action="store_true",
                      help="deterministic offline runner; no network or model calls")
    mode.add_argument("--live", action="store_true",
                      help="operator-invoked live collection, like benchmark.py --mode live: billed model "
                           "requests and, for automatic Switchyard arms, hosted Jev routing calls; "
                           "evaluate.py --validate, --dry-run and the unit tests never do this")
    parser.add_argument("--public-synthetic-ack", action="store_true")
    parser.add_argument("--max-turns", type=int,
                        help="live only: planned prompt turns to authorise; must cover every planned turn. "
                             "The hard API request cap is --max-turns x --max-iterations, retries included")
    parser.add_argument("--max-iterations", type=int, default=8,
                        help="live only: model API iterations allowed per prompt turn")
    parser.add_argument("--catalogs", type=_csv(str), default=["small-12", "large-72", "scaled-247"])
    parser.add_argument("--arms", type=_csv(str), default=list(DEFAULT_SKILL_ARM_KINDS),
                        help=f"skill arm kinds (default: {','.join(DEFAULT_SKILL_ARM_KINDS)}); "
                             "switchyard-excerpt is opt-in and runs only when listed here")
    parser.add_argument("--desc-limits", type=_csv(int), default=list(DESC_LIMITS))
    parser.add_argument("--task-limit", type=int)
    parser.add_argument("--abba-rounds", type=int, default=1)
    parser.add_argument("--cwd-mode", choices=("both", *CWD_MODES), default="both",
                        help="agent cwd: a synthetic code repository, a plain folder, or both")
    parser.add_argument("--coding-context", choices=CODING_CONTEXT_MODES, default="auto",
                        help="Hermes agent.coding_context; focus demotes non-coding categories in a code cwd")
    parser.add_argument("--model")
    parser.add_argument("--provider", default="openrouter")
    parser.add_argument("--reasoning-effort", default="high")
    parser.add_argument("--repo", type=Path, default=REPO, help="Switchyard source tree to install")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    for flag, values in (("--catalogs", args.catalogs), ("--arms", args.arms), ("--desc-limits", args.desc_limits)):
        if not values:
            parser.error(f"{flag} must list at least one value")
    if args.task_limit is not None and args.task_limit < 1:
        parser.error("--task-limit must be positive")
    if args.abba_rounds < 1:
        parser.error("--abba-rounds must be positive")
    if args.max_iterations < 1:
        parser.error("--max-iterations must be positive")
    unknown = [name for name in args.catalogs if name not in CATALOGS]
    if unknown:
        parser.error(f"unknown catalogs: {', '.join(unknown)}")
    bad_arms = [name for name in args.arms if name not in SKILL_ARM_KINDS]
    if bad_arms:
        parser.error(f"unknown arms: {', '.join(bad_arms)}")
    if any(limit < 60 or limit > 1024 for limit in args.desc_limits):
        parser.error("--desc-limits must be within Hermes' 60..1024 range")
    if args.provider not in PROVIDER_CREDENTIALS:
        parser.error(f"--provider must be one of: {', '.join(sorted(PROVIDER_CREDENTIALS))}")
    if args.live:
        if not args.public_synthetic_ack or not args.model:
            parser.error("--live requires --public-synthetic-ack and --model")
        need = planned_turns(args)
        if args.max_turns is None or args.max_turns < need:
            parser.error(f"--live requires --max-turns of at least {need} for this plan")
    return args


def main(argv: Sequence[str] | None = None, *, runner=None) -> int:
    args = parse_args(argv)
    catalogs = ["small-12"] if args.suite == "effort-abba" else args.catalogs
    try:
        if args.dry_run:
            runner = runner or SyntheticRunner(reasoning_effort=args.reasoning_effort)
            source = {name: "offline-only-placeholder" for name in
                      set(PROVIDER_CREDENTIALS[args.provider]) | set(JEV_CREDENTIALS)}
        else:
            runner, source = _live_runner(args)
        with tempfile.TemporaryDirectory(prefix="native-ab-") as temp:
            common = dict(work_dir=Path(temp), provider=args.provider, credential_source=source,
                          base_env=dict(os.environ), repo=args.repo.resolve())
            if args.suite == "skills":
                arms = skill_arms(args.arms, args.desc_limits, cwd_modes(args.cwd_mode), args.coding_context)
                result = run_skills_suite(runner, catalogs=catalogs, arms=arms,
                                          task_limit=args.task_limit, **common)
            else:
                result = run_effort_abba_suite(runner, rounds=args.abba_rounds, cwd_modes=cwd_modes(args.cwd_mode),
                                               coding_context=args.coding_context, **common)
    except (HarnessInvalid, ValidityError) as exc:
        print(f"native_ab: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    report = build_report(result, synthetic=runner.synthetic, catalogs=catalogs,
                          model=args.model, provider=args.provider, repo=args.repo.resolve())
    budget = getattr(runner, "budget", None)
    if budget is not None:
        report["live_budget"] = {"planned_turns": planned_turns(args), **budget.as_dict()}
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        write_report_atomic(args.output, text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
