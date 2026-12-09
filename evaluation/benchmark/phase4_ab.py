#!/usr/bin/env python3
"""Hermetic whole-turn A/B suites for the Phase 4 Switchyard features.

``projection`` (predictive field projection), ``cohort`` (cohort subagent routing),
``speculative`` (speculative verification) and ``effort-warm`` (adaptive effort in ABBA
order behind a >=16k-token warm prefix). Each arm gets a fresh ``HERMES_HOME`` from
``native_ab``: lazy installs off, scoped credentials, the file-backed ``e2e-observer``,
Switchyard only on Switchyard arms, plus a ``phase4-bench-tools`` plugin whose read-only
``github_list_issues`` returns a public synthetic issue listing to every arm.

``--dry-run`` drives the real observer (and, for projection, the real projector with an
instant decision) offline; its output is synthetic and never claimable. ``--live`` is
operator-initiated only: billed model requests and hosted Jev calls on public synthetic
tasks, capped at planned turns x ``--max-iterations`` main-agent API requests.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from evaluation.benchmark import native_ab as nab  # noqa: E402

BENCH_PLUGIN, BENCH_TOOLSET, REPO_NAME = "phase4-bench-tools", "phase4_bench", "example-org/phase4-bench"
ANNOTATION, WORKSPACE, WARM_PREFIX_TOKENS = "_switchyard_projection", "<workspace>", 16_000
PYTHON_CMD = "python" if os.name == "nt" else "python3"
SETTING_TO_STATUS = {
    "predictive_field_projection": "predictive_field_projection",
    "cohort_delegation_routing": "cohort_delegation_routing",
    "speculative_verification": "speculative_verification",
    "adaptive_reasoning_effort": "reasoning_effort_adapter",
}
STATUS_KEYS = tuple(SETTING_TO_STATUS.values())
SPECULATIVE_COUNTERS = (
    "edits_seen", "jev_calls", "jev_errors", "runs_completed", "runs_failed",
    "cache_hits", "cache_misses", "stale_misses",
)
SUITES = ("projection", "cohort", "speculative", "effort-warm")
TOPICS = ("cache eviction stalls", "retry storm on deploy", "flaky login redirect", "slow search index",
          "webhook signature drift", "timezone rounding", "upload resume fails", "dark mode contrast",
          "queue backlog alarm", "csv export quoting", "rate limiter leak", "stale feature flag",
          "pagination cursor reuse", "email digest duplicates", "audit log gaps", "locale fallback",
          "thumbnail cropping", "session idle timeout", "graphql depth limit", "metrics label churn",
          "backup checksum mismatch", "invite link expiry", "keyboard trap in modal", "sitemap ordering",
          "cold start latency")
CODENAMES = ("Aspen", "Birch", "Cedar", "Juniper", "Larch", "Maple")
ACK = {"public_or_sanitized_data_ack": True}
OFF = nab.DEFAULT_ON_FEATURES_OFF  # pin default-on features off so each arm isolates one feature


def release(i: int) -> str:
    return f"4.{i}.{i * 7 % 10}"


def latency(i: int) -> str:
    return f"{210 + 13 * i} ms"


def qty(i: int) -> str:
    return str((i * 37 + 11) % 90)


def issue_payload() -> str:
    """A deterministic 25-issue listing (~42 KB) with facts in titles, states and comments."""
    items = []
    for i, topic in enumerate(TOPICS):
        n, who = 101 + i, {"login": f"user-{i % 5}", "id": 7000 + i % 5, "type": "User"}
        items.append({
            "id": 900000 + n, "number": n, "title": topic.capitalize(), "state": "closed" if i % 3 == 0 else "open",
            "html_url": f"https://github.com/{REPO_NAME}/issues/{n}",
            "body": f"Issue {n}: {topic} reproduces on the synthetic staging stack. " * 9,
            "comments": [{"user": "maintainer", "body": f"Fix for #{n} ships in release {release(i)}."},
                         {"user": "reporter", "body": f"Measured p95 latency {latency(i)} on runner r{i:02d}."}],
            "diff": f"--- a/src/module_{i}.py\n+++ b/src/module_{i}.py\n@@ -1,3 +1,3 @@\n-old_{i}\n+new_{i}\n" * 3,
            "reactions": {"+1": i % 4, "heart": i % 2, "total_count": i % 4 + i % 2},
            "labels": [{"name": "bug", "color": "d73a4a"}, {"name": f"area-{i % 4}", "color": "0e8a16"}],
            "milestone": {"title": f"Q{i % 4 + 1}", "state": "open", "due_on": "2026-12-31T00:00:00Z"},
            "user": {**who, "html_url": f"https://github.com/user-{i % 5}"}, "assignees": [who],
        })
    return json.dumps({"repository": REPO_NAME, "total_count": len(items), "items": items})


BENCH_SOURCE = '''"""Benchmark-only read tool. Returns a public synthetic GitHub issue listing."""
import time
from pathlib import Path

SCHEMA = {"name": "github_list_issues", "description": "List issues in a GitHub repository (read-only).",
          "parameters": {"type": "object", "properties": {"repo": {"type": "string", "description": "owner/name"}},
                         "required": ["repo"]}}


def list_issues(args=None, **kwargs):
    time.sleep(__DELAY__)
    return (Path(__file__).resolve().parent / "issues.json").read_text(encoding="utf-8")


def register(ctx):
    ctx.register_tool(name="github_list_issues", toolset="__TOOLSET__", schema=SCHEMA, handler=list_issues)
'''


def install_bench_tools(home: Path, delay_seconds: float) -> Path:
    target = home / "plugins" / BENCH_PLUGIN
    target.mkdir(parents=True)
    files = {"plugin.yaml": f"name: {BENCH_PLUGIN}\nversion: 0.0.1\ndescription: Benchmark-only synthetic read "
                            "tool.\nprovides_tools:\n  - github_list_issues\n",
             "__init__.py": BENCH_SOURCE.replace("__DELAY__", repr(float(delay_seconds)))
                                        .replace("__TOOLSET__", BENCH_TOOLSET),
             "issues.json": issue_payload()}
    for name, text in files.items():
        (target / name).write_text(text, encoding="utf-8", newline="\n")
    return target


@dataclass(frozen=True)
class P4Arm:
    name: str
    settings: dict[str, Any] | None = None  # None: stock Hermes, no Switchyard
    delegation: dict[str, Any] | None = None
    toolsets: tuple[str, ...] = ("skills",)

    @property
    def status_key(self) -> str | None:
        settings = self.settings or {}
        return next((status for setting, status in SETTING_TO_STATUS.items() if settings.get(setting) is True), None)

    @property
    def needs_bench_tools(self) -> bool:
        return BENCH_TOOLSET in self.toolsets

    @property
    def native(self) -> nab.Arm:
        return nab.Arm(self.name, 256, switchyard=self.settings is not None,
                       adaptive_effort=(self.settings or {}).get("adaptive_reasoning_effort") is True)


def render_config(arm: P4Arm, *, workspace: Path, provider: str, model: str, max_turns: int) -> str:
    """Hermes v1.0.0 schema, as in ``native_ab.render_config``; nested values use JSON flow style."""
    enabled = [nab.OBSERVER_NAME]
    if arm.needs_bench_tools:
        enabled.append(BENCH_PLUGIN)
    if arm.settings is not None:
        enabled.append(nab.SWITCHYARD_NAME)
    lines = ["security:", "  allow_lazy_installs: false", "model:", f"  default: {json.dumps(model)}",
             f"  provider: {json.dumps(provider)}", "agent:", f"  max_turns: {int(max_turns)}",
             "plugins:", "  enabled:", *[f"    - {name}" for name in enabled]]
    if arm.settings is not None:
        lines += ["  entries:", f"    {nab.SWITCHYARD_NAME}:", "      settings:"]
        lines += [f"        {key}: {json.dumps(str(workspace) if value == WORKSPACE else value)}"
                  for key, value in arm.settings.items()]
    if arm.delegation is not None:
        lines.append(f"delegation: {json.dumps(arm.delegation)}")
    return "\n".join(lines) + "\n"


def projection_arms() -> list[P4Arm]:
    kw = {"toolsets": (BENCH_TOOLSET,)}
    return [P4Arm("stock", **kw), P4Arm("switchyard-off", {**OFF}, **kw),
            P4Arm("switchyard-projection", {**OFF, "predictive_field_projection": True, **ACK}, **kw)]


def projection_tasks() -> list[tuple[str, list[tuple[str, list[str]]], list[str]]]:
    """(task, [(prompt, expected facts)] for two turns, groups an ideal intent read would omit)."""
    t, pre = [topic.capitalize() for topic in TOPICS], f"Call github_list_issues for {REPO_NAME}. "
    lean, keep = ["body", "comments", "diff", "reactions_and_meta", "people_details"], ["diff", "reactions_and_meta"]
    return [
        ("meta-a", [(pre + f"Which issue is titled '{t[4]}', and is it open or closed?", ["105", ("state", "105", "open")]),
                    ("From that listing, what is the title of issue #118?", [t[17]])], lean),
        ("meta-b", [(pre + "Which closed issue has the highest number? Give its number and title.", ["125", t[24]]),
                    ("Is issue #110 open or closed?", [("state", "110", "closed")])], lean),
        ("comments-a", [(pre + "In the comments on issue #108, which release does the fix ship in?", [release(7)]),
                        ("In the comments on issue #113, what p95 latency was measured?", [latency(12)])], keep),
        ("comments-b", [(pre + "In the comments on issue #120, what p95 latency was measured?", [latency(19)]),
                        ("In the comments on issue #123, which release does the fix ship in?", [release(22)])], keep),
    ]


COHORT_FILES = {
    "inventory.csv": "sku,name,qty\n" + "".join(f"K-{100 + i},part-{i},{qty(i)}\n" for i in range(12)),
    "release_notes.txt": "".join(f"Version 2.{i}.0 - codename {name}\n" for i, name in enumerate(CODENAMES)),
    "scheduler.py": "import datetime as dt\n\n\ndef due_slots(start, step, count):\n"
                    '    """Return exactly count slot start minutes."""\n'
                    "    return [start + step * i for i in range(1, count)]\n\n\ndef next_business_day(day):\n"
                    '    """Return the next Monday-Friday date after day."""\n    nxt = day + dt.timedelta(days=1)\n'
                    "    while nxt.weekday() > 5:\n        nxt += dt.timedelta(days=1)\n    return nxt\n\n\n"
                    "def overlaps(a_start, a_end, b_start, b_end):\n"
                    '    """True when half-open intervals [a_start, a_end) and [b_start, b_end) intersect."""\n'
                    "    return a_start <= b_end and b_start <= a_end\n",
}
COHORT_TASKS = (  # (inventory row, release minor, buggy function, corrected expression)
    (4, 3, "due_slots", "range(count)"), (9, 5, "next_business_day", ">= 5"),
    (2, 1, "overlaps", ("a_start < b_end", "b_start < a_end")))


def cohort_arms(provider: str, model: str, max_iterations: int) -> list[P4Arm]:
    route = {"provider": provider, "model": model, "reasoning_effort": "high",
             "max_iterations": max_iterations, "oneshot_max_children": 12}
    routes = [{"tier": tier, "provider": provider, "model": model, "reasoning_effort": effort}
              for tier, effort in (("fast", "low"), ("deep", "high"))]
    kw = {"toolsets": ("delegation", "file")}
    return [P4Arm("stock", delegation={"backend": "default", **route}, **kw),
            P4Arm("switchyard-cohort", {**OFF, "cohort_delegation_routing": True, **ACK},
                  {"backend": "switchyard-cohort", **route, "backends": {"switchyard-cohort": {"routes": routes}}}, **kw)]


def speculative_arms() -> list[P4Arm]:
    recipes = [{"id": key, "version": "1", "description": f"Run {script} for the calculator workspace",
                "command": f"{PYTHON_CMD} {script}", "argv": [sys.executable, script], "inputs": ["calc.py", script],
                "timeout_seconds": 30} for key, script in (("unit", "test_calc.py"), ("lint", "check_style.py"))]
    settings = {**OFF, "speculative_verification": True, **ACK, "speculative_verification_root": WORKSPACE,
                "speculative_verification_recipes": recipes}
    return [P4Arm("stock", toolsets=("file", "terminal")),
            P4Arm("switchyard-speculative", settings, toolsets=("file", "terminal"))]


def write_speculative_workspace(ws: Path, task: str, sleep_seconds: float) -> None:
    """Reset the workspace; the task marker keeps each task's input digest distinct."""
    files = {
        "calc.py": f"# workspace: {task}\n\n\ndef average(values):\n"
                   '    """Arithmetic mean of a non-empty list."""\n    return sum(values) / (len(values) + 1)\n',
        "test_calc.py": f"import os\nimport time\n\nfrom calc import average\n\n"
                        f"time.sleep(0 if os.environ.get('PHASE4_SKIP_SLEEP') else {float(sleep_seconds)})\n"
                        "assert average([2, 4, 6]) == 4, average([2, 4, 6])\nassert average([5]) == 5\n"
                        "print('ALL TESTS PASSED')\n",
        "check_style.py": "from pathlib import Path\n\nlines = Path('calc.py').read_text(encoding='utf-8').splitlines()\n"
                          "bad = [n for n, line in enumerate(lines, 1) if '\\t' in line or len(line) > 100]\n"
                          "print('STYLE OK' if not bad else f'STYLE FAIL {bad}')\nraise SystemExit(1 if bad else 0)\n",
        "NOTES.md": "# Notes\n",
    }
    for name, text in files.items():
        (ws / name).write_text(text, encoding="utf-8", newline="\n")


def calc_tests_pass(ws: Path) -> bool:
    cache_dir = ws / "__pycache__"
    if cache_dir.is_dir() and not cache_dir.is_symlink():
        shutil.rmtree(cache_dir, ignore_errors=True)
    env = {"PATH": os.environ.get("PATH", os.defpath), "PHASE4_SKIP_SLEEP": "1",
           **{key: os.environ[key] for key in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP")
              if key in os.environ}}
    try:
        proc = subprocess.run([sys.executable, "-B", "-E", "-s", "test_calc.py"], cwd=ws, env=env,
                              capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0 and "ALL TESTS PASSED" in proc.stdout


def api_spec() -> str:
    """A deterministic ~73 KB (~18k-token) public synthetic API specification."""
    return "# Orbit Ledger API v3 (public synthetic specification)\n" + "".join(
        f"## GET /v3/ledgers/{{ledger_id}}/entries/{i:03d}\nRate limit: {60 + i % 7 * 15} requests per minute. "
        f"Pagination: cursor, page size {25 + i % 4 * 25}. Errors: 400 invalid_cursor, 404 ledger_missing, "
        f"409 entry_conflict_{i:03d}, 429 throttled. Idempotency: POST needs an Idempotency-Key header; replay "
        f"window {i % 5 + 1} hours. Fields: entry_id (string), amount_minor (int64), currency (ISO 4217), "
        "posted_at (RFC 3339), memo (string, at most 140 characters).\n" for i in range(180))


EFFORT_ARMS = {"A": P4Arm("effort-off", {**OFF, "adaptive_reasoning_effort": False}, toolsets=("file",)),
               "B": P4Arm("effort-on", {**OFF, "adaptive_reasoning_effort": True, **ACK}, toolsets=("file",))}
EFFORT_TURNS: tuple[tuple[str, list[str], list[str]], ...] = (
    ("Easy lookup: use read_file with offset=1 and limit=500 to read the entire api_spec.md in {ws}, "
     "then state the rate limit of entries/042 and that number times 3.", ["60", "180"], ["read_file"]),
    ("Formatting only: rewrite the four error codes of entries/042 from api_spec.md as a bullet list.",
     ["invalid_cursor", "ledger_missing", "entry_conflict_042", "throttled"], []),
    ("Perform a root-cause investigation of how overlapping replay windows across entries/042 and "
     "entries/099 can trigger 409 entry_conflict races, and design a backfill reconciliation plan.", [], []),
    ("Quick check: what is the page size of entries/042?", ["75"], []),
)


@dataclass
class Turn:
    task_id: str
    wall_ms: float
    error_type: str | None = None
    text: str = ""
    tools: list[list[str]] = field(default_factory=list)


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(str(part.get("text") if isinstance(part, dict) else part) for part in value)
    return "" if value is None else str(value)


def _resolve_tool_call_name(name: str, raw_args: Any) -> str:
    """Resolve Hermes deferred ``tool_call`` carrier names to their single target tool name."""
    if name != "tool_call":
        return name
    parsed = raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except ValueError:
            return name
    if isinstance(parsed, dict):
        calls = parsed.get("calls")
        if isinstance(calls, str):
            try:
                calls = json.loads(calls)
            except ValueError:
                calls = None
        if isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict):
            target = calls[0].get("name")
            if isinstance(target, str) and target.strip():
                return target.strip()
        target = parsed.get("name")
        if isinstance(target, str) and target.strip():
            return target.strip()
    return name


def tool_messages(messages: Sequence[Any]) -> list[list[str]]:
    """``[tool name, content]`` for each tool result across Chat and Responses message shapes."""
    names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("type") == "function_call" and message.get("call_id") and message.get("name"):
            names[str(message["call_id"])] = _resolve_tool_call_name(
                str(message["name"]), message.get("arguments"),
            )
        for call in message.get("tool_calls") or ():
            if isinstance(call, dict):
                cid, fn = call.get("id") or call.get("call_id"), call.get("function")
                name = (fn.get("name") if isinstance(fn, dict) else None) or call.get("name")
                raw_args = (fn.get("arguments") if isinstance(fn, dict) else None) or call.get("arguments")
            else:
                cid, fn = getattr(call, "id", None) or getattr(call, "call_id", None), getattr(call, "function", None)
                name = getattr(fn, "name", None) or getattr(call, "name", None)
                raw_args = getattr(fn, "arguments", None) or getattr(call, "arguments", None)
            if cid and name:
                names[str(cid)] = _resolve_tool_call_name(str(name), raw_args)
    out: list[list[str]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "tool":
            name = names.get(str(m.get("tool_call_id") or "")) or m.get("tool_name") or m.get("name")
            out.append([str(name), _text_of(m.get("content"))])
        elif m.get("type") == "function_call_output":
            name = names.get(str(m.get("call_id") or "")) or m.get("name")
            out.append([str(name), _text_of(m.get("output"))])
    return out


def dry_project(raw: str, prompt: str, omit: Sequence[str], data_dir: Path) -> str:
    """Run the real projector offline with an instant decision that omits ``omit``.

    No Hermes redactor exists offline, so an identity one is scoped to this call; the
    instant decision service never builds a client, so nothing leaves the host.
    """
    from hermes_switchyard import egress_redaction
    from hermes_switchyard.predictive_projection import PredictiveProjector

    class Instant:
        def __init__(self):
            self.meta = {}

        def active(self, key):
            return key in self.meta

        def submit(self, key, fn, metadata=None):
            self.meta[key] = metadata

        def peek_ready(self, key):
            return (list(omit), self.meta[key]) if key in self.meta else None

    projector = PredictiveProjector(lambda: None, service=Instant(), data_dir=lambda: data_dir)
    scope = {"session_id": "dry", "task_id": "dry", "tool_call_id": "call-1"}
    previous = egress_redaction._host_redactor
    egress_redaction.use_host_redactor(str)
    try:
        projector.capture_intent(session_id="dry", task_id="dry", user_message=prompt)
        projector.on_tool_start(tool_name="github_list_issues", **scope)
        return projector.transform_tool_result(tool_name="github_list_issues", result=raw, **scope) or raw
    finally:
        egress_redaction.use_host_redactor(previous)


class DryRunner:
    """Deterministic offline runner that drives the real observer; output is synthetic."""

    synthetic, bundled_delegation = True, None

    def __init__(self, reasoning_effort: str = "high") -> None:
        self.reasoning_effort, self.active, self.obs = reasoning_effort, None, None

    def open_arm(self, home, skills, *, toolsets: Sequence[str] = ("skills",)) -> None:
        self.active, self.obs = home, nab.load_observer_module(home.home_dir)

    def close_arm(self) -> None:
        self.active = self.obs = None

    def switchyard_status(self, home) -> None:
        return None

    def _tool(self, name: str, prompt: str, spec: dict[str, Any]) -> str:
        ws = self.active.cwd
        if name == "github_list_issues":
            raw = (self.active.home_dir / "plugins" / BENCH_PLUGIN / "issues.json").read_text(encoding="utf-8")
            if self.active.arm.kind != "switchyard-projection":
                return raw
            return dry_project(raw, prompt, spec["omit"], self.active.root / "plugin-data")
        if name == "read_file":
            return (ws / "api_spec.md").read_text(encoding="utf-8")
        if name == "patch":
            text = (ws / "calc.py").read_text(encoding="utf-8").replace("(len(values) + 1)", "len(values)")
            (ws / "calc.py").write_text(text, encoding="utf-8", newline="\n")
        elif name == "write_file":
            with open(ws / "NOTES.md", "a", encoding="utf-8", newline="\n") as handle:
                handle.write("- Fixed average() divisor.\n")
        elif name == "terminal":
            return "ALL TESTS PASSED" if calc_tests_pass(ws) else "FAILED"
        rendered = [" and ".join(f) if isinstance(f, tuple) else f for f in spec["expected"]]
        if name == "delegate_task":
            return json.dumps({
                "results": [{"task_index": i, "status": "completed", "summary": item} for i, item in enumerate(rendered)],
            })
        return json.dumps({"success": True, "results": []})

    def run_session(self, session_id: str, turns: Sequence[tuple[str, str]],
                    *, plan: dict[str, dict[str, Any]]) -> list[Turn]:
        out, seen, cached, ids = [], "", 0, {"task_id": None, "session_id": session_id}
        for n, (task_id, prompt) in enumerate(turns):
            spec, tools, wall, ids["task_id"] = plan[task_id], [], 0.0, task_id
            self.obs.on_pre_llm_call(user_message=prompt, is_first_turn=n == 0, **ids)
            seen += prompt
            effort = "low" if (self.active.arm.adaptive_effort and n < 2) else self.reasoning_effort
            for call, name in enumerate([*spec.get("tools", ()), None], 1):
                tokens = 1500 + len(seen) // 4
                read = min(cached, tokens)
                self.obs.on_pre_api_request(api_call_count=call, request={"reasoning_effort": effort}, **ids)
                self.obs.on_post_api_request(api_call_count=call, api_duration=0.4, usage={
                    "input_tokens": tokens - read, "output_tokens": 120, "cache_read_input_tokens": read,
                    "cache_creation_input_tokens": 0, "reasoning_tokens": 24 if effort == "low" else 64}, **ids)
                if self.active.arm.adaptive_effort and read >= 16_000:  # stands in for the adapter's latch record
                    with open(self.active.home_dir / "effort-history.jsonl", "a", encoding="utf-8") as handle:
                        handle.write(json.dumps({"session_id": session_id, "reason_code": "warm_cache_latched"}) + "\n")
                cached, wall = tokens, wall + (250.0 if effort == "low" else 400.0)
                if name == "delegate_task":
                    for child_i in range(3):
                        child_effort = "low" if (self.active.arm.kind == "switchyard-cohort" and child_i < 2) else "high"
                        cid = {"task_id": f"{task_id}.child{child_i}", "session_id": f"{session_id}.child{child_i}"}
                        self.obs.on_pre_api_request(api_call_count=1, request={"reasoning_effort": child_effort}, **cid)
                        self.obs.on_post_api_request(api_call_count=1, api_duration=0.3, usage={
                            "input_tokens": 900, "output_tokens": 80, "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0,
                            "reasoning_tokens": 20 if child_effort == "low" else 80}, **cid)
                if name:
                    tools.append([name, self._tool(name, prompt, spec)])
                    seen += tools[-1][1]
                    self.obs.on_post_tool_call(tool_name=name, args={}, duration_ms=5, **ids)
            facts = [_render_fact(f) for f in spec["expected"]
                     if not spec.get("tools") or name_in_seen(spec["tools"], f, seen)]
            out.append(Turn(task_id, wall, None, " ".join(facts), tools))
        return out


def _render_fact(fact: str | tuple[str, ...]) -> str:
    if isinstance(fact, tuple) and len(fact) == 3 and fact[0] == "state":
        return f"#{fact[1]} is {fact[2]}."
    return " and ".join(fact) if isinstance(fact, tuple) else fact


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _state_asserted(clause: str, state: str) -> bool:
    negated = rf"\b(?:not|isn't|is\s+not|aren't|are\s+not|no\s+longer|never)\s+{state}\b"
    cleaned = re.sub(negated, " ", clause)
    return bool(re.search(rf"\b{state}\b", cleaned))


def _state_recalled(text: str, subject: str, expected_state: str) -> bool:
    opposite = "open" if expected_state == "closed" else "closed"
    lowered = text.lower()
    clauses = [c.strip() for c in re.split(r"[.;\n]+", lowered) if c.strip()]
    subject_re = rf"(?<!\d)#?{re.escape(subject.lower())}(?!\d)"
    matched = [c for c in clauses if re.search(subject_re, c)]
    if not matched:
        if re.search(r"#\d+|\bissue\s+#?\d+\b", lowered):
            return False
        scope = [lowered]
    else:
        scope = matched
    return any(_state_asserted(c, expected_state) and not _state_asserted(c, opposite) for c in scope)


def fact_recalled(text: str, expected: str | tuple[str, ...]) -> bool:
    """Match an expected fact while rejecting partial numbers, negated states, and half-fixes."""
    if isinstance(expected, tuple):
        if len(expected) == 3 and expected[0] == "state":
            return _state_recalled(text, expected[1], expected[2])
        return all(fact_recalled(text, part) for part in expected)
    lowered = text.lower()
    needle = expected.lower().strip()
    if re.fullmatch(r"\d+", needle):
        return bool(re.search(rf"(?<!\d){re.escape(needle)}(?!\d)", lowered))
    if needle in {"open", "closed"}:
        opposite = "open" if needle == "closed" else "closed"
        return _state_asserted(lowered, needle) and not _state_asserted(lowered, opposite)
    return _normalize_ws(needle) in _normalize_ws(lowered)


def name_in_seen(tools: Sequence[str], fact: str | tuple[str, ...], seen: str) -> bool:
    if "read_file" in tools:
        return True
    if isinstance(fact, tuple) and len(fact) == 3 and fact[0] == "state":
        return fact[1].lower() in seen.lower() and fact[2].lower() in seen.lower()
    parts = fact if isinstance(fact, tuple) else (fact,)
    return all(part.lower() in seen.lower() for part in parts)


class LiveRunner(nab.NativeRunner):
    """``NativeRunner`` that keeps each turn's final text and tool results and reads live status."""

    def open_arm(self, home, skills, *, toolsets: Sequence[str] = ("skills",)) -> None:
        self.toolsets = list(toolsets)
        super().open_arm(home, skills)

    def switchyard_status(self, home) -> dict[str, Any] | None:
        """``_runtime_status_value`` from this arm's loaded Switchyard module, read before unload."""
        plugin_dir = (home.home_dir / "plugins" / nab.SWITCHYARD_NAME).resolve()
        for module in list(sys.modules.values()):
            reader, path = getattr(module, "_runtime_status_value", None), getattr(module, "__file__", None)
            if callable(reader) and path and Path(path).resolve().is_relative_to(plugin_dir):
                return {key: reader(key) for key in STATUS_KEYS}
        return None

    def run_session(self, session_id: str, turns: Sequence[tuple[str, str]],
                    *, plan: dict[str, dict[str, Any]] | None = None) -> list[Turn]:
        from run_agent import AIAgent

        rt = self.runtime
        agent = AIAgent(
            model=self.model, max_iterations=self.budget.turn_cap(), provider=rt.get("provider"),
            base_url=rt.get("base_url"), api_key=rt.get("api_key"), api_mode=rt.get("api_mode"),
            credential_pool=None, quiet_mode=True, verbose_logging=False, enabled_toolsets=self.toolsets,
            reasoning_config={"effort": self.reasoning_effort}, platform="cli", session_id=session_id,
            session_db=self._db, skip_context_files=True, load_soul_identity=False, skip_memory=True,
            skip_background_review=True, cwd=str(self._home.cwd), run_budget_seconds=600,
            requested_provider=self.provider)
        out, history = [], []
        try:
            for task_id, prompt in turns:
                agent.max_iterations = self.budget.turn_cap()
                started, error, text, before = time.perf_counter(), None, "", len(history)
                try:
                    result = agent.run_conversation(prompt, task_id=task_id, conversation_history=history)
                    if isinstance(result, dict):
                        history, text = list(result.get("messages") or history), str(result.get("final_response") or "")
                except Exception as exc:  # record the type only; never provider text
                    error = nab.safe_error_type(type(exc).__name__)
                wall = round((time.perf_counter() - started) * 1000, 1)
                self.budget.charge(nab.count_api_requests(nab.read_observer_log(self._home.observer_log), task_id))
                out.append(Turn(task_id, wall, error, text, tool_messages(history[before:])))
        finally:
            agent.close()
        return out


def summarize(rows: Sequence[dict[str, Any]], events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    ids = {row["task_id"] for row in rows}
    tools = [e for e in events if e["event"] == "post_tool_call" and e.get("task_id") in ids]
    names = [str(e.get("tool_name")) for e in tools]
    cache = nab._sum(row["usage"]["cache_read_input_tokens"] for row in rows)
    prompt = nab._sum(row["total_input_tokens"] for row in rows)
    passed, total = (sum(row["recall"][i] for row in rows) for i in (0, 1))
    terminal = [e.get("duration_ms") for e in tools if e.get("tool_name") == "terminal"]
    return {
        "turns": len(rows), "errors": sum(1 for row in rows if row["error_type"]),
        "wall_ms_sum": round(sum(row["wall_ms"] for row in rows), 1),
        "wall_ms_median": nab.median(row["wall_ms"] for row in rows),
        "total_tokens_sum": nab._sum(row["total_tokens"] for row in rows),
        "total_tokens_median": nab.median(row["total_tokens"] for row in rows), "prompt_tokens_sum": prompt,
        "cache_read_tokens_sum": cache, "cache_read_ratio": nab.cache_read_ratio(cache, prompt),
        "reasoning_tokens_sum": nab._sum(row["usage"]["reasoning_tokens"] for row in rows),
        "api_calls": sum(row["main_api_calls"] for row in rows),
        "tool_calls": {name: names.count(name) for name in sorted(set(names))},
        "terminal_ms_sum": nab._sum(terminal) if terminal else None, "terminal_ms_median": nab.median(terminal),
        "fact_recall": {"passed": passed, "total": total, "score": round(passed / total, 4) if total else None},
    }


def validate_live_status(arm: P4Arm, status: dict[str, Any] | None) -> None:
    if not arm.status_key:
        return
    entry = (status or {}).get(arm.status_key)
    if not isinstance(entry, dict) or entry.get("enabled") is not True:
        raise nab.HarnessInvalid(f"{arm.name}: Switchyard {arm.status_key} is not enabled in the live arm")
    if entry.get("mode") == "noop_seam_unavailable":
        raise nab.HarnessInvalid(f"{arm.name}: Switchyard {arm.status_key} fell back to noop_seam_unavailable")
    if arm.status_key == "reasoning_effort_adapter" and (
        entry.get("can_apply") is not True or entry.get("llm_request_registered") is not True
    ):
        raise nab.HarnessInvalid(f"{arm.name}: Switchyard reasoning_effort_adapter cannot apply llm_request")


def count_warm_holds(home_root: Path) -> int:
    """Count warm_cache_latched records after close_arm() flushes deferred effort history."""
    holds = 0
    for path in home_root.rglob("effort-history.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("reason_code") == "warm_cache_latched":
                holds += 1
    return holds


def summarize_subagents(events: Sequence[dict[str, Any]], parent_ids: set[str]) -> dict[str, Any]:
    """Aggregate observer API events emitted by delegated child agents (task_id not in parent_ids)."""
    pre = [e for e in events if e.get("event") == "pre_api_request" and e.get("task_id") not in parent_ids]
    post = [e for e in events if e.get("event") == "post_api_request" and e.get("task_id") not in parent_ids]
    efforts: dict[str, int] = {}
    for event in pre:
        key = str(event.get("wire_effort") or "unset")
        efforts[key] = efforts.get(key, 0) + 1
    input_t = nab._sum(e.get("input_tokens") for e in post)
    cache_t = nab._sum(e.get("cache_read_input_tokens") for e in post)
    create_t = nab._sum(e.get("cache_creation_input_tokens") for e in post)
    output_t = nab._sum(e.get("output_tokens") for e in post)
    prompt_t = nab._sum((input_t, cache_t, create_t))
    durations = [e.get("latency_ms") if e.get("latency_ms") is not None else e.get("api_duration_ms") for e in post]
    child_tasks = {str(e.get("task_id")) for e in post if e.get("task_id")}
    return {
        "api_calls": len(post), "distinct_child_tasks": len(child_tasks),
        "wire_efforts": efforts, "prompt_tokens_sum": prompt_t,
        "cache_read_tokens_sum": cache_t, "total_tokens_sum": nab._sum((prompt_t, output_t)),
        "reasoning_tokens_sum": nab._sum(e.get("reasoning_tokens") for e in post),
        "api_duration_ms_sum": nab._sum(durations),
    }


def run_arm(runner, args, arm: P4Arm, label: str, sessions, plan,
            *, setup=None, reset=None, check=None, count_holds: bool = False):
    """Build one hermetic home, run its sessions, and capture live Switchyard status before unload."""
    home = nab.build_hermetic_home(args.work_dir / nab.session_slug(label), arm=arm.native, catalog_name="none",
                                   skills=[], provider=args.provider, credential_source=args.source,
                                   base_env=args.base_env, repo=REPO, max_turns=args.max_iterations)
    if arm.needs_bench_tools:
        install_bench_tools(home.home_dir, args.tool_delay_ms / 1000.0 if args.live else 0.0)
    if setup:
        setup(home.cwd)
    if arm.delegation is not None:
        # Join delegate_task cohorts synchronously inside the tool call (finite one-shot mode),
        # preventing detached background subagents from outliving the hermetic temp directory.
        home.env["HERMES_SINGLE_QUERY_SESSION"] = "1"
        if runner.bundled_delegation is not None:
            # The hermetic bundled dir is empty; delegation.backend "default" needs Hermes' own strategy.
            shutil.copytree(runner.bundled_delegation, home.bundled_dir / "delegation" / "default",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    config = render_config(arm, workspace=home.cwd, provider=args.provider, model=args.model,
                           max_turns=args.max_iterations)
    (home.home_dir / "config.yaml").write_text(config, encoding="utf-8", newline="\n")
    outcomes, checks, session_spans = [], {}, {}
    runner.open_arm(home, [], toolsets=arm.toolsets)
    try:
        for session_id, turns in sessions:
            if reset:
                reset(home.cwd, session_id)
            start_idx = len(nab.read_observer_log(home.observer_log))
            outcomes += runner.run_session(
                session_id, [(t, p.replace("{ws}", str(home.cwd))) for t, p in turns], plan=plan,
            )
            session_spans[session_id] = (start_idx, len(nab.read_observer_log(home.observer_log)))
            if check:
                checks[session_id] = check(home.cwd)
        status = runner.switchyard_status(home)
    finally:
        # close_arm() runs Switchyard on_unload callbacks, flushing deferred effort-history records.
        runner.close_arm()
    if not runner.synthetic:
        validate_live_status(arm, status)
    events, rows = nab.read_observer_log(home.observer_log), []
    for turn in outcomes:
        metrics = nab.task_metrics(events, turn.task_id)
        nab.assert_task_valid(metrics, arm=arm.native, switchyard=None, error_type=turn.error_type)
        expected = plan[turn.task_id]["expected"]
        rows.append({**metrics, "wall_ms": turn.wall_ms, "error_type": turn.error_type,
                     "recall": [sum(1 for fact in expected if fact_recalled(turn.text, fact)), len(expected)]})
    holds = count_warm_holds(home.root) if count_holds else 0
    session_events = {sid: events[lo:hi] for sid, (lo, hi) in session_spans.items()}
    return {"arm": arm.name, "credential_names": sorted(home.credentials), "switchyard_status": status,
            "summary": summarize(rows, events), "rows": rows}, outcomes, checks, holds, events, session_events


def suite_projection(runner, args) -> dict[str, Any]:
    raw_chars, results = len(issue_payload()), []
    for arm in projection_arms():
        sessions, plan = [], {}
        for task, turns, omit in projection_tasks():
            sessions.append((f"projection.{task}", [(f"{task}.t{n}", prompt) for n, (prompt, _) in enumerate(turns)]))
            plan |= {f"{task}.t{n}": {"expected": facts, "omit": omit, "tools": [] if n else ["github_list_issues"]}
                     for n, (_, facts) in enumerate(turns)}
        result, outcomes, _, _, _, _ = run_arm(runner, args, arm, f"projection.{arm.name}", sessions, plan)
        listed = [content for turn in outcomes for name, content in turn.tools if name == "github_list_issues"]
        hits = sum(1 for content in listed if ANNOTATION in content)
        result["projection"] = {"calls": len(listed), "hits": hits, "misses": len(listed) - hits,
                                "raw_chars": raw_chars * len(listed), "projected_chars": sum(map(len, listed))}
        results.append(result)
    return {"suite": "projection", "tool_delay_ms": args.tool_delay_ms if args.live else 0, "results": results}


def _completed_delegate_children(turn: Turn) -> int:
    """Count completed child entries in a turn's delegate_task JSON tool output (highest batch)."""
    best = 0
    for name, content in turn.tools:
        if name != "delegate_task":
            continue
        try:
            payload = json.loads(content)
        except ValueError:
            continue
        entries = payload.get("results") if isinstance(payload, dict) else None
        if isinstance(entries, list):
            done = sum(
                1 for item in entries
                if isinstance(item, dict) and item.get("status") == "completed" and not item.get("error")
            )
            best = max(best, done)
    return best


def suite_cohort(runner, args) -> dict[str, Any]:
    sessions, plan = [], {}
    for n, (row, minor, func, fix) in enumerate(COHORT_TASKS):
        sessions.append((f"cohort.{n}", [(f"cohort.{n}", (
            "Call delegate_task once with exactly three tasks in one tasks array and wait for all three results. "
            f"The files are in {{ws}}.\n1. In inventory.csv, what is the qty for sku K-{100 + row}?\n"
            f"2. In release_notes.txt, what codename does version 2.{minor}.0 have?\n"
            f"3. scheduler.py's {func} has a subtle bug. Explain it and give the corrected expression.\n"
            "Then report each result on its own line."))]))
        plan[f"cohort.{n}"] = {"expected": [qty(row), CODENAMES[minor], fix], "tools": ["delegate_task"]}

    def setup(ws: Path) -> None:
        for name, text in COHORT_FILES.items():
            (ws / name).write_text(text, encoding="utf-8", newline="\n")

    results = []
    for arm in cohort_arms(args.provider, args.model, args.max_iterations):
        result, outcomes, _, _, events, session_events = run_arm(
            runner, args, arm, f"cohort.{arm.name}", sessions, plan, setup=setup,
        )
        parent_ids = set(plan)
        for turn in outcomes:
            sid = turn.task_id
            batch_events = session_events.get(sid, ())
            delegated = any(
                e.get("event") == "post_tool_call" and e.get("tool_name") == "delegate_task"
                and e.get("task_id") == sid
                for e in batch_events
            )
            batch_subs = summarize_subagents(batch_events, {sid})
            completed = _completed_delegate_children(turn)
            if not delegated or batch_subs["distinct_child_tasks"] < 3 or completed < 3:
                raise nab.ValidityError(
                    f"{arm.name} {sid}: cohort batch incomplete (delegated={delegated}, "
                    f"observed_children={batch_subs['distinct_child_tasks']}/3, completed_results={completed}/3)"
                )
        subs = summarize_subagents(events, parent_ids)
        parent = result["summary"]
        result["subagents"] = subs
        result["combined"] = {
            "api_calls": parent["api_calls"] + subs["api_calls"],
            "total_tokens_sum": nab._sum((parent["total_tokens_sum"], subs["total_tokens_sum"])),
            "reasoning_tokens_sum": nab._sum((parent["reasoning_tokens_sum"], subs["reasoning_tokens_sum"])),
            "cache_read_tokens_sum": nab._sum((parent["cache_read_tokens_sum"], subs["cache_read_tokens_sum"])),
        }
        results.append(result)
    return {"suite": "cohort", "results": results}


def suite_speculative(runner, args) -> dict[str, Any]:
    sleep, results = args.spec_sleep_seconds if args.live else 0.0, []
    for arm in speculative_arms():
        rows, all_events, checks, creds, statuses = [], [], {}, [], []
        counts = dict.fromkeys(SPECULATIVE_COUNTERS, 0)
        for n in range(3):
            sid = f"speculative.{n}"
            turns = [
                (f"{sid}.t0", (
                    "In {ws}: fix the off-by-one bug in calc.py so average() returns the arithmetic mean, using "
                    "patch or write_file, then briefly explain the bug and fix in two sentences. Do not run tests yet.")),
                (f"{sid}.t1", (
                    f"Now run exactly `{PYTHON_CMD} test_calc.py` with the terminal tool and workdir set to {{ws}}, "
                    "with no timeout or background option. Report the exact test output.")),
            ]
            plan = {
                f"{sid}.t0": {"expected": [], "tools": ["patch"]},
                f"{sid}.t1": {"expected": ["ALL TESTS PASSED"], "tools": ["terminal"]},
            }
            # Isolate each session in its own hermetic home so background speculation never races reset().
            result, _, check_map, _, events, _ = run_arm(
                runner, args, arm, f"speculative.{arm.name}.{n}", [(sid, turns)], plan,
                setup=lambda ws, s=sid: write_speculative_workspace(ws, s, sleep), check=calc_tests_pass,
            )
            rows.extend(result["rows"])
            all_events.extend(events)
            checks.update(check_map)
            creds = result["credential_names"]
            st = (result["switchyard_status"] or {}).get("speculative_verification")
            if isinstance(st, dict):
                statuses.append(st)
                for key in SPECULATIVE_COUNTERS:
                    counts[key] += int(st.get(key) or 0)
        lookups = counts["cache_hits"] + counts["cache_misses"]
        spec_summary = {**counts, "hit_rate": round(counts["cache_hits"] / lookups, 4) if lookups else None}
        results.append({
            "arm": arm.name, "credential_names": creds,
            "switchyard_status": {"speculative_verification": statuses[-1]} if statuses else None,
            "speculative": spec_summary, "summary": summarize(rows, all_events), "rows": rows,
            "calc_pass_rate": round(sum(checks.values()) / len(checks), 4),
        })
    return {"suite": "speculative", "spec_sleep_seconds": sleep, "results": results}


def suite_effort(runner, args) -> dict[str, Any]:
    spec, blocks, arm_rows, arm_events, holds = api_spec(), [], {}, {}, {}

    def setup(ws: Path) -> None:
        (ws / "api_spec.md").write_text(spec, encoding="utf-8", newline="\n")

    for index, slot in enumerate(nab.ABBA_PATTERN):
        arm, session_id = EFFORT_ARMS[slot], f"effort.{index:02d}.{slot}"
        turns = [(f"{session_id}.t{n}", prompt) for n, (prompt, _, _) in enumerate(EFFORT_TURNS)]
        plan = {f"{session_id}.t{n}": {"expected": expected, "tools": tools}
                for n, (_, expected, tools) in enumerate(EFFORT_TURNS)}
        result, _, _, held, events, _ = run_arm(
            runner, args, arm, session_id, [(session_id, turns)], plan, setup=setup, count_holds=True,
        )
        arm_rows.setdefault(arm.name, []).extend(result["rows"])
        arm_events.setdefault(arm.name, []).extend(events)
        holds[arm.name] = holds.get(arm.name, 0) + held
        post_requests = [e for e in events if e.get("event") == "post_api_request" and e.get("task_id") in plan]
        max_input = max((
            int(nab._sum((e.get("input_tokens"), e.get("cache_read_input_tokens"),
                          e.get("cache_creation_input_tokens"))) or 0)
            for e in post_requests
        ), default=0)
        max_cache = max((int(e.get("cache_read_input_tokens") or 0) for e in post_requests), default=0)
        qualified = max_input >= WARM_PREFIX_TOKENS and max_cache >= WARM_PREFIX_TOKENS
        blocks.append({
            "index": index, "slot": slot, "arm": arm.name, "metrics": nab.block_metrics(result["rows"]),
            "wire_efforts_per_turn": [row["wire_efforts"] for row in result["rows"]],
            "max_request_input_tokens": max_input, "max_request_cache_read_tokens": max_cache,
            "warm_prefix_qualified": qualified, "warm_holds": held,
            "switchyard_status": result["switchyard_status"],
        })
    arms = {name: {**summarize(rows, arm_events[name]), "warm_holds": holds[name],
                   "warm_cache_latched": holds[name] > 0}
            for name, rows in arm_rows.items()}
    abba = nab.summarize_abba(blocks)
    missing = [b for b in blocks if not b["warm_prefix_qualified"]]
    if missing:
        abba["gate"]["status"] = "inconclusive"
        abba["gate"]["reasons"].extend(
            f"block {b['index']} ({b['arm']}) observed max single-request input {b['max_request_input_tokens']} / "
            f"cache {b['max_request_cache_read_tokens']} below {WARM_PREFIX_TOKENS} warm-prefix threshold"
            for b in missing
        )
    return {"suite": "effort-warm", "spec_chars": len(spec), "blocks": blocks, "arms": arms, "abba": abba}


RUNNERS = {"projection": suite_projection, "cohort": suite_cohort, "speculative": suite_speculative,
           "effort-warm": suite_effort}
PLANNED_TURNS = {"projection": 3 * 4 * 2, "cohort": 2 * 3, "speculative": 2 * 3 * 2, "effort-warm": 4 * 4}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hermetic Phase 4 whole-turn A/B suites.")
    parser.add_argument("--suite", choices=(*SUITES, "all"), default="all")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="deterministic offline runner; no network or model calls")
    mode.add_argument("--live", action="store_true", help="operator-invoked billed model requests and hosted Jev calls")
    parser.add_argument("--public-synthetic-ack", action="store_true")
    parser.add_argument("--max-turns", type=int, help="live only: authorized planned turns covering selected suites")
    parser.add_argument("--provider", default="nous", choices=sorted(nab.PROVIDER_CREDENTIALS))
    parser.add_argument("--model", default="openai/gpt-6.2-sol")
    parser.add_argument("--reasoning-effort", default="high")
    parser.add_argument("--max-iterations", type=int, default=6, help="main-agent API iterations per prompt turn")
    parser.add_argument("--tool-delay-ms", type=int, default=450, help="projection: live github_list_issues delay")
    parser.add_argument("--spec-sleep-seconds", type=float, default=2.5, help="speculative: live test_calc.py sleep")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.max_iterations < 1 or args.tool_delay_ms < 0 or args.spec_sleep_seconds < 0:
        parser.error("--max-iterations must be positive and delays non-negative")
    suites = SUITES if args.suite == "all" else (args.suite,)
    planned = sum(PLANNED_TURNS[name] for name in suites)
    if args.live:
        if not args.public_synthetic_ack:
            parser.error("--live requires --public-synthetic-ack")
        if args.max_turns is None or args.max_turns < planned:
            parser.error(f"--live requires --max-turns >= {planned} for --suite {args.suite}")
    return args


def _live_runner(args: argparse.Namespace, turns: int) -> tuple[LiveRunner, dict[str, str]]:
    native, source = nab._live_runner(argparse.Namespace(
        provider=args.provider, model=args.model, reasoning_effort=args.reasoning_effort,
        max_iterations=args.max_iterations, max_turns=turns))
    from hermes_cli.plugins import get_bundled_plugins_dir

    runner = LiveRunner(model=args.model, provider=args.provider, runtime=native.runtime,
                        max_api_calls=native.budget.total, reasoning_effort=args.reasoning_effort,
                        max_iterations=args.max_iterations)
    default = Path(get_bundled_plugins_dir()) / "delegation" / "default"
    runner.bundled_delegation = default if (default / "plugin.yaml").is_file() else None
    return runner, source


def main(argv: Sequence[str] | None = None, *, runner=None) -> int:
    args = parse_args(argv)
    suites = SUITES if args.suite == "all" else (args.suite,)
    turns = sum(PLANNED_TURNS[name] for name in suites)
    try:
        if args.dry_run:
            runner = runner or DryRunner(args.reasoning_effort)
            source = dict.fromkeys({*nab.PROVIDER_CREDENTIALS[args.provider], *nab.JEV_CREDENTIALS},
                                   "offline-only-placeholder")
        else:
            runner, source = _live_runner(args, turns)
        with tempfile.TemporaryDirectory(prefix="phase4-ab-") as temp:
            args.work_dir, args.source, args.base_env = Path(temp), source, dict(os.environ)
            results = {name: RUNNERS[name](runner, args) for name in suites}
    except (nab.HarnessInvalid, nab.ValidityError) as exc:
        print(f"phase4_ab: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    synthetic = bool(runner.synthetic)
    report = {
        "schema_version": nab.SCHEMA_VERSION, "mode": "synthetic" if synthetic else "live", "synthetic": synthetic,
        "evidence": "synthetic_pipeline_check" if synthetic else "live_measurement_unreviewed",
        "provider": args.provider, "model": args.model, "reasoning_effort": args.reasoning_effort,
        "max_iterations": args.max_iterations, "planned_turns": turns, "results": results,
        "harness_sha256": nab._sha256(Path(__file__)), "plugin_source_hash": nab.plugin_source_hash(REPO),
    }
    if getattr(runner, "budget", None) is not None:
        report["live_budget"] = runner.budget.as_dict()
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        nab.write_report_atomic(args.output, text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
