# Hermes Switchyard

Version: 0.6.2

**Switchyard gives [Hermes Agent](https://github.com/NousResearch/hermes-agent) a fast helper model ([Jev](https://typesafe.ai/blog/introducing-system-one-models-and-jev)) for small multiple-choice and yes/no decisions, enforces limits you control on your own machine, and records local receipts for automatic routing and adaptive-effort decisions.**

During a conversation, an AI agent faces small logistical choices: *Which installed skill fits this task? Does "thanks!" really need maximum thinking effort? Which link on this public documentation page should I click next?* Asking a large frontier model to stop and deliberate over every small routing step wastes tokens and time. Switchyard hands those bounded questions to **Jev** — a fast decision model that answers in a few hundred milliseconds — then checks the answer against local rules before acting.

![Rail-yard map of Hermes Switchyard: bounded decisions pass local policy before Hermes acts](docs/assets/hermes-switchyard-overview.png)

## New to Hermes? Start here

If any of these terms are new, here is everything you need to read the rest of this page (the [Concepts primer](docs/CONCEPTS.md) goes deeper):

- **Hermes Agent** is an open-source AI assistant you run in your terminal (`hermes chat`), desktop app, or messaging gateway. You pick the **main model** that writes your answers and runs tools.
- **A plugin** is an add-on Hermes loads when a session starts. Switchyard is a standalone plugin — it never modifies Hermes itself.
- **A skill** is a folder with a `SKILL.md` instruction guide that teaches Hermes how to handle a specific job (for example, managing Docker containers or triaging GitHub issues).
- **A toolset** is a named group of tools a Hermes session is allowed to call. Switchyard puts all of its tools in one toolset named `hermes_switchyard`.
- **Reasoning effort** (`/reasoning` in Hermes) controls how much extra "thinking" budget your main model spends (`low`, `medium`, `high`, `xhigh`, `max`). Switchyard treats your `/reasoning` setting as a **ceiling (cap)**: when you turn on adaptive effort, it can use less effort on easy turns, never more (unless you explicitly opt into post-error raises).
- **Jev** is a specialized decision model from TypeSafe built for multiple-choice (`Choice`), rating (`Score`), and yes/no (`Noul`) questions — not chat essays. You connect to Jev with your own **TypeSafe** or **OpenRouter** API key. Those small calls are billed by TypeSafe or OpenRouter separately from any ChatGPT, Claude, or Codex subscription.
- **A receipt** is a small local JSON record saved in your Hermes profile (`plugin-data/hermes-switchyard/`) showing what Switchyard decided, why, how long it took, and whether Jev was called.

## How Switchyard behaves out of the box

**A fresh install gives you on-demand decision tools and local diagnostics immediately, with zero background overhead.** Out of the box, Switchyard runs **no background hooks, no request middleware, and no automatic Jev calls**, and it never appends status text under Hermes' replies.

- **On by default (ready immediately after saving an API key):**
  - **Six Jev decision tools** (`jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`) under the `hermes_switchyard` toolset — callable on demand with zero background cost when unused.
  - **Terminal CLI commands** (`hermes switchyard ...` and collision-safe alias `hermes hermes-switchyard ...`), including `setup`, `status`, `test`, `receipt`, `stats`, `wow`, `guide`, `ensure-toolsets`, `cleanup`, plus offline `lint-skills` and `scan-catalog`.
  - **Chat slash commands** (`/switchyard wow` and `/hermes-switchyard wow`; `/switchyard effort ...` becomes active once adaptive effort is opted in).
  - **Ready-to-use provider & safety defaults:** `jev_provider: auto` (prefers direct TypeSafe when a key is saved, otherwise OpenRouter), `public_or_sanitized_data_ack: true` (standing consent so explicit decision tools work right away), and local light-turn/no-skill skips (`automatic_skill_light_turn_bypass: true`, `automatic_skill_honor_no_skill_gate: true`) plus secret scrubbing when you opt into hosted features.
- **Off by default (opt-in only):** Every background hook, middleware, context engine, delegation provider, `jev_computer_use`, and the bundled `hermes-switchyard-operations` skill (`expose_operations_skill: false`) stays off until you explicitly enable it in `config.yaml`, so nothing adds per-turn latency, alters provider prompt caches, or sends conversation text to Jev automatically.

| Feature | Plain-language summary | Default after install |
| --- | --- | --- |
| **Decision tools (6)** | On-demand tools (`jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`) under `hermes_switchyard`. | **On** (callable when `hermes_switchyard` toolset is active; runs only when called) |
| **Terminal CLI & offline diagnostics** | `hermes switchyard` (`setup`, `status`, `test`, `receipt`, `stats`, `wow`, `lint-skills`, `scan-catalog`, `ensure-toolsets`, `cleanup`) and alias `hermes hermes-switchyard`. | **On** (ready immediately) |
| **Chat slash commands** | `/switchyard wow` (7-day local receipt report) and `/hermes-switchyard wow`; `/switchyard effort ...` once adaptive effort is enabled. | **On** (`wow` active immediately) |
| **Adaptive reasoning effort** | Lowers effort on routine turns while keeping `/reasoning` as your ceiling; holds effort monotonically once a `>= 16k`-token prompt cache is warm (best suited to shorter `< 16k` sessions). | **Off** (opt in with `adaptive_reasoning_effort: true`) |
| **Automatic skill routing** | Picks and pre-loads a matching skill at the start of a turn so Hermes saves a `skill_view` round-trip. *(Pair with `automatic_skill_hosted_detail: descriptions` for best accuracy.)* | **Off** (opt in with `automatic_skill_recommendation: true`) |
| **Computer use (`jev_computer_use`)** | Drives public `https://` web pages in a clean, throwaway Chromium profile or desktop apps through Hermes' desktop driver, one Jev step at a time. | **Off** (opt in with `computer_use_enabled: true`) |
| **Off-critical-path & pilot helpers** | Source prefetch (`evidence_finder_enabled`), post-turn skill staging (`predictive_skill_staging`), tool-output field projection (`predictive_field_projection`), parallel subagent cohort routing (`cohort_delegation_routing`), speculative test verification (`speculative_verification`), and cache-locked extractive compaction (`cache_locked_compaction`). | **Off** (opt-in pilots & experiments) |

**What Switchyard never does:** It never silently switches your main conversation model, never logs into websites or touches your personal browser cookies, and never treats "Jev said done" as proof that a real-world task succeeded.

## Quickstart

**Requirements:**
- **Hermes Agent v1.0+** (or **0.21.3+**; `0.21.4+` for adaptive effort; `0.21.6+` for Desktop Settings and `hermes plugins config`).
- One API key from **TypeSafe** (lowest latency, direct) or **OpenRouter**.
- Comfort sending **public or sanitized** text to that provider when you call Jev tools or opt into hosted features (see [Privacy at a glance](#privacy-at-a-glance)).

### 1. Install and enable the plugin

Install the latest reviewed release from the official Hermes plugin catalog:

```text
hermes plugins install hermes-switchyard --enable
```

Or open the Desktop one-click link: `hermes://plugin/install?catalog=hermes-switchyard`.

*(Want to inspect the code before enabling, or install a specific commit directly from GitHub?)*

```text
# Catalog install, inspect first:
hermes plugins install hermes-switchyard --no-enable
hermes plugins enable hermes-switchyard --no-allow-tool-override

# Or install directly from GitHub (Hermes runs a local security scan first):
hermes plugins install bgrablin/hermes-switchyard --no-enable
hermes plugins enable hermes-switchyard --no-allow-tool-override
# Pin an exact reviewed commit SHA:
hermes plugins install bgrablin/hermes-switchyard --ref <SHA> --enable
```

### 2. Save your Jev API key

Run `setup` to enter your key at a masked prompt (never paste API keys into chat messages, plain CLI arguments, URLs, or `config.yaml`):

```text
hermes switchyard setup --provider typesafe
# or:
hermes switchyard setup --provider openrouter
```

`setup` saves your key in your Hermes profile's private `.env` store and runs `hermes switchyard ensure-toolsets` so CLI sessions include `hermes_switchyard`.

> **Desktop & interactive config (Hermes 0.21.6+ / v1.0+):** You can also save `TYPESAFE_API_KEY` or `OPENROUTER_API_KEY` in Desktop **Settings → Plugins** or via `hermes plugins config hermes-switchyard`, then run `hermes switchyard ensure-toolsets`.

### 3. Start a fresh Hermes session and verify readiness

Hermes loads plugins when a session starts, so open a **new** terminal session (and run `hermes gateway restart` if you use the messaging gateway), then check status:

```text
hermes switchyard status --json
hermes plugins doctor hermes-switchyard --ci
```

Look for `"status": "ready"`. That confirms your key is saved and the six default decision tools are callable in a fresh session (`jev_computer_use` will show `"reason": "opt_in_disabled"` until you turn on `computer_use_enabled`). `status` is 100% local and makes no network call.

### 4. Optional: run one real connectivity check

To send a single synthetic yes/no test question to Jev (billed at a tiny fraction of a cent) and confirm your key works end-to-end:

```text
hermes switchyard test --live --public-or-sanitized-data-ack
```

It prints `"status": "passed"` only after Jev responds.

**Quick fixes if setup hits a snag:**
- **Security scan blocked a GitHub install:** Read the reported findings carefully — never blindly add `--force` to bypass a scan warning.
- **Tools don't show up in an already-open chat:** Start a fresh `hermes chat` session (and `hermes gateway restart` for gateway sessions).
- **`hermes plugins doctor` prints hook warnings or passes while a call fails:** On a clean default install, `doctor` may warn that Switchyard's opt-in hooks aren't registered while disabled — that is expected when background hooks are off. Conversely, `doctor` only checks local registration, not your API key balance or session toolsets; use `hermes switchyard status --json` for session readiness.
- **Command name collision with another plugin:** If you also install `nvidia-switchyard`, use `hermes hermes-switchyard <subcommand>` in your terminal and `/hermes-switchyard <subcommand>` inside chat.
- More help: [Troubleshooting](#troubleshooting) · [Full setup guide](docs/SETUP.md) · [Historical first-run timing](docs/FIRST-RUN.md).

## What you'll see

Assistant replies stay completely clean — Switchyard never tacks `Reasoning: …` footer lines onto Hermes' answers.

Instead, when you opt into adaptive reasoning effort or automatic skill routing, you can inspect recorded decisions locally from inside chat or your terminal (explicit decision tools such as `jev_assess` return their result directly and do not write a routing receipt for `hermes switchyard receipt`):

```text
/switchyard effort status
  Cap high · last sent low · auto · why: local decision
  last 2 decisions (cap -> sent, why, latency):
    high -> low, local decision, no call
    high -> high, consequential request, 218 ms
```

Notice how your Hermes status bar still displays your `/reasoning` setting (`high` above): that setting is your **cap (ceiling)**. `/switchyard effort status` and `summary` show what Switchyard actually **sent** on each request. *(Older releases appended a receipt line like [docs/assets/effort-receipts-recorded.png](docs/assets/effort-receipts-recorded.png); current releases keep replies clean and automatically strip legacy receipt lines from older session transcripts before replaying messages when adaptive-effort middleware is active.)*

### Everyday commands

| Command | Where to run it | What it does |
| --- | --- | --- |
| `/switchyard effort status` | Inside `hermes chat` | Shows your current cap, the last effort level sent, and why |
| `/switchyard effort summary` | Inside `hermes chat` | Counts lowered, kept, local, cached, and cloud effort decisions this session |
| `/switchyard effort pin` / `auto` | Inside `hermes chat` | Pins effort to your exact `/reasoning` level, or returns to automatic lowering |
| `hermes switchyard wow` (or `/switchyard wow`) | Terminal or chat | Read-only 7-day local summary of turns, pre-loaded skills, re-fetches (`skills_refetched`), and provider-reported `recorded_cost` from retained routing and adaptive-effort receipts |
| `hermes switchyard receipt --human` | Terminal | Plain-English breakdown of the latest skill-routing decision, load status, shortlist size, and any `hosted_gate` reasons (also works with `--last N` or `--session ID`) |
| `hermes switchyard receipt` / `--json` | Terminal | Latest skill-routing receipt as formatted JSON (default) or compact single-line JSON (`--json`) |
| `hermes switchyard stats [--since 24h]` | Terminal | Aggregated routing and adaptive-effort counts, latencies, `hosted_gate_reasons`, `skill_refetched` rates, and known vs. unknown Jev costs |
| `hermes switchyard guide` | Terminal | Prints the local post-install cheat sheet without network access |

*(Remember: a receipt proves what Switchyard decided locally — not that Hermes' final answer was right or that a browser task completed.)* Guides: [Adaptive effort](docs/ADAPTIVE-REASONING-EFFORT.md) · [Automatic skill routing](docs/AUTOMATIC-INTEGRATION.md).

## Privacy at a glance

Jev runs on an external service (TypeSafe or OpenRouter). **On a default install, nothing is sent to Jev in the background** — data only leaves your machine when a `jev_*` tool is explicitly called or after you opt into a hosted feature.

| Feature | What goes to Jev (when used or enabled) | What never goes | How to keep it 100% local / off |
| --- | --- | --- | --- |
| **Decision tools** (callable on demand) | The inputs passed to that tool call. Only `jev_session_search_rerank` runs automatic scrubbing (redacting search cards/previews and your recall question, and failing open to local search order if Hermes' scrubber is unavailable). | Unpassed files or full transcripts | Set `public_or_sanitized_data_ack` → `false` to block all tool and effort calls |
| **Adaptive effort** *(default: off)* | Up to **1,200 characters** of your **current message** (after secret scrubbing) plus basic turn status flags. | Earlier chat history, memory, tool outputs, or files | Leave `adaptive_reasoning_effort` → `false` |
| **Automatic skill routing** *(default: off)* | Up to **4,000 characters** of your **current message** (after secret scrubbing) plus your skill **names**. If you also opt into `automatic_skill_hosted_detail`, `descriptions` sends bounded ≤400-char descriptions for top finalists, `excerpt` adds ≤1,200-char `SKILL.md` excerpts for top finalists, and `compact_descriptions` sends one scanned, redacted ≤120-char snippet per skill in stage 1 (any snippet failing the local scan falls back to its bare name). | Full `SKILL.md` bodies, conversation history | Leave `automatic_skill_recommendation` → `false`, or set `automatic_skill_routing_mode` → `local_only` |
| **Predictive skill staging** *(default: off; requires `automatic_skill_recommendation: true` in `hosted_sanitized` `load` mode)* | After a turn whose own hosted routing egress was allowed: a redacted turn summary (≤500 chars), up to 8 generic `tool:` / `ext:` signals, and up to 24 locally shortlisted skills; plus background skill facet fingerprinting (up to 4 clean skills/call, ≤240-char descriptions when hosted detail permits). | Turns whose egress was denied, full transcripts, tool outputs, or skills failing the local scan/redactor | Leave `predictive_skill_staging` → `false` |
| **Computer use: browser** *(default: off)* | The goal and a bounded snapshot of visible page controls, text, and recent steps. Values in `text_inputs` are never sent to Jev directly and are masked on a best-effort basis if the page echoes them back. | Your personal browser profile, logins, cookies, or local files | Leave `computer_use_enabled` → `false` |
| **Computer use: desktop** *(default: off)* | The goal, app/window title, visible control labels, context text, and recent steps on each action. **Not masked** — anything visible in that app window can appear in control labels. | Other apps not captured | Leave `computer_use_enabled` → `false`, or run only on public/sanitized apps |
| **Source prefetch** *(default: off)* | Your lookup question plus text from 1–8 files you explicitly name (up to 80,000 bytes total) inside your approved `evidence_finder_root`. If secret scrubbing would alter anything, nothing is sent. | Files outside `evidence_finder_root` | Leave `evidence_finder_enabled` → `false` |
| **Predictive field projection** *(default: off)* | Up to **1,600 characters** of your scrubbed **current message** plus fixed field-group labels while an eligible read-only GitHub, web-search, or MCP list tool runs. | Tool arguments, tool results, history, or files | Leave `predictive_field_projection` → `false` |
| **Cohort subagent routing** *(default: off; also requires `delegation.backend: switchyard-cohort`)* | For 2–16 task `delegate_task` spawns: up to **400 characters** of each task's `goal` and **240 characters** of `context`, **only** when the local scan and redaction leave every task unchanged (otherwise the whole batch stays local on the default route). | Single-task calls, tasks altered by scrubbing, parent chat history, or files | Leave `cohort_delegation_routing` → `false` |
| **Speculative verification** *(default: off)* | After an eligible `write_file` or `patch` edit: the workspace-relative file path plus screened recipe IDs and descriptions (≤200 chars each). | File contents, edits, environment variables, or test outputs | Leave `speculative_verification` → `false` |
| **Cache-locked compaction** *(default: off; also requires `context.engine: switchyard-cache-locked`)* | After each turn: structural metadata (role, tool name, size, age, error marker) for up to 16 completed middle messages; bounded redacted 800-char excerpts (400 head + 400 tail) are sent **only** when `cache_locked_compaction_send_excerpts: true`. | User turns, protected head/tail messages, multimodal blocks, or unredactable/restricted blocks | Leave `cache_locked_compaction` → `false` |
| **Cross-tool stuck advice** *(default: off)* | After 3 consecutive errors across 2+ tools: up to three scrubbed error excerpts (≤500 chars each) and generic tool categories (`terminal`, `file`, `other`), once per turn within 0.8 s ([details](docs/FEATURE-EXPANSION.md)). | Session IDs or custom/MCP tool names | Leave `cross_tool_stuck_detection` → `false` |
| **Smart approval provider** *(default: off; also requires `auxiliary.approval.provider: switchyard-approvals`)* | Command and operator policy (≤4,000 chars each) only after local checks pass and scrubbing changes neither string; routes strictly to TypeSafe or OpenRouter by model slug and never sends one provider's key to the other ([details](docs/FEATURE-EXPANSION.md)). | Commands hitting local credential/irreversible triggers or altered by scrubbing | Leave `smart_approval_provider` → `false` |

### Built-in local safeguards (and their honest limits)

- **Smart local skips:** Simple greetings/thanks, unmistakable coding or debugging prompts (tracebacks, unified diffs, multi-file refactors), and warm `>= 16k`-token prompt-cache holds are decided right on your machine with **zero** Jev calls. Explicit skill names you mention yourself skip skill routing with no Jev call; adaptive effort can still call Jev for those turns.
- **Confidentiality banner check:** When Hermes supplies no per-turn egress policy, Switchyard runs a local check first and keeps messages marked `proprietary`, `company/employer/client confidential`, or carrying a standalone `Confidential` banner on your machine. (If Hermes explicitly supplies an allow envelope for the turn, Hermes' policy governs.)
- **Missing-scrubber fallback:** If an older host lacks Hermes' secret scrubber, skill routing stays local and adaptive effort sends only message *shape* (length buckets and simple flags — zero text).
- **Local-only helpers:** `consequential_tool_gate`, `repeated_output_compaction`, `retrieved_screen_enabled`, `browser_plan_cache`, `lint-skills`, and `scan-catalog` run strictly on your machine and never call Jev.
- **Plain-words warning — scrubbing is not magic DLP:** Pattern scrubbing catches recognizable tokens, API keys, URL passwords, auth headers, numeric PIN/OTP assignments, and payment-card numbers, but it cannot recognize novel secret formats or sensitive business prose (and ordinary words like `"password"`, emails, or phone numbers in prompts are not blocked as secrets). `public_or_sanitized_data_ack` records **your** confirmation that inputs are public or sanitized — **never send real credentials, secrets, regulated data, or private employer material through hosted features.**

To force local-only routing or turn off hosted effort at any time (then start a fresh session):

```text
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort false
```

## Supported features

Here is the complete inventory of surfaces Switchyard registers with Hermes:

| Surface | Available now | Default |
| --- | --- | --- |
| Tools (7) | `jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`, `jev_computer_use` | Callable when the `hermes_switchyard` toolset is selected (see [Toolsets and session exposure](#toolsets-and-session-exposure)); `jev_computer_use` also requires `computer_use_enabled: true` |
| Hooks (10) | `pre_llm_call` (skill routing, effort/output/projection capture), `post_llm_call` (clears capture, flushes records, and kicks off post-turn skill staging), `post_tool_call` (tool outcomes, skill re-fetches, speculative verification, and staging signals), `post_api_request` (prompt-cache token counts), `pre_tool_call` (approval escalation), `on_tool_start` (async field-projection kickoff), `transform_tool_result` (output compaction, stuck advice, and field projection), `subagent_start` / `subagent_stop` (passive cohort route timing observers), and `on_skill_lifecycle` (refreshes staged skill facet fingerprints) | Lifecycle hooks for field projection, automatic skill routing, and skill staging are on by default; the rest are opt-in (no `pre_tool_call` by default) |
| Middleware (2) | `llm_request` applies per-request reasoning effort (and optional decision-tool schema deferral); `tool_execution` plans parallel `delegate_task` cohort routes and reuses completed speculative verification runs on matching foreground `terminal` calls | Opt-in through the corresponding feature settings (Hermes 0.21.4+ / v1.0+) |
| Cohort subagent routing | The `switchyard-cohort` delegation backend: when a `delegate_task` spawn carries 2–16 tasks, one bounded Jev batch scores each task's kind, depth, and ambiguity so a local optimizer can pick a configured route per task balancing join time, cost, and repair risk (falling back to Hermes' default route on any scan/redaction hit, missing ack, or Jev error) | Experimental opt-in (`cohort_delegation_routing: true`, `delegation.backend: switchyard-cohort`, and 2+ routes under `delegation.backends.switchyard-cohort.routes`) |
| Predictive skill staging | After an egress-allowed turn, one background Jev call predicts the next turn's skill from a redacted ≤500-character summary, up to 8 `tool:` / `ext:` signals, and up to 24 locally shortlisted skills; a confident matching next turn pre-loads that skill with zero blocking Jev calls or narrows routing to ≤8 staged skills | On by default with automatic skill routing in `hosted_sanitized` `load` mode; idle below the 40-skill catalog floor (`predictive_skill_staging: false` opts out) |
| Speculative verification | After an eligible file edit, Jev ranks operator-approved verification recipes in the background for local execution in a private temp snapshot; matching foreground `terminal` calls reuse a fresh result when declared inputs and execution identity still match | Opt-in, off by default (`speculative_verification: true` with a valid root and recipes; synthetic fixture measured in [docs/BENCHMARKS.md](docs/BENCHMARKS.md)) |
| Cache-locked compaction | Registers the `switchyard-cache-locked` `ContextEngine` (subclassing Hermes' built-in `ContextCompressor`) to defer compaction while a `>= 16k`-token prompt cache is warm (up to 88% hard ceiling) and perform extractive Jev-scored compaction from 65% once cold | Engine registration on by default (no runtime work or Jev calls until Hermes selects `context.engine: switchyard-cache-locked`; `cache_locked_compaction: false` opts out) |
| CLI | `hermes switchyard setup`, `status`, `test`, `receipt`, `stats`, `guide`, `ensure-toolsets`, `cleanup` (collision-safe alias: `hermes hermes-switchyard ...`) | On demand |
| CLI (offline) | `hermes switchyard lint-skills [--json]` flags overlapping or empty skill descriptions ([guide](docs/LINT-SKILLS.md)); `hermes switchyard scan-catalog PATH` inspects a local package/MCP folder with hashes and coverage gaps ([guide](docs/FEATURE-EXPANSION.md)) | Explicit only; zero network calls, zero file edits |
| Local report | `hermes switchyard wow` and `/switchyard wow` summarize 7-day local receipts, including `recorded_cost` and `skills_refetched` ([guide](docs/WOW-LOCAL-REPORT.md)) | Read-only; last 7 days by default (`--days N`) |

### What each of the 7 tools does

- **`jev_assess`** — Asks Jev structured multiple-choice (`choice`), rating (`score`), or yes/no (`noul`) questions over data the model supplies, and validates the response schema.
- **`jev_skill_select`** — Picks the single best matching skill from a candidate list (or abstains if none clearly fits). Does not auto-load the skill itself.
- **`jev_skill_select_many`** — Picks multiple skills needed together for a multi-part task. Does not auto-load them.
- **`jev_model_route`** & **`jev_model_route_approved`** — *Recommend* the most cost-effective capable model from an explicit candidate list or your profile's versioned, unexpired approved model registry ([guide](docs/MODEL-ROUTING.md)). Advisory only (`applied: false`) — they never switch your active model.
- **`jev_session_search_rerank`** — Re-orders past-session search shortlists from Hermes' lexical `session_search` so recall questions find the right conversation first ([guide](docs/SESSION-SEARCH-RERANK.md)).
- **`jev_computer_use`** — Runs a step-by-step action loop on a public `https://` web page or a desktop app when `computer_use_enabled: true` ([guide](docs/DOM-BROWSER-BACKEND.md)).

`hermes plugins doctor` reports eight hook registrations by default, or nine with source prefetch enabled. As more features are enabled, multiple handlers share `pre_llm_call`, `post_llm_call`, `post_tool_call`, and `transform_tool_result` across the ten hook kinds declared in `plugin.yaml`.

### Automatic source prefetch (opt-in pilot)

When you set `evidence_finder_enabled: true` and point `evidence_finder_root` at an approved local folder, you can ask naturally — *"In notes.md, what is the retry limit?"* — and Switchyard locates the exact passage before Hermes' first main-model call. If a prompt doesn't match that simple file-lookup shape or confidence is low, Hermes falls back to its normal file tools seamlessly. Details: [Source prefetch guide](docs/SOURCE-FINDER.md).

### Cohort subagent routing (experimental opt-in)

When Hermes spawns 2–16 parallel subagents via `delegate_task`, assigning every lookup and bug diagnosis to the same heavy route wastes time and budget. Set `cohort_delegation_routing: true` in Switchyard settings and configure two or more candidate routes under `delegation.backends.switchyard-cohort.routes` in Hermes `config.yaml`:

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

Single-task or >16-task calls, control actions (`list`/`steer`/`stop`/`continue`), tasks whose goal or context hits the local scan or changes under redaction, disabled consent, and Jev timeouts all fall back cleanly to Hermes' default route without modifying `delegate_task` arguments.

### Speculative verification (experimental opt-in)

Enable this only for a workspace you control with trusted, deterministic test or lint checks. Each recipe declares its exact foreground `terminal` command, equivalent `argv` list, and relative workspace input globs covering **every workspace file the check depends on** (source files, tests, fixtures, and config dependencies) so background snapshots contain all required inputs and cache identity tracks every change; background runs execute in a private temporary copy of those inputs with a reduced environment (note: they still run under your host user account — the snapshot is not an OS security sandbox):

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
    inputs: ["src/**/*.py", "tests/**/*.py", "tests/fixtures/**"]
```

A matching foreground `terminal` call reuses a completed result only when its `workdir` (explicit, or resolved from the session's active cwd when omitted) resolves to `speculative_verification_root`, the command matches the recipe verbatim (ignoring outer whitespace), no non-recipe `terminal` command has run since that verification started (and none in that session has changed persistent shell state), the declared inputs (contents and execute bits) and execution identity still match, and Hermes' own pre-dispatch checks (hosted-scope refusal, thread tool whitelist, compressed-argument guard, hardline/dangerous/remote-write policies, and `pre_tool_call` hooks) would run the call unchanged. A reused result goes through Hermes' foreground terminal finalizer (secret redaction, truncation, exit-code hints, and verification evidence) when the host provides it. Jev receives the edited relative path and screened recipe IDs and descriptions; use public or sanitized names and descriptions because local screening is not DLP. A terminal cache miss uses normal Hermes dispatch immediately without waiting for background work.

## Automatic skill recommendations

**Opt-in (`default: false`).** When you have dozens of skills installed, Hermes normally has to notice a skill in its index and spend an extra tool round calling `skill_view` to read it. Turning on `automatic_skill_recommendation: true` (followed by a fresh session) lets Switchyard pick and pre-load a clearly matching skill before Hermes' first model call.

**Recommended setup for best accuracy:** By default, hosted skill routing sends only bare skill **names** (`automatic_skill_hosted_detail: names`) to maximize privacy, which means Jev has to abstain when two skill slugs look ambiguous. If your skill descriptions are public or non-sensitive, pair routing with `descriptions` so Jev can read short descriptions for the top Stage-2 finalists:

```text
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_recommendation true
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_hosted_detail descriptions
```

How it stays safe and predictable:

- **Your words always win:** Name a skill explicitly in your prompt and Switchyard steps aside with zero Jev calls (`explicit_override`). Switchyard also keeps its own bundled `hermes-switchyard-operations` helper guide out of automatic routing unless your prompt explicitly names Switchyard or Jev.
- **Abstaining is normal:** Greetings, no-overlap turns, and low-confidence matches load nothing instead of guessing wrong.
- **Zero-refetch framing & spill protection:** Pre-loaded skills are clearly framed so Hermes doesn't waste a duplicate `skill_view` call (`0/48` refetches in live Hermes v1.0.0 testing), and already-present skills aren't re-injected later in the same conversation. If a huge `SKILL.md` would exceed Hermes' `hooks.output_spill.max_chars` limit (`10,000` chars by default), Switchyard sends a compact pointer (`load_deferred`) instead of truncated text, and skills still needing setup fall back to advisory hints.
- **Privacy & control knobs:** Use `automatic_skill_routing_mode: local_only` for on-device word matching with zero network calls, `automatic_skill_consumer_mode: advisory` for lightweight hints without pre-loading, `automatic_skill_max_preloaded_skills: 2` when tasks routinely need two skills at once, or experimental `predictive_skill_staging: true` to predict and stage the next turn's likely skill off the critical path after each turn. *(Experimental `automatic_skill_record_skill_view`, default `false`, also marks Hermes' internal repeat-view cache; keep it off unless needed because Hermes retains that mark across undone/retried turns.)*

Full walkthroughs: [Automatic routing setup](docs/AUTOMATIC-SETUP.md) · [How routing gates and receipts work](docs/AUTOMATIC-INTEGRATION.md).

## Computer use

**Opt-in (`default: false`).** Set `computer_use_enabled: true` and start a fresh session to make `jev_computer_use` callable and include its usage guidance in Hermes' system prompt. It handles two targets:

- **Public `https://` web pages (headless DOM loop):** Launches a fresh, isolated Chromium profile starting from `about:blank` with strict network interception that blocks private/local IPs, non-HTTPS downgrades, logins, file uploads, and popups. If a public search box needs text, Hermes supplies the text in `text_inputs` — Jev chooses *which field* to use without seeing the typed value directly (and page echoes are masked best-effort).
- **Desktop apps:** Dispatches bounded actions through Hermes' desktop computer-use driver on Windows, macOS, and Linux, re-verifying window and control identity before clicking.

**Always verify outcomes yourself:** When a run finishes, `jev_computer_use` returns a `completion_candidate`. Desktop runs always report `verified: false`, and browser runs only set `verified: true` when both a pre-fixed local URL/title/text check passes **and** Jev independently confirms `DONE` (early local-predicate stops still report `verified: false`; see [Action evidence](docs/DOM-BROWSER-BACKEND.md#action-evidence)). Full security rules and troubleshooting: [Browser and desktop guide](docs/DOM-BROWSER-BACKEND.md).

## Toolsets and session exposure

Hermes only allows a conversation to call a plugin tool if that tool's **toolset** is enabled for the session. Switchyard groups its seven tools under a single toolset:

| Toolset | Tools |
| --- | --- |
| `hermes_switchyard` | `jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`, `jev_computer_use` |

On a standard setup, `hermes switchyard setup` (or `hermes switchyard ensure-toolsets`) adds `hermes_switchyard` to your CLI toolsets automatically, and `jev_computer_use` stays hidden until `computer_use_enabled: true`.

**Two Hermes behaviors new users often trip over:**

1. **Coding focus mode (`agent.coding_context: focus`):** When active in Hermes, focus mode picks a minimal coding toolset list for unpinned CLI sessions and ignores `platform_toolsets.cli`. Either leave focus mode or pass `-t` explicitly.
2. **Pinning toolsets with `-t` (`--toolsets`) *replaces* defaults:**
   - Pinning `hermes_switchyard` exposes the six decision tools, plus computer use when enabled.
   - Pinning a list that omits `hermes_switchyard` exposes none of the seven tools (and pinning *only* `hermes_switchyard` hides Hermes' terminal/file tools unless you list them too!).

To expose all seven in one CLI session (after setting `computer_use_enabled: true`), run:

```text
hermes -t hermes_switchyard chat
```

Not sure what a fresh session will see? Run `hermes switchyard status --json` (or add `--toolsets ...`). It checks **registered** (Hermes loaded the plugin) and **callable** (your session toolset selection can actually invoke it) separately. Details: [Confirm what a session exposes](docs/SETUP.md#confirm-what-a-session-exposes).

## Configuration

Every optional background feature starts **off** so you can adopt features deliberately. After changing any setting, **start a fresh Hermes session** (and restart the gateway if you use it):

| Goal | Command to run |
| --- | --- |
| Turn on adaptive reasoning effort | `hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort true` |
| Start new adaptive-effort sessions pinned until `/switchyard effort auto` | `hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_mode pinned` |
| Turn on automatic skill routing (recommended with `descriptions` detail) | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_recommendation true` |
| Let hosted skill routing inspect Stage-2 finalist descriptions | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_hosted_detail descriptions` |
| Keep opted-in skill routing 100% local (no Jev calls) | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only` |
| Suggest matching skills without auto-loading them | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_consumer_mode advisory` |
| Turn on background field projection for bulky read-tool JSON | `hermes config set plugins.entries.hermes-switchyard.settings.predictive_field_projection true` |
| Turn on `jev_computer_use` | `hermes config set plugins.entries.hermes-switchyard.settings.computer_use_enabled true` |
| Pick TypeSafe or OpenRouter explicitly instead of `auto` | `hermes config set plugins.entries.hermes-switchyard.settings.jev_provider typesafe` *(or `openrouter`)* |

On Hermes 0.21.6+ and v1.0+, you can also toggle every setting in a menu with `hermes plugins config hermes-switchyard` or Desktop **Settings → Plugins**. Every setting, limit, and default is documented in the [Configuration reference](docs/CONFIGURATION.md).

## Troubleshooting

When `hermes switchyard status --json` or a routing receipt reports a **reason code**, that code simply names the safety or configuration gate that stopped an action — most are normal guardrails, not crashes:

| Reason code | Plain-English meaning | How to resolve it |
| --- | --- | --- |
| `tools_not_registered` / `not_registered` | Hermes hasn't loaded Switchyard's tools yet. | Run `hermes plugins enable hermes-switchyard` and start a **fresh** session. |
| `tools_not_callable` / `toolset_not_selected` | Tools are loaded, but your current session doesn't include `hermes_switchyard`. | Run `hermes switchyard ensure-toolsets`, check `agent.disabled_toolsets`, or include `hermes_switchyard` in `-t`. |
| `opt_in_disabled` (on `jev_computer_use`) | Normal default: computer use is turned off. | Leave as-is, or set `computer_use_enabled: true` and start a fresh session if you want it. |
| `credential_required` | No API key saved for the selected Jev provider (`typesafe` or `openrouter`). | Run `hermes switchyard setup --provider typesafe` (or `openrouter`). |
| `ack_required` | A public/sanitized data acknowledgement setting was set to `false`. | Keep it `false` for private work, or set it back to `true` only for public/sanitized inputs. |
| `consumer_contract_unmet` | Skill routing is in `advisory` mode, so Switchyard skips paid Jev calls. | Keep `advisory` for free local hints, or switch `automatic_skill_consumer_mode` to `load`. |
| `local_scan_restricted_data` / `local_scan_restricted_marking` | Your message contained a confidentiality marking, so Switchyard kept it local. | Expected behavior — keep confidential text local and do not reword prompts to bypass the check. |
| `per_turn_policy_denied` / `per_turn_policy_invalid` | Hermes' own per-turn egress policy disallowed or malformed the hosted envelope. | Check your host egress policy; this turn stayed local safely. |
| `client_unavailable` / `provider_request_failed` (or `http_403_*`) | Jev couldn't be reached or rejected the request (for example `http_403_auth` or `http_403_spend_limit`). | Check your API key, provider setting, and account credits, then run `hermes switchyard receipt --human`. Switchyard never silently falls back to another paid provider. |

**Why didn't adaptive effort run on my turn?**
- Adaptive effort defaults to **off** (`adaptive_reasoning_effort: false`) — enable it and start a fresh session (Hermes 0.21.4+ / v1.0+).
- Check that your active model isn't excluded by `adaptive_reasoning_effort_exclude_models` (defaults to `["typesafe/jev-router*"]`), and inspect decisions with `/switchyard effort status`, `/switchyard effort summary`, or `hermes switchyard stats`.
- If another plugin (such as `nvidia-switchyard`) claims `switchyard`, use `/hermes-switchyard effort status` in chat and `hermes hermes-switchyard status --json` in your terminal.

More diagnostics (including `--browser` startup probes and Windows PowerShell quoting): [Setup guide](docs/SETUP.md).

## Uninstall and rollback

- **Pause temporarily** (keeps installed files and saved receipts):
  ```text
  hermes plugins disable hermes-switchyard
  ```
- **Roll back to an earlier version:** `hermes plugins update hermes-switchyard` upgrades *forward*. To return to a specific earlier commit, reinstall that reviewed Git commit SHA (`hermes plugins install bgrablin/hermes-switchyard --ref <SHA> --enable`). *(Note: downgrading to `0.6.0` or older drops newer `0.6.1+` receipt fields during the next history compaction.)*
- **Uninstall completely:** Back up anything you want to keep from `<profile>/plugin-data/hermes-switchyard/`, then run:
  ```text
  hermes plugins remove hermes-switchyard
  ```
  Start a fresh session afterward (no need to delete your Hermes profile or gateway).

## What's in this release & measured benchmarks

**v0.6.2 + post-0.6.2 updates on `main`:** Fixes approval previews on current Hermes, failed-turn unknown-cost reporting, public-page browser preflight, native terminal output compaction, and human routing receipts ([CHANGELOG.md](CHANGELOG.md)), followed by Hermes **v1.0.0** compatibility alignment, lean opt-in defaults, shared Jev connection pooling, zero-refetch skill pre-loading (plus a guard keeping Switchyard's own bundled operations skill out of unrequested auto-routing), a cache-safe monotonic warm-effort latch, Windows CRLF/DACL hardening, and experimental off-critical-path helpers (predictive field projection, cohort subagent routing, speculative verification, and post-turn predictive skill staging).

**Excluded after failing evaluation:** Research Navigator (F1, [PR #132](https://github.com/bgrablin/hermes-switchyard/pull/132)) and DOM Progress & Recovery (F2, [PR #135](https://github.com/bgrablin/hermes-switchyard/pull/135)), as well as combined initial turn triage (PR #188), remain **Not included** after failing their frozen end-to-end admission gates. Do not install those closed PRs or copy their settings (see [Issue #139](https://github.com/bgrablin/hermes-switchyard/issues/139)).

**Live whole-turn Hermes v1.0.0 A/B results (`177` Phase 3 turns + `70` Phase 4 turns on `openai/gpt-6.2-sol`):**
- **Zero duplicate skill refetches:** `0.0%` refetch rate (`0/48` pre-loaded turns across all five Switchyard routing arms).
- **Opt-in skill routing (`hosted_detail: descriptions`):** Beat stock Hermes v1.0.0 on the 72-skill `large-72` suite (**−18.4%** main-model API calls, **−11.2%** total tokens vs. `stock@60`, **−10.5%** median wall time, tied recall `17/19`), while staying mixed on aggregate wall time in the 247-skill `coding_context: focus` workspace (`scaled-247`) despite saving a full round-trip on 9 single-skill tasks.
- **Opt-in adaptive reasoning effort:** Passed all 3 ABBA gates on short `< 16k` sessions (**−9.8%** median wall time, **−47.7%** median reasoning tokens), but failed on `>= 16k` warm-cache sessions (`effort-warm`) where even a single upward `low → high` raise invalidated the ~22K-token provider prompt cache (`−6.14 pp` cache-read ratio, `+26.7%` tokens, `+22.4%` wall time).
- **Off-critical-path synthetic Phase 4 pilots:** Predictive field projection cut tokens **−59.3%** and median wall time **−38.3%** on ~42 KB GitHub issue listings (`10/10` recall); speculative verification hit `3/3` background caches at its `4.0 s` deadline, cutting `terminal` duration **−99.7%** (`2,796 → 9.0 ms`) and verify-turn median wall time **−47.3%**; and cohort subagent routing cut median wall time **−17.4%** across 18 subagents on same-model effort tiers, while total wall time rose **+15.6%** (driven by upstream retries on one batch).
- **Single-turn text microbenchmarks (35 live Jev 1.13 calls):** `12/12` single-skill picks (vs. `7/12` lexical), `5/5` multi-skill sets, `3/3` model route recommendations, and `3/3` typed assessments. All automatic and background features remain opt-in (`default: false`) until broader workloads clear default-on promotion. Full tables, caveats, and reproduction commands: [docs/BENCHMARKS.md](docs/BENCHMARKS.md#proven-vs-stock-hermes-v100-live-whole-turn-ab).

## Learn more

- [Documentation map](docs/README.md) — every guide organized by task
- [Concepts primer](docs/CONCEPTS.md) · [Setup guide](docs/SETUP.md) · [Configuration reference](docs/CONFIGURATION.md) · [Benchmarks](docs/BENCHMARKS.md)
- [Changelog](CHANGELOG.md) · [Release process](docs/RELEASE.md) · [Security policy](SECURITY.md) · [Third-party references](THIRD_PARTY.md) · [Contributing](CONTRIBUTING.md)
- Packaged [Switchyard branding image](docs/assets/hermes-switchyard-branding.png)