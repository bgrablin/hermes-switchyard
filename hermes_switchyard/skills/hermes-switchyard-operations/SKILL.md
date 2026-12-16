---
name: hermes-switchyard-operations
description: Use when explicitly operating Switchyard or Jev tools.
version: 0.7.1
author: bgrablin
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Jev, Computer-Use, Cua-Driver, Routing, TypeSafe, OpenRouter]
---

# Hermes Switchyard Operations

Switchyard provides explicit Jev decision tools plus default-on off-critical-path
field projection, large-catalog (`>= 40` skills) automatic skill staging/loading,
`switchyard-cache-locked` compaction engine registration, and local activity notices
(zero default middleware). Opt-in features include single-pass `descriptions` skill routing (requires
`automatic_skill_two_stage: true` and `automatic_skill_max_preloaded_skills: 1`;
a single `compact_descriptions` partition already uses one Stage-1 request),
speculative verification, cohort subagent routing,
adaptive reasoning effort, and bounded computer use. Use this guide to operate
those features, not to grant execution, data-sharing, model-switching, or
spending authority.

## When to use

- Diagnose skill selection, effort changes, receipts, or missing Switchyard tools.
- Choose between automatic behavior, a session-only pin, and a privacy opt-out.
- Review a Switchyard approval prompt or use its bounded decision/computer tools.
- Do not use a Jev score as proof of safety, factual correctness, or task completion.

## Start with local evidence

Use a fresh Hermes process after installation or persistent settings changes.
Find this bundled skill with `skills_list`, then pass the exact returned identifier
to `skill_view`; do not substitute an old user-local copy. Plugin Doctor establishes
discovery/import/registration, not tool availability in a particular session.

```python
terminal(command="hermes switchyard status --json")
terminal(command="hermes switchyard status --check")
terminal(command="hermes switchyard status --toolsets hermes_switchyard --json")
terminal(command="hermes switchyard guide")
```

Compare `plugin_version`, `plugin_loaded`, `effective_provider`, credential-presence
booleans, and `tool_exposure`. If another installed plugin claims `hermes switchyard`,
use the secondary alias `hermes hermes-switchyard <subcommand>` (available in `0.6.1+`).
All seven Switchyard tools live on the `hermes_switchyard` toolset; `jev_computer_use`
also requires `computer_use_enabled: true` (and a fresh session), otherwise it reports
`opt_in_disabled` while the six decision tools stay `ready`. A registered tool can
still be hidden by session toolset selection or disabled toolsets. Do not silently
change them.
These commands make no Jev request. `status --browser` is different: it launches
a diagnostic browser, so do not add it to a read-only check without that scope.

`--check` sets the exit code from the same report: 0 means the top-level status is
exactly `ready`, 1 means not ready, missing, or unknown, and 2 means invalid usage.
Output does not change; `--check` alone starts no browser, makes no provider call,
writes no configuration, and enables no tools.
It checks a fresh session's local readiness only, not whether a provider key
works or a tool is callable in the current session.
Treat exit code 1 as "read the JSON", not as an error to retry.

## Automatic versus explicit behavior

| Surface | Default and boundary |
| --- | --- |
| Explicit decision tools | Callable when `hermes_switchyard` is selected. Run only when called; a selection or route recommendation does not apply itself. |
| Predictive field projection | **On by default** (`predictive_field_projection: true`, requires `public_or_sanitized_data_ack: true`). Runs Jev in parallel with eligible read-only GitHub, web-search, web-extract (`web_extract`, `fetch_url`), and MCP list/search/extract/doc tools; `0 B` tool-arg/result egress; archives full results locally; bypasses full/verbatim requests; never waits for Jev. |
| Automatic skill routing + predictive staging | **On by default on large catalogs** (`automatic_skill_recommendation: true`, `predictive_skill_staging: true`, `automatic_skill_min_catalog_size: 40`, `automatic_skill_hosted_detail: descriptions`, `hosted_sanitized` + `load`). Auto-discovered catalogs under 40 skills skip routing with zero Jev calls. Explicit skill instructions, mandatory-skill conflicts, abstention, and loader rejection prevent an inappropriate load. Set `automatic_skill_recommendation: false`, `automatic_skill_routing_mode: local_only`, or `automatic_skill_public_or_sanitized_data_ack: false` to stop hosted skill routing; `predictive_skill_staging` requires both `public_or_sanitized_data_ack: true` and `automatic_skill_public_or_sanitized_data_ack: true`. |
| Cache-locked compaction engine | **Registered by default** (`cache_locked_compaction: true`, requires `public_or_sanitized_data_ack: true`). Zero runtime cost or Jev calls unless Hermes explicitly selects `context.engine: switchyard-cache-locked`. |
| Local activity notices | **On by default** for verified activity on local interactive turns. Use `activity_notice_enabled: false` to turn them off. |
| Adaptive effort | **Opt-in (default off).** When `adaptive_reasoning_effort: true` (Hermes 0.21.4+), starts in `auto` with one decision per turn (`adaptive_reasoning_effort_step_adaptation` is also off by default). Changing effort can invalidate warm provider prompt caches; never selects another model/provider. |
| Computer use (`jev_computer_use`) | **Opt-in (default off).** Hidden with no system-prompt text until `computer_use_enabled: true` (fresh session). Lives under `hermes_switchyard` and can perform GUI/browser actions when called. |
| Speculative verification, cohort routing, and extra screening/approval/output features | Opt-in (default off); do not assume they are active because their code is installed. |

Automatic routing does not rewrite the cached system prompt or replace mandatory
skills. By default, some light turns, such as a thank-you or a greeting-only
message, skip Jev (`automatic_skill_light_turn_bypass`). Unknown wording and
compound requests keep normal routing. The two-stage selector can shortlist a
large catalog; inspect its receipt rather than assuming every candidate reached
the provider. A valid hosted abstention is final for that turn. A hosted failure
may retain a local match, which is **local fallback**, not another provider call.

## Local activity notices

`activity_notice_enabled` defaults to `true` when unset. Set it to `false` to turn
off notices, then start a fresh Hermes session. Restart the gateway first for
gateway-backed sessions. Switchyard reads both notice settings at registration.

The default `activity_notice_style` is `inline`. On Desktop/Web it emits
`plugin.hermes-switchyard.notice` via `ctx.emit_to_session` for the composer banner,
which clears on the next user message. Inline falls back to `ctx.post_message` and
uses it directly in Ink TUI and classic CLI. The `toast` style uses `ctx.post_message`
on every supported local surface. Notices make zero provider calls and add no
session-FIFO inputs, transcript rows, or `ctx.post_card` calls. Quiet turns,
messaging platforms, scheduled jobs, delegated subagents, and detached forks stay
silent.

## Reasoning: a cap is not a pin

In `auto`, `/reasoning` sets the ceiling after Hermes' per-model clamp. Changing
it does not turn auto mode off. `/reasoning max` alone therefore does **not**
guarantee max on every request. For fixed effort in the current session, use the
native session commands in this order and verify each acknowledgment:

```text
/switchyard effort pin
/reasoning max
/switchyard effort status
```

Choose a level the current host/model supports; `max` is the example, not a new
provider entitlement. Pin prevents Switchyard lowering the host's selected level;
it does not bypass host clamps, create a missing effort field, or prove backend
acceptance. To resume adaptation, use `/switchyard effort auto`.

| Native session command | Effect |
| --- | --- |
| `/switchyard effort status` | Current session cap, last sent level, mode, reason, recent decisions, and summary. |
| `/switchyard effort summary` | In-memory session counters, with no Jev request. |
| `/switchyard effort pin` | Session-only pin, including before the first message. |
| `/switchyard effort auto` | Session-only auto mode using the current level as cap. |
| `/switchyard effort receipt auto` | Saves `auto` for compatibility; Switchyard does **not** append receipt lines to replies (`transform_llm_output` is not registered). Use `status` or `summary` instead. |
| `/switchyard effort receipt always` | Saves `always` for compatibility; no reply line is appended. |
| `/switchyard effort receipt off` | Saves `off` persistently; not a privacy opt-out. |

These are slash commands, not `hermes switchyard effort` CLI subcommands. Type the
full command; do not promise nested argument autocomplete. Read native `/status`
for the session's model/provider and `/reasoning` for its chosen level. The TUI
status chip is not proof of the level Switchyard sent.

Switchyard does not append `Reasoning: ...` lines to assistant replies (while
adaptive-effort middleware is enabled, legacy persisted receipt lines from older
sessions are still stripped before replay to the model; under the middleware-free
default they are left untouched). Inspect `/switchyard effort status`, `/switchyard effort summary`,
or `hermes switchyard stats` for actual sent levels and reasons (`local decision`
and `high-effort request (local)` mean no Jev call; `held for warm prompt cache`
means a `>= 16k`-token warm cache is held monotonically for up to 1 hour, releasable
via `/switchyard effort auto` or `pin`; `shape only` means metadata, not message text,
went to Jev; `not adapted` means pass-through, not a successful downgrade). On some routes,
Switchyard maps a level that the route rejects to one it accepts, for example
`minimal` to `low`. This keeps the request valid. It is not an adaptive raise. If
the host already supplied `low`, do not blame Switchyard without a cap-to-sent
record. Missing evidence stays unknown. Token savings are estimates from measured
baselines, not guaranteed savings or evidence of equal answer quality.

On timeout, invalid output, missing acknowledgment, an excluded model, or an
unsupported route, effort stays at the host-requested value. By default,
`adaptive_reasoning_effort_exclude_models` is `["typesafe/jev-router*"]` (set an
explicit list such as `[]` to replace it). On OpenRouter Chat Completions routes
for reasoning-mandatory Claude models (Claude 4.6+, 5, 5.5, Fable/Mythos, and
newer), Switchyard reads and rewrites top-level `verbosity` without adding
`reasoning` keys (clamping `none`/`minimal` → `low`, `ultra` → `max`, and
`xhigh` on Claude 4.6 → `high`; verified offline with synthetic fixtures, no
live OpenRouter run yet). The default never raises effort. The explicit
`adaptive_reasoning_effort_allow_raise` opt-in permits one level above the cap
after a failed tool call and holds that raised level for the remainder of the turn. See the
[effort guide](../../../docs/ADAPTIVE-REASONING-EFFORT.md).

## Privacy, providers, and failure handling

Jev requests can be billed separately from the conversation model. `jev_provider`
`auto` selects TypeSafe when its profile key exists, otherwise OpenRouter;
explicit `typesafe` or `openrouter` selects that route. This is initial selection,
not failover permission. The client accepts only the fixed provider endpoints,
rejects redirects, and disables OpenRouter provider fallback. Admitted `jev_model`
values are endpoint-specific:

- **Direct TypeSafe:** `jev-latest` (default when `jev_model` is empty; resolves to admitted concrete slugs including `jev-1.14.0`), `jev-1.13`, `jev-1.13.0`, `jev-1.14`, `jev-1.14.0`.
- **OpenRouter:** `typesafe/jev-1.13` (default when `jev_model` is empty), `typesafe/jev-1.13-20260917`, `typesafe/jev-1.14`, `typesafe/jev-1.14-20261014`.

If `TYPESAFE_API_KEY` is saved and you explicitly choose an OpenRouter `typesafe/...`
model, also set `jev_provider` to `openrouter`; under `auto`, TypeSafe is preferred
and rejects OpenRouter slugs. Never change provider, model, keys, or billing route
to hide a failure.

`public_or_sanitized_data_ack` defaults true as the standing consent switch for
explicit Jev tools, default-on `predictive_field_projection`,
`predictive_skill_staging`, and `cache_locked_compaction` engine registration,
plus opt-in `adaptive_reasoning_effort`, `speculative_verification`,
`cohort_delegation_routing`, `smart_approval_provider`,
`cross_tool_stuck_detection`, and `evidence_finder_enabled`. For explicit tools,
omitting the argument uses the standing setting; passing `false` refuses that
call, and a `false` standing setting refuses every call even if a caller passes
`true`. It is not blanket egress authority. Send no secrets,
payment/verification data, or unapproved private/employer material. Redaction is
not DLP and cannot detect all unmarked private text.

- **Effort:** may send a bounded, redacted excerpt of the current user message,
  plus status flags. History, memory, skill bodies, and tool arguments/results
  are not its input. Without a usable redactor it may send shape-only metadata.
- **Automatic skills:** separate acknowledgment and routing settings. By default
  on auto-discovered catalogs of 40+ skills (`automatic_skill_hosted_detail: descriptions`),
  sends bounded approved text, exact candidate names, up to 32 relevance-ranked
  already-loaded session skill names, and bounded scanned Stage-2 descriptions
  (≤400 chars). Restrict to bare names with `automatic_skill_hosted_detail: names`.
  An explicit host allow envelope supplies the approved text; otherwise standing
  acknowledgment requires a clean local scan. Deny/unknown/malformed policies
  block hosting. Optional hosted excerpts (`excerpt`) need their own review.
- **Explicit tools:** the caller supplies their state/cards/candidates. Minimize
  and sanitize these inputs; do not assume the automatic-routing scan covers them.

For an **authorized persistent privacy change**, settings are under
`plugins.entries.hermes-switchyard.settings`. These examples keep skill matching
local and stop effort adaptation, respectively:

```python
terminal(command="hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only")
terminal(command="hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort false")
```

Use `automatic_skill_consumer_mode: advisory` for suggestions without auto-loading;
it also suppresses hosted skill routing. `automatic_skill_recommendation: false`
disables that feature. `public_or_sanitized_data_ack: false` stops explicit Jev
tools, default-on `predictive_field_projection`, `predictive_skill_staging`, and
`cache_locked_compaction` registration, plus opt-in `adaptive_reasoning_effort`
(which then sends no message text), `speculative_verification`,
`cohort_delegation_routing`, `smart_approval_provider`,
`cross_tool_stuck_detection`, and `evidence_finder_enabled`; it does **not**
stop hosted automatic skill routing itself, which uses the separate
`automatic_skill_public_or_sanitized_data_ack` switch (or
`automatic_skill_routing_mode: local_only`). Because `predictive_skill_staging`
requires both switches to be `true`, setting either to `false` disables staging.
Read back the setting and use a fresh session. Do not restart an active gateway
without authorization. Full options: [configuration](../../../docs/CONFIGURATION.md).

## Read routing receipts before retrying

```python
terminal(command="hermes switchyard receipt --human")
terminal(command="hermes switchyard receipt --last 5 --human")
terminal(command="hermes switchyard receipt --last 5 --json")
terminal(command="hermes switchyard stats --since 24h --json")
terminal(command="hermes switchyard compaction status --json")
terminal(command="hermes switchyard wow --days 7 --json")
```

Routing receipts and effort receipts describe different operations. Use
`receipt --session SESSION_ID --last 5 --json` with the actual session identifier
when correlating routing history. Distinguish cache reuse, local selection,
hosted selection, hosted abstention, hosted failure/local fallback, and hosting
skipped. `selected` does not alone prove that the skill loaded or helped.
Inspect these `0.6.1+` receipt and history fields when diagnosing skill routing:

- `consumer_status: load_deferred` means the framed `SKILL.md` exceeded Hermes' `hooks.output_spill.max_chars` limit, so Switchyard sent a short pointer instead of letting Hermes spill it.
- `consumer_status: already_loaded` appears only with opt-in `automatic_skill_record_skill_view: true` when a later turn selects the same unchanged skill.
- `hosted_gate` records gate `reasons`, `top_candidate`, and scores when hosted selection ran or abstained (`stats` aggregates `hosted_gate_reasons`); `offered_names` (capped at 32) shows which candidates reached Jev when `local_prefilter_shortlist` trimmed a large catalog.
- `hosted_error_detail` classifies structured HTTP 403 responses into closed-set subcodes (`http_403_spend_limit`, `http_403_moderation`, `http_403_model_permission`, `http_403_auth`, `http_403_policy`, fallback `http_403`); upstream error text is never stored in receipts or logs.
- History records add `model_skill_views` (skills the model itself loaded via `skill_view` in that turn) and `skill_refetched` (whether the model re-fetched a pre-loaded skill; summarized in `stats` and `wow` `metrics.skills_refetched`).

`wow` summarizes retained local observations across four local histories
(routing, adaptive effort, field projection, and explicit `jev_*` tools,
including provider-reported costs recorded in retained routing, effort, and
explicit-tool histories), not total spend, savings, a benchmark, or a
task-success certificate. A missing receipt is unavailable evidence, not
success or failure.

For offline analysis, `python -m hermes_switchyard.outcome_labels` labels a copy
of the receipt history. It needs three explicit paths (`--history-dir`,
`--evidence`, `--output`), makes no network call, and does not change routing.
Missing evidence stays `UNKNOWN`. The labels are not a quality score. See
[outcome labels](../../../docs/OUTCOME-LABELS.md).

On a refusal or failure, inspect its bounded reason, input scope, route, and
tool exposure. Correct only the proven issue within authority. Do not loop on
live requests or turn a local check into `test --live`; that command requires
explicit billed-test and public/sanitized-data consent.

## Explicit tools

Load the current schema with `tool_describe` when deferred. Use exact identifiers
from discovery; do not trim or invent candidate IDs. These are the callable tools:

| Tool | Use and limitation |
| --- | --- |
| `jev_assess` | Typed Choice, Score, or Noul questions over caller-provided `state` and `questions`. Valid types are not factual verification. |
| `jev_skill_select` | Choose one of `candidates` for `task`, or abstain. The caller decides whether to `skill_view` the exact selected name. |
| `jev_skill_select_many` | Recommend multiple skills using the threshold and optional `max_selections`; it does not load them. |
| `jev_model_route` | Filter explicit approved candidates by required data classes, capabilities, context, budget, and cost; choose the cheapest qualified candidate with input-order ties. Advisory only. |
| `jev_model_route_approved` | Use the profile's approved, versioned, unexpired registry. Missing/stale/ineligible registry abstains; no automatic model switch. |
| `jev_session_search_rerank` | First call native `session_search`, then send compact ordered cards plus `query`. Unavailable/low-confidence Jev keeps the FTS fallback; optional screening can withhold cards. Do not send full transcripts. |
| `jev_computer_use` | Bounded action loop with required `goal` and nonempty `app`; verify the outcome independently. |

For example, after confirming an exact discovered skill, call
`jev_skill_select` with `task: "Diagnose a Docker container"` and
`candidates: [{"name": "docker-management", "description": "Manage Docker containers"}]`.
This is a hosted decision, not a local diagnostic; use it only if that skill exists
and the task/data/cost are authorized. Choice confidence is concentration, and
Noul/fit values are intended probabilities with no independent correctness
calibration. A threshold of 0.8 does not mean 80% correct or safe.

For authorized multi-step GUI work, prefer `jev_computer_use`; respect a user's
explicit native-tool preference. Public HTTPS goals use the DOM browser loop,
not Hermes `computer_use` between clicks. Desktop apps without a URL use Cua
Driver. The desktop loop rechecks exposed app/window/control identity before
actions; hotkeys require an explicit semantic allowlist. Sensitive targets stay
excluded. In normal runs, both DOM and desktop completion candidates return
`verified: false`. In the DOM browser loop, a satisfied `completion_condition`
stops first once `min_actions_before_done` is met with `status: completion_candidate`,
`completion_source: local_predicate`, and `verified: false`, while provider
`DONE` returns `completion_source: provider_decision` and `verified: false`
because no local condition was satisfied; the receipt builder's dual-gate
`verified: true` state (provider `DONE` plus a satisfied local condition) is not
reached by the normal loop, and per-action records always keep
`goal_verified: false` (separating `action_dispatched` and `effect_observed`
from goal verification). Desktop `DONE` always returns `verified: false`. A
blocked, stale, or incomplete run needs inspection, not blind continuation.
Read back the actual page/app target yourself.

## Approval prompts and opt-in features

Keep native approval controls in charge. `consequential_tool_gate` is
experimental and should be left off for everyday use: when enabled, it inspects
arguments on every tool call, adds a request for human approval on code-defined
indicators (its `approve` hook directive means **ask the human**, not permission
to execute), and can trigger extra, repeated prompts because withheld/uninspectable
previews apply only to that invocation even if Session or Always is selected.
`smart_approval_provider` is a separate **experimental** opt-in (default off;
leave off for everyday use). It reviews commands for native smart approval only
when explicitly selected as `auxiliary.approval` provider
`switchyard-approvals`, preserves validated confident `DENY` verdicts over
corroborating risk signals while failing closed to `ESCALATE` on ambiguity or
fault, and can still escalate safe commands.

- Normal prompts name the tool, trigger category, and field. They show redacted matched input, target/context, and a bounded input preview. Before redaction, each string in the preview keeps at most 1,024 input characters, cut at a word boundary. The matched-input and preview lines are then cut to 240 and 600 characters, and can end inside a word.
- Allow once covers this call. Session/always covers only the same tool with identical input. Uninspectable approvals cover this invocation only; session/always cannot approve a later call.
- Trigger categories: `irreversible_operation`, `credential_access`, `native_hardline`, and `native_policy_unavailable`.
- The gate inspects the `terminal` command, its `workdir`/`cwd` paths, and `execute_code` code. Credential directories such as `.ssh`, `.aws`, and `.gnupg` require approval; a plain `env` directory does not. For `write_file` and `patch`, it checks target paths and patch file deletions. File bodies are withheld from previews. `delegate_task` prose is not scanned; child tool calls have their own approval.
- On POSIX hosts, literal-only `echo`, `printf`, and `python3 -c` assignments/prints can suppress text indicators, but never the native hardline floor. Expansion, substitution, redirects, compound commands, and newlines keep their indicators.
- On Windows hosts, `echo` and `printf` keep their indicators. A direct `python`, `python3`, or `py -c` of literal prints does not; a `-c` payload that calls `os.remove` or another destructive call still requires approval.
- `execute_code` retains matched indicators even in literal-looking prints. Persistent session state can rebind `print`, so these calls still require approval. This is intentional fail-closed behavior.
- For supported tools with a dict argument envelope, incomplete inspection asks for approval with `incomplete_inspection`. Limits include 16,000 total key/value characters, 256 visited values or collection elements, unsupported values, and missing operation targets. These limits include passive file bodies. If safe preview building fails after a finding, the prompt names the tool, category, field, and invocation-only scope, with `redaction_unavailable`; input and target are withheld.
- Inside a credential substitution, a normal prompt keeps operation indicators and masks credential values, literal output, and heredoc bodies. It withholds the input when masking would hide interpreter code, subcommands, unknown producer operands, or any operation indicator.
- Hermes redacts the prompt again before it shows the prompt. If that redaction would hide an indicator or merge lines, the prompt withholds the input and covers only that call.
- In comments and heredoc data, credential labels with plain quotes are masked to the end of the line. Heredoc header continuations are also masked. Comment masks stop at their own line.
- After a credential label that Switchyard recognizes, the prompt shows only a complete mask, a credential-context substitution that Switchyard masked itself, or a truncation marker that Switchyard added. Anything else, including escaped or encoded forms and marker text from the input, withholds the input for that call only.
- Obfuscated labels, such as a `\u{...}` escape or a label split by quotes or `+`, are not recognized.
- In an unquoted shell word such as `password=value`, the next argument is separate and remains visible.
- This is not a full shell parser. If redaction or truncation removes any indicator from view, or changes the input when the native check triggered, the prompt withholds the input and covers only that call.
- `execute_code` and `python -c` request approval for a closed set that includes `os.remove` and `shutil.rmtree`. `getattr`, `exec`, `eval`, and star imports are not detected. This gate only adds prompts and never grants execution. Native Hermes approval checks still apply.

For a suspected false positive, record the exact bounded command, intended
effects, plugin/host versions, enabled gate/provider, and returned reason without
secrets. Inspect any referenced script locally. Distinguish a lexical indicator,
missing context, unavailable reviewer, and an actual dangerous effect. A displayed
flag or score is review evidence, not proof the command is malicious or safe.
Seek native human disposition when required. Do not rewrite, encode, or split
the same action to evade the prompt, auto-approve it, or disable approvals as a workaround.

All of these settings default **off** and need deliberate enablement:

| Setting | Limit |
| --- | --- |
| `adaptive_reasoning_effort` | Opt-in; registers `llm_request` middleware and can invalidate warm provider prompt caches when effort changes across turns. |
| `cache_cost_protection` / `cache_cost_min_incremental` | Off by default. Shows an input-cost estimate from explicit `cache_context` and local rates in advisory model routing (`applied: false`). With adaptive effort enabled, checks matched sub-16K cache reads before a supported `high` to `low` change. The minimum estimated increase defaults to `0.002` in the declared currency. |
| `adaptive_reasoning_effort_step_adaptation` | Opt-in; adds mid-turn Jev checks and effort shifts that can invalidate warm caches. Leave off for one decision per turn. |
| `computer_use_enabled` | Opt-in; exposes `jev_computer_use` under `hermes_switchyard` and adds a system-prompt section (requires a fresh session). |
| `expose_operations_skill` | Opt-in; exposes this bundled `hermes-switchyard-operations` skill in the model's Skills index (`/switchyard` and `hermes switchyard` CLI stay active while off). |
| `approved_model_desktop_apply` | Opt-in (default off); on Hermes v1.0.0+ Desktop/Web with `ctx.emit_to_session`, `ctx.register_rpc`, `COMPOSER_AREAS.top`, and `host.request`, renders a separate composer-top action banner for selected `jev_model_route_approved` recommendations so a deliberate click applies a session-only (`--session`) model switch after live approval/expiry re-check and native guarded-model confirmation (`surfaceModelSwitchConfirm`). Keeps `jev_model_route_approved` advisory (`applied: false`) and never silently edits global config. Read at plugin registration time (gateway restart + fresh session). |
| `speculative_verification` | Opt-in; requires an explicit workspace root without symlinks and operator-approved recipes with exact `command`, `argv`, and `inputs` globs. |
| `cohort_delegation_routing` | Opt-in; requires `delegation.backend: switchyard-cohort` and 2+ configured routes for 2–16 task parallel `delegate_task` batches. |
| `retrieved_screen_enabled` | Bounded instruction/role-spoof indicators; search is shadow-only by default. Not a trust verdict or full injection defense. |
| `consequential_tool_gate` / `smart_approval_provider` | Separate experimental opt-ins (both default off; leave off for everyday use); neither replaces native authorization. `consequential_tool_gate` inspects every tool call and can cause repeated invocation-only prompts even when Session or Always is selected if a safe preview cannot be shown. `smart_approval_provider` adds blocking Jev calls (`TYPESAFE_API_KEY` or `OPENROUTER_API_KEY`, routed by model slug with per-provider key isolation) and can add extra human escalations on safe commands. Failed host hooks can be ignored by Hermes. |
| `repeated_output_compaction` | Collapses consecutive identical progress-like lines (4+) in a fresh successful terminal result into one line plus a count. This differs from Hermes' own output truncation (head/tail window with a spill file) and later history compaction. Requests for full, exact, every-line, row, CSV/TSV/JSON-lines, or machine-readable output, data-shaped rows, and results with native truncation or spill evidence pass through unchanged. A backend may merge stderr into `output`; the plugin does not parse text to infer stderr. Leave off for byte-exact evidence. |
| `cross_tool_stuck_detection` | Bounded advisory check across tool failures; adds up to a 0.8 s blocking Jev call with redacted error excerpts when triggered. Does not force retries or block tools. |
| `browser_plan_cache` | Memory-only reuse of matching public link decisions; fresh action checks remain. Never caches DONE or certifies success. |
| `evidence_finder_enabled` | Source-prefetch pilot for a simple request that names one or more files; needs an approved root. Adds pre-LLM latency on matching requests. Not a callable search tool. |
| `defer_switchyard_tool_schemas` | Experimental; registers `llm_request` middleware and toggling schemas mid-session can invalidate prompt caches. |
| `automatic_skill_record_skill_view` | Experimental repeat-view dedup recording for pre-loaded skills (`already_loaded` / `unchanged` stub). Stays off because Hermes keeps that record across retried or undone turns. |

Local review commands are explicit, not auto-install or approval actions:

```python
terminal(command="hermes switchyard lint-skills --json")
terminal(command="hermes switchyard lint-skills --style --limit 10")
terminal(command="hermes switchyard scan-catalog ./candidate-package")
```

Lint is advisory by default; `--fail-on warning` or `--fail-on error` requests a
failure exit. Catalog scanning reports hashes, indicators, and coverage gaps,
never admission. Unsupported safe file primitives can prevent scanning. Details:
[feature boundaries](../../../docs/FEATURE-EXPANSION.md) and
[skill lint](../../../docs/LINT-SKILLS.md).

## Verification

Confirm the requested local setting/session mode or exact tool result, then verify
the actual outcome separately. Keep discovery, callable exposure, provider
response, skill loading, and completed user work distinct. Never infer release,
installation, safety, or quality from an offline test alone. Developer test and
benchmark procedures belong in [CONTRIBUTING](../../../CONTRIBUTING.md), not in
the normal user workflow.
