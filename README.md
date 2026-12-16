# Hermes Switchyard

Version: 0.7.1

**Hermes Switchyard trims bulky tool results and skips extra skill lookups for [Hermes Agent](https://github.com/NousResearch/hermes-agent) using a fast helper model ([Jev](https://typesafe.ai/blog/introducing-system-one-models-and-jev)).**

When you ask Hermes to find a GitHub issue or look up a detail in the docs, tools often return pages of extra fields your question never needed. Switchyard trims those results before your main model reads them and saves the full output locally. In [two live Hermes `v1.0.0` tests](docs/BENCHMARKS.md#phase-5c-real-hermes-mcp--dataweb-field-projection-projection-real-16-turnsrun-two-live-runs) on those tasks, Hermes with Switchyard found all **13/13 facts** each time using **42.0%–49.5% fewer tokens** than Hermes alone. On 40+ skill profiles, it also preloads matching skills between turns.

**[Quickstart](#quickstart)** · **[Benchmarks & setup](docs/BENCHMARKS.md#proven-vs-stock-hermes-v100-live-whole-turn-ab)** · **[Privacy & opt-outs](#privacy-at-a-glance)** — uses your TypeSafe or OpenRouter key; default hosted features send bounded, secret-scrubbed current-turn text; isolated test results vary by workload.

![Railway map showing the Hermes turn alongside Switchyard's track for field projection, skill staging, and cache-locked compaction.](docs/assets/hermes-switchyard-overview.png)

In Hermes Desktop, a notice above the message box shows which skill Switchyard loaded for your request.

![Switchyard shows a dismissible skill preload notice above the Hermes message box.](docs/assets/switchyard-inline-notice.png)

*Switchyard preloaded the `database-migrations` skill in 792 ms on this turn. Inline notices are on by default. Set `activity_notice_enabled: false` to turn them off. Run `/switchyard wow` for a local summary.*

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

**Local activity notices are on by default.** Eligible hosted features start once you save a Jev API key. Out of the box, Switchyard registers **zero `llm_request` or `tool_execution` middleware**, **zero `pre_tool_call` gates**, and **never** appends status text under Hermes' replies.

- **On by default (active once a Jev key is saved):**
  - **Predictive field projection (`predictive_field_projection: true`):** While eligible read-only GitHub, web-search, web-extract, or MCP list/search/extract/doc tools run, asks Jev in the background which bulky optional JSON field groups (such as raw HTML, web-page chrome, or lower-ranked search tail snippets) your turn does not need and omits or compacts them before the payload enters context (`0` bytes of tool arguments or results leave the host; full raw output archived locally with private permissions). Never waits for Jev.
  - **Automatic skill routing + idle predictive skill staging (`automatic_skill_recommendation: true`, `predictive_skill_staging: true`, `automatic_skill_hosted_detail: descriptions`, `automatic_skill_min_catalog_size: 40`):** On auto-discovered catalogs of **40+ skills**, stages and pre-loads clearly matching skills so Hermes skips extra `skill_view` round-trips (`0%` duplicate refetches in live Hermes v1.0.0 runs). Auto-discovered catalogs under 40 skills skip turn-start routing with **zero** Jev calls (explicit `automatic_skill_candidates` lists bypass the floor).
  - **Cache-locked compaction engine registration (`cache_locked_compaction: true`):** Registers the `switchyard-cache-locked` `ContextEngine` (subclassing Hermes' built-in `ContextCompressor`). Registration alone has **zero** runtime overhead and makes **zero** Jev calls until Hermes selects `context.engine: switchyard-cache-locked` (`hermes switchyard setup` activates it automatically unless you pass `--no-cache-locked-compaction`, or toggle anytime with `hermes switchyard compaction enable|disable`).
  - **Six explicit Jev decision tools** (`jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`) under the `hermes_switchyard` toolset — callable on demand with zero background cost when unused.
  - **Terminal CLI & chat commands:** `hermes switchyard ...` (and collision-safe alias `hermes hermes-switchyard ...`: `setup`, `status`, `compaction`, `test`, `receipt`, `stats`, `wow`, `guide`, `ensure-toolsets`, `cleanup`, `lint-skills`, `scan-catalog`) plus `/switchyard wow` and `/hermes-switchyard wow`.
  - **Ready-to-use provider & local safeguards:** `jev_provider: auto` (prefers direct TypeSafe when a key is saved, otherwise OpenRouter), `public_or_sanitized_data_ack: true` and `automatic_skill_public_or_sanitized_data_ack: true`, local light-turn/no-skill skips (`automatic_skill_light_turn_bypass: true`, `automatic_skill_honor_no_skill_gate: true`), `expose_operations_skill: false`, and secret scrubbing before hosted calls.
- **Off by default (opt-in only):** `adaptive_reasoning_effort` (can bust warm `>= 16k` prompt caches), `cache_cost_protection` (uses local rates to estimate the cold-input premium for model advice and supported sub-16K effort changes), `computer_use_enabled` (`jev_computer_use` + prompt text), `speculative_verification` (requires explicit workspace recipes), `cohort_delegation_routing` (requires multi-tier delegation routes), `approved_model_desktop_apply` (separate Desktop/Web composer-top action banner for `jev_model_route_approved` recommendations that applies a session-only `--session` model switch on deliberate click after live approval re-check and native guarded-model confirmation; keeps `jev_model_route_approved` advisory `applied: false`), `automatic_skill_single_pass` (reduces `descriptions` pools up to 24 skills to one Jev request when `automatic_skill_two_stage: true` and `automatic_skill_max_preloaded_skills: 1`; a single `compact_descriptions` partition already uses one Stage-1 request), `evidence_finder_enabled`, `expose_operations_skill`, and the six opt-in tool/output/approval switches stay **off** until you enable them in `config.yaml`.

| Feature | Plain-language summary | Default after install |
| --- | --- | --- |
| **Predictive field projection** | Runs Jev in parallel with eligible read-only GitHub, web-search, web-extract, and MCP list/search/extract/doc tools to drop unneeded JSON field groups or page chrome before they bloat context (`0 B` tool-result egress; private local archive). | **On** (`predictive_field_projection: true`; never waits for Jev) |
| **Automatic skill routing + predictive staging** | Pre-loads matching skills on large auto-discovered catalogs (`>= 40` skills) and stages likely next-turn skills off the critical path after each turn (`descriptions` detail). Auto-discovered catalogs `< 40` skip with zero Jev calls (explicit `automatic_skill_candidates` bypass the floor). | **On** (`automatic_skill_recommendation: true`, `predictive_skill_staging: true`, `min_catalog_size: 40`) |
| **Cache-locked compaction engine** | Registers `switchyard-cache-locked` `ContextEngine` to defer compaction while a `>= 16k` prompt cache is warm and run cold-phase extractive compaction from 65%. | **Registered** (`cache_locked_compaction: true`; `hermes switchyard setup` activates it by default when the current engine is Hermes' `compressor` and settings/consent allow it; custom engines are preserved; `--no-cache-locked-compaction` skips activation; zero runtime cost if left unselected) |
| **Decision tools (6)** | On-demand tools (`jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`) under `hermes_switchyard`. | **On** (callable when `hermes_switchyard` toolset is active; runs only when called) |
| **Terminal CLI & offline diagnostics** | `hermes switchyard` (`setup`, `status`, `compaction`, `test`, `receipt`, `stats`, `wow`, `lint-skills`, `scan-catalog`, `ensure-toolsets`, `cleanup`) and alias `hermes hermes-switchyard`. | **On** (ready immediately) |
| **Chat slash commands** | `/switchyard wow` (7-day local receipt report) and `/hermes-switchyard wow`; `/switchyard effort ...` once adaptive effort is enabled. | **On** (`wow` active immediately) |
| **Local activity notices** | Verified preloads and other Switchyard activity appear above the Desktop/Web composer, with Hermes notifications in Ink TUI and CLI. The inline banner clears on the next user message. Quiet and remote turns stay silent. | **On** (`inline`, zero extra provider calls or transcript rows). Set `activity_notice_enabled: false` to opt out. [Settings](docs/CONFIGURATION.md#local-activity-notice) |
| **Adaptive reasoning effort** | Lowers effort on routine turns while keeping `/reasoning` as your ceiling; holds effort monotonically once a `>= 16k`-token prompt cache is warm (best suited to shorter `< 16k` sessions). | **Off** (opt in with `adaptive_reasoning_effort: true`) |
| **Computer use (`jev_computer_use`)** | Drives public `https://` web pages in a clean, throwaway Chromium profile or desktop apps through Hermes' desktop driver, one Jev step at a time. | **Off** (opt in with `computer_use_enabled: true`) |
| **Workspace & experimental opt-ins** | Speculative test verification (`speculative_verification`), parallel subagent cohort routing (`cohort_delegation_routing`), source prefetch (`evidence_finder_enabled`), bundled operations skill (`expose_operations_skill`), and tool/approval/output hooks. | **Off** (opt-in only) |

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

`setup` saves your key in your Hermes profile's private `.env` store, runs `hermes switchyard ensure-toolsets` so CLI sessions include `hermes_switchyard`, and activates `context.engine: switchyard-cache-locked` when Hermes is on its default `compressor` engine and settings/consent allow it (leaving any custom third-party engine untouched). Pass `--no-cache-locked-compaction` to skip activation during setup without changing the current `context.engine`, or run `hermes switchyard compaction disable` to switch back to Hermes' default `compressor` engine.

> **Desktop & interactive config (Hermes 0.21.6+ / v1.0+):** You can also save `TYPESAFE_API_KEY` or `OPENROUTER_API_KEY` in Desktop **Settings → Plugins** or via `hermes plugins config hermes-switchyard`, then run `hermes switchyard ensure-toolsets`.

### 3. Start a fresh Hermes session and verify readiness

Hermes loads plugins when a session starts, so open a **new** terminal session (and run `hermes gateway restart` if you use the messaging gateway), then check status:

```text
hermes switchyard status --json
hermes plugins doctor hermes-switchyard --ci
```

Look for `"status": "ready"`. That confirms your key is saved and the six default decision tools are callable in a fresh session (`jev_computer_use` will show `"reason": "opt_in_disabled"` until you turn on `computer_use_enabled`). `status` is 100% local and makes no network call.

> **If your current directory has a local `./hermes-switchyard` folder:** `hermes plugins doctor` resolves local paths before installed plugins. Run Doctor from a neutral directory or pass your active profile's installed path (`hermes plugins doctor "${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-switchyard" --ci`; PowerShell: `Join-Path ($env:HERMES_HOME ?? "$HOME\.hermes") "plugins\hermes-switchyard"`).

### 4. Optional: run one real connectivity check

To send a single synthetic yes/no test question to Jev (billed at a tiny fraction of a cent) and confirm your key works end-to-end:

```text
hermes switchyard test --live --public-or-sanitized-data-ack
```

It prints `"status": "passed"` only after Jev responds.

### 5. Try one real turn and inspect `/switchyard wow`

Open a fresh `hermes chat` session with Hermes' `web` toolset and a web-search backend configured (run `hermes tools` to check or enable `web` if `web_search` is unavailable), and run a short public lookup without asking for verbatim output:

```text
Use web_search to find the official Python 3.14 release highlights and summarize the top 3 points.
```

*(Using a read-only GitHub MCP server instead of `web_search`? Ask Hermes to list recent open issues in a public repository and summarize the top 3 titles.)*

Then run `/switchyard wow` in chat (or `hermes switchyard wow` in your terminal; [local report guide](docs/WOW-LOCAL-REPORT.md)) and check what Switchyard recorded locally:
- **Field projection:** look for whether the tool output was trimmed, how many bytes were omitted locally, and that no projection worker errors occurred (Switchyard does not wait for Jev, so small payloads or fast tool returns skip trimming cleanly; when a result is trimmed, Switchyard writes the raw output to a private local archive and appends a projection history record under a bounded lock before returning, and quiet sections with no activity may be omitted).
- **Skill routing & recorded cost:** profiles with fewer than 40 auto-discovered skills skip automatic skill routing with zero Jev calls, and abstaining is normal on 40+ skill catalogs too, so no skill preload is guaranteed on any given turn. When routing runs, the report shows retained routing counts and provider-reported routing cost only (never total spend, token savings, or task quality).

**Quick fixes if setup hits a snag:**
- **Security scan blocked a GitHub install:** Read the reported findings carefully — never blindly add `--force` to bypass a scan warning.
- **Tools don't show up in an already-open chat:** Start a fresh `hermes chat` session (and `hermes gateway restart` for gateway sessions).
- **`hermes plugins doctor` prints hook warnings or passes while a call fails.** A clean install registers the default lifecycle hooks. Doctor may report that opt-in hooks and middleware are inactive. Run `hermes switchyard status --json` to check session readiness, including route and toolset availability.
- **`hermes plugins doctor hermes-switchyard --ci` checks a local folder instead of the installed plugin:** `status` (`cwd_shadow_warning`) and `cleanup` warn when `./hermes-switchyard` shadows the installed copy; run Doctor from a neutral directory, pass `"${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-switchyard"`, or rename `./hermes-switchyard` manually (`cleanup` never modifies external checkouts, even with `--apply`).
- **Command name collision with another plugin:** If you also install `nvidia-switchyard`, use `hermes hermes-switchyard <subcommand>` in your terminal and `/hermes-switchyard <subcommand>` inside chat.
- More help: [Troubleshooting](#troubleshooting) · [Full setup guide](docs/SETUP.md) · [Historical first-run timing](docs/FIRST-RUN.md).

## What you'll see

Assistant replies stay completely clean — Switchyard never tacks `Reasoning: …` footer lines onto Hermes' answers.

Instead, for automatic skill routing (on by default on catalogs of 40+ skills) and opt-in adaptive reasoning effort, you can inspect recorded decisions locally from inside chat or your terminal (explicit decision tools such as `jev_assess` return their result directly and do not write a routing receipt for `hermes switchyard receipt`):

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
| `hermes switchyard wow` (or `/switchyard wow`) | Terminal or chat | Read-only activity report with per-source UTC coverage, compaction scoring, routing outcomes, staged hits, re-fetches (`skills_refetched`), local bytes omitted and provider-reported `recorded_cost`. Explicit `jev_*` tool latency medians use positive samples with `request_count == 1` and exclude multi-request totals. Requests seven days by default. |
| `hermes switchyard receipt --human` | Terminal | Plain-English breakdown of the latest skill-routing decision, load status, shortlist/candidate counts, staging mode, provider-reported cost, and any `hosted_gate` reasons (also works with `--last N` or `--session ID`) |
| `hermes switchyard receipt` / `--json` | Terminal | Latest skill-routing receipt as formatted JSON (default) or compact single-line JSON (`--json`) |
| `hermes switchyard compaction status\|enable\|disable` | Terminal | Inspects `switchyard-cache-locked` host activation and persisted `retained_history` totals, or toggles `context.engine` cleanly |
| `hermes switchyard stats [--since 24h] [--human]` | Terminal | Aggregated routing and adaptive-effort counts, latencies, `hosted_gate_reasons`, `skill_refetched` rates, and known vs. unknown Jev costs |
| `hermes switchyard guide` | Terminal | Prints the local post-install cheat sheet without network access |

Interactive terminals use Switchyard’s rail mark, section headings and bars with exact counts. Narrow screens keep the numbers. Set `NO_COLOR=1` for monochrome. Redirected output and `TERM=dumb` use plain text. Commands that normally return JSON keep that default. Use `--human` with `receipt`, `stats`, `scan-catalog` or the explicitly billed connectivity `test` for a readable summary. The test still requires both confirmations.

*(Remember: a receipt proves what Switchyard decided locally — not that Hermes' final answer was right or that a browser task completed.)* Guides: [Adaptive effort](docs/ADAPTIVE-REASONING-EFFORT.md) · [Automatic skill routing](docs/AUTOMATIC-INTEGRATION.md).

## Privacy at a glance

Jev runs on an external service (TypeSafe or OpenRouter). **On a default install (once a Jev API key is saved)**, Switchyard's default-on features (`predictive_field_projection`, plus `automatic_skill_recommendation` and `predictive_skill_staging` on auto-discovered catalogs of 40+ skills or explicit `automatic_skill_candidates` lists) send bounded, secret-scrubbed current-turn text along with fixed projection field-group labels, candidate skill names, bounded scanned Stage-2/facet descriptions, and generic `tool:` / `ext:` staging signals — never tool results, conversation history, or files. Turn off **all** hosted Jev calls globally by setting both standing data acknowledgements (`public_or_sanitized_data_ack` and `automatic_skill_public_or_sanitized_data_ack`) to `false` (see below).

| Feature | What goes to Jev (when used or enabled) | What never goes | How to keep it 100% local / off |
| --- | --- | --- | --- |
| **Predictive field projection** *(default: on)* | Up to **4,000 characters** of your scrubbed **current message** plus fixed field-group labels while an eligible read-only GitHub, web-search, web-extract, or MCP list/search/extract/doc tool runs. | Tool arguments, tool results, history, or files | Set `predictive_field_projection` → `false` (or `public_or_sanitized_data_ack` → `false`) |
| **Automatic skill routing** *(default: on; active on `>= 40`-skill auto-discovered catalogs or explicit `automatic_skill_candidates`)* | Up to **4,000 characters** of your **current message** (after secret scrubbing) plus skill **names** and, by default (`automatic_skill_hosted_detail: descriptions`), bounded ≤400-char descriptions for top Stage-2 finalists. *(Restrict detail to bare names with `automatic_skill_hosted_detail: names`; `excerpt` sends ≤1,200-char `SKILL.md` excerpts; `compact_descriptions` sends one scanned, redacted ≤120-char snippet per skill in stage 1.)* Auto-discovered catalogs `< 40` skills make zero Jev calls. | `SKILL.md` bodies under default `descriptions`/`names` modes *(under opt-in `excerpt`, a clean body ≤1,200 chars can be sent in full)*, conversation history, auto-discovered catalogs `< 40` skills | Set `automatic_skill_routing_mode` → `local_only`, `automatic_skill_public_or_sanitized_data_ack` → `false`, or `automatic_skill_recommendation` → `false` |
| **Predictive skill staging** *(default: on with automatic routing on `>= 40`-skill auto-discovered catalogs or explicit `automatic_skill_candidates`)* | After a turn whose own hosted routing egress was allowed: a redacted turn summary (≤500 chars; derived from `allowed_payload` when a host allow envelope governs the turn), up to 8 generic `tool:` / `ext:` signals, and up to 24 locally shortlisted skills (names, plus scanned ≤240-char descriptions under default `descriptions` detail); plus background skill facet fingerprinting (up to 4 clean skills/call, ≤240-char descriptions when hosted detail permits). | Turns whose egress was denied, auto-discovered catalogs `< 40` skills (without explicit `automatic_skill_candidates`), full transcripts, tool outputs, or skills failing the local scan/redactor | Set `predictive_skill_staging` → `false`, `public_or_sanitized_data_ack` → `false`, or `automatic_skill_public_or_sanitized_data_ack` → `false` |
| **Cache-locked compaction** *(registered by default; activated by `hermes switchyard setup` unless `--no-cache-locked-compaction` is passed)* | Zero calls unless Hermes selects `switchyard-cache-locked`. When selected: after each turn, structural metadata (role, tool name, size, age, error marker) for up to 16 completed middle messages; bounded redacted 800-char excerpts (400 head + 400 tail) are sent **only** when `cache_locked_compaction_send_excerpts: true`. | User turns, protected head/tail messages, multimodal blocks, or unredactable/restricted blocks | Pass `--no-cache-locked-compaction` to `setup`, run `hermes switchyard compaction disable`, or set `cache_locked_compaction` → `false` (or `public_or_sanitized_data_ack` → `false`) |
| **Decision tools** (callable on demand) | The inputs passed to that tool call. Only `jev_session_search_rerank` runs automatic scrubbing (redacting search cards/previews and your recall question, and failing open to local search order if Hermes' scrubber is unavailable). | Unpassed files or full transcripts | Set `public_or_sanitized_data_ack` → `false` to block all explicit tool and non-skill hosted calls |
| **Adaptive effort** *(default: off)* | Up to **1,200 characters** of your **current message** (after secret scrubbing) plus basic turn status flags. | Earlier chat history, memory, tool outputs, or files | Leave `adaptive_reasoning_effort` → `false` |
| **Computer use: browser** *(default: off)* | The goal and a bounded snapshot of visible page controls, text, and recent steps. Values in `text_inputs` are never sent to Jev directly and are masked on a best-effort basis if the page echoes them back. | Your personal browser profile, logins, cookies, or local files | Leave `computer_use_enabled` → `false` |
| **Computer use: desktop** *(default: off)* | The goal, app/window title, visible control labels, context text, and recent steps on each action. **Not masked** — anything visible in that app window can appear in control labels. | Other apps not captured | Leave `computer_use_enabled` → `false`, or run only on public/sanitized apps |
| **Source prefetch** *(default: off)* | Your lookup question plus text from 1–8 files you explicitly name (up to 80,000 bytes total) inside your approved `evidence_finder_root`. If secret scrubbing would alter anything, nothing is sent. | Files outside `evidence_finder_root` | Leave `evidence_finder_enabled` → `false` |
| **Cohort subagent routing** *(default: off; also requires `delegation.backend: switchyard-cohort`)* | For 2–16 task `delegate_task` spawns: up to **400 characters** of each task's `goal` and **240 characters** of `context`, **only** when the local scan and redaction leave every task unchanged (otherwise the whole batch stays local on the default route). | Single-task calls, tasks altered by scrubbing, parent chat history, or files | Leave `cohort_delegation_routing` → `false` |
| **Speculative verification** *(default: off)* | After an eligible `write_file` or `patch` edit: the workspace-relative file path plus screened recipe IDs and descriptions (≤200 chars each). | File contents, edits, environment variables, or test outputs | Leave `speculative_verification` → `false` |
| **Cross-tool stuck advice** *(default: off)* | After 3 consecutive errors across 2+ tools: up to three scrubbed error excerpts (≤500 chars each) and generic tool categories (`terminal`, `file`, `other`), once per turn within 0.8 s ([details](docs/FEATURE-EXPANSION.md)). | Session IDs or custom/MCP tool names | Leave `cross_tool_stuck_detection` → `false` |
| **Smart approval provider** *(experimental, default: off; leave off for everyday use; also requires `auxiliary.approval.provider: switchyard-approvals`)* | Command and operator policy (≤4,000 chars each) only after local checks pass and scrubbing changes neither string; routes strictly to TypeSafe or OpenRouter by model slug and never sends one provider's key to the other ([details](docs/FEATURE-EXPANSION.md)). | Commands hitting local credential/irreversible triggers or altered by scrubbing | Leave `smart_approval_provider` → `false` |

### Built-in local safeguards (and their honest limits)

- **Smart local skips:** Catalogs under 40 skills skip automatic skill routing completely (`automatic_skill_min_catalog_size: 40`), simple greetings/thanks skip hosted routing, unmistakable coding/debugging prompts and warm `>= 16k`-token prompt-cache holds stay local when adaptive effort is opted in, and full/verbatim output requests bypass field projection. Explicit skill names you mention yourself skip skill routing with no Jev call; adaptive effort (if enabled) can still call Jev for those turns.
- **Confidentiality banner check:** When Hermes supplies no per-turn egress policy, Switchyard runs a local check first and keeps messages marked `proprietary`, `company/employer/client confidential`, or carrying a standalone `Confidential` banner on your machine. (If Hermes explicitly supplies an allow envelope for the turn, Hermes' policy governs.)
- **Missing-scrubber fallback:** If an older host lacks Hermes' secret scrubber, skill routing stays local and adaptive effort sends only message *shape* (length buckets and simple flags — zero text).
- **Local-only helpers:** Activity notices, `consequential_tool_gate` *(experimental; leave off for everyday use)*, `repeated_output_compaction`, `retrieved_screen_enabled`, `browser_plan_cache`, `lint-skills`, and `scan-catalog` run strictly on your machine and never call Jev.
- **Plain-words warning — scrubbing is not magic DLP:** Pattern scrubbing catches recognizable tokens, API keys, URL passwords, auth headers, numeric PIN/OTP assignments, and payment-card numbers, but it cannot recognize novel secret formats or sensitive business prose (and ordinary words like `"password"`, emails, or phone numbers in prompts are not blocked as secrets). `public_or_sanitized_data_ack` and `automatic_skill_public_or_sanitized_data_ack` record **your** confirmation that inputs are public or sanitized — **never send real credentials, secrets, regulated data, or private employer material through hosted features.**

To keep skill routing local-only, turn off all hosted Jev calls globally, or disable background defaults (then start a fresh session):

```text
# Keep automatic skill routing strictly on your machine (zero hosted skill calls):
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only
# Stop ALL hosted Jev calls (both explicit tools/projection/staging/compaction AND automatic skill routing):
hermes config set plugins.entries.hermes-switchyard.settings.public_or_sanitized_data_ack false
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_public_or_sanitized_data_ack false
# Or disable individual default-on background features directly:
hermes config set plugins.entries.hermes-switchyard.settings.predictive_field_projection false
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_recommendation false
```

## Supported features

Here is the complete inventory of surfaces Switchyard registers with Hermes:

| Surface | Available now | Default |
| --- | --- | --- |
| Tools (7) | `jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`, `jev_computer_use` | Callable when the `hermes_switchyard` toolset is selected (see [Toolsets and session exposure](#toolsets-and-session-exposure)); `jev_computer_use` also requires `computer_use_enabled: true` |
| Hooks (11) | `pre_llm_call` (skill routing, effort/output/projection capture), `post_llm_call` (clears capture, flushes records, and kicks off post-turn skill staging), `post_tool_call` (tool outcomes, skill re-fetches, speculative verification, and staging signals), `post_api_request` (prompt-cache token counts and opt-in cache-cost protection), `pre_tool_call` (experimental approval escalation), `on_tool_start` (async field-projection kickoff), `transform_tool_result` (output compaction, stuck advice, and field projection), `subagent_start` / `subagent_stop` (passive cohort route timing observers), `on_skill_lifecycle` (refreshes staged skill facet fingerprints), and `on_session_delete` ([clears session state after committed deletions](docs/CONFIGURATION.md#conversation-deletion)) | Field projection, automatic skill routing and skill staging register by default. Session cleanup also registers by default on hosts that support the deletion hook. Other hooks are opt-in (zero blocking hooks by default). |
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

On the pinned Hermes build, `hermes plugins doctor` reports nine hook registrations by default, or ten with source prefetch enabled. As more features are enabled, multiple handlers share `pre_llm_call`, `post_llm_call`, `post_tool_call`, and `transform_tool_result` across the eleven hook kinds declared in `plugin.yaml`. Older hosts without the deletion hook can still run the plugin but cannot notify it of removed sessions.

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

**On by default (`automatic_skill_recommendation: true`, `predictive_skill_staging: true`, `automatic_skill_hosted_detail: descriptions`, `automatic_skill_min_catalog_size: 40`).** When you have dozens of skills installed (40 or more auto-discovered skills), Hermes normally has to notice a skill in its index and spend an extra tool round calling `skill_view` to read it. Switchyard pre-loads clearly matching skills before Hermes' first model call and runs post-turn predictive staging off the critical path so follow-up turns preload without waiting on a blocking Jev request. On smaller profiles (`< 40` skills), Hermes' built-in index already fits cheaply, so Switchyard steps aside automatically with zero Jev calls.

**Privacy & detail modes:** By default, Stage-2 finalists and predictive-staging facet fingerprints send bounded, scanned skill descriptions (`automatic_skill_hosted_detail: descriptions`). If your skill descriptions are private or you prefer zero hosted skill calls, tighten detail or switch to local-only matching (then start a fresh session):

```text
# Send bare skill names only (no skill descriptions):
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_hosted_detail names
# Or keep routing 100% local on your machine (zero hosted Jev calls):
hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only
```

How it stays safe and predictable:

- **Your words always win:** Name a skill explicitly in your prompt and Switchyard steps aside with zero Jev calls (`explicit_override`). Switchyard also keeps its own bundled `hermes-switchyard-operations` helper guide out of the model's Skills index (`expose_operations_skill: false`) and out of automatic routing unless your prompt explicitly names Switchyard or Jev.
- **Abstaining is normal:** Greetings, small `< 40`-skill catalogs, no-overlap turns, and low-confidence matches load nothing instead of guessing wrong.
- **Zero-refetch framing & spill protection:** Pre-loaded skills are clearly framed so Hermes doesn't waste a duplicate `skill_view` call (`0/48` refetches in Phase 3 live Hermes v1.0.0 runs and `0%` refetch in Phase 5 staged multi-turn runs), and already-present skills aren't re-injected later in the same conversation. If a huge `SKILL.md` would exceed Hermes' `hooks.output_spill.max_chars` limit (`10,000` chars by default), Switchyard sends a compact pointer (`load_deferred`) instead of truncated text, and skills still needing setup fall back to advisory hints.
- **Additional control knobs:** Use `automatic_skill_min_catalog_size: 0` to allow routing on small catalogs, `automatic_skill_consumer_mode: advisory` for lightweight hints without pre-loading, `automatic_skill_max_preloaded_skills: 2` when tasks routinely need two skills at once, `predictive_skill_staging: false` to disable post-turn staging, or opt-in `predictive_skill_staging_hybrid_shortlist: true` (default `false`, synthetic offline coverage only) to narrow soft staging pivots to a `<= 24`-skill union shortlist. *(Experimental `automatic_skill_record_skill_view`, default `false`, also marks Hermes' internal repeat-view cache; keep it off unless needed because Hermes retains that mark across undone/retried turns.)*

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

Proven off-critical-path and large-catalog features start **on** with zero default middleware (`predictive_field_projection: true`, `automatic_skill_recommendation: true` + `predictive_skill_staging: true` gated at `>= 40` skills with `descriptions`, and `cache_locked_compaction: true` registration), while adaptive effort, computer use, speculative verification, cohort routing, and other optional pilots start **off**. After changing any setting, **start a fresh Hermes session** (and restart the gateway if you use it):

| Goal | Command to run |
| --- | --- |
| Activate Switchyard's cache-locked context engine in Hermes | `hermes switchyard compaction enable` *(or, to intentionally replace a custom engine, `hermes config set context.engine switchyard-cache-locked`)* |
| Keep automatic skill routing strictly on your machine (no Jev calls) | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only` |
| Restrict hosted skill routing to bare names (no descriptions) | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_hosted_detail names` |
| Turn off automatic skill routing or predictive field projection | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_recommendation false` *(or `predictive_field_projection false`)* |
| Suggest matching skills without auto-loading them | `hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_consumer_mode advisory` |
| Turn on opt-in adaptive reasoning effort | `hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort true` |
| Start new adaptive-effort sessions pinned until `/switchyard effort auto` | `hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_mode pinned` |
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

**v0.7.1** shows a local notice when Switchyard does work. Use `/switchyard wow` to see how many turns had a verified skill preload and how much context was trimmed. Set `activity_notice_enabled: false` for a quieter session.

Two opt-in features help you decide when to switch models. With matching usage and pricing data, `cache_cost_protection` estimates the cost of losing a warm cache. With an approved registry and `approved_model_desktop_apply`, you can accept a recommendation in Desktop for the current session. Your default model stays the same. [All changes](CHANGELOG.md#071)

### How to read the benchmarks

The last live scorecard was collected for **v0.7.0**. It was not re-collected for **v0.7.1**. See the [measurement details](docs/BENCHMARKS.md) for workloads and limits.

<details>
<summary>Which Switchyard versions were measured?</summary>

| Measurement | Plugin source hash | Matching Switchyard revision |
| --- | --- | --- |
| Phase 3 and text tools | `569b2ee6a8e5…` (Phase 3), `a0cfc63dd0b4…` (text tools) | [`b97c461`](https://github.com/bgrablin/hermes-switchyard/commit/b97c4617d4114a8e3aff5f22e265273dc672e28d) |
| Phase 4 initial runs | `4afb64ac88c3…` | [`3605e39`](https://github.com/bgrablin/hermes-switchyard/commit/3605e3967034b6e12ee7d2e4ec05f26f32ce7b1d) |
| Phase 4 speculative verification with a 4 s deadline | `b021e90d9bd7…` | [`62b9915`](https://github.com/bgrablin/hermes-switchyard/commit/62b99155b0cf37894426ca8ee848bf91e412ff69) |
| Follow-up skill and Phase 4 runs | `4bbb1a1d147c…` | [`fcb5145`](https://github.com/bgrablin/hermes-switchyard/commit/fcb514520ebd3df9bf8183cb951db23c03b96cc9) |
| Skill staging and projection run 1 | `5dafc4b8e1c1…` | [`56daa66`](https://github.com/bgrablin/hermes-switchyard/commit/56daa662d216f3d8912f3c3a3679aec57bf03d00) |
| Cache compaction | `e3e56a876307…` | [`12af66e`](https://github.com/bgrablin/hermes-switchyard/commit/12af66e394efcbcff44cc6f2032b57793934afbc) with `hermes_switchyard/host_compat.py` from [`56daa66`](https://github.com/bgrablin/hermes-switchyard/commit/56daa662d216f3d8912f3c3a3679aec57bf03d00) |
| Projection run 2 and speculative verification v4a | `9abb1dc6f7b1…` | [`12af66e`](https://github.com/bgrablin/hermes-switchyard/commit/12af66e394efcbcff44cc6f2032b57793934afbc) |

The historical browser result dates to v0.5.0 at [`a8dae19`](https://github.com/bgrablin/hermes-switchyard/commit/a8dae196b0b9892eeb627829d97363ec3d4bb9c9). See [Phase 5 provenance](docs/BENCHMARKS.md#phase-5-provenance-and-reproduction) for the cache-compaction snapshot.

</details>

**Excluded after failing evaluation:** Research Navigator (F1, [PR #132](https://github.com/bgrablin/hermes-switchyard/pull/132)) and DOM Progress & Recovery (F2, [PR #135](https://github.com/bgrablin/hermes-switchyard/pull/135)), as well as combined initial turn triage (PR #188), remain **Not included** after failing their frozen end-to-end admission gates. Do not install those closed PRs or copy their settings (see [Issue #139](https://github.com/bgrablin/hermes-switchyard/issues/139)).

![Hermes Switchyard live A/B benchmark highlights vs. stock Hermes v1.0.0: field projection drops unused JSON fields from large tool outputs (42.0%–49.5% fewer total tokens, 13.6%–21.9% faster), idle skill staging pre-loads likely skills between turns on the multi-turn large-72 workload (42.2% fewer total tokens, 27.0% faster, zero duplicate skill refetches), and cache-locked compaction holds warm prompt caches on a shared 104K window (22.1% faster, +12.63 pp cache-read ratio, zero mid-session compactions).](docs/assets/hermes-switchyard-performance.png)

**Live whole-turn Hermes v1.0.0 A/B results (`462` turns across Phases 3–5: `177` Phase 3 + `70` Phase 4 + `91` Phase 5 + `124` hardened re-measurement turns on `openai/gpt-6.2-sol`, `0` turn errors):**
- **Predictive field projection (default on):** Cut tokens **−42.0% to −49.5%** (`162k → 81.9k` in Run 2; up to **−59.3%** on synthetic GitHub issues) and wall time **−13.6% to −21.9%** across real Hermes `mcp__github__list_issues` and `mcp__docs__search_docs` (`data.web`) tools with **100% (`13/13`) recall**, `4/4` verified local archives, and **0 bytes** of tool-arg/result egress to Jev.
- **Automatic skill routing + predictive skill staging (default on for `>= 40`-skill catalogs):** On multi-turn `large-72` sessions, staged routing beat both stock Hermes (**−42.2% total tokens**, **−49.0% median tokens**, **−27.0% wall time**, **−38.9% API calls**, **−88.5% `skill_view`**, `0.0%` refetch, `9/9` accuracy) and blocking Switchyard (**−32.6% tokens**, **−32.5% wall time**). With `expose_operations_skill: false`, `scaled-247` (`coding_context: focus`) also turned net positive (**−7.1% tokens**, **−3.0% median wall**, **−34.3% `skill_view`**, `0.0%` refetch).
- **Cache-locked compaction engine (registered by default; opt in via `context.engine: switchyard-cache-locked`):** Eliminated both mid-session compactions on a shared 104K window (`0` vs. `2` stock via `12` warm deferrals), lifted prompt cache-read ratio **+12.63 pp** (`67.8% → 80.4%`, `97.7%` on Turn 4), and cut total wall time **−22.1%** (`95.5 → 74.4 s`) with tied `18/18` recall and flat uncached input (`+0.4%`; cold-phase extractive compaction remains unit-tested only).
- **Speculative verification (opt-in, workspace-configured):** Achieved **6/6 (100%)** cache hits across V4A `patch`, unrelated doc edits (`NOTES.md` ignored), omitted `workdir`, and Hermes' `finalize_foreground_result`, cutting `terminal` duration **−99.1%** (`7,979 → 71 ms`; **−47.3%** verify-turn wall time in Phase 4C).
- **Cohort subagent routing (opt-in, multi-tier routes) & adaptive reasoning effort (opt-in):** Cohort routing offloaded **89%** (`16/18`) of heterogeneous `Haiku + Sol` child calls with `4.5×` subagent cache reads (`−2.6%` median wall, `+7.2%` total wall due to cold Batch 0). Adaptive reasoning effort passed short `< 16k` ABBA (**−9.8%** median wall, **−47.7%** reasoning tokens) but failed `>= 16k` warm-cache ABBA (`−6.14 pp` cache-read ratio, `+26.7%` tokens) and stays opt-in (`default: false`).
- **Single-turn text microbenchmarks (35 live Jev 1.13 calls):** `12/12` single-skill picks (vs. `7/12` lexical), `5/5` multi-skill sets, `3/3` model route recommendations, and `3/3` typed assessments. Full tables, caveats, and reproduction commands: [docs/BENCHMARKS.md](docs/BENCHMARKS.md#proven-vs-stock-hermes-v100-live-whole-turn-ab).

## Learn more

- [Documentation map](docs/README.md) — every guide organized by task
- [Concepts primer](docs/CONCEPTS.md) · [Setup guide](docs/SETUP.md) · [Configuration reference](docs/CONFIGURATION.md) · [Benchmarks](docs/BENCHMARKS.md)
- [Changelog](CHANGELOG.md) · [Release process](docs/RELEASE.md) · [Threat model](THREAT-MODEL.md) · [Security policy](SECURITY.md) · [Third-party references](THIRD_PARTY.md) · [Contributing](CONTRIBUTING.md)
- Packaged [Switchyard branding image](docs/assets/hermes-switchyard-branding.png)
