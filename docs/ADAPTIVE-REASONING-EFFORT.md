# Adaptive reasoning effort

**Opt-in (default off).** When enabled (`adaptive_reasoning_effort: true`), you set `/reasoning` to the most effort you're willing to pay for, and Switchyard asks whether each turn really needs that much. Saying "thanks!" doesn't need `high` effort, while "deploy to prod" does. Inspect decisions anytime with `/switchyard effort status`, `/switchyard effort summary`, or `hermes switchyard stats` (Switchyard does not append `Reasoning: …` lines to assistant replies).

> **Performance trade-off:** Enabling adaptive effort registers `llm_request` middleware on every model call, adds up to the Jev deadline (`0.7 s` OpenRouter / `0.4 s` direct TypeSafe by default) before dispatch on cold non-trivial turns, and changing effort across turns can invalidate warm provider prompt caches. Once a session has a warm cached prefix (`>= 16,000` observed or replayed tokens), Switchyard holds the wire effort monotonically for the 1-hour cache window with no Jev calls to avoid oscillating back down. Leave adaptive effort off unless you want that trade-off.

The rules:

- **Your level is the cap.** Switchyard can go lower, never higher, unless you explicitly allow one step up after a failed tool call (`adaptive_reasoning_effort_allow_raise`).
- **One decision per turn by default.** Mid-turn step adaptation (`adaptive_reasoning_effort_step_adaptation`) is also off by default.
- **Obvious turns are decided locally.** Greetings/thanks lower locally (`local_trivial`), and unmistakable coding/debugging turns (tracebacks, unified diffs, fenced debugging code, multi-file refactors, root-cause investigations) keep your cap locally (`kept_requested_local_high_effort`) with no Jev call.
- **When in doubt, your level wins.** On a timeout, error, invalid answer, or privacy refusal, your level goes out unchanged.
- **Opt in when you want it.** Enable with `hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort true` and start a fresh session. Once adaptive effort is enabled, use `/switchyard effort pin` to lock a single session to your `/reasoning` level without disabling the setting globally.

It needs Hermes 0.21.4 or newer. New to these terms? See the [Concepts primer](CONCEPTS.md).

## Everyday use

### Commands

```text
/switchyard effort status            what was sent last, why, recent decisions, and the session summary
/switchyard effort summary           just the session summary
/switchyard effort pin               always send your /reasoning level in this session
/switchyard effort auto              let Switchyard lower effort again
/switchyard effort receipt auto|always|off  compatibility setting (no reply lines are appended)
```

`auto` uses your current level as the new cap. Commands act on the session where you run them. If you run one before the session's first model request, it applies from the first message.

### Cap vs. sent

Two numbers matter, and they show up in different places:

| Where | What it shows |
| --- | --- |
| Status bar and `/reasoning` | Your chosen level, the **cap**. It doesn't change when effort is lowered. |
| `/switchyard effort status` and `summary` | The level actually **sent** on each turn, with a plain-language reason and session counters. |

This release doesn't sync the TUI status chip to the sent level. The status bar always shows the cap.

### Inspecting decisions (no reply lines appended)

Switchyard no longer registers `transform_llm_output` and does **not** append `Reasoning: …` lines to assistant replies. Keep replies clean and use `/switchyard effort status`, `/switchyard effort summary`, or `hermes switchyard stats` instead.

Plain-language reasons reported in `status`:

- `local decision` (lowered on your machine, no Jev call)
- `high-effort request (local)` (unmistakable coding/debugging turn kept at your cap, no Jev call)
- `held for warm prompt cache` (warm `>= 16k`-token prefix held monotonically for the 1-hour cache window, no Jev call; shown in `status` as `warm-cache hold: <level>`)
- `consequential request`
- `after a tool failure`
- `after a write`
- `change request`
- `cloud unavailable`
- `invalid cloud answer`
- `cloud over budget`
- `cloud decision` (Jev picked your level)
- `shape only (message text not sent)` (metadata-only fallback when Hermes' egress redactor is unavailable)

`/switchyard effort receipt auto|always|off` still saves `adaptive_reasoning_effort_receipt_mode` for compatibility (legacy `work`/`on` map to `auto`), without appending lines to replies. While adaptive-effort middleware is active (`adaptive_reasoning_effort: true`), Switchyard strips legacy persisted `Reasoning: …` and `switchyard: effort …` lines from older session histories before outbound model requests so the model never sees them; other text is untouched. Under the middleware-free default (`adaptive_reasoning_effort: false`), no request middleware runs and resumed older histories are sent unmodified.

### Session summary

`/switchyard effort summary`, also part of `status`, uses only in-memory counters. It makes no network or Jev call.

```text
Switchyard effort summary (this session)
  Cap high · last sent low · auto · why: cloud decision
  turns: 4
  requests: lowered 1, kept 3, raised 0, not adapted 0
  cloud decisions: 3, p50 190 ms, p95 240 ms
  local decisions: 1
  cached reuses: 0
  warm-cache holds: 0
  estimated tokens saved: ~500 output (est., 1 of 1 lowered requests measured)
```

- **`local decisions`** counts turns decided on your machine without calling Jev (`local_trivial` and `kept_requested_local_high_effort`). They aren't cloud calls and add no latency sample.
- **`not adapted`** counts pass-through requests: pinned, excluded model, no room, or no host effort.
- **Without a measured baseline**, the last line reads `estimated tokens saved: unknown (no measured baseline yet)`.

The human-readable output avoids raw reason codes. The codes are still in `--json` and the history file. `status` also lists up to five recent decisions:

```text
  Cap high · last sent low · auto · why: cloud decision
  last 2 decisions (cap -> sent, why, latency):
    high -> low, cloud decision, 238 ms
    high -> high, after a write, no call
```

### The "tokens saved" estimate

The figure is built only from **measured** token counts. Switchyard reads `usage` from Hermes' `post_api_request` hook. That's token counts only, never text.

1. Each request sent at your level adds a baseline sample for that model and level. The last 20 per session are kept.
2. For a lowered request, if there are at least 3 baseline samples for the same model and level, the estimate is `median(baseline) − measured`. It uses reasoning tokens when every baseline sample reports them; otherwise it uses output tokens, and the line says which.
3. The figure appears only when every lowered request in the turn was measured. A zero or negative result shows `no reasoning tokens saved (est.)`.

With fewer than 3 samples, or no usage data from the host, no figure is shown. Switchyard never makes up a number. It's still an estimate: a routine message sent at full effort might have used fewer tokens than the median.

## What Jev sees (and doesn't)

With adaptive effort on and `public_or_sanitized_data_ack` set to `true`, Switchyard sends **bounded text from your current message** to your Jev provider. That's how Jev tells "thanks!" from a short but serious request.

**Jev receives:**

- **`current_request`:** your current message as Hermes passes it to the `pre_llm_call` hook, before memory and plugin context are added.
  - Only text is sent. For multi-part messages, only `text` or `input_text` parts count. Image, file, document, and tool-result parts are never sent, even when they carry a `text` field.
  - Over 1,200 characters, Switchyard sends the first and last parts.
  - Over 16,000 characters, the message stays local: it's not scanned, cut, or sent, and your level is kept.
- **Status flags:** `turn_phase`, `recent_tool_statuses` (`ok`, `error`, `failed`, or `unknown`), and `latest_tool_failed`.
- **For step-level asks only:** `recent_tool_kinds` (one of `read`, `write`, `exec`, `other`) and `routine_success_streak` (a count). Tool names are mapped to kinds locally and are never sent.
- The candidate effort levels.

**Jev never receives:**

- conversation history or assistant replies
- the system prompt, memory, or plugin context
- loaded skills
- tool names, arguments, or results
- file paths
- the provider request itself

Switchyard never reads task text from the provider request, because that request can contain memory and tool results.

**No Jev call at all, and your level is kept, when:**

- no current message was captured for this turn (a delegated subagent turn, a background turn, or a host without `pre_llm_call`);
- the message is empty, has no text part, has an unknown shape, or is longer than 16,000 characters;
- a local scan finds a restricted document marking such as `proprietary` or `company confidential`.

### Secret scrubbing

Text is passed through Hermes' egress redactor before it's cut and sent, so secret-looking values are masked. Emails and phone numbers are not treated as sensitive.

**Masked as secret values:**

- a value assigned to a secret-like name (`DB_PASSWORD=…`, `OPENAI_API_KEY: …`, `"api_key": "…"`, `--api-key …`)
- a password in a URL (`scheme://user:…@host`)
- an `Authorization:` header value
- known token prefixes

**Not treated as values:**

- a name on its own
- placeholders like `<your-password>` or `$OPENAI_API_KEY`
- plain numbers like `MAX_TOKENS=4096`

The scrubber is conservative, so some public text that looks like an assignment (such as `token: required`) may also be masked. The rest of the message is still sent.

**This is not data loss prevention.** It checks values and markings, not topics, so a public question about password hashing is still sent. It can't detect unmarked private or employer text. Don't enter that kind of text in a session with adaptive effort on.

### Metadata-only mode (older Hermes)

If Hermes has no egress redactor (`ctx.redact_text(force=True)` on Hermes 1.0+ and `agent.redact.redact_for_egress` on older Hermes are missing, raise an error, or return the unavailable marker), Switchyard sends **no message text at all**. When available, Switchyard also applies its bearer-token, secret-assignment/flag, and Luhn-card masks before cutting and sending. Otherwise, Jev still gets one question per turn, using simple facts computed locally:

- **`request_shape`:**
  - `chars`, one of `1-16`, `17-64`, `65-256`, `257-1024`, or `1025+`
  - `lines`, one of `1`, `2-3`, `4-10`, or `11+`
  - true/false flags `has_code_fence`, `has_url`, `has_file_path`, and `has_question_mark`
- **`turn_index`:** how many user turns this session has had.
- The tool statuses, and for step-level asks, the tool kinds and read streak.

Two checks run on the full text locally and are never sent:

- A change request (`fix`, `edit`, `delete`, `deploy`, …) keeps your level with no Jev call (`kept_requested_metadata_change_request`).
- A high-stakes word (`prod`, `delete`, `password`, `token`, `billing`, `security`, …) does the same (`kept_requested_metadata_high_stakes`).

Receipts show `scan_reason` `metadata_only`, and the line ends with `shape only (message text not sent)`. Restricted markings and oversized messages still stay local.

### Turning off text sending

- Set `adaptive_reasoning_effort` to `false`. This is the privacy opt-out for this feature.
- Or set `public_or_sanitized_data_ack` to `false`.

Either way, your level is always sent unchanged. This doesn't affect automatic skill routing, which has its own settings.

The captured text lives only in memory for the current turn and is cleared when the turn ends. It's never written to receipts, the history file, or logs.

## How decisions are made (detailed rules)

**Reading the cap**

- Switchyard reads the level from each request: your `/reasoning` setting after Hermes' per-model clamp.
- On OpenRouter Chat Completions routes for reasoning-mandatory Claude models (Claude 4.6+, 5, 5.5, Fable/Mythos, and newer), Hermes sends your effort on top-level `verbosity` and omits `reasoning` fields. Switchyard reads and rewrites `verbosity` on those routes without adding any `reasoning` or `extra_body.reasoning` field, clamping `none` / `minimal` to `low`, `ultra` to `max`, and `xhigh` on Claude 4.6 (`claude-opus-4-6`/`4.6`, `claude-sonnet-4-6`/`4.6`) to `high`. Top-level `verbosity` on OpenAI/non-Claude Chat Completions, legacy optional-reasoning Claude models, non-OpenRouter routes, and Responses API `text.verbosity` remain untouched. On fail-closed, pinned, or excluded turns, the host's request passes through unchanged.
- Before the trivial-turn floor or Jev candidate list is built, Switchyard maps internal levels onto the **route's** accepted wire set. Codex / Responses / Astra, Anthropic Messages, enum-strict Chat Completions relays such as `commandcode`, and OpenRouter reasoning-mandatory Claude models (all of which reject `none` and `minimal` on the wire) map `none` / `minimal` to `low`, so a greeting never writes an invalid enum (#181, #220).
- In `auto` mode, it asks Jev to choose among the levels at or below that cap for the provider.
- With `adaptive_reasoning_effort_allow_raise` on and the latest tool call failed, it may offer one level higher.

**Trivial turns stay local.** When your current message is a closed-list greeting, thanks, or pure conversational acknowledgement, Switchyard sends the lowest allowed level with no Jev call and no network (`local_trivial`).

- Examples: `hi`, `thanks`, `ok thanks!`, `👍`.
- **Short continuations and approvals stay non-trivial for effort:** replies such as `yes`, `no`, `sure`, `go ahead`, `continue`, `proceed`, `done`, `again`, `lgtm`, `agreed`, and `sounds good` still skip hosted skill routing (`trivial_turn`), but never lower reasoning effort locally because the work they authorize lives in prior turn context.
- A greeting-only instruction also counts, such as `Reply with exactly one short greeting sentence. Do not use tools.`
- Detection lives in `hermes_switchyard/trivial_turn.py` (`is_effort_trivial_turn` uses `CONVERSATIONAL_TRIVIAL_WORDS` only). Acknowledgements are at most 6 words from the list, or up to 8 characters with no letters or digits. Greeting prompts must ask for a greeting *as the reply* and name no second deliverable, so `Write a hello world program in Python.` is not trivial.
- A task word (`hi, delete the prod backups`, `thanks, now deploy`), a code block, a URL, or a file path makes the message non-trivial, and Jev decides.
- The cap and pin rules still apply. After a tool call in the same turn, Switchyard asks Jev again.
- Delegated tasks never use this shortcut, because they have no user message of their own.

**High-effort coding turns keep your cap locally.** Before calling Jev, Switchyard checks up to 16,000 characters of the current message for unmistakable coding/debugging work: a Python traceback or 2+ stack frames, a unified diff (`diff --git` / `@@ ... @@`), a fenced code block of 5+ non-empty lines with a debugging cue, a refactor naming 2+ files or "across multiple/all files/modules", or an explicit root-cause investigation. Single-line `?` questions never trigger the cue rules. Matching turns keep your cap locally with zero Jev calls (`kept_requested_local_high_effort`).

**No room, no call.** If the requested level is outside the route's ladder, or there's no lower level within the cap (for example `low` on OpenAI Codex models), there's no Jev call and your level is sent.

**A `/reasoning` change sets a new cap.**

- Changing `/reasoning` mid-session on the same model makes the new level the cap. The session stays in `auto`, and Jev is asked again next time. For example, after `/reasoning max`, a reply to `thanks!` can still go out below `max`.
- Use `/switchyard effort pin` to send your level unchanged.
- TUI windows opened before an install keep their old plugin code until restarted.

**Model switches re-baseline.** A model switch or fallback reads the new level and keeps the current mode.

**Fail closed to your level.** A Jev timeout, error, invalid or missing answer, or missing data acknowledgement all mean your level is sent unchanged.

**The current message decides.** Jev answers two questions about your current message: an effort choice, and a `stakes` score from 0 to 1. Code, not Jev, applies the result:

- A stakes score of 0.5 or more never lowers your level. The 0.5 threshold is provisional, not a measured accuracy guarantee.
- After a failed tool call, the level is never lowered below yours.

**Fresh context per turn.** Tool outcomes and the "stuck" flag reset at each new user turn. The stuck flag reflects only the latest tool call.

**Fewer calls.** Jev is asked only when the context changes: a new turn, a tool outcome that flips the stuck flag, a new cap, or a step-level ask. Retries in the same context reuse the last choice.

**Step-level adaptation, bounded.** In a long turn, Switchyard can ask again after routine read-only tool rounds. All of these must hold:

- the request isn't asking for a change (no `fix`, `edit`, `write`, `delete`, `deploy`, …);
- the turn has no high-stakes signal;
- no tool call failed;
- no write tool ran this turn.

Limits on step asks:

- at least 2 routine read rounds in a row, and at least 3 rounds since the last ask;
- at most 4 per turn, and none after two decisions agree;
- each one offers only your level and one level below.

After a write tool, the next request goes back to your level with no Jev call (`kept_requested_after_write`). Set `adaptive_reasoning_effort_step_adaptation` to `false` for one decision per turn.

**Monotonic warm-cache hold.** Only request-scoped effort (or OpenRouter Claude `verbosity`) fields change (aside from stripping legacy persisted Switchyard receipt lines from older histories when adaptive-effort middleware is active). Once a session has a warm cached prefix (`>= 16,000` cached tokens observed via `post_api_request`, or estimated from system prompt plus replayed history through the last assistant turn), Switchyard holds the wire effort monotonically for the 1-hour cache window (`warm_cache_latched`, no Jev calls): it never lowers back down, and only rises monotonically up to your cap on a failed tool call, local high-effort/high-stakes turn, or scan-blocked turn. The hold releases automatically after 1 hour idle, a `/reasoning` cap change, a model/route change, or `/switchyard effort pin|auto`.

**Opt-in sub-16K cost-aware cache protection.** With adaptive effort already enabled, set `cache_cost_protection: true` to check proposed `high` to `low` changes on the Nous Chat Completions route for `openai/gpt-6.2-sol`. The [small-12 benchmark](BENCHMARKS.md#adaptive-reasoning-effort-abba-small-12-general-cwd-16-turns) observed reduced cache reads on that change. Switchyard requires a recent positive read from the immediately preceding request on the same route, a matching prefix, and applicable input and cache-read rates. The in-memory prefix fingerprint expires for this check after five minutes. To provide rates, use a current [approved registry](MODEL-ROUTING.md#optional-cost-aware-cache-protection-cache_cost_protection) with a unique approved entry for the route, an explicit `base_url` of `https://inference-api.nousresearch.com/v1`, and your applicable standard rate card. Hermes does not supply rates for this route at the pinned version.

When the estimated cold-prefix premium reaches `cache_cost_min_incremental`, Switchyard retains `high` within your cap and reports `cache_cost_protected` in `/switchyard effort status`. The estimate covers prefix input alone. Ordinary effort rules apply with missing rates or evidence, on other effort or provider changes (including Anthropic adaptive thinking), or when tool schema deferral is enabled. The check has no new hosted calls and keeps the existing `/reasoning` cap, pin and failed-tool recovery rules.

Offline replay for the sub-16K case in #217 used synthetic rates of 2.50 USD per million input tokens and 0.60 USD per million cache-read tokens. The ordinary decision for this follow-up was low effort.

| Observed cache reads | Opt-in prefix premium | Normal effort | With protection |
| ---: | ---: | --- | --- |
| 0 | — | Low | Low |
| 300 | 0.00057 USD | Low | Low |
| 1,046 | 0.0019874 USD | Low | Low |
| 3,502 | 0.0066538 USD | Low | High via cost protection |
| 16,000 and 22,000 | — | High via the existing latch | High via the existing latch |

The same-turn recovery replay also held effort after the first successful tool call without asking Jev again (#279).

**Delegated tasks keep their own state.** A subagent or background fork that shares the session ID but runs under a different task ID gets its own level, model, mode, cached choice, and tool outcomes. It never changes the foreground cap or mode, and `/switchyard effort` neither reads nor changes it.

**Compression rotation.** When compression moves the session to a new ID before the first request of a turn:

- The turn keeps its original task ID. A `pin` or `auto` you set before that message still applies, because the controller also accepts the task ID that holds the pending mode.
- If you change the mode more than once before that request, only the last command applies, even if the commands were stored under IDs from before and after the rotation.
- Hermes calls `pre_llm_call` once per user turn with an empty `parent_session_id` for foreground turns. Switchyard uses that to bind the first rotated request to the foreground state, so `/switchyard effort status` shows it.
- A delegated child always has a parent ID and stays isolated.
- If the host doesn't send `parent_session_id`, Switchyard doesn't guess: the task keeps separate state under the normal cap.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `adaptive_reasoning_effort` | `false` | Opt-in master switch. `false` (default) keeps the feature off, sends no message text, and registers no `llm_request` middleware. |
| `adaptive_reasoning_effort_mode` | `auto` | Starting mode for new sessions when adaptive effort is enabled: `auto` or `pinned`. |
| `adaptive_reasoning_effort_exclude_models` | `["typesafe/jev-router*"]` | Model name patterns (case-insensitive wildcards, such as `["typesafe/jev-router*", "*astra*"]`) that are never touched and never trigger a Jev call. Defaults to `["typesafe/jev-router*"]` so Switchyard does not stack a second Jev decision in front of OpenRouter's `typesafe/jev-router` (whose handling of client-sent effort is unverified live). Setting this list explicitly replaces the default; set `[]` to include every model. |
| `adaptive_reasoning_effort_allow_raise` | `false` | Opt-in. When `true`, `auto` may go one level above your level after a failed tool call; once raised, the higher level holds for the rest of that turn and resets on the next turn. |
| `adaptive_reasoning_effort_deadline_seconds` | `0.0` | How long to wait for Jev: `0.0` (default) uses the route default (`0.7 s` on OpenRouter, `0.4 s` on direct TypeSafe); explicit values from `0.1` to `1.5` s apply on every route. In `hermes switchyard status --json`, `settings.deadline_seconds` is `null` when using the route default (in-session `session_status()` shows the resolved float). On timeout, your level is sent unchanged. |
| `adaptive_reasoning_effort_step_adaptation` | `false` | Opt-in. When `true`, allows bounded step-level asks after routine read-only rounds (at most one level below yours). `false` (default) makes one decision per turn. |
| `cache_cost_protection` | `false` | Opt-in check for a supported sub-16K `high` to `low` change with a matched cached prefix and local rates. |
| `cache_cost_min_incremental` | `0.002` | Minimum estimated input premium in the declared currency. |
| `adaptive_reasoning_effort_receipt_mode` | `auto` | Retained for compatibility (`auto`, `always`, `off`). Switchyard no longer appends receipt lines to replies; inspect via `/switchyard effort status` or `summary`. |
| `adaptive_reasoning_effort_receipt_line` | `true` | Legacy on/off (`true` → `auto`, `false` → `off`). Prefer `adaptive_reasoning_effort_receipt_mode`. |
| `adaptive_reasoning_effort_default` | `medium` | Deprecated and unused since 0.5.4. |

Example:

```text
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_exclude_models '["typesafe/jev-router*", "*astra*"]'
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_mode pinned
```

Settings are read when the plugin loads. Start a new session, and restart the gateway for messaging platforms, after a change.

## Records and statistics

Every decision appends one record to `effort-history.jsonl` in the plugin data folder (in-place append through 2,250 retained rows—2,000 target plus 250 slack—while within 2 MiB and the 4,096-character line cap, using a cached raw line count on the fast path and re-reading the bounded tail on cache misses; compaction rewrites to at most 2,000 valid records and a `7/8` byte target of `1.75 MiB`, leaving `1/8` free, dropping malformed or oversized lines while preserving valid legacy `v0.5.4` and current schema-1 rows). Each record holds:

- session and turn ID, model, and mode
- requested level, sent level, and cap
- reason code
- whether Jev was called, plus its latency, confidence, and stakes score
- the stuck flag
- optional accounting fields when available: `jev_provider` (`openrouter` or `typesafe`), `jev_usage`, `jev_cost_usd`, and main-model `cache_read_input_tokens` / `cache_creation_input_tokens`

No message text is stored.

`hermes switchyard stats [--since 24h]` includes a `reasoning_effort` section:

- levels requested and sent
- how often effort was lowered, unchanged, or raised
- reasons
- Jev calls per request, latency p50/p95, and recorded Jev cost (`jev_calls_costed`, `jev_cost_usd_total`, `cost_total_known`)
- retained window coverage (`first_recorded_at`, `last_recorded_at`, `truncated`)

To find the level actually sent, use `/switchyard effort status`, `/switchyard effort summary`, these records, or a request dump. The status bar shows your cap, not the per-turn level.

## Hermes integration point

This feature requires Hermes 0.21.4 or later: `PluginContext.register_middleware("llm_request", ...)` plus `hermes_cli.middleware.apply_llm_request_middleware`. Hosts without that API record `noop_seam_unavailable` and change nothing. The `/switchyard` command and its collision-safe `/hermes-switchyard` alias are registered only when the host provides `register_command`.

Model routing (`jev_model_route`) stays advisory (`applied: false`). This feature is the one that actually changes a request.

## Receipt fields and reason codes

`hermes switchyard status --json` includes `reasoning_effort_adapter` with the effective settings. `last_receipt()` in `hermes_switchyard.reasoning_effort_adapter` returns the last decision with `status`, `effort` (the level sent), `requested_effort`, `cap`, `mode`, `reason_code`, and `applied`.

| Group | Reason codes |
| --- | --- |
| Decided | `jev_selected`, `jev_step_selected`, `local_trivial` (`jev_called: false`), `warm_cache_latched` (`jev_called: false`), `cache_cost_protected`, `cached`, `cached_unchanged` |
| Passed through | `no_room`, `pinned`, `excluded_model`, `no_host_effort`, `reasoning_disabled`, `unsupported_route`, `disabled` |
| Kept your level | `invalid_choice`, `kept_requested_local_high_effort` (`jev_called: false`), `kept_requested_on_jev_timeout`, `kept_requested_on_jev_failure`, `kept_requested_ack_required`, `kept_requested_no_task_text`, `kept_requested_restricted_text`, `kept_requested_high_stakes`, `kept_requested_after_tool_failure`, `kept_requested_after_write`, `kept_requested_low_confidence`, `kept_requested_metadata_change_request`, `kept_requested_metadata_high_stakes` |

A metadata-only decision also has `scan_reason` `metadata_only`.

`kept_requested_low_confidence` means Jev chose a lower level with confidence below 0.5 (`LOWER_MIN_CONFIDENCE`). The route-clamped requested level (for example, `xhigh` clamped to `high` on routes without `xhigh`) is sent and reused while the turn's decision context remains unchanged (a tool failure or cap change can still trigger a new decision in the same turn).

Since 0.5.5, `pinned_by_user_change` is no longer used: a `/reasoning` change sets a new cap and keeps `auto`.
