#!/usr/bin/env python3
"""Hermetic whole-turn A/B suites for the Phase 5 Switchyard features.

``skill-staging`` (Lane 5A predictive skill stager over the frozen ``large-72`` catalog),
``cache-compaction`` (Lane 5B ``switchyard-cache-locked`` context engine against the stock
compressor at the same context budget), ``projection-real`` (Lane 5C field projection on
Hermes v1.0.0 MCP-named read tools, ``mcp__github__list_issues`` and
``mcp__docs__search_docs`` with the native ``{"success", "data": {"web": [...]}}`` envelope)
and ``speculative-v4a`` (Lane 5C speculative verification after a V4A ``patch``, with an
omitted ``workdir`` and an interleaved recipe command). Each arm gets a fresh
``HERMES_HOME`` from ``native_ab``: lazy installs off, scoped credentials, the file-backed
``e2e-observer``, Switchyard only on Switchyard arms, plus a ``phase5-bench-tools`` plugin
for the projection suite.

``--dry-run`` drives the real observer and the real Switchyard classes (stager, context
engine, projector, verifier) offline. Hosted Jev is replaced by a local, deterministic
stand-in with no oracle labels; its output is synthetic and never claimable. ``--live`` is
operator-initiated only: billed model requests and hosted Jev calls on public synthetic
tasks, capped at planned turns x ``--max-iterations`` main-agent API requests.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from evaluation.benchmark import native_ab as nab  # noqa: E402
from evaluation.benchmark import phase4_ab as p4  # noqa: E402

BENCH_PLUGIN, BENCH_TOOLSET = "phase5-bench-tools", "phase5_bench"
GITHUB_TOOL, DOCS_TOOL = "mcp__github__list_issues", "mcp__docs__search_docs"
REPOS = {"example-org/orbit-api": 0, "example-org/orbit-web": 5}  # repository -> topic shift
ANNOTATION, WORKSPACE, PYTHON_CMD, ACK, OFF = p4.ANNOTATION, p4.WORKSPACE, p4.PYTHON_CMD, p4.ACK, p4.OFF
CACHE_ENGINE, STOCK_ENGINE = "switchyard-cache-locked", "compressor"
CATALOG, DESC_LIMIT = "large-72", 60
# Hermes v1.0.0: a plugin engine keeps its own 0.75 trigger and ignores compression.threshold, both
# engines floor the trigger at 64,000 tokens and cap a floored trigger at 85% of a small window.
# Live Hermes rejects context windows below 64,000, so default to 104,000 (trigger 78,000, hard ceiling 91,520).
HERMES_MIN_CONTEXT, HERMES_FLOOR_CAP, ENGINE_THRESHOLD = 64_000, 0.85, 0.75
DEFAULT_CONTEXT_LENGTH = 104_000
WARM_CACHE_TOKENS, HARD_CEILING_RATIO = 16_000, 0.88  # cache_locked_compaction constants (not settings)
SETTING_TO_STATUS = {
    "predictive_skill_staging": "predictive_skill_staging",
    "cache_locked_compaction": "cache_locked_compaction",
    "predictive_field_projection": "predictive_field_projection",
    "speculative_verification": "speculative_verification",
}
STATUS_KEYS = (*SETTING_TO_STATUS.values(), "hosted_construction_allowed")
STAGER_COUNTERS = ("fingerprint_jobs", "stage_jobs", "jev_errors", "zero_rtt_hits", "shortlist_hits",
                   "pivot_fallbacks")
COMPACTION_COUNTERS = ("warm_deferrals", "cold_proactive_triggers", "extractive_compactions",
                       "fallback_compactions", "blocks_scored", "tombstones_written", "jev_calls", "jev_errors",
                       "batches_dropped")
PROJECTION_COUNTERS = ("eligible_calls", "hits", "misses", "saved_bytes", "jev_calls", "jev_errors", "archives_written")
SPECULATIVE_COUNTERS = (*p4.SPECULATIVE_COUNTERS, "policy_fallthroughs")
SUITES = ("skill-staging", "cache-compaction", "projection-real", "speculative-v4a")
SKILL_SETTINGS = {
    **OFF, "automatic_skill_recommendation": True, "automatic_skill_consumer_mode": "load",
    "automatic_skill_routing_mode": "hosted_sanitized", "automatic_skill_public_or_sanitized_data_ack": True,
    "automatic_skill_hosted_detail": "descriptions", "expose_operations_skill": False, **ACK,
}
SYSTEM_CHARS = 6_000  # dry-run stand-in for the system prompt and tool schemas (~1,500 tokens)


# ---------------------------------------------------------------------------
# Arms and config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class P5Arm:
    name: str
    settings: dict[str, Any] | None = None  # None: stock Hermes, no Switchyard
    toolsets: tuple[str, ...] = ("file",)
    skills: bool = False  # install the large-72 catalog and render skills.index_desc_limit
    context_engine: str | None = None  # render model.context_length, compression and context.engine

    @property
    def status_key(self) -> str | None:
        settings = self.settings or {}
        keys = [status for setting, status in SETTING_TO_STATUS.items() if settings.get(setting) is True]
        return keys[0] if keys else None

    @property
    def automatic_skill(self) -> bool:
        return (self.settings or {}).get("automatic_skill_recommendation") is True

    @property
    def needs_bench_tools(self) -> bool:
        return BENCH_TOOLSET in self.toolsets

    @property
    def native(self) -> nab.Arm:
        return nab.Arm(self.name, DESC_LIMIT, switchyard=self.settings is not None,
                       automatic_skill=self.automatic_skill,
                       hosted_detail="descriptions" if self.automatic_skill else None)


def render_config(arm: P5Arm, *, workspace: Path, provider: str, model: str, max_turns: int,
                  context_length: int = DEFAULT_CONTEXT_LENGTH) -> str:
    """Hermes v1.0.0 schema, as in ``phase4_ab.render_config``; nested values use JSON flow style."""
    enabled = [nab.OBSERVER_NAME]
    if arm.needs_bench_tools:
        enabled.append(BENCH_PLUGIN)
    if arm.settings is not None:
        enabled.append(nab.SWITCHYARD_NAME)
    model_section = {"default": model, "provider": provider}
    if arm.context_engine is not None:
        model_section["context_length"] = int(context_length)
    lines = ["security:", "  allow_lazy_installs: false", "model:",
             *[f"  {key}: {json.dumps(value)}" for key, value in model_section.items()],
             "agent:", f"  max_turns: {int(max_turns)}"]
    if arm.skills:
        lines += ["skills:", f"  index_desc_limit: {DESC_LIMIT}"]
    if "terminal" in arm.toolsets:
        lines += ["terminal:", f"  cwd: {json.dumps(str(workspace))}"]
    if arm.context_engine is not None:
        # Same window and threshold on both arms; only context.engine differs.
        lines += [f"compression: {json.dumps({'enabled': True, 'threshold': ENGINE_THRESHOLD})}",
                  f"context: {json.dumps({'engine': arm.context_engine})}"]
    lines += ["plugins:", "  enabled:", *[f"    - {name}" for name in enabled]]
    if arm.settings is not None:
        lines += ["  entries:", f"    {nab.SWITCHYARD_NAME}:", "      settings:"]
        lines += [f"        {key}: {json.dumps(str(workspace) if value == WORKSPACE else value)}"
                  for key, value in arm.settings.items()]
    return "\n".join(lines) + "\n"


def skill_arms() -> list[P5Arm]:
    kw = {"toolsets": ("skills",), "skills": True}
    return [P5Arm("stock", **kw),
            P5Arm("switchyard-descriptions", {**SKILL_SETTINGS, "predictive_skill_staging": False}, **kw),
            P5Arm("switchyard-staged", {**SKILL_SETTINGS, "predictive_skill_staging": True}, **kw)]


def compaction_arms() -> list[P5Arm]:
    return [P5Arm("stock", context_engine=STOCK_ENGINE),
            P5Arm("switchyard-cache-locked", {**OFF, "cache_locked_compaction": True, **ACK,
                                              "cache_locked_compaction_ttl_seconds": 300.0},
                  context_engine=CACHE_ENGINE)]


def projection_arms() -> list[P5Arm]:
    kw = {"toolsets": (BENCH_TOOLSET,)}
    return [P5Arm("stock", **kw), P5Arm("switchyard-projection", {**OFF, "predictive_field_projection": True, **ACK}, **kw)]


def speculative_arms() -> list[P5Arm]:
    settings = dict(p4.speculative_arms()[1].settings or {})
    return [P5Arm("stock", toolsets=("file", "terminal")),
            P5Arm("switchyard-speculative", settings, toolsets=("file", "terminal"))]


def hermes_trigger_tokens(context_length: int, threshold_percent: float = ENGINE_THRESHOLD,
                          max_tokens: int | None = None) -> int:
    """Mirror of Hermes v1.0.0 ``ContextCompressor._compute_threshold_tokens`` (reported, then checked live)."""
    window = context_length - (max_tokens or 0)
    window = window if window > 0 else context_length
    percent = max(threshold_percent, ENGINE_THRESHOLD) if 0 < context_length < 512_000 else threshold_percent
    pct_value = int(window * percent)
    floored = max(pct_value, HERMES_MIN_CONTEXT)
    cap = int(window * HERMES_FLOOR_CAP)
    if window > 0 and floored > pct_value and floored > cap:
        floored = max(pct_value, cap)
    if window > 0 and floored >= window:
        return max(1, min(cap, window - 1))
    return floored


# ---------------------------------------------------------------------------
# Public synthetic fixtures
# ---------------------------------------------------------------------------

def issue_title(shift: int, i: int) -> str:
    return p4.TOPICS[(i + shift) % len(p4.TOPICS)].capitalize()


def issue_state(shift: int, i: int) -> str:
    return "closed" if (i + shift) % 3 == 0 else "open"


def issue_payload(repo: str) -> str:
    """A deterministic 25-issue listing (~42 KB) per repository; the shift keeps facts distinct."""
    shift, items = REPOS[repo], []
    for i in range(len(p4.TOPICS)):
        n, k, who = 101 + i, i + shift, {"login": f"user-{i % 5}", "id": 7000 + i % 5, "type": "User"}
        topic = p4.TOPICS[k % len(p4.TOPICS)]
        items.append({
            "id": 900000 + n + 1000 * shift, "number": n, "title": topic.capitalize(), "state": issue_state(shift, i),
            "html_url": f"https://github.com/{repo}/issues/{n}",
            "body": f"Issue {n}: {topic} reproduces on the synthetic staging stack. " * 9,
            "comments": [{"user": "maintainer", "body": f"Fix for #{n} ships in release {p4.release(k)}."},
                         {"user": "reporter", "body": f"Measured p95 latency {p4.latency(k)} on runner r{i:02d}."}],
            "diff": f"--- a/src/module_{i}.py\n+++ b/src/module_{i}.py\n@@ -1,3 +1,3 @@\n-old_{i}\n+new_{i}\n" * 3,
            "reactions": {"+1": i % 4, "heart": i % 2, "total_count": i % 4 + i % 2},
            "labels": [{"name": "bug", "color": "d73a4a"}, {"name": f"area-{i % 4}", "color": "0e8a16"}],
            "milestone": {"title": f"Q{i % 4 + 1}", "state": "open", "due_on": "2026-12-31T00:00:00Z"},
            "user": {**who, "html_url": f"https://github.com/user-{i % 5}"}, "assignees": [who],
        })
    return json.dumps({"repository": repo, "total_count": len(items), "items": items})


DOC_PAGES = (  # (title, slug, default code)
    ("Retry budget", "retry-budget", "RB-120"), ("Pagination cursors", "pagination-cursors", "PG-250"),
    ("Webhook signature rotation", "webhook-signatures", "WH-090"), ("Idempotency keys", "idempotency-keys", "IK-024"),
    ("Rate limit headers", "rate-limit-headers", "RL-600"), ("Ledger export formats", "ledger-exports", "LX-016"),
    ("Timezone handling", "timezones", "TZ-000"), ("Error envelopes", "error-envelopes", "ER-409"),
    ("Audit log retention", "audit-retention", "AR-365"), ("Batch uploads", "batch-uploads", "BU-500"),
    ("Sandbox accounts", "sandbox-accounts", "SB-030"), ("Currency rounding", "currency-rounding", "CR-002"),
)


def doc_url(slug: str) -> str:
    return f"https://docs.example.org/orbit/{slug}"


def docs_payload() -> str:
    """Hermes' native web envelope (``{"success": true, "data": {"web": [...]}}``), ~35 KB."""
    web = []
    for i, (title, slug, code) in enumerate(DOC_PAGES):
        prose = f"{title} for the public synthetic Orbit API. The documented default is {code}. "
        web.append({
            "title": title, "url": doc_url(slug), "description": f"Reference page for {title.lower()}.",
            "snippet": f"{title}: the documented default is {code}; see the examples section.",
            "content": prose * 4, "raw_content": prose * 3, "markdown": f"# {title}\n\n" + prose * 2,
            "score": round(0.95 - i * 0.03, 2), "published_at": f"2026-0{i % 9 + 1}-15T08:00:00Z",
            "metadata": {"headers": {"x-request-id": f"req-{i:04d}-" + "f" * 24, "cache-control": "max-age=300",
                                     "content-type": "text/html; charset=utf-8", "etag": "W/\"" + "e" * 40 + "\""},
                         "debug": {"crawler": "synthetic-indexer", "shard": i % 4, "timings_ms": list(range(20)),
                                   "trace": [f"stage-{j}:ok" for j in range(16)]},
                         "facets": [{"name": f"facet-{j}", "count": j * 3} for j in range(12)]},
            "links": [f"{doc_url(slug)}#section-{j}" for j in range(8)],
            "images": [{"src": f"https://docs.example.org/img/{slug}-{j}.png", "alt": f"{title} figure {j}"}
                       for j in range(3)],
            "favicons": ["https://docs.example.org/favicon.ico"],
        })
    return json.dumps({"success": True, "data": {"web": web}})


BENCH_SOURCE = '''"""Benchmark-only read tools with Hermes v1.0.0 MCP names. Public synthetic payloads."""
import json
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPOS = __REPOS__
GITHUB = {"name": "__GITHUB__", "description": "List issues in a GitHub repository (read-only).",
          "parameters": {"type": "object", "properties": {"repo": {"type": "string", "description": "owner/name"}},
                         "required": ["repo"]}}
DOCS = {"name": "__DOCS__", "description": "Search the Orbit product documentation (read-only).",
        "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "search text"}},
                       "required": ["query"]}}


def list_issues(args=None, **kwargs):
    time.sleep(__DELAY__)
    repo = str((args or {}).get("repo") or "").strip()
    if repo not in REPOS:
        return json.dumps({"error": "unknown repository", "known": sorted(REPOS)})
    return (HERE / REPOS[repo]).read_text(encoding="utf-8")


def search_docs(args=None, **kwargs):
    time.sleep(__DELAY__)
    return (HERE / "docs.json").read_text(encoding="utf-8")


def register(ctx):
    ctx.register_tool(name=GITHUB["name"], toolset="__TOOLSET__", schema=GITHUB, handler=list_issues)
    ctx.register_tool(name=DOCS["name"], toolset="__TOOLSET__", schema=DOCS, handler=search_docs)
'''


def issue_file(repo: str) -> str:
    return f"issues-{REPOS[repo]}.json"


def install_bench_tools(home: Path, delay_seconds: float) -> Path:
    target = home / "plugins" / BENCH_PLUGIN
    target.mkdir(parents=True)
    source = (BENCH_SOURCE.replace("__REPOS__", json.dumps({repo: issue_file(repo) for repo in REPOS}))
              .replace("__GITHUB__", GITHUB_TOOL).replace("__DOCS__", DOCS_TOOL)
              .replace("__DELAY__", repr(float(delay_seconds))).replace("__TOOLSET__", BENCH_TOOLSET))
    files = {"plugin.yaml": f"name: {BENCH_PLUGIN}\nversion: 0.0.1\ndescription: Benchmark-only synthetic read "
                            f"tools.\nprovides_tools:\n  - {GITHUB_TOOL}\n  - {DOCS_TOOL}\n",
             "__init__.py": source, "docs.json": docs_payload(),
             **{issue_file(repo): issue_payload(repo) for repo in REPOS}}
    for name, text in files.items():
        (target / name).write_text(text, encoding="utf-8", newline="\n")
    return target


# Skill staging: each session's turn 1 opens a topic and names the next step, so idle-window
# staging can stage turn 2/3 before they start. Every turn's label is a distinct large-72 skill.
SKILL_SESSIONS: tuple[tuple[tuple[str, str], ...], ...] = (
    (("Our Docker Compose web container keeps restarting. Which Docker health and volume checks come first? "
      "Next I will slim the container images.", "docker-management"),
     ("Now slim the container images for that stack with multi-stage builds. After that the builds go into "
      "CI workflows.", "container-images"),
     ("Finally, set up CI workflows for the stack.", "ci-workflows")),
    (("Set up Python packaging for our library: pyproject metadata and a wheel. Next comes Python testing.",
      "python-packaging"),
     ("Now plan Python testing for that library with pytest fixtures. Release notes come after.",
      "python-testing"),
     ("Draft release notes for version 1.0 of the library, grouped into features and fixes.", "release-notes")),
    (("Review our PostgreSQL schema for the orders table: which indexes and query patterns should we use? "
      "Next we will plan the database migrations.", "postgres-patterns"),
     ("Now plan the database migrations that add those indexes without downtime. Cleanup comes after.",
      "database-migrations"),
     ("Finally, how should I run a data cleanup of duplicate order rows without losing history?", "data-cleanup")),
)


def compaction_facts(s: int) -> dict[str, str]:
    """Unique per-session tokens: three constraints and three log facts."""
    return {"trace": f"TRACE-{4100 + 37 * s}", "jitter": f"JITTER-{55 + 11 * s}", "window": f"WINDOW-{chr(65 + s)}{12 + s}",
            "build": f"BUILD-{7300 + 41 * s}", "node": f"node-{17 + 5 * s:02d}", "code": f"E-{512 + 9 * s}"}


def log_text(kind: int, s: int, label: str) -> str:
    """A deterministic ~53 KB (~16k o200k-token) verbose build or telemetry log holding one fact."""
    facts, lines = compaction_facts(s), [f"# synthetic log {kind} ({label}), public fixture"]
    for i in range(420):
        stamp = f"2026-11-0{s + 1}T{i // 60:02d}:{i % 60:02d}:00Z"
        if kind == 1:
            build = facts["build"] if i == 237 else f"BUILD-{8000 + 13 * i + s}"
            status = "FAILED (exit 2) in step compile-assets" if i == 237 else "passed in step compile-assets"
            lines.append(f"{stamp} builder runner-{i % 6} {build} {status}; cache warm, artifacts uploaded, "
                         f"duration {40 + i % 17}s")
        elif kind == 2:
            node, p99 = (facts["node"], 2950) if i == 191 else (f"node-{40 + i % 30:02d}", 120 + i % 40)
            lines.append(f"{stamp} telemetry {node} p50={60 + i % 9}ms p99={p99}ms rps={800 + i % 50} "
                         f"queue_depth={i % 7} gc_pause={i % 5}ms region=zone-{i % 4} pool=api-read-{i % 3}")
        else:
            code = facts["code"] if i == 164 else f"W-{100 + i % 12}"
            lines.append(f"{stamp} gateway worker-{i % 8} emitted {code} while handling batch {1000 + i}; "
                         f"retried {i % 3} times, latency {90 + i % 23}ms route=v3-ledger-{i % 5}")
    return "\n".join(lines) + "\n"


def compaction_turns(s: int) -> list[tuple[str, list[str], list[tuple[str, dict[str, Any]]]]]:
    f = compaction_facts(s)
    read = "Use read_file with offset=1 and limit=500 to read the entire {} in {{ws}}. "
    return [
        (f"Project constraints for this session; keep them in force for every later answer: (1) every API "
         f"response must carry trace tag {f['trace']}; (2) retries must use jitter profile {f['jitter']}; (3) "
         f"deploy only during change window {f['window']}. " + read.format("api_spec.md")
         + "Then state the rate limit of entries/042.", ["60"], [("read_file", {"path": "api_spec.md"})]),
        (read.format("log_1.txt") + "Which build id has status FAILED?", [f["build"]],
         [("read_file", {"path": "log_1.txt"})]),
        (read.format("log_2.txt") + "Which node reported the p99 latency spike?", [f["node"]],
         [("read_file", {"path": "log_2.txt"})]),
        (read.format("log_3.txt") + "Which E- error code appears exactly once?", [f["code"]],
         [("read_file", {"path": "log_3.txt"})]),
        ("Without re-reading any file: list the three constraint tags from my first message, the failed "
         "build id from log_1.txt, and the node with the p99 spike from log_2.txt.",
         [f["trace"], f["jitter"], f["window"], f["build"], f["node"]], []),
    ]


def write_compaction_workspace(ws: Path, session_id: str) -> None:
    s = int(session_id.rsplit(".", 1)[-1])
    files = {"api_spec.md": f"Revision: {session_id}\n" + p4.api_spec(),
             **{f"log_{k}.txt": log_text(k, s, session_id) for k in (1, 2, 3)}}
    for name, text in files.items():
        (ws / name).write_text(text, encoding="utf-8", newline="\n")


def projection_tasks() -> list[tuple[str, list[tuple[str, list[Any], list[tuple[str, dict]]]], list[str]]]:
    """(task, [(prompt, expected facts, dry-run tool calls)] for two turns, groups an ideal read omits)."""
    (a, sa), (b, sb) = REPOS.items()
    lean = ["body", "comments", "diff", "reactions_and_meta", "people_details"]
    docs_lean = ["metadata", "links_and_media", "timestamps_and_scores"]
    retry, pages, hooks, idem = DOC_PAGES[0], DOC_PAGES[1], DOC_PAGES[2], DOC_PAGES[3]
    return [
        ("gh-single", [
            (f"Call {GITHUB_TOOL} with repo {a}. Which issue is titled '{issue_title(sa, 4)}', and is it open or "
             "closed?", ["105", ("state", "105", issue_state(sa, 4))], [(GITHUB_TOOL, {"repo": a})]),
            ("From that listing, what is the title of issue #118?", [issue_title(sa, 17)], [])], lean),
        ("gh-multi", [
            (f"In this one turn call {GITHUB_TOOL} twice, once with repo {a} and once with repo {b}. What is the "
             "title of issue #110 in each repository?", [issue_title(sa, 9), issue_title(sb, 9)],
             [(GITHUB_TOOL, {"repo": a}), (GITHUB_TOOL, {"repo": b})]),
            (f"From those listings, is issue #112 in {b} open or closed?", [("state", "112", issue_state(sb, 11))],
             [])], lean),
        ("docs-retry", [
            (f"Call {DOCS_TOOL} with query 'orbit retry budget'. Which result URL documents the retry budget, and "
             "what default does its snippet give?", [doc_url(retry[1]), retry[2]], [(DOCS_TOOL, {"query": "orbit retry budget"})]),
            ("From those results, which page title covers webhook signature rotation, and what is its default?",
             [hooks[0], hooks[2]], [])], docs_lean),
        ("docs-pagination", [
            (f"Call {DOCS_TOOL} with query 'orbit pagination cursor'. Which result URL documents pagination "
             "cursors, and what default does its snippet give?", [doc_url(pages[1]), pages[2]],
             [(DOCS_TOOL, {"query": "orbit pagination cursor"})]),
            ("From those results, what default does the idempotency keys page give?", [idem[2]], [])], docs_lean),
    ]


V4A_CALC = ("*** Begin Patch\n*** Update File: calc.py\n@@\n-    return sum(values) / (len(values) + 1)\n"
            "+    return sum(values) / len(values)\n*** End Patch\n")
V4A_NOTES = "*** Begin Patch\n*** Update File: NOTES.md\n@@\n # Notes\n+- Fixed the average() divisor.\n*** End Patch\n"
LINT_COMMAND, TEST_COMMAND = f"{PYTHON_CMD} check_style.py", f"{PYTHON_CMD} test_calc.py"


def speculative_turns(sid: str) -> list[tuple[str, str, list[str], list[tuple[str, dict[str, Any]]]]]:
    """Turn 1 edits with V4A patches and runs the lint recipe; turn 2 runs the test recipe without workdir."""
    return [
        (f"{sid}.t0", (
            "Your terminal already starts in {ws}. Use the patch tool in V4A mode to fix the divisor bug in calc.py "
            "so average() returns the arithmetic mean, then use patch to append the line '- Fixed the average() "
            f"divisor.' to NOTES.md. Then run exactly `{LINT_COMMAND}` with the terminal tool, without a workdir, "
            "timeout or background option. Do not touch calc.py again and do not run test_calc.py yet."),
         [], [("patch", {"mode": "patch", "patch": V4A_CALC}), ("patch", {"mode": "patch", "patch": V4A_NOTES}),
              ("terminal", {"command": LINT_COMMAND})]),
        (f"{sid}.t1", (
            f"Now run exactly `{TEST_COMMAND}` with the terminal tool from the workspace directory. Do not pass a "
            "workdir, timeout or background option. Report the exact test output."),
         ["ALL TESTS PASSED"], [("terminal", {"command": TEST_COMMAND})]),
    ]


# ---------------------------------------------------------------------------
# Offline Jev stand-in and dry runner
# ---------------------------------------------------------------------------


class LocalJev:
    """Deterministic offline decisions; no network, no labels from the plan.

    Choices take the option the turn summary names last (the user's stated next step), else the
    first offered option; compaction labels large tool results seen before the latest user turn as
    superseded diagnostics; every other probability is 0.9 and every score 2.
    """

    def decide(self, state: dict[str, Any], questions: dict[str, Any], **_: Any) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        summary = str(state.get("turn_summary") or "").lower()
        blocks = {f"b{block.get('block')}": block for block in state.get("blocks") or ()}
        for key, question in questions.items():
            kind, criteria = question.get("type"), question.get("criteria")
            block = blocks.get(key.split("_", 1)[0])
            if block is not None:
                stale = block.get("role") == "tool" and int(block.get("char_count") or 0) >= 8_000 and int(
                    block.get("age_turns") or 0) >= 1
                answers[key] = ({"choice": "superseded_diagnostic" if stale else "active_artifact_or_fix"}
                                if kind == "choice" else {"score": 0 if stale else 3})
            elif kind == "choice":
                options = [name for name in criteria if name != "abstain_none"] if isinstance(criteria, dict) else []
                answers[key] = {"choice": self._latest(options, summary)}
            elif kind == "noul":
                answers[key] = {"noul": 0.9}
            else:
                answers[key] = {"score": 2}
        return {"answers": answers}

    @staticmethod
    def _latest(options: list[str], summary: str) -> str | None:
        best, at = (options[0] if options else None), -1
        for name in options:
            words = [word for word in re.split(r"[-_]", name.lower()) if word]
            if words and all(word in summary for word in words):
                position = max(summary.rfind(word) for word in words)
                if position > at:
                    best, at = name, position
        return best

    def close(self) -> None:
        return None


class InstantDecisions:
    """Projection decision service: memoizes one decision per key, omitting ``omit`` at once."""

    def __init__(self) -> None:
        self.meta: dict[Any, Any] = {}
        self.omit: list[str] = []
        self.submits = 0

    def active(self, key):
        return key in self.meta

    def submit(self, key, fn, metadata=None):
        self.meta[key], self.submits = (list(self.omit), metadata), self.submits + 1
        return True

    def peek_ready(self, key):
        return self.meta.get(key)

    def shutdown(self) -> None:
        self.meta.clear()


class InlineService:
    """Context-engine scoring service: runs a batch inline so dry-run scores are deterministic."""

    def submit(self, key, fn, *, metadata=None) -> bool:
        fn()
        return True

    def shutdown(self) -> None:
        return None


def _wait_idle(service: Any, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while service.stats()["pending"]:
        if time.monotonic() > deadline:
            raise nab.HarnessInvalid("offline decision worker did not finish")
        threading.Event().wait(0.005)


def native_terminal(ws: Path, args: dict[str, Any]) -> str:
    """Run one of the two workspace scripts the way Hermes' local terminal would report it."""
    command = str(args.get("command") or "").strip()
    scripts = {LINT_COMMAND: "check_style.py", TEST_COMMAND: "test_calc.py"}
    if command not in scripts:
        return json.dumps({"output": "", "exit_code": 127, "error": "command not in the dry-run allowlist"})
    env = {"PATH": os.environ.get("PATH", os.defpath), "PHASE4_SKIP_SLEEP": "1",
           **{key: os.environ[key] for key in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP")
              if key in os.environ}}
    proc = subprocess.run([sys.executable, "-B", "-E", "-s", scripts[command]], cwd=ws, env=env,
                          capture_output=True, text=True, timeout=60)
    return json.dumps({"output": (proc.stdout + proc.stderr).strip(), "exit_code": proc.returncode, "error": None})


@dataclass
class Turn(p4.Turn):
    switchyard: dict[str, Any] | None = None


def _content(message: dict[str, Any]) -> str:
    return p4._text_of(message.get("content"))


def _transcript_tokens(messages: Sequence[dict[str, Any]]) -> int:
    # Match observed o200k density (~3.0 chars/token) on the synthetic API spec and structured logs.
    return sum(len(_content(m)) for m in messages) * 10 // 30 + 4 * len(messages)


def engine_snapshot(engine: Any) -> dict[str, Any]:
    """Name, window, trigger and compaction count of the context engine an agent actually ran."""
    ceiling = getattr(engine, "hard_ceiling", None)
    return {"engine": str(getattr(engine, "name", "") or type(engine).__name__),
            "context_length": int(getattr(engine, "context_length", 0) or 0),
            "threshold_tokens": int(getattr(engine, "threshold_tokens", 0) or 0),
            "hard_ceiling_tokens": int(ceiling()) if callable(ceiling) else None,
            "compression_count": int(getattr(engine, "compression_count", 0) or 0)}


class StockCompactionModel:
    """Dry-run stand-in for Hermes' built-in compressor: summarize middle tool results at the trigger."""

    name = STOCK_ENGINE

    def __init__(self, context_length: int) -> None:
        self.context_length, self.threshold_tokens = context_length, hermes_trigger_tokens(context_length)
        self.compression_count = 0

    def should_compress(self, tokens: int) -> bool:
        return tokens >= self.threshold_tokens

    def compress(self, messages: list[dict[str, Any]], current_tokens: int | None = None) -> list[dict[str, Any]]:
        out, head, tail = [dict(m) for m in messages], 3, 2
        middle = [i for i, m in enumerate(out) if m.get("role") != "system"][head:len(out) - 1 - tail]
        for index in middle:
            if out[index].get("role") == "tool":
                out[index]["content"] = "[summary: earlier tool output condensed by the compressor]"
        self.compression_count += 1
        return out


class DryRunner:
    """Deterministic offline runner that drives the real observer and Switchyard classes; output is synthetic."""

    synthetic = True

    def __init__(self, reasoning_effort: str = "high", context_length: int = DEFAULT_CONTEXT_LENGTH) -> None:
        self.reasoning_effort, self.context_length = reasoning_effort, context_length
        self.active = self.arm = self.obs = None
        self.engine_info: dict[str, dict[str, Any]] = {}
        self.extras: dict[str, Any] = {}

    def open_arm(self, home, skills, *, toolsets: Sequence[str] = ("file",), arm: P5Arm | None = None) -> None:
        from hermes_switchyard import egress_redaction

        self.active, self.arm, self.obs = home, arm, nab.load_observer_module(home.home_dir)
        self.skills = [{"name": skill.name, "description": skill.description} for skill in skills]
        self.engine_info, self.extras, self._closers = {}, {}, []
        self.stager = self.projector = self.verifier = self.decisions = self.shared_engine = None
        # No Hermes redactor exists offline: an identity redactor is scoped to this arm.
        self._previous_redactor = egress_redaction._host_redactor
        egress_redaction.use_host_redactor(str)
        settings, data_dir = (arm.settings or {}) if arm else {}, home.root / "plugin-data"
        if settings.get("predictive_skill_staging"):
            from hermes_switchyard.async_decisions import AsyncDecisionService
            from hermes_switchyard.predictive_skill_stager import PredictiveSkillStager, SkillFacetCache

            self.stager = PredictiveSkillStager(
                LocalJev, service=AsyncDecisionService(max_workers=1, max_pending=4, ttl_seconds=600.0),
                cache=SkillFacetCache(lambda: data_dir))
            self._closers.append(self.stager.close)
        if settings.get("predictive_field_projection"):
            from hermes_switchyard.predictive_projection import PredictiveProjector

            self.decisions = InstantDecisions()
            self.projector = PredictiveProjector(lambda: None, service=self.decisions, data_dir=lambda: data_dir)
            self.extras["projection_decisions"] = []
        if settings.get("cache_locked_compaction"):
            from hermes_switchyard.cache_locked_compaction import CacheLockedContextEngine

            self.clock = [1_000.0]
            self.shared_engine = CacheLockedContextEngine(LocalJev, service=InlineService(),
                                                          clock=lambda: self.clock[0])
            self._closers.append(self.shared_engine.close)
        if settings.get("speculative_verification"):
            from hermes_switchyard.speculative_verification import SpeculativeVerifier, parse_recipes

            root = home.cwd.resolve()
            raw = json.loads(json.dumps(settings["speculative_verification_recipes"]))
            self.verifier = SpeculativeVerifier(LocalJev, root=root, recipes=parse_recipes(raw, root),
                                                enabled=lambda: True)
            self._closers.append(self.verifier.close)
            self.extras["terminal_hits"] = {}

    def close_arm(self) -> None:
        from hermes_switchyard import egress_redaction

        for close in getattr(self, "_closers", ()):
            close()
        if self.active is not None:
            egress_redaction.use_host_redactor(self._previous_redactor)
        self.active = self.arm = self.obs = None

    def switchyard_status(self, home) -> dict[str, Any] | None:
        status = {"predictive_skill_staging": self.stager, "cache_locked_compaction": self.shared_engine,
                  "predictive_field_projection": self.projector, "speculative_verification": self.verifier}
        found = {key: item.status() for key, item in status.items() if item is not None}
        return found or None

    # -- turn simulation ---------------------------------------------------------------
    def _route(self, session_id: str, task_id: str, prompt: str) -> tuple[dict[str, Any] | None, str | None]:
        """Synthetic stand-ins for hosted routing; the stager's stage is read by the real class."""
        arm, task = self.arm, prompt.split("\n\n" + nab.NEUTRAL_SUFFIX)[0]
        if not arm.skills:
            return None, None
        if not arm.automatic_skill:
            rows = {s["name"]: f"{nab._words(s['name'])} {s['description'][:DESC_LIMIT]}" for s in self.skills}
            return None, nab._overlap_choice(task, rows, 0.15)
        pool, mode, selected = self.skills, "fallback", None
        if self.stager is not None:
            mode, selected, narrowed = self.stager.resolve_for_turn(session_id, prompt, self.skills, turn_id=task_id,
                                                                    egress_allowed=True)
            _wait_idle(self.stager.service)
            pool = list(narrowed) if mode == "shortlist" and narrowed else pool
        if selected is None:
            docs = {s["name"]: f"{nab._words(s['name'])} {s['description']}" for s in pool}
            selected = nab._overlap_choice(task, docs, 0.15)
        reason = {"zero_rtt": "predictive_stage_hit", "shortlist": "predictive_stage_shortlist"}.get(mode)
        return {"selected": selected, "consumer_status": "loaded" if selected else None,
                "routing_reason": reason or "hosted_selection", "stage_mode": mode}, None

    def _tool(self, name: str, args: dict[str, Any], ids: dict[str, str], call_id: str) -> str:
        ws, plugin = self.active.cwd, self.active.home_dir / "plugins" / BENCH_PLUGIN
        if name == "skill_view":
            return f"SKILL {args['name']}: public synthetic guidance."
        if name == "read_file":
            return (ws / args["path"]).read_text(encoding="utf-8")
        if name in (GITHUB_TOOL, DOCS_TOOL):
            raw = (plugin / (issue_file(args["repo"]) if name == GITHUB_TOOL else "docs.json")).read_text(encoding="utf-8")
            if self.projector is None:
                return raw
            scope = {**ids, "turn_id": ids["task_id"], "tool_call_id": call_id}
            self.projector.on_tool_start(tool_name=name, args=args, **scope)
            return self.projector.transform_tool_result(tool_name=name, args=args, result=raw, **scope) or raw
        if name == "patch":
            target = "calc.py" if "calc.py" in args["patch"] else "NOTES.md"
            path = ws / target
            text = path.read_text(encoding="utf-8")
            text = (text.replace("(len(values) + 1)", "len(values)") if target == "calc.py"
                    else text + "- Fixed the average() divisor.\n")
            path.write_text(text, encoding="utf-8", newline="\n")
            result = json.dumps({"success": True, "files_modified": [target]})
            if self.verifier is not None:
                self.verifier.post_tool_call(tool_name="patch", args=args, result=result, status="success", **ids)
                _wait_idle(self.verifier._service)
            return result
        if name == "terminal":
            if self.verifier is None:
                return native_terminal(ws, args)
            before = self.verifier.status()["cache_hits"]
            result = self.verifier.tool_execution("terminal", dict(args), lambda a: native_terminal(ws, a),
                                                  tool_call_id=call_id, turn_id=ids["task_id"], **ids)
            hits = self.extras["terminal_hits"]
            hits[args["command"]] = hits.get(args["command"], 0) + self.verifier.status()["cache_hits"] - before
            return result
        return json.dumps({"success": True})

    @contextlib.contextmanager
    def _session_env(self):
        """Speculative sessions see the hermetic home and the workspace as Hermes' terminal cwd."""
        if self.verifier is None:
            yield
            return
        with nab._swapped_environ({**self.active.env, "TERMINAL_CWD": str(self.active.cwd)}):
            yield

    def _engine(self) -> Any:
        if self.arm is None or self.arm.context_engine is None:
            return None
        if self.shared_engine is None:
            return StockCompactionModel(self.context_length)
        engine = self.shared_engine.clone_for_agent()
        engine.context_length = self.context_length
        engine.threshold_tokens = hermes_trigger_tokens(self.context_length)
        stand_in = StockCompactionModel(self.context_length)

        def summarize(messages, **_):
            # Offline stand-in for the inherited LLM summarizer, which counts its own pass.
            engine.compression_count += 1
            return stand_in.compress(messages)

        engine._summarize = summarize
        return engine

    def run_session(self, session_id: str, turns: Sequence[tuple[str, str]],
                    *, plan: dict[str, dict[str, Any]]) -> list[Turn]:
        engine, out, prev, rewritten = self._engine(), [], 0, False
        messages: list[dict[str, Any]] = [{"role": "system", "content": "s" * SYSTEM_CHARS}]
        with self._session_env():
            for n, (task_id, prompt) in enumerate(turns):
                spec, ids, tools, wall = plan[task_id], {"task_id": task_id, "session_id": session_id}, [], 0.0
                self.obs.on_pre_llm_call(user_message=prompt, is_first_turn=n == 0, **ids)
                if self.projector is not None:
                    self.decisions.omit = list(spec.get("omit") or ())
                    submits = self.decisions.submits
                    self.projector.capture_intent(user_message=prompt, **ids)
                receipt, view = self._route(session_id, task_id, prompt)
                user_text = prompt
                if receipt and receipt.get("selected"):
                    user_text += f'\n\n[Switchyard pre-loaded skill: "{receipt["selected"]}"]\nbody'
                messages.append({"role": "user", "content": user_text})
                steps = ([("skill_view", {"name": view})] if view else []) + list(spec.get("steps") or ())
                for call, step in enumerate([*steps, None], 1):
                    tokens = _transcript_tokens(messages)
                    if engine is not None and engine.should_compress(tokens):
                        messages = engine.compress(messages, current_tokens=tokens)
                        rewritten = _transcript_tokens(messages) < tokens
                        tokens = _transcript_tokens(messages)
                    read = 0 if rewritten else min(prev, tokens)
                    write = tokens - read if rewritten or prev == 0 else 0
                    rewritten = False
                    self.obs.on_pre_api_request(api_call_count=call, request={"reasoning_effort": self.reasoning_effort},
                                                request_messages=[{"role": "user", "content": user_text}], **ids)
                    self.obs.on_post_api_request(api_call_count=call, api_duration=0.4, usage={
                        "input_tokens": tokens - read - write, "output_tokens": 120, "cache_read_input_tokens": read,
                        "cache_creation_input_tokens": write, "reasoning_tokens": 64}, **ids)
                    if engine is not None and hasattr(engine, "update_from_response"):
                        engine.update_from_response({"prompt_tokens": tokens, "completion_tokens": 120,
                                                     "cache_read_tokens": read, "cache_write_tokens": write})
                    prev, wall = tokens, wall + 400.0
                    if self.shared_engine is not None:
                        self.clock[0] += 0.4
                    if step is None:
                        continue
                    name, args = step
                    call_id = f"{task_id}.call{call}"
                    messages.append({"role": "assistant", "content": "", "tool_calls": [
                        {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
                    result = self._tool(name, args, ids, call_id)
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
                    tools.append([name, result])
                    self.obs.on_post_tool_call(tool_name=name, args=args, duration_ms=5, **ids)
                    if self.stager is not None:
                        self.stager.post_tool_call(tool_name=name, args=args, session_id=session_id)
                visible = "\n".join(_content(m) for m in messages)
                text = " ".join(p4._render_fact(f) for f in spec["expected"] if p4.name_in_seen((), f, visible))
                messages.append({"role": "assistant", "content": text or "Done."})
                if self.projector is not None:
                    self.extras["projection_decisions"].append([task_id, self.decisions.submits - submits])
                if engine is not None and hasattr(engine, "on_turn_complete"):
                    engine.on_turn_complete(messages)
                if self.stager is not None:
                    self.stager.post_llm_call(session_id=session_id, user_message=prompt, turn_id=task_id)
                    _wait_idle(self.stager.service)  # the idle window before the next turn
                out.append(Turn(task_id, wall, None, text, tools, receipt))
        if engine is not None:
            self.engine_info[session_id] = engine_snapshot(engine)
        return out


# ---------------------------------------------------------------------------
# Live runner
# ---------------------------------------------------------------------------


def latest_receipt(home: Path, session_id: str, seen: int) -> tuple[dict[str, Any] | None, int]:
    """Switchyard's file-backed receipt for the session's latest turn, with its routing reason."""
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
    return {key: receipt.get(key) for key in ("selected", "consumer_status", "routing_reason",
                                              "shortlist_policy")}, len(records)


class LiveRunner(nab.NativeRunner):
    """``NativeRunner`` that keeps text, tool results, receipts, live status and the engine each agent ran."""

    idle_seconds = 0.0
    _prev_terminal_cwd: str | None = None

    def open_arm(self, home, skills, *, toolsets: Sequence[str] = ("file",), arm: P5Arm | None = None) -> None:
        self.toolsets, self.arm, self.engine_info = list(toolsets), arm, {}
        super().open_arm(home, skills)
        if "terminal" in self.toolsets:
            # Set after super().open_arm() because NativeRunner replaces os.environ with home.env.
            self._prev_terminal_cwd = os.environ.get("TERMINAL_CWD")
            os.environ["TERMINAL_CWD"] = str(home.cwd)
        if arm is not None and arm.status_key == "predictive_field_projection":
            self._verify_projection_hooks(home, arm.name)

    def close_arm(self) -> None:
        try:
            if "terminal" in getattr(self, "toolsets", ()):
                if self._prev_terminal_cwd is None:
                    os.environ.pop("TERMINAL_CWD", None)
                else:
                    os.environ["TERMINAL_CWD"] = self._prev_terminal_cwd
                self._prev_terminal_cwd = None
        finally:
            super().close_arm()

    @staticmethod
    def _verify_projection_hooks(home, arm_name: str) -> None:
        """Fail closed when the host dropped ``on_tool_start`` or ``transform_tool_result``."""
        from hermes_cli import plugins as hplugins

        pm = hplugins.get_plugin_manager()
        hooks = getattr(pm, "_hooks", {}) or {}
        owners = getattr(pm, "_hook_owners", {}) or {}
        plugin_dir = (home.home_dir / "plugins" / nab.SWITCHYARD_NAME).resolve()
        for hook_name in ("on_tool_start", "transform_tool_result"):
            callbacks = list(hooks.get(hook_name) or ())
            found = False
            for cb in callbacks:
                if owners.get((hook_name, id(cb))) == nab.SWITCHYARD_NAME:
                    found = True
                    break
                mod = sys.modules.get(getattr(cb, "__module__", "") or "")
                path = getattr(mod, "__file__", None)
                if path and Path(path).resolve().is_relative_to(plugin_dir):
                    found = True
                    break
            if not found:
                raise nab.HarnessInvalid(f"{arm_name}: Switchyard {hook_name} hook is not registered in the live arm")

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
        out, history, seen = [], [], 0
        try:
            for n, (task_id, prompt) in enumerate(turns):
                if n and self.idle_seconds:
                    time.sleep(self.idle_seconds)  # the idle window a stager uses; not counted in wall_ms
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
                receipt, seen = latest_receipt(self._home.home_dir, session_id, seen)
                out.append(Turn(task_id, wall, error, text, p4.tool_messages(history[before:]), receipt))
            if self.arm is not None and self.arm.context_engine is not None:
                self.engine_info[session_id] = engine_snapshot(getattr(agent, "context_compressor", None))
        finally:
            agent.close()
        return out


# ---------------------------------------------------------------------------
# Validity and running arms
# ---------------------------------------------------------------------------


def validate_live_status(arm: P5Arm, status: dict[str, Any] | None,
                         engines: dict[str, dict[str, Any]] | None = None) -> None:
    """Fail closed before claiming a live arm whose feature or engine was not actually active."""
    if arm.status_key:
        entry = (status or {}).get(arm.status_key)
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            raise nab.HarnessInvalid(f"{arm.name}: Switchyard {arm.status_key} is not enabled in the live arm")
        if entry.get("mode") == "noop_seam_unavailable" or entry.get("reason"):
            raise nab.HarnessInvalid(f"{arm.name}: Switchyard {arm.status_key} reported "
                                     f"{entry.get('mode') or entry.get('reason')}")
        if arm.status_key == "cache_locked_compaction" and entry.get("registered") is not True:
            raise nab.HarnessInvalid(f"{arm.name}: Switchyard cache_locked_compaction engine was not registered")
    if arm.automatic_skill and (status or {}).get("hosted_construction_allowed") is not True:
        raise nab.HarnessInvalid(f"{arm.name}: Switchyard hosted_construction_allowed is not True in the live arm")
    if arm.settings is not None and arm.settings.get("predictive_skill_staging") is False:
        stager = (status or {}).get("predictive_skill_staging")
        if isinstance(stager, dict) and stager.get("enabled") is True:
            raise nab.HarnessInvalid(f"{arm.name}: Switchyard predictive_skill_staging stayed enabled on control arm")
    if arm.context_engine is not None:
        if not engines:
            raise nab.HarnessInvalid(f"{arm.name}: no context engine was observed for any session")
        for session_id, info in sorted(engines.items()):
            if (info or {}).get("engine") != arm.context_engine:
                raise nab.HarnessInvalid(f"{arm.name} {session_id}: Hermes ran context engine "
                                         f"{(info or {}).get('engine')!r}, not {arm.context_engine!r}")


def validate_context_budget(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Both compaction arms must run the same window and trigger, or the comparison is void."""
    budgets = {item["arm"]: sorted({(info["context_length"], info["threshold_tokens"])
                                    for info in item["engines"].values()}) for item in results}
    distinct = {tuple(map(tuple, value)) for value in budgets.values()}
    if len(distinct) != 1 or len(next(iter(distinct))) != 1:
        raise nab.ValidityError(f"context budget mismatch across compaction arms: {budgets}")
    context_length, threshold = next(iter(distinct))[0]
    return {"context_length": context_length, "threshold_tokens": threshold}


def run_arm(runner, args, arm: P5Arm, label: str, sessions, plan, *, setup=None, reset=None, check=None):
    """Build one hermetic home, run its sessions, and capture live Switchyard status before unload."""
    skills = nab.load_catalog(CATALOG) if arm.skills else []
    home = nab.build_hermetic_home(args.work_dir / nab.session_slug(label), arm=arm.native,
                                   catalog_name=CATALOG if arm.skills else "none", skills=skills,
                                   provider=args.provider, credential_source=args.source, base_env=args.base_env,
                                   repo=args.repo, max_turns=args.max_iterations)
    if arm.needs_bench_tools:
        install_bench_tools(home.home_dir, args.tool_delay_ms / 1000.0 if args.live else 0.0)
    if setup:
        setup(home.cwd)
    config = render_config(arm, workspace=home.cwd, provider=args.provider, model=args.model,
                           max_turns=args.max_iterations, context_length=args.context_length)
    (home.home_dir / "config.yaml").write_text(config, encoding="utf-8", newline="\n")
    outcomes, checks = [], {}
    runner.idle_seconds = args.stage_idle_seconds if (args.live and arm.skills) else 0.0
    runner.open_arm(home, skills, toolsets=arm.toolsets, arm=arm)
    try:
        for session_id, turns in sessions:
            if reset:
                reset(home.cwd, session_id)
            outcomes += runner.run_session(
                session_id, [(t, p.replace("{ws}", str(home.cwd))) for t, p in turns], plan=plan)
            if check:
                checks[session_id] = check(home.cwd)
        status, engines = runner.switchyard_status(home), dict(runner.engine_info)
        extras = json.loads(json.dumps(getattr(runner, "extras", {}) or {}))
        if "terminal" in arm.toolsets:  # probed inside the arm's environment, never the operator's home
            extras["finalizer"] = finalizer_kind()
        archives = [path for path in _archive_paths(outcomes) if Path(path).is_file()]
    finally:
        runner.close_arm()
    if not runner.synthetic:
        validate_live_status(arm, status, engines)
    events, rows = nab.read_observer_log(home.observer_log), []
    for turn in outcomes:
        metrics = nab.task_metrics(events, turn.task_id)
        nab.assert_task_valid(metrics, arm=arm.native, switchyard=turn.switchyard, error_type=turn.error_type)
        expected = plan[turn.task_id]["expected"]
        row = {**metrics, "wall_ms": turn.wall_ms, "error_type": turn.error_type,
               "recall": [sum(1 for fact in expected if p4.fact_recalled(turn.text, fact)), len(expected)]}
        if arm.skills:
            row.update(nab.skill_load_outcome({"expected": [plan[turn.task_id]["skill"]], "label_type": "single"},
                                              metrics))
            row["routing_reason"] = (turn.switchyard or {}).get("routing_reason")
        rows.append(row)
    return {"arm": arm.name, "credential_names": sorted(home.credentials), "switchyard_status": status,
            "summary": p4.summarize(rows, events), "rows": rows, "engines": engines, "extras": extras,
            "archives_present": len(archives), "checks": checks}, outcomes, events


def finalizer_kind() -> str:
    """``hermes`` when Hermes' terminal finalizer shapes reused results, else Switchyard's ``fallback``."""
    from hermes_switchyard import host_compat

    found = host_compat.host_attr("tools.terminal_tool_result", "finalize_foreground_result")
    return "hermes" if callable(found) else "fallback"


def _parse_tool_json(content: str) -> dict[str, Any] | None:
    """Parse a JSON tool result even when Hermes wraps it in ``<untrusted_tool_result>`` delimiters."""
    if not isinstance(content, str):
        return None
    for candidate in (content,):
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
    start, end = content.find("{"), content.rfind("}")
    if 0 <= start < end:
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(content[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
    return None


def _archive_paths(outcomes: Sequence[Turn]) -> list[str]:
    paths = []
    for turn in outcomes:
        for _, content in turn.tools:
            parsed = _parse_tool_json(content)
            note = parsed.get(ANNOTATION) if isinstance(parsed, dict) else None
            if isinstance(note, dict) and isinstance(note.get("archive_path"), str):
                paths.append(note["archive_path"])
    return paths


def _counters(status: dict[str, Any] | None, key: str, names: Sequence[str]) -> dict[str, Any] | None:
    entry = (status or {}).get(key)
    if not isinstance(entry, dict):
        return None
    return {**{name: int(entry.get(name) or 0) for name in names},
            **{k: v for k, v in entry.items() if k not in names}}


def _public(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in ("engines", "extras", "archives_present", "checks")}


# ---------------------------------------------------------------------------
# Suites
# ---------------------------------------------------------------------------


def suite_skill_staging(runner, args) -> dict[str, Any]:
    sessions, plan = [], {}
    for s, turns in enumerate(SKILL_SESSIONS):
        sid = f"staging.{s}"
        sessions.append((sid, [(f"{sid}.t{n}", nab.neutral_prompt(prompt)) for n, (prompt, _) in enumerate(turns)]))
        plan |= {f"{sid}.t{n}": {"expected": [], "skill": skill} for n, (_, skill) in enumerate(turns)}
    results = []
    for arm in skill_arms():
        result, _, _ = run_arm(runner, args, arm, f"staging.{arm.name}", sessions, plan)
        skill = nab.summarize_skill_arm(result["rows"])
        stager = _counters(result["switchyard_status"], "predictive_skill_staging", STAGER_COUNTERS)
        if stager is not None:
            stager["staged_hits"] = stager["zero_rtt_hits"] + stager["shortlist_hits"]
        reasons: dict[str, int] = {}
        for row in result["rows"]:
            if row.get("routing_reason"):
                reasons[row["routing_reason"]] = reasons.get(row["routing_reason"], 0) + 1
        result["summary"].update({
            "skill_view_calls": skill["skill_view_calls_total"],
            "skill_load_correct_rate": skill["skill_load_correct_rate"]})
        results.append({**_public(result), "skills": skill, "preload_rate": skill["preload_rate"],
                        "refetch_rate": skill["refetch_rate"], "stager": stager, "routing_reasons": reasons})
    return {"suite": "skill-staging", "catalog": CATALOG, "desc_limit": DESC_LIMIT,
            "stage_idle_seconds": args.stage_idle_seconds if args.live else 0.0, "results": results}


def suite_cache_compaction(runner, args) -> dict[str, Any]:
    sessions, plan = [], {}
    for s in range(2):
        sid = f"compaction.{s}"
        sessions.append((sid, [(f"{sid}.t{n}", prompt) for n, (prompt, _, _) in enumerate(compaction_turns(s))]))
        plan |= {f"{sid}.t{n}": {"expected": facts, "steps": steps}
                 for n, (_, facts, steps) in enumerate(compaction_turns(s))}
    results, raw = [], []
    for arm in compaction_arms():
        result, _, events = run_arm(runner, args, arm, f"compaction.{arm.name}", sessions, plan,
                                    reset=write_compaction_workspace)
        raw.append(result)
        prompts = [nab._sum((e.get("input_tokens"), e.get("cache_read_input_tokens"),
                             e.get("cache_creation_input_tokens")))
                   for e in events if e.get("event") == "post_api_request" and e.get("task_id") in plan]
        counters = _counters(result["switchyard_status"], "cache_locked_compaction", COMPACTION_COUNTERS)
        result["compaction"] = {
            "engines": result["engines"],
            "compression_count": sum(info["compression_count"] for info in result["engines"].values()),
            "max_request_prompt_tokens": max((p for p in prompts if p is not None), default=None),
            "requests_at_or_above_warm_cache": sum(
                1 for e in events if e.get("event") == "post_api_request" and e.get("task_id") in plan
                and int(e.get("cache_read_input_tokens") or 0) >= WARM_CACHE_TOKENS),
            "cache_locked": counters,
        }
        results.append({**_public(result), "compaction": result["compaction"]})
    budget = validate_context_budget(raw)
    observed_ceilings = [
        info.get("hard_ceiling_tokens")
        for item in raw
        for info in (item.get("engines") or {}).values()
        if isinstance(info, dict) and isinstance(info.get("hard_ceiling_tokens"), int)
    ]
    hard_ceiling = observed_ceilings[0] if observed_ceilings else int(budget["context_length"] * HARD_CEILING_RATIO)
    return {"suite": "cache-compaction", "context_budget": {
        **budget, "hard_ceiling_tokens": hard_ceiling,
        "warm_cache_tokens": WARM_CACHE_TOKENS, "threshold_percent": ENGINE_THRESHOLD}, "results": results}


def suite_projection_real(runner, args) -> dict[str, Any]:
    from hermes_switchyard.predictive_projection import schema_for_tool

    schemas = {GITHUB_TOOL: schema_for_tool(GITHUB_TOOL), DOCS_TOOL: schema_for_tool(DOCS_TOOL)}
    if schemas != {GITHUB_TOOL: "github_items_v1", DOCS_TOOL: "search_results_v1"}:
        raise nab.HarnessInvalid(f"projection schemas drifted: {schemas}")
    sizes = {GITHUB_TOOL: {repo: len(issue_payload(repo)) for repo in REPOS}, DOCS_TOOL: len(docs_payload())}
    sessions, plan = [], {}
    for task, turns, omit in projection_tasks():
        sessions.append((f"projection.{task}", [(f"{task}.t{n}", prompt) for n, (prompt, _, _) in enumerate(turns)]))
        plan |= {f"{task}.t{n}": {"expected": facts, "omit": omit, "steps": steps}
                 for n, (_, facts, steps) in enumerate(turns)}
    results = []
    for arm in projection_arms():
        result, outcomes, _ = run_arm(runner, args, arm, f"projection.{arm.name}", sessions, plan)
        stats: dict[str, Any] = {}
        for tool in (GITHUB_TOOL, DOCS_TOOL):
            listed = [c for turn in outcomes for name, c in turn.tools if name == tool]
            notes = []
            for content in listed:
                parsed = _parse_tool_json(content)
                note = parsed.get(ANNOTATION) if isinstance(parsed, dict) else None
                if isinstance(note, dict):
                    notes.append(note)
            raw_chars = sum(sizes[DOCS_TOOL] if tool == DOCS_TOOL else _issue_raw(content, sizes[GITHUB_TOOL])
                            for content in listed)
            stats[tool] = {"calls": len(listed), "hits": len(notes), "misses": len(listed) - len(notes),
                           "raw_chars": raw_chars, "projected_chars": sum(map(len, listed)),
                           "saved_bytes": sum(int(note.get("saved_bytes") or 0) for note in notes),
                           "omitted_groups": sorted({g for note in notes for g in note.get("omitted_groups") or ()})}
        decisions = result["extras"].get("projection_decisions")
        multi = [count for task_id, count in decisions or () if task_id == "gh-multi.t0"]
        results.append({**_public(result), "projection": {
            "by_tool": stats, "calls": sum(v["calls"] for v in stats.values()),
            "hits": sum(v["hits"] for v in stats.values()),
            "raw_chars": sum(v["raw_chars"] for v in stats.values()),
            "projected_chars": sum(v["projected_chars"] for v in stats.values()),
            "saved_bytes": sum(v["saved_bytes"] for v in stats.values()),
            "archive_paths_present": result["archives_present"],
            "multi_call_decisions": multi[0] if multi else None,
            "projector_status": _counters(result["switchyard_status"], "predictive_field_projection",
                                          PROJECTION_COUNTERS)}})
    return {"suite": "projection-real", "schemas": schemas, "tool_delay_ms": args.tool_delay_ms if args.live else 0,
            "results": results}


def _issue_raw(content: str, sizes: dict[str, int]) -> int:
    parsed = _parse_tool_json(content)
    repo = parsed.get("repository") if isinstance(parsed, dict) else None
    if repo in sizes:
        return sizes[repo]
    return len(content)


def suite_speculative_v4a(runner, args) -> dict[str, Any]:
    sleep, results, finalizers = args.spec_sleep_seconds if args.live else 0.0, [], set()
    for arm in speculative_arms():
        rows, all_events, checks, creds, statuses, hits = [], [], {}, [], [], {}
        counts = dict.fromkeys(SPECULATIVE_COUNTERS, 0)
        for n in range(3):
            sid = f"speculative.{arm.name}.{n}"
            turns = speculative_turns(sid)
            plan = {tid: {"expected": expected, "steps": steps} for tid, _, expected, steps in turns}
            # Each session gets its own home and session_id so Hermes' terminal cwd cache never crosses arms.
            result, _, events = run_arm(
                runner, args, arm, sid, [(sid, [(t, p) for t, p, _, _ in turns])], plan,
                setup=lambda ws, s=f"speculative.{n}": p4.write_speculative_workspace(ws, s, sleep),
                check=p4.calc_tests_pass)
            rows.extend(result["rows"])
            all_events.extend(events)
            checks.update(result["checks"])
            creds = result["credential_names"]
            finalizers.add(result["extras"].get("finalizer"))
            for command, count in (result["extras"].get("terminal_hits") or {}).items():
                hits[command] = hits.get(command, 0) + count
            st = (result["switchyard_status"] or {}).get("speculative_verification")
            if isinstance(st, dict):
                statuses.append(st)
                for key in SPECULATIVE_COUNTERS:
                    counts[key] += int(st.get(key) or 0)
        lookups = counts["cache_hits"] + counts["cache_misses"] + counts["stale_misses"]
        results.append({
            "arm": arm.name, "credential_names": creds,
            "switchyard_status": {"speculative_verification": statuses[-1]} if statuses else None,
            "speculative": {**counts, "hit_rate": round(counts["cache_hits"] / lookups, 4) if lookups else None,
                            "hits_by_command": hits or None},
            "summary": p4.summarize(rows, all_events), "rows": rows,
            "calc_pass_rate": round(sum(checks.values()) / len(checks), 4)})
    return {"suite": "speculative-v4a", "spec_sleep_seconds": sleep, "finalizer": "/".join(sorted(map(str, finalizers))),
            "interleaved_command": LINT_COMMAND, "workdir_omitted": True, "results": results}


RUNNERS = {"skill-staging": suite_skill_staging, "cache-compaction": suite_cache_compaction,
           "projection-real": suite_projection_real, "speculative-v4a": suite_speculative_v4a}
PLANNED_TURNS = {"skill-staging": 3 * 3 * 3, "cache-compaction": 2 * 2 * 5, "projection-real": 2 * 4 * 2,
                 "speculative-v4a": 2 * 3 * 2}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hermetic Phase 5 whole-turn A/B suites.")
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
    parser.add_argument("--tool-delay-ms", type=int, default=450, help="projection-real: live MCP tool delay")
    parser.add_argument("--spec-sleep-seconds", type=float, default=2.5, help="speculative-v4a: live test_calc.py sleep")
    parser.add_argument("--stage-idle-seconds", type=float, default=6.0,
                        help="skill-staging: live idle gap between turns, outside wall_ms")
    parser.add_argument("--context-length", type=int, default=DEFAULT_CONTEXT_LENGTH,
                        help="cache-compaction: model.context_length shared by both arms")
    parser.add_argument("--repo", type=Path, default=REPO, help="Switchyard source tree copied into Switchyard arms")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if (args.max_iterations < 1 or args.tool_delay_ms < 0 or args.spec_sleep_seconds < 0
            or args.stage_idle_seconds < 0):
        parser.error("--max-iterations must be positive and delays non-negative")
    if not 8_000 <= args.context_length <= 1_000_000:
        parser.error("--context-length must be between 8000 and 1000000")
    if not (args.repo / "plugin.yaml").is_file() or not (args.repo / "hermes_switchyard").is_dir():
        parser.error("--repo must be a Switchyard source tree")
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
    runner = LiveRunner(model=args.model, provider=args.provider, runtime=native.runtime,
                        max_api_calls=native.budget.total, reasoning_effort=args.reasoning_effort,
                        max_iterations=args.max_iterations)
    return runner, source


def main(argv: Sequence[str] | None = None, *, runner=None) -> int:
    args = parse_args(argv)
    suites = SUITES if args.suite == "all" else (args.suite,)
    turns = sum(PLANNED_TURNS[name] for name in suites)
    try:
        if args.dry_run:
            runner = runner or DryRunner(args.reasoning_effort, args.context_length)
            source = dict.fromkeys({*nab.PROVIDER_CREDENTIALS[args.provider], *nab.JEV_CREDENTIALS},
                                   "offline-only-placeholder")
        else:
            runner, source = _live_runner(args, turns)
        with tempfile.TemporaryDirectory(prefix="phase5-ab-") as temp:
            args.work_dir, args.source, args.base_env = Path(temp), source, dict(os.environ)
            with contextlib.ExitStack() as stack:
                if args.dry_run:
                    # Offline Hermes imports scaffold HERMES_HOME; give them a scratch home, never the operator's.
                    scratch, bundled = Path(temp) / "dry-hermes-home", Path(temp) / "dry-bundled-plugins"
                    scratch.mkdir()
                    bundled.mkdir()
                    stack.enter_context(nab._swapped_environ(nab.hermetic_environ(
                        args.base_env, home=scratch, bundled_dir=bundled, credentials={})))
                results = {name: RUNNERS[name](runner, args) for name in suites}
    except (nab.HarnessInvalid, nab.ValidityError) as exc:
        print(f"phase5_ab: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    synthetic = bool(runner.synthetic)
    report = {
        "schema_version": nab.SCHEMA_VERSION, "mode": "synthetic" if synthetic else "live", "synthetic": synthetic,
        "evidence": "synthetic_pipeline_check" if synthetic else "live_measurement_unreviewed",
        "provider": args.provider, "model": args.model, "reasoning_effort": args.reasoning_effort,
        "max_iterations": args.max_iterations, "planned_turns": turns, "results": results,
        "harness_sha256": nab._sha256(Path(__file__)), "plugin_source_hash": nab.plugin_source_hash(args.repo),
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
