# Hermes Switchyard

Version: 0.6.2

**Switchyard routes small turn decisions in [Hermes Agent](https://github.com/NousResearch/hermes-agent) through Jev, acts only within local limits you set, and writes a local receipt for each one.**

Every turn, an AI agent makes small calls: *Which skill fits this request? Does "thanks!" really need maximum reasoning effort? Which button on this page should I click?* Switchyard hands those questions to [Jev](https://typesafe.ai/blog/introducing-system-one-models-and-jev), a fast decision model that answers in a few hundred milliseconds. Code in the plugin then acts on the answer within limits you set, and writes a local receipt of what happened.

![Rail-yard map of Hermes Switchyard: bounded decisions pass local policy before Hermes acts](docs/assets/hermes-switchyard-overview.png)

## New here?

If these terms are unfamiliar, here is the 30-second version. The [Concepts primer](docs/CONCEPTS.md) has more.

- **Hermes Agent** is an open-source AI agent you chat with in your terminal. It uses a main language model of your choice and can run tools.
- **A plugin** is an add-on Hermes loads at startup. Switchyard is one.
- **Jev** is a separate, fast model from TypeSafe for small multiple-choice, scoring, and yes/no questions. You call it through **TypeSafe** or **OpenRouter** with your own API key. It is billed separately from any ChatGPT or Codex subscription.
- **A skill** is a packaged set of instructions (a `SKILL.md`) that teaches Hermes one kind of task.

## What Switchyard does for you

| Feature | What you'll notice | On by default? |
| --- | --- | --- |
| **Decision tools** | Six explicit tools for typed multiple-choice checks, single/multi-skill picks, model recommendations, and re-ranking past-session search. | Available as tools |
| **Adaptive reasoning effort** | Easy turns like "hi" or "thanks" go out at lower effort while `/reasoning` stays the cap. Inspect decisions with `/switchyard effort status` or `summary` (no reply line appended). **Performance note:** registers `llm_request` middleware and changing effort can invalidate warm provider prompt caches. | No (opt-in) |
| **Automatic skill routing** | Picks and loads a matching skill from your catalog at turn start. **Performance note:** adds a blocking pre-LLM Jev call before first token on non-light turns. | No (opt-in) |
| **Computer use** | Exposes `jev_computer_use` under `hermes_switchyard` and adds its system-prompt guidance to drive a public web page or desktop app. | No (opt-in) |
| **Source prefetch** | Ask "In notes.md, find the retry limit" and the exact passage is ready before Hermes answers. | No (opt-in pilot) |

Some things Switchyard deliberately does **not** do: it never switches your main model, never logs into websites for you, and never treats "Jev said done" as proof a task is finished.

## Quickstart

**You need:** Hermes Agent **0.21.3+** (0.21.4+ for adaptive effort; 0.21.6+ for UI/config-command setup), one **TypeSafe** or **OpenRouter** API key, and to be comfortable sending **public or sanitized** task text to that provider. See [Privacy at a glance](#privacy-at-a-glance).

1. **Install and enable** from the reviewed Hermes catalog:

   ```text
   hermes plugins install hermes-switchyard --enable
   ```

   Or use the Desktop one-click link: `hermes://plugin/install?catalog=hermes-switchyard` (installs the latest reviewed catalog release). To inspect before enabling, run `hermes plugins install hermes-switchyard --no-enable` and then `hermes plugins enable hermes-switchyard --no-allow-tool-override`.

   To install directly from the public GitHub repository instead (for example to pin an exact reviewed commit, or if a catalog release predates `0.6.1` and you need the `hermes hermes-switchyard` CLI alias):

   ```text
   hermes plugins install bgrablin/hermes-switchyard --no-enable
   hermes plugins enable hermes-switchyard --no-allow-tool-override
   # or pin a reviewed commit SHA: hermes plugins install bgrablin/hermes-switchyard --ref <SHA> --enable
   ```

   Hermes security-scans GitHub source installs first.

2. **Add your key.** You type it into a masked prompt, so never paste it into a command, chat, URL, or file:

   ```text
   hermes switchyard setup --provider typesafe
   # or: hermes switchyard setup --provider openrouter
   ```

   On Hermes 0.21.6+, you can also save `TYPESAFE_API_KEY` or `OPENROUTER_API_KEY` in Desktop **Settings → Plugins** or `hermes plugins config hermes-switchyard` (stored in `.env`, never `config.yaml`), then run `hermes switchyard ensure-toolsets`.

3. **Start a fresh Hermes session**, then check that everything is wired up:

   ```text
   hermes switchyard status --json
   hermes plugins doctor hermes-switchyard --ci
   ```

   `status` should say `ready`. That means your key is present and the six default decision tools are callable (`jev_computer_use` stays `opt_in_disabled` until `computer_use_enabled: true`). It does not make a Jev call.

4. **Optional: make one real (billed) test call** with public sample data:

   ```text
   hermes switchyard test --live --public-or-sanitized-data-ack
   ```

   This reports `passed` only after Jev actually answers.

**If something looks off:**

- **The install was blocked by a security scan.** Read the findings before you approve anything. A blocked install is not a success, and adding `--force` just to get past it defeats the point.
- **A running session doesn't see the plugin.** Sessions load plugins at startup. Start a new session, and run `hermes gateway restart` if you use the gateway.
- **Doctor passes but something still fails.** Plugin Doctor checks that the plugin is registered. It does not check your account, your key, or answer quality.
- **For anything else,** see [Troubleshooting](#troubleshooting) or the full [setup guide](docs/SETUP.md).

In an earlier 0.5.4 source-install baseline ([first-run check](docs/FIRST-RUN.md)), the local install steps took about 9 seconds; catalog installs, key entry, and a first live answer were not timed.

## What you'll see

On a clean install, Switchyard adds **zero hooks, zero `llm_request` middleware, and no text under assistant replies** — it only registers the six explicit Jev decision tools until you opt into background features.

When you opt into adaptive reasoning effort (`adaptive_reasoning_effort: true`) or automatic skill routing (`automatic_skill_recommendation: true`), Switchyard records every decision locally instead of appending `Reasoning: …` lines to assistant replies (`transform_llm_output` is not registered). Use the session commands and local CLI to see what happened:

```text
/switchyard effort status
  Cap high · last sent low · auto · why: local decision
  last 2 decisions (cap -> sent, why, latency):
    high -> low, local decision, no call
    high -> high, consequential request, 218 ms
```

Your status bar keeps showing your `/reasoning` level, which is the **cap**. `/switchyard effort status` and `summary` show what was actually **sent** on each turn. (An older historical rendering of appended receipt lines is kept in [docs/assets/effort-receipts-recorded.png](docs/assets/effort-receipts-recorded.png); current releases keep assistant replies clean, and while adaptive-effort middleware is enabled they still strip legacy persisted receipt lines from older histories before replay to the model.)

Useful commands:

| Command | Shows |
| --- | --- |
| `/switchyard effort status` | The last effort decision and why |
| `/switchyard effort summary` | Effort choices this session, with local and cloud counts |
| `/switchyard effort pin` / `auto` | Always send your level / let Switchyard lower it again |
| `hermes switchyard wow` / `/switchyard wow` | 7-day read-only local summary, including `recorded_cost` (routing receipts only) and `skills_refetched` |
| `hermes switchyard receipt` | The latest skill-routing receipt as formatted JSON |
| `hermes switchyard receipt --human` | A readable summary of the decision, selected skill, verified load result, and (when present) `hosted_gate` reasons, `top_candidate`, and shortlist size |
| `hermes switchyard receipt --json` | The latest skill-routing receipt as compact JSON |
| `hermes switchyard stats` | Totals across recent turns, including `hosted_gate_reasons` and `skill_refetched` counts/rates |

`--human` also formats receipt history selected with `--session` or `--last`. JSON remains the default. A receipt records a decision. It does not prove the answer was correct or a browser task finished. More: [adaptive effort](docs/ADAPTIVE-REASONING-EFFORT.md) · [skill routing](docs/AUTOMATIC-INTEGRATION.md).

## Privacy at a glance

Jev is an external service. Here is what each feature sends to it:

| Feature | What goes to Jev | What never goes | How to keep it local |
| --- | --- | --- | --- |
| **Adaptive effort** (off by default) | When opted in: up to 1,200 characters of your **current message**, after secret scrubbing, plus simple status flags | Earlier messages, memory, tool output, files | Leave `adaptive_reasoning_effort` → `false` |
| **Skill routing** (off by default) | When opted in: up to 4,000 characters of your **current message**, after secret scrubbing, plus your skill **names**. When Hermes supplies no policy for the turn, a local scan runs first; text Hermes explicitly authorizes skips that scan. If you also opt in with `automatic_skill_hosted_detail`, `descriptions` / `excerpt` send bounded detail for stage-two finalists, and `compact_descriptions` sends one scanned, redacted ≤120-character snippet per offered skill in stage one (failing snippets fall back to bare names) | Full skill bodies, history | Leave `automatic_skill_recommendation` → `false`, or set `automatic_skill_routing_mode` → `local_only` |
| **Decision tools** | What the model passes to the tool. Only `jev_session_search_rerank` redacts anything (both its result cards/previews and the recall question, failing open with `redaction_unavailable` and no provider call when Hermes egress redaction is unavailable) | — | `public_or_sanitized_data_ack` → `false` |
| **Computer use: browser** (off by default) | When opted in (`computer_use_enabled: true`) and called: the goal and a bounded view of the page (labels, visible text, recent steps). Values you ask it to type are masked out where they echo back (best-effort: a value copied into a host name or transformed by the page can slip through) | Your logins, cookies, files | Leave `computer_use_enabled` → `false` |
| **Computer use: desktop** (off by default) | When opted in (`computer_use_enabled: true`) and called: the goal, app and window title, control labels, visible context, and recent actions on every step. This is **not** masked, so typed values or signed-in app content can reappear | — | Leave off, or use only on public/sanitized apps and values |
| **Source prefetch** (off by default) | Your lookup question, plus text from 1–8 files you name (80,000 bytes max in total). If the scrubber would change anything, nothing is sent and Hermes handles the request normally | Anything outside the folder you approve | Leave it off |
| **Stuck advice** (off, `cross_tool_stuck_detection`) | After three consecutive errors across 2+ tools: up to three redacted error excerpts (≤500 chars each) and generic tool categories, once per scoped turn within a 0.8 s budget ([details](docs/FEATURE-EXPANSION.md)) | Scoped IDs and concrete custom/MCP tool names as metadata | Leave it off |
| **Smart approval provider** (off, `smart_approval_provider`; also needs `auxiliary.approval.provider: switchyard-approvals`) | Command and operator policy (up to 4,000 chars each) only after local checks pass and scrubbing leaves both unchanged; routes by `auxiliary.approval.model` (defaulting to TypeSafe `jev-latest` when `TYPESAFE_API_KEY` is present, else OpenRouter `typesafe/jev-1.13`) and never sends one provider's key to the other ([details](docs/FEATURE-EXPANSION.md)) | Commands matching known credential/irreversible patterns; inputs over the limits or changed by scrubbing are not sent | Leave it off |

Some turns never reach Jev:

- Obvious greetings, thanks, unmistakable coding/debugging turns (tracebacks, diffs, multi-file refactors), and warm `>= 16k`-token prompt-cache holds are decided on your machine without calling Jev.
- When Hermes supplies no policy for the turn, messages with document markings such as `proprietary`, `company confidential`, or a standalone `Confidential` banner stay local.
- If your Hermes version lacks its secret scrubber, skill routing falls back to local matching and adaptive effort sends only message *shape* (length buckets and flags), no text.

**The fine print, in plain words:**

- Scrubbing catches *recognizable* secrets such as API keys, passwords in URLs, and auth headers. It is pattern-based and can miss new formats.
- Ordinary words like "password," and email addresses or phone numbers, are not treated as sensitive.
- The acknowledgement settings (`public_or_sanitized_data_ack`, `automatic_skill_public_or_sanitized_data_ack`) record *your* promise that inputs are public or sanitized. They are not a data-loss-prevention system.
- **Don't send secrets, credentials, payment data, or private or employer content** through Switchyard.

On a clean install, **no background feature sends data to Jev automatically** — only explicit `jev_*` tool calls you invoke talk to Jev. If you opt into automatic skill routing or adaptive effort later, you can still keep them local or disable them anytime:

```text
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort false
```

Source prefetch (`evidence_finder_enabled`), stuck advice (`cross_tool_stuck_detection`), and the smart approval provider (`smart_approval_provider`) are off by default and can send data only when you enable them, so leave them off.

The consequential-tool gate (`consequential_tool_gate`), repeated-line compaction, retrieved-text screening, and browser plan cache run only on your machine and send nothing to Jev themselves.

Start a fresh session after changing settings. The full rules are in [setup](docs/SETUP.md) and [automatic routing](docs/AUTOMATIC-INTEGRATION.md).

## Supported features

The complete list of what Switchyard adds to Hermes:

| Surface | Available now | Default |
| --- | --- | --- |
| Tools (7) | `jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`, `jev_computer_use` | Callable when the `hermes_switchyard` toolset is selected (see [Toolsets](#toolsets-and-session-exposure)); `jev_computer_use` also needs `computer_use_enabled: true` |
| Hooks (10) | `pre_llm_call` (skill routing and effort capture), `post_llm_call` (clears capture and stages a predicted skill), `post_tool_call` (effort, skill re-fetches, speculative verification, and staging signals), `post_api_request` (token counts), `pre_tool_call` (requests approval), `on_tool_start` (experimental field projection), `transform_tool_result` (output handling, stuck advice, and experimental field projection), `subagent_start` / `subagent_stop` (cohort route observations), and `on_skill_lifecycle` (refreshes staged skill fingerprints) | All opt-in |
| Middleware (2) | `llm_request` adapts effort or defers tool schemas. `tool_execution` plans cohort routes and can reuse a completed verification for a matching foreground terminal call | Opt-in through the corresponding feature settings |
| Cohort subagent routing | The `switchyard-cohort` delegation backend: for eligible 2–16 task `delegate_task` spawns (otherwise falling back to the default route without calling Jev when tasks fail scanning/redaction, consent is off, or Jev errs), one bounded Jev call informs a local optimizer that picks a configured route per task for join time, cost, and repair risk | Experimental opt-in, unmeasured live: `cohort_delegation_routing: true`, `delegation.backend: switchyard-cohort`, and two or more entries under `delegation.backends.switchyard-cohort.routes` |
| Predictive skill staging | After a turn, one background Jev call predicts the next turn's skill from a redacted summary of at most 500 characters, at most 8 `tool:` / `ext:` signals, and at most 24 locally shortlisted skills. A matching next turn preloads that skill with no blocking Jev call or routes over at most 8 staged skills | Experimental opt-in, unmeasured live: `predictive_skill_staging: true` with automatic skill routing in hosted_sanitized load mode |
| Speculative verification | After an eligible edit, Jev ranks approved recipes for local execution. Matching foreground terminal calls can reuse a completed result for the declared inputs and execution identity | Experimental opt-in, unmeasured live |
| CLI | `hermes switchyard setup`, `status`, `test`, `receipt`, `stats`, `guide`, `ensure-toolsets`, `cleanup` (alias: `hermes hermes-switchyard ...` in 0.6.1+ if another plugin claims `switchyard`) | Run when you want |
| CLI (offline) | `hermes switchyard lint-skills [--json]` flags ambiguous descriptions ([guide](docs/LINT-SKILLS.md)); `hermes switchyard scan-catalog PATH` reviews package/MCP content with hashes and coverage gaps ([guide](docs/FEATURE-EXPANSION.md)) | Explicit only; no network, no edits |
| Local report | `hermes switchyard wow` and `/switchyard wow` summarize what Switchyard recorded locally, including `recorded_cost` (routing receipts only) and `skills_refetched` ([guide](docs/WOW-LOCAL-REPORT.md)) | Last 7 days; read-only |

What each tool is for:

- **`jev_skill_select`** picks one skill from a catalog. **`jev_skill_select_many`** picks several for a multi-part task. Neither loads skills; only the automatic hook does that, one skill per turn.
- **`jev_assess`** asks Jev typed questions (multiple-choice, score, or yes/no) and validates the answers.
- **`jev_model_route`** and **`jev_model_route_approved`** *recommend* a model. They never switch it.
- **`jev_session_search_rerank`** reorders Hermes' past-session search results for recall questions.
- **`jev_computer_use`** drives a public web page or a desktop app, one Jev decision per step.

`hermes plugins doctor` reports zero hook registrations by default, or one with source prefetch enabled. With the opt-in features on, several handlers share `pre_llm_call`, `post_tool_call`, and `transform_tool_result`. The manifest lists ten distinct hook kinds, including three optional tool hooks (`pre_tool_call`, `on_tool_start`, and `transform_tool_result`), two optional subagent observers (`subagent_start` and `subagent_stop`), and one optional skill lifecycle observer (`on_skill_lifecycle`).

### Automatic source prefetch (opt-in pilot)

Ask Hermes normally: "In notes.md, find the retry limit." With `evidence_finder_enabled` set to `true` and `evidence_finder_root` pointing at an approved folder, Switchyard finds the exact passage before Hermes' first model call. There's no slash command or tool to learn. If the request doesn't fit the pattern, or the evidence is uncertain, Hermes searches and reads files as usual. See [setup and limits](docs/SOURCE-FINDER.md).

### Cohort subagent routing (experimental opt-in, unmeasured live)

Set `cohort_delegation_routing: true` in Switchyard settings and configure `delegation.backend: switchyard-cohort` with two or more candidate entries under `delegation.backends.switchyard-cohort.routes` in Hermes `config.yaml`:

```yaml
delegation:
  backend: switchyard-cohort
  backends:
    switchyard-cohort:
      routes:
        - tier: fast
          model: fast-model
        - tier: deep
          profile: deep-profile
          label: Deep
```

Single-task or >16-task calls, control actions (`list`/`steer`/`stop`/`continue`), tasks whose goal or context is flagged by the local scan or altered by redaction, revoked consent, and Jev timeouts or errors all fall back to Hermes' default route without changing `delegate_task` arguments.

### Speculative verification

Enable this only for a workspace you operate with trusted, deterministic checks. Each recipe declares its foreground terminal command, equivalent argument list, and all workspace inputs. Commands run with a reduced environment in a private temporary copy of those inputs. They run with the host process's permissions, so the snapshot provides no OS sandbox.

```yaml
speculative_verification: true
public_or_sanitized_data_ack: true
speculative_verification_root: /path/to/workspace
speculative_verification_recipes:
  - id: unit
    version: "1"
    description: Run the workspace unit tests
    command: python -m unittest discover -s tests
    argv: [python, -m, unittest, discover, -s, tests]
    inputs: ["src/**/*.py", "tests/**/*.py"]
```

A matching foreground terminal call reuses a completed result only when it passes an explicit absolute `workdir` resolving to the configured root, the command matches the recipe verbatim (ignoring outer whitespace), no non-recipe `terminal` command has run since that verification started (and none in that session has changed persistent shell state), the declared inputs (contents and execute bits) and execution identity still match, and Hermes' own pre-dispatch checks (hosted-scope refusal, compressed-argument guard, hardline policy, and `pre_tool_call` hooks) would run the call unchanged. A reused result goes through Hermes' foreground terminal finalizer (secret redaction, truncation, and exit-code hints) when the host provides it. Jev receives the edited relative path and screened recipe IDs and descriptions; use public or sanitized names and descriptions because local screening is not DLP. A terminal cache miss uses normal Hermes dispatch immediately without waiting for background work.

## Automatic skill recommendations

**Opt-in (default off).** Enable with `automatic_skill_recommendation: true` (and start a fresh session). At the start of an eligible turn, Switchyard looks at your active profile's skills and works out which one fits. When opted in, it defaults to asking Jev (`hosted_sanitized` + `load`), then loads the winner through Hermes' normal skill loader inside a clear frame so the model sees it is already loaded. **Performance note:** hosted routing adds a blocking pre-LLM Jev call before first token on non-light turns (`automatic_skill_early_light_bypass_before_discover` is on by default so greetings skip catalog discovery). You'll find the details in its receipt.

- **You stay in charge.** If you name a skill yourself, that wins and Switchyard stays out of the way.
- **It can say "none."** No good match, an unclear answer, or a failed check all mean no skill is loaded, which is normal.
- **Spill-safe and setup-aware:** if a framed `SKILL.md` would exceed Hermes' `hooks.output_spill.max_chars` limit (10,000 characters by default), Switchyard sends a short pointer instead and records `load_deferred`; skills that still need setup are skipped and fall back to advisory context.
- **Optional repeat-view dedup:** `automatic_skill_record_skill_view` (default `false`) records pre-loads in Hermes' repeat-view check; keep it off until live re-fetch rates justify its retry/undo trade-off.
- **Keep it local:** `automatic_skill_routing_mode=local_only` uses on-device word matching only.
- **Suggest, don't load:** `automatic_skill_consumer_mode=advisory`.

Neither setting affects your normal Hermes model calls or the explicit Jev tools. Gates and receipt fields: [routing details](docs/AUTOMATIC-INTEGRATION.md). Step-by-step setup: [automatic setup](docs/AUTOMATIC-SETUP.md).

## Computer use

**Opt-in (default off).** Set `computer_use_enabled: true` and start a fresh session to expose `jev_computer_use` (under the `hermes_switchyard` toolset) and its system-prompt guidance. `jev_computer_use` handles two kinds of goals:

- **Public web pages:** It opens a fresh, throwaway Chromium profile. It never attaches to your signed-in browser, never logs in, and never uploads files. If a form needs text, the model supplies the values in `text_inputs`. Jev picks *where* to type, and the values are never sent to it directly. Copies that echo back on the page are masked on a best-effort basis.
- **Desktop apps:** It uses Hermes' Cua Driver on supported systems.

When a run thinks it's finished, it returns a *completion candidate* with `verified: false`. The browser receipt has a stricter dual-gate verified state, but the current loop never reaches it; see the [browser guide](docs/DOM-BROWSER-BACKEND.md#action-evidence). The receipt shows whether it stopped because a local check passed (for example, "the URL equals …") or because Jev decided it was done. Either way, check the result yourself before treating it as done. Destination rules, receipts, and recovery: [browser and desktop guide](docs/DOM-BROWSER-BACKEND.md).

## Toolsets and session exposure

Hermes only lets a session call a plugin tool when that tool's **toolset** is turned on. Switchyard registers its seven tools under one toolset:

| Toolset | Tools |
| --- | --- |
| `hermes_switchyard` | `jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`, `jev_computer_use` |

With Hermes' default selection, it is on, and `hermes switchyard setup` adds it to your CLI toolsets. `jev_computer_use` stays hidden until you set `computer_use_enabled: true`; desktop runs still use Hermes' own computer use tool. One exception: if Hermes' coding focus mode (`agent.coding_context: focus`) is active, it overrides that list for sessions without `-t`. Check with `hermes switchyard status --json`. Watch out when you pin toolsets with `-t`: a pin **replaces** the defaults.

- Pinning only `hermes_switchyard` exposes the six decision tools, plus computer use when it is enabled.
- A pin listing only other toolsets exposes none of the seven tools.

To expose all seven in one CLI session, enable computer use and run:

```text
hermes -t hermes_switchyard chat
```

`hermes switchyard status --json` tells you what a **fresh** session would get. It reports "registered" (Hermes knows the tool) and "callable" (the session can use it) separately. See [Confirm what a session exposes](docs/SETUP.md#confirm-what-a-session-exposes).

## Configuration

Clean installs keep background hooks, `llm_request` middleware, and `jev_computer_use` off so nothing slows down turns you did not opt into. Common adjustments:

| I want to… | Run |
| --- | --- |
| Opt into automatic skill routing | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_recommendation true` |
| Keep opted-in skill routing on my machine | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only` |
| Get opted-in skill suggestions without auto-loading | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_consumer_mode advisory` |
| Opt into adaptive reasoning effort | `hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort true` |
| Opt into `jev_computer_use` | `hermes config set plugins.entries.hermes-switchyard.settings.computer_use_enabled true` |
| Pin `/reasoning` in new sessions when effort is enabled | `hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_mode pinned` |
| Choose a provider explicitly | `hermes config set plugins.entries.hermes-switchyard.settings.jev_provider typesafe` (or `openrouter`) |

Start a fresh session after any change. On Hermes 0.21.6+, you can also edit settings interactively with `hermes plugins config hermes-switchyard` or Desktop **Settings → Plugins**. Every setting, grouped by feature and explained: [Configuration reference](docs/CONFIGURATION.md).

## Troubleshooting

`hermes switchyard status --json` and routing receipts report a **reason code** when something didn't happen. A reason code names the gate that stopped it; it isn't necessarily a bug:

| Reason | What it means | What to do |
| --- | --- | --- |
| `tools_not_registered` / `not_registered` | Hermes didn't register the plugin's tools. | Enable the plugin and start a fresh session. |
| `tools_not_callable` / `toolset_not_selected` | The tools are registered, but this session hasn't turned on their toolset. | Select `hermes_switchyard`, and check `agent.disabled_toolsets`. |
| `credential_required` | No key for the provider Switchyard is set to use. | Run `hermes switchyard setup --provider …` for that provider. |
| `ack_required` | A public/sanitized acknowledgement setting is off. | Decide whether your input is public or sanitized first. Only then turn the setting back on. |
| `consumer_contract_unmet` | Skill routing is in `advisory` mode, so it won't pay for a Jev call. | Switch to `load` only if you want skills loaded automatically. |
| `local_scan_restricted_data` / `local_scan_restricted_marking` | The local scan found marked or restricted content, so the turn stayed local. | Keep this input local. Don't try to get around the scan with different wording. |
| `per_turn_policy_denied` / `per_turn_policy_invalid` | Hermes' own per-turn policy refused hosting, or sent something malformed. | Check the host policy. This turn stays local. |
| `client_unavailable` / `provider_request_failed` | No working Jev client, or the provider call failed. | Check your key, provider, and account balance, then read the receipt. Don't assume a fallback happened. |

**Checking adaptive effort decisions:**

- Switchyard does not append `Reasoning: …` lines under replies (`transform_llm_output` is not registered). Use `/switchyard effort status`, `/switchyard effort summary`, or `hermes switchyard stats` instead.
- Adaptive reasoning effort is **off by default**. Enable `adaptive_reasoning_effort: true`, start a fresh session (Hermes 0.21.4+), and confirm your model does not match `adaptive_reasoning_effort_exclude_models` (default `["typesafe/jev-router*"]`).

`/switchyard effort status` shows the current state. If another installed plugin (such as `nvidia-switchyard`) also registers `hermes switchyard` or `/switchyard`, use the collision-safe aliases `hermes hermes-switchyard <subcommand>` (CLI) and `/hermes-switchyard <subcommand>` (in-session slash command) instead. More status reasons, browser startup, and toolset pins: [setup guide](docs/SETUP.md).

## Uninstall and rollback

**Pause it** (keeps the installed files):

```text
hermes plugins disable hermes-switchyard
```

**Roll back:** `hermes plugins update hermes-switchyard` moves you *forward*, so it is not a rollback. To return to an earlier version, reinstall that exact reviewed Git commit through your normal security review. Note that downgrading to `0.6.0` or earlier causes the next history compaction to drop `receipt-history.jsonl` records containing `0.6.1` optional fields or consumer statuses (`hosted_gate`, `offered_names`, `model_skill_views`, `skill_refetched`, `load_deferred`, `already_loaded`).

**Remove it** once you no longer need its local data:

```text
hermes plugins remove hermes-switchyard
```

Before removing, save any receipts you want from the profile's `plugin-data/hermes-switchyard` folder. Start a fresh session afterwards. Don't delete a shared profile or gateway just to remove this plugin.

## What's in this release

Switchyard v0.6.2 fixes approval previews on current Hermes, failed-turn cost reporting, browser preflight for public pages, native terminal output compaction, and routing receipts. The [changelog](CHANGELOG.md) lists the fixes and compatibility changes.

**Not included:** Research Navigator (F1) and DOM Progress & Recovery (F2) remain excluded after failing their release evaluations ([PR #132](https://github.com/bgrablin/hermes-switchyard/pull/132), [PR #135](https://github.com/bgrablin/hermes-switchyard/pull/135)). Don't install those PRs or copy their settings. Follow-up work is tracked in [issue #139](https://github.com/bgrablin/hermes-switchyard/issues/139).

**Whole-turn Hermes v1.0.0 A/B & refreshed microbenchmarks.** Across 177 live whole-turn runs (`165` sessions, `openai/gpt-6.2-sol` + OpenRouter `typesafe/jev-1.13` at `b97c461`), zero-refetch skill preload hit **0.0% refetches** (`0/48` preloaded turns), opt-in `hosted_detail: descriptions` beat stock Hermes on `large-72` (`−18.4%` API calls, `−11.2%` tokens vs. `stock@60`, `−10.5%` median wall time) while remaining mixed on `scaled-247` (`code/focus`), and opt-in adaptive reasoning effort passed all 3 ABBA gates (`−9.8%` median wall time, `−47.7%` reasoning tokens). Both remain opt-in (`default: false`) until broader workloads clear default-on promotion. All four single-turn text microbenchmarks were also refreshed at `b97c461` (`12/12` single-skill vs. `7/12` lexical, `5/5` multi-skill sets, `3/3` model route, `3/3` typed assess); full tables and provenance live in [docs/BENCHMARKS.md](docs/BENCHMARKS.md#proven-vs-stock-hermes-v100-live-whole-turn-ab).

## Learn more

- [Documentation map](docs/README.md): every guide, sorted by what you want to do
- [Concepts primer](docs/CONCEPTS.md) · [Setup guide](docs/SETUP.md) · [Configuration reference](docs/CONFIGURATION.md)
- [Changelog](CHANGELOG.md) · [Release process](docs/RELEASE.md) · [Security](SECURITY.md) · [Third-party references](THIRD_PARTY.md) · [Contributing](CONTRIBUTING.md)
- Packaged [Switchyard branding image](docs/assets/hermes-switchyard-branding.png)
