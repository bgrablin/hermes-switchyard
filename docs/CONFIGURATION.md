# Configuration reference

Every Switchyard setting, grouped by feature, with its default and what it does in plain language. Clean installs enable proven, zero-middleware wins (`predictive_field_projection: true`, `automatic_skill_recommendation: true` + `predictive_skill_staging: true` gated at `>= 40` skills with `descriptions`, and `cache_locked_compaction: true` engine registration) while keeping `llm_request` / `tool_execution` middleware, `adaptive_reasoning_effort`, `jev_computer_use`, `speculative_verification`, `cohort_delegation_routing`, and `expose_operations_skill` off unless you opt in.

## How to change a setting

All settings live under `plugins.entries.hermes-switchyard.settings` in the active Hermes profile. Use `hermes config set`:

```text
hermes config set plugins.entries.hermes-switchyard.settings.<key> <value>
```

To go back to the default, unset the key:

```text
hermes config unset plugins.entries.hermes-switchyard.settings.<key>
```

List values are passed as one quoted YAML/JSON argument, for example `'["typesafe/jev-router*", "*astra*"]'`.

On Hermes **0.21.6+**, you can also view and edit settings interactively with `hermes plugins config hermes-switchyard` or Desktop **Settings → Plugins**.

### When saved settings take effect

`hermes config set`, `hermes plugins config hermes-switchyard`, and Desktop **Settings → Plugins** write `config.yaml` (or `.env` for API keys) without reloading running processes. `hermes switchyard status` runs in its own fresh CLI process and previews a **fresh** session's tool catalog — it cannot inspect an already-running gateway or open chat.

| Timing | Settings & actions | How to apply |
| --- | --- | --- |
| **Next call** | `retrieved_screen_enabled`, `browser_plan_cache`, `browser_executable`, `predictive_field_projection_doc_chrome` (next eligible result with an already-registered projector), valid `jev_provider` / `api_endpoint` / `jev_model` changes, `/switchyard effort auto\|pin`, plus live off-revocation on already-registered background/provider helpers (`predictive_field_projection`, `predictive_skill_staging`, `cache_locked_compaction`, `cache_locked_compaction_send_excerpts`, `speculative_verification`, `cohort_delegation_routing`, `smart_approval_provider`, `cross_tool_stuck_detection`) | Takes effect automatically on the next tool/model call in the loaded process (turning an off helper **on** still requires plugin registration). |
| **Plugin registration (`register()`)** | Hooks, `llm_request` / `tool_execution` middleware, providers, context-engine registration, slash commands, standing consent (`public_or_sanitized_data_ack`, `automatic_skill_public_or_sanitized_data_ack` across explicit tools, automatic skill routing, and adaptive effort), `adaptive_reasoning_effort*`, `automatic_skill_*`, enabling `predictive_field_projection` / `predictive_skill_staging` / `cache_locked_compaction*` / `activity_notice_*` / gates / output compaction / stuck detection / `speculative_verification*` / `cohort_delegation_routing` / `evidence_finder_*` / `defer_switchyard_tool_schemas` / `expose_operations_skill`, changes to `predictive_skill_staging_hybrid_shortlist` and `approved_model_desktop_apply`, and captured defaults (`computer_max_steps`, `approved_model_registry*`, `session_search_rerank_*`) | **Running gateway:** run `hermes switchyard reload` on Hermes v1.0+ (profile-wide plugin rediscovery), or `hermes gateway restart`. **Standalone CLI/TUI & Desktop backends:** start a fresh session / restart the process. |
| **Fresh session** | `computer_use_enabled`, `preloaded-skills` system-prompt section, `ensure-toolsets` / `platform_toolsets` / `agent.disabled_toolsets`, and `hermes switchyard compaction enable\|disable` (`context.engine`) | Start a fresh Hermes session (open chats keep their initial tool catalog, system prompt, and `ContextEngine` instance). |

- **Modern explicit gateway reload (Hermes v1.0+):** `hermes switchyard reload` (or `--json`) asks the running gateway to reload **all enabled plugins in the active profile** (not a single setting). The text and `activated_now` / `deferred` JSON report only what the host returned for `hermes-switchyard`: multiple features can share a hook name, and the host summary omits middleware. Use `hermes switchyard status` to preview a fresh session from saved settings. If the host returns no Switchyard details, check that the plugin is enabled; a deferred-only reply means only fresh-session changes were reported. New `.env` API keys in open chats still need `/reload` or `hermes gateway restart`.
- **Fallback on older hosts (`0.21.x`) and separate processes:** Older hosts without the gateway `reload-plugins` control verb, gateways that do not answer, and disabling already-wired platform callbacks fall back to `hermes gateway restart`. Standalone `hermes chat` / TUI processes and separate Desktop/dashboard backends do not reload via `hermes switchyard reload` and need a restart or fresh session.

An empty string (`""`) or empty list (`[]`) means "nothing configured." The defaults below match this release's `plugin.yaml`.

## The settings most people touch

| I want to… | Setting | Value |
| --- | --- | --- |
| Activate Switchyard's cache-locked context engine in Hermes | `hermes switchyard compaction enable` *(or, to intentionally replace a custom engine, `context.engine: switchyard-cache-locked`)* | `switchyard-cache-locked` |
| Keep automatic skill routing strictly on my machine | `automatic_skill_routing_mode` | `local_only` |
| Restrict hosted skill routing to bare skill names | `automatic_skill_hosted_detail` | `names` |
| Turn off automatic skill routing or predictive field projection | `automatic_skill_recommendation` / `predictive_field_projection` | `false` |
| Turn off local activity notices | `activity_notice_enabled` | `false` |
| Get skill suggestions without auto-loading | `automatic_skill_consumer_mode` | `advisory` |
| Opt into adaptive reasoning effort | `adaptive_reasoning_effort` | `true` |
| Always use my `/reasoning` level when effort is enabled | `adaptive_reasoning_effort_mode` | `pinned` |
| Opt into `jev_computer_use` | `computer_use_enabled` | `true` |
| Use a specific Jev provider | `jev_provider` | `typesafe` or `openrouter` |

## Provider and connection

| Key | Default | What it does |
| --- | --- | --- |
| `jev_provider` | `auto` | Which provider to call. `auto` uses TypeSafe when a TypeSafe key exists, otherwise OpenRouter. You can also set `typesafe` or `openrouter`. |
| `api_endpoint` | `https://openrouter.ai/api/alpha/decisions` | The Jev endpoint. Only the fixed TypeSafe (`https://api.typesafe.ai/v1/systemone`) and OpenRouter endpoints are accepted; anything else is refused. |
| `jev_model` | `""` | Provider-specific Jev model alias. Leave empty for the provider default: `jev-latest` on TypeSafe (also accepts `jev-1.13`, `jev-1.13.0`, `jev-1.14`, `jev-1.14.0`) or `typesafe/jev-1.13` on OpenRouter (frozen evaluated baseline; also accepts `typesafe/jev-1.13-20260917`, `typesafe/jev-1.14`, `typesafe/jev-1.14-20261014`). If a TypeSafe key is saved and you choose an OpenRouter `typesafe/...` slug, also set `jev_provider` to `openrouter`, because `auto` prefers TypeSafe and rejects OpenRouter slugs. |

API keys are **not** stored in `config.yaml`. Save `TYPESAFE_API_KEY` or `OPENROUTER_API_KEY` to your profile `.env` with `hermes switchyard setup --provider typesafe` (or `openrouter`), or on Hermes 0.21.6+ via `hermes plugins config hermes-switchyard` (`typesafe_api_key` / `openrouter_api_key`) or Desktop **Settings → Plugins** (all use masked inputs). When you save a key via `hermes plugins config` or Desktop instead of `setup`, also run `hermes switchyard ensure-toolsets` and start a fresh session (and restart any running gateway).

## Corporate proxy for Jev calls (opt-in)

Off by default: Switchyard dials the fixed Jev host directly, and an ambient `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` or `NO_PROXY` in the environment is **ignored**. To route Jev calls through an HTTP CONNECT proxy, set these in your profile `.env` (read through the profile's secret scope, so each profile has its own), then start a fresh session:

| Setting | Default | What it does |
| --- | --- | --- |
| `SWITCHYARD_JEV_HTTPS_PROXY` (`jev_https_proxy` in `hermes plugins config`, masked) | unset | `http://` or `https://` proxy URL, optionally `user:password@` (percent-encode special characters). No path, query or fragment; other schemes such as `socks5://` are refused. A missing port means 80 for `http://` and 443 for `https://`. |
| `SWITCHYARD_JEV_NO_PROXY` | unset | Comma-separated hosts that skip the proxy and connect directly: `host`, `.suffix`, `*.suffix`, optional `:port`, or `*`. The Jev destination is always one of two fixed hosts (`api.typesafe.ai`, `openrouter.ai`), so IP and CIDR entries never match. |

How it behaves:

- The client sends `CONNECT <jev host>:443` to the proxy, then completes TLS to the pinned Jev host through the tunnel. The Jev certificate chain and hostname are verified exactly as on a direct connection. Only the Jev destination is fixed: the proxy you configure is also contacted, sees the destination host and traffic volume, and is trusted by you to relay.
- **Non-inspecting relay or TLS-inspecting proxy?** A plain forwarding relay cannot read the inner request, so your Jev API key and payload stay inside the TLS session. A TLS-inspecting proxy only works if its CA is already trusted by the store Hermes uses (`SSL_CERT_FILE`); it then ends the TLS session itself and can read every Jev request header, including the API key, and the full payload and response. Use one only if you trust its operator with that data. Switchyard does not detect inspection, and this setting does not weaken or replace certificate validation.
- With an `https://` proxy URL, TLS to the proxy is verified (chain and hostname) with the same trust store before `CONNECT`, and the target TLS then runs inside it. Switchyard never downgrades an `https://` proxy to plaintext.
- Proxy credentials are sent only to the proxy, as `Proxy-Authorization: Basic`. Over an `http://` proxy that hop is unencrypted, so use an `https://` proxy when the path to it is not trusted. NTLM, Kerberos and other proxy authentication schemes are not supported.
- An invalid value, an unreadable scope, an unreachable proxy, a refused `CONNECT` (including 407) or a TLS failure fails the Jev call with a closed-set code in receipts and logs (`proxy_config_invalid`, `proxy_connect_failed`, `proxy_tls_failed`, `proxy_auth_required`, `proxy_refused`, `proxy_target_tls_failed`). A proxy setup failure is never retried and never becomes a direct connection, and a request not covered by `SWITCHYARD_JEV_NO_PROXY` never bypasses the proxy. The existing bounded retries (one stale-connection replay, and capped 429/529 retries) are unchanged and always go through the same proxy.
- Redirects stay rejected, existing timeouts bound proxy setup too, and idle keep-alive sockets are never shared between direct and proxied use, between different proxies or proxy credentials, or between profiles.
- It applies to Jev calls only. Browser, Hermes and any other network traffic follow their own proxy settings, and the proxy cannot be set from a tool argument.
- Not covered: SOCKS, PAC files, system proxy discovery, proxy-side failover, and a live check against a real enterprise proxy. Verification so far is synthetic loopback doubles only.

## Local activity notice

Local activity notices are **on by default** for verified Switchyard activity on CLI, TUI, and Desktop/Web turns. An unset `activity_notice_enabled` enables notices on fresh installs and upgrades. A saved boolean `false` keeps them off. Invalid values such as a quoted boolean or `null` also leave them off.

Turn off notices in Hermes **Settings → Plugins** or run the following command:

```text
hermes config set plugins.entries.hermes-switchyard.settings.activity_notice_enabled false
```

Switchyard reads the enable and style settings when it registers. Start a fresh session after changing either setting. For gateway-backed sessions, run `hermes switchyard reload` on Hermes v1.0+ or `hermes gateway restart` first. Use a restart when disabling already-wired callbacks. Quiet turns stay silent. Notices reuse existing callbacks and add zero provider calls or permissions.

Choose the display format with `activity_notice_style` (read at registration time):

- **`inline` (default)** delivers notices out-of-band with zero `ctx.post_card` calls, session inputs, or transcript rows. With Switchyard enabled in Desktop/Web **Settings → Plugins**, `desktop/plugin.js` renders `plugin.hermes-switchyard.notice` above the composer. Dismissing the banner or submitting the next message clears it for that turn. If `ctx.emit_to_session` is unavailable or delivery fails, it falls back to `ctx.post_message`. Ink TUI and classic CLI use `ctx.post_message` directly, including when a Desktop session is resumed in TUI. Historical `switchyard-notice` card rows still render behind the `source === ''` check.
- **`toast`:** Uses Hermes's out-of-band `ctx.post_message` (`notification.show`) seam across every local surface with zero conversation-history rows. A notice keeps the primary event compact (`preloaded skill`, `trimmed <size>`, or `effort <level>`) followed by ` · ` metadata (skill name(s), elapsed routing-and-load time, counts, and `/switchyard wow`), which Hermes Desktop/Web splits onto a clean muted second line. Switchyard retains up to 128 recent per-session notification handles in an LRU cache so later turns in the same session replace the single notice in place instead of stacking multiple sticky toasts (Hermes v1.0.0's `ctx.post_message` publishes sticky `info` notices without TTL, clear/dismiss, or click actions on Web/Desktop, and queues each update as a turn-end line in classic non-Ink CLI; if an older session is evicted after more than 128 other sessions and later resumed, Switchyard posts a fresh notice handle).

Delivery runs in the background and requires a local interactive surface and an identified turn. If the hook omits the platform, the session ID must start with `local-`. Messaging platforms, scheduled jobs, delegated subagents, detached forks, hooks running on an asyncio event loop, and turns with no usable event or message handle stay silent. Hermes v1.0.0 supplies no turn ID to its cache-locked compaction call, so those compactions stay silent too.

## Adaptive reasoning effort

**Opt-in (default off).** Lets Jev lower your `/reasoning` level on routine turns. **Performance warning:** enabling registers `llm_request` middleware on every model call and changing effort across turns can invalidate warm provider prompt caches. Full guide: [ADAPTIVE-REASONING-EFFORT.md](ADAPTIVE-REASONING-EFFORT.md).

| Key | Default | What it does |
| --- | --- | --- |
| `adaptive_reasoning_effort` | `false` | Opt-in master switch. When `false` (default), registers no `llm_request` middleware and sends no message text to Jev. |
| `adaptive_reasoning_effort_mode` | `auto` | Starting mode for new sessions when adaptive effort is enabled. `auto` may lower effort; `pinned` always sends your level. Change the current session with `/switchyard effort auto` or `/switchyard effort pin`. |
| `adaptive_reasoning_effort_exclude_models` | `["typesafe/jev-router*"]` | Model name patterns (case-insensitive wildcards such as `"typesafe/jev-router*"`, `"*astra*"`) the feature never touches and never calls Jev for. Setting an explicit list (including `[]` to include every model) replaces the default. |
| `adaptive_reasoning_effort_allow_raise` | `false` | Opt-in. When `true`, effort may go **one** level above your cap after a failed tool call, holding that raised level for the remainder of the turn (changing effort can invalidate warm prompt caches). |
| `adaptive_reasoning_effort_step_adaptation` | `false` | Opt-in. When `true`, allows extra mid-turn checks after routine read-only tool calls (at most one level below your cap), adding mid-turn Jev calls and potential cache invalidation. `false` (default) makes one decision per turn. |
| `adaptive_reasoning_effort_receipt_mode` | `auto` | Retained for compatibility (`auto`, `always`, `off`). Switchyard no longer appends `Reasoning: …` lines to replies (`transform_llm_output` is not registered); inspect decisions with `/switchyard effort status` or `summary`. |
| `adaptive_reasoning_effort_receipt_line` | `true` | Legacy on/off version of the setting above (`true` → `auto`, `false` → `off`). |
| `adaptive_reasoning_effort_deadline_seconds` | `0.0` | How long to wait for Jev: `0.0` (default) uses the route default (`0.7 s` on OpenRouter, `0.4 s` on direct TypeSafe); explicit values from `0.1` to `1.5` seconds override every route. On timeout, your level is sent unchanged. |
| `adaptive_reasoning_effort_default` | `medium` | Deprecated and unused since 0.5.4. |
| `cache_cost_protection` | `false` | Opt-in estimate using `cache_context` for [advisory model routing](MODEL-ROUTING.md#optional-cost-aware-cache-protection-cache_cost_protection) and matched cache reads for a supported [adaptive effort](ADAPTIVE-REASONING-EFFORT.md) change. Rate resolution is local. |
| `cache_cost_min_incremental` | `0.002` | Minimum estimated input-cost increase for protection in the declared rate currency. Accepted values range from `0` to `100`. |

## Automatic skill routing: everyday settings

**On by default for large catalogs (`>= 40` skills).** Picks, pre-loads, and stages matching skills so Hermes avoids duplicate `skill_view` round-trips. Auto-discovered catalogs under 40 skills skip turn-start routing with zero Jev calls (`automatic_skill_min_catalog_size: 40`). Full guides: [setup](AUTOMATIC-SETUP.md) and [how it works](AUTOMATIC-INTEGRATION.md).

| Key | Default | What it does |
| --- | --- | --- |
| `automatic_skill_recommendation` | `true` | Master switch for automatic skill routing (gated at `>= 40` auto-discovered skills by default and paired with idle `predictive_skill_staging`). Set `false` to register no skill-routing hooks and make no Jev calls. |
| `automatic_skill_min_catalog_size` | `40` | Skips turn-start automatic skill routing when an auto-discovered catalog has fewer than this many skills (`0` disables the floor). Explicit `automatic_skill_candidates` lists are never floored. |
| `predictive_skill_staging` | `true` | Off-critical-path skill facet fingerprinting and post-turn predictive shortlist staging so later turns can preload a staged skill without waiting on a blocking Jev call. Idle when automatic routing does not run (for example auto-discovered catalogs below `automatic_skill_min_catalog_size` without explicit `automatic_skill_candidates`). Requires `public_or_sanitized_data_ack: true`, `automatic_skill_public_or_sanitized_data_ack: true`, `automatic_skill_recommendation: true`, `hosted_sanitized`, and `load`. Set `false` to opt out. |
| `automatic_skill_routing_mode` | `hosted_sanitized` | `hosted_sanitized` may ask Jev: after a local privacy scan when Hermes supplies no policy for the turn, or directly (redacted, not re-scanned) when Hermes authorizes the text. `local_only` uses only on-device matching, and `off` disables routing. |
| `automatic_skill_consumer_mode` | `load` | `load` loads the chosen skill through Hermes' normal loader. `advisory` only adds a suggestion to the context, and never calls Jev. |
| `automatic_skill_public_or_sanitized_data_ack` | `true` | Your standing agreement that turns sent for hosted automatic skill routing are public or sanitized. `false` stops hosted automatic skill routing. This is not a data classifier. |
| `automatic_skill_candidates` | `[]` | Empty uses every skill in the active profile. Otherwise, an explicit list of names or `{name, description}` objects to choose from. |
| `automatic_skill_mandatory_skills` | `[]` | Exact skill IDs that an automatic load must never displace. A conflicting pick is recorded as `mandatory_conflict` and not loaded. |
| `automatic_skill_platforms` | `[]` | Empty covers interactive platforms and skips API-server, batch, cron, webhook, and Kanban worker turns. `[all]` covers every platform; `[cli, telegram]` covers just those. |
| `automatic_skill_hosted_detail` | `descriptions` | What Jev sees about candidate skills. `descriptions` (default) sends bounded, scanned Stage-2 finalist descriptions and predictive-staging facet descriptions; `names` sends bare names only; `excerpt` adds bounded `SKILL.md` excerpts for Stage-2 finalists; `compact_descriptions` sends one scanned, Hermes-redacted ≤120-character snippet per offered skill in stage one (1 request up to 254 skills; failing snippets fall back to bare names). |
| `automatic_skill_light_turn_bypass` | `true` | Skips hosted routing for obvious no-skill turns ("thanks", a greeting, or "List the files in the current directory. Do not modify anything."). Listings of other paths still use Jev. |
| `expose_operations_skill` | `false` | Opt-in. Exposes Switchyard's bundled `hermes-switchyard-operations` skill in the model's Skills index (`false` keeps `/switchyard` and `hermes switchyard` CLI active with zero ambient skill-index token cost). |

## Automatic skill routing: tuning (advanced)

You rarely need these. Thresholds are local policy values, not calibrated probabilities.

| Key | Default | What it does |
| --- | --- | --- |
| `automatic_skill_jev_mode` | `always` | `always` asks Jev on every eligible turn. `uncertain_only` asks only when local matching is unsure, which saves latency but loses some accuracy. |
| `automatic_skill_honor_no_skill_gate` | `true` | When `true` (default), skip Jev in `always` mode when the request shares almost no words with any skill. Set `false` to restore full fan-out on short, opaque prompts. |
| `automatic_skill_early_light_bypass_before_discover` | `true` | Run the light-turn check before reading the skill catalog, so greetings skip discovery when automatic routing is opted in. |
| `automatic_skill_local_threshold` | `0.2` | Minimum local word-overlap score for a local pick (0–1). |
| `automatic_skill_local_margin` | `0.05` | How far the top local pick must beat the runner-up (0–1). |
| `automatic_skill_cache_seconds` | `30.0` | How long a recommendation is cached in memory (0–300 s). |
| `automatic_skill_deadline_seconds` | `20.0` | Total time budget for hosted routing on one turn. It stays below Hermes' ~30 s hook timeout. |
| `automatic_skill_two_stage` | `true` | Use the two-stage selector (shortlist, then recheck finalists). `false` uses the older single pass. |
| `automatic_skill_recheck_top_k` | `3` | How many finalists the second stage rechecks (1–8). |
| `automatic_skill_max_preloaded_skills` | `1` | Opt-in (1–2). `2` lets stage two pick one extra finalist (`>= 0.80` fit) when 2+ finalists qualify and pre-load both if they fit the hook context budget. `1` keeps single-skill behavior. |
| `automatic_skill_single_pass` | `false` | Opt-in (requires `automatic_skill_two_stage: true`), not yet measured live. With `descriptions` and one pre-loaded skill, a pool of at most 24 skills can be decided in one Jev request using scanned, Hermes-redacted ≤120-character snippets; withheld snippets fall back to names, and without Hermes' redactor the usual two-stage path runs. (`compact_descriptions` already uses one stage-one request for a single partition.) On catalogs of 40+ skills, attempts a clean local shortlist of 16–24 skills; otherwise, catalogs that fit one request stay whole and larger catalogs use the existing prefilter policy. |
| `automatic_skill_early_stop` | `true` | Allows a "no skill needed" signal to stop early. |
| `automatic_skill_early_stop_threshold` | `0.3` | Threshold for that early stop (0–1). |
| `automatic_skill_record_skill_view` | `false` | Experiment. In `load` mode, also record the pre-load in Hermes' repeat-view check, so a repeat `skill_view` by the model gets Hermes' short "unchanged" reply. Hermes keeps that record across retried or undone turns, so the model can get that reply without the skill in context. Off until measured. |
| `automatic_skill_stage1_single_round` | `true` | Send all first-stage requests in parallel. `false` probes one first, which saves requests on no-fit turns but is slower otherwise. |
| `automatic_skill_stage1_min_probability` | `0.05` | Minimum first-stage score to become a finalist (0–1). |
| `automatic_skill_parallel_requests` | `4` | Maximum parallel first-stage requests (1–8). |
| `predictive_skill_staging_hybrid_shortlist` | `false` | Opt-in (not yet measured live). When `predictive_skill_staging` sees a soft `outside_outscored` pivot (below the hard-pivot lead), merges staged skills with top local IDF outside matches up to 24 skills instead of jumping straight to a full-catalog scan (starting with one redacted `<=120`-char snippet request under `descriptions` + single-skill selection when Hermes' redactor is active, `names` when detail is `names`, or two-stage otherwise; clear hard pivots and unmet-need retries still scan the full catalog). If local and hosted choices agree and only the need score misses the cutoff while above 0.50, one extra Jev call can recheck that winner using its existing snippet. All selection gates still apply. |
| `automatic_skill_jev` | `true` | Deprecated. Kept for old configs; it does not enable hosted routing by itself. |

## Off-critical-path performance helpers (field projection, cache-locked compaction, cohort routing, speculative verification)

Field projection and cache-locked engine registration start **on** (`predictive_field_projection: true`, `cache_locked_compaction: true`) with zero default middleware; cohort subagent routing and speculative verification start **off** (`false`) because they require operator-configured routes or workspace recipes. Measured live results: [BENCHMARKS.md](BENCHMARKS.md).

| Key | Default | What it does |
| --- | --- | --- |
| `predictive_field_projection` | `true` | On by default when `public_or_sanitized_data_ack` is `true` (set `false` to opt out). While an eligible read-only GitHub, web-search, web-extract, or MCP (`mcp__<server>__<tool>`) list/search/extract/doc tool runs, asks Jev in the background which bulky optional field groups (such as raw HTML, web-page chrome, or lower-ranked search tail snippets) the current turn does not need and omits or compacts them in large JSON results before they enter context. Sends up to 4,000 scrubbed characters of the current user message and fixed field-group labels only (`0 B` tool-arg/result egress), archives the full raw result locally with private permissions, never waits for Jev, and bypasses full/verbatim requests. |
| `predictive_field_projection_doc_chrome` | `false` | Opt-in (default off). Extends `web_extract_v1` `page_chrome` stripping during `predictive_field_projection` to trim unambiguous duplicated docs navigation-link clusters, unbroken leading nav-link sidebars up to 400 lines (over-limit leading link blocks and post-prose reference lists fail closed intact), duplicated header or linked breadcrumbs, inline or `#anchor`-only `On this page` TOC chrome, code-fence-adjacent `Copy` widgets, and standalone `#anchor` stubs while preserving fenced code, line endings, and Hermes truncation notices. Reuses existing schemas, thresholds, `0 B` tool-result egress, and private local archives; verified on offline synthetic fixtures only. |
| `cache_locked_compaction` | `true` | On by default for registration when `public_or_sanitized_data_ack` is `true`: registers the `switchyard-cache-locked` `ContextEngine` (subclassing Hermes' built-in `ContextCompressor`). Registration alone has zero runtime overhead and makes zero Jev calls; the engine runs only when Hermes selects `context.engine: switchyard-cache-locked`. Defers compaction during warm `>= 16k`-token prompt caches (up to 88% hard ceiling) and compacts early from 65% once cold using background Jev metadata scoring. Set `false` to skip registration. |
| `cache_locked_compaction_send_excerpts` | `false` | Opt-in. When `true`, allows `switchyard-cache-locked` to send bounded redacted 800-character excerpts (400 head + 400 tail) of completed middle tool/assistant blocks to Jev for scoring. `false` (default) sends structural metadata only (role, tool name, size, age, error marker). Sharing requires opt-in at registration. If the host reports that permission was withdrawn or the setting becomes unreadable, the engine and its clones discard queued excerpts before dispatch and stay in metadata-only mode until registration. A host that caches settings may need a reload to expose changes. Previously dispatched requests cannot be recalled. |
| `cache_locked_compaction_ttl_seconds` | `300.0` | Prompt-cache warmth window in seconds for `switchyard-cache-locked` when Hermes provides no host prompt-cache clock verdict (`300 s` default for 5-minute caches; raise toward `3600` only for 1-hour caches; clamped to `30`–`86400`). |
| `cohort_delegation_routing` | `false` | Opt-in (default off). Registers the `switchyard-cohort` delegation provider, `tool_execution` middleware, and passive `subagent_start` / `subagent_stop` hooks. When Hermes `delegation.backend: switchyard-cohort` has 2+ routes configured, routes 2–16 task parallel `delegate_task` batches with one bounded Jev call (`<= 0.8 s`, up to 400 goal chars + 240 context chars per task, only if scan/redaction leaves every task unchanged). |
| `speculative_verification` | `false` | Opt-in (default off). Ranks operator-approved verification recipes in the background after matching `write_file` / `patch` edits and executes them in a private temporary snapshot (still under your host user account), reusing fresh results on matching foreground `terminal` calls after repeating Hermes pre-dispatch checks and foreground finalization. Registers no hooks or middleware when off or without a valid root and recipes. |
| `speculative_verification_root` | `""` | Absolute workspace directory without symlinks for `speculative_verification`. |
| `speculative_verification_recipes` | `[]` | Up to 24 operator-approved verification recipes (`id`, `version`, public/sanitized `description`, exact `command`, equivalent `argv` list, relative `inputs` globs covering every workspace dependency, plus optional `env_keys` and `timeout_seconds`). |

## Automatic source prefetch (opt-in pilot)

Finds an exact passage in a named file before Hermes' first model call. Off by default. Guide: [SOURCE-FINDER.md](SOURCE-FINDER.md).

| Key | Default | What it does |
| --- | --- | --- |
| `evidence_finder_enabled` | `false` | Turns the pilot on. It also needs a root directory. |
| `evidence_finder_root` | `""` | Absolute path to a folder of public or sanitized text files you approve for lookup. Empty disables prefetch. |

## Computer use

**Opt-in (default off).** Settings for `jev_computer_use` (under the `hermes_switchyard` toolset). Guide: [DOM-BROWSER-BACKEND.md](DOM-BROWSER-BACKEND.md).

| Key | Default | What it does |
| --- | --- | --- |
| `computer_use_enabled` | `false` | Opt-in switch. When `true` (and after starting a fresh session), offers `jev_computer_use` under `hermes_switchyard` and adds its system-prompt guidance. Performance note: adds the tool schema and system-prompt section to every turn while enabled. |
| `browser_executable` | `""` | Absolute path to a Chromium-family browser. Empty means auto-discover (Chrome, Chromium, Edge, and so on). |
| `computer_max_steps` | `100` | Maximum actions per computer-use run. A call can ask for fewer. |

## Approved model registry

Used by the advisory `jev_model_route_approved` tool. Empty by default, so it recommends nothing until you configure it. Guide: [MODEL-ROUTING.md](MODEL-ROUTING.md).

| Key | Default | What it does |
| --- | --- | --- |
| `approved_model_registry` | `[]` | Your list of approved model records. Optional `pricing` and `base_url` support local cache estimates. The ordinal `cost` still controls ranking and the routing budget. |
| `approved_model_registry_version` | `""` | A version label you manage. Required. |
| `approved_model_registry_valid_until` | `""` | Expiry time with a timezone (ISO-8601). After it passes, the registry is treated as stale. |
| `approved_model_desktop_apply` | `false` | Opt-in (default off). On Hermes Desktop/Web (v1.0.0+ with `ctx.emit_to_session`, `ctx.register_rpc`, `COMPOSER_AREAS.top`, and `host.request`), renders a separate composer-top action banner for selected `jev_model_route_approved` recommendations so a deliberate click applies a session-only model switch for subsequent turns (`config.set` with `--session`) after re-checking current profile approval constraints and expiry, honoring native guarded/expensive-model confirmation (`surfaceModelSwitchConfirm`). Keeps `jev_model_route_approved` advisory (`applied: false`) and never silently changes global config. Read at plugin registration time (restart the gateway and start a fresh session after changing). |

## Session search re-rank

Used by the `jev_session_search_rerank` tool. Guide: [SESSION-SEARCH-RERANK.md](SESSION-SEARCH-RERANK.md).

| Key | Default | What it does |
| --- | --- | --- |
| `session_search_rerank_choice_confidence_threshold` | `0.8` | Below this Jev confidence, keep Hermes' original search order. |
| `session_search_rerank_winning_probability_threshold` | `0.8` | Below this winning probability, keep the original order. |
| `session_search_rerank_max_card_chars` | `360` | Maximum characters per search result sent to Jev (after redaction). |

## Tool review, screening, output handling, and browser cache (opt-in)

All six runtime switches default to `false` and add no listeners when off. Guide: [FEATURE-EXPANSION.md](FEATURE-EXPANSION.md).

| Key | Default | What it does |
| --- | --- | --- |
| `retrieved_screen_enabled` | `false` | Locally withholds session-search cards and stops DOM loops on explicit instruction-override or role-spoof indicators. When off, search receipts record shadow indicators without withholding cards and DOM runs are unchanged. |
| `consequential_tool_gate` | `false` | Experimental (leave off for everyday use). Registers `pre_tool_call` to request native human approval on code-defined credential-path, deletion, or irreversible-operation indicators for `terminal`, `execute_code`, `write_file`, `patch`, and `delegate_task`. Can trigger extra, repeated approvals: when a complete safe preview cannot be shown, approval applies only to this invocation even if Session or Always is selected, and normal prompts scope Session/Always only to the same tool with identical input. Inspects arguments on every tool call; never grants execution or replaces native authorization. |
| `smart_approval_provider` | `false` | Experimental (leave off for everyday use). Registers the `switchyard-approvals` provider for explicit `auxiliary.approval` selection. Reviews bounded public or sanitized commands through Jev (`TYPESAFE_API_KEY` or `OPENROUTER_API_KEY`, routed by `auxiliary.approval.model` with strict per-provider credential isolation); does not change the host approval provider automatically. Can add extra human escalations on safe commands and adds a blocking Jev network call on reviewed commands. |
| `repeated_output_compaction` | `false` | Collapses consecutive identical lines (4+ repeats) in a fresh, eligible successful terminal result into one line plus a count, preserving each unique line and the footer. Separate from Hermes' own output truncation and later history compaction. Full, verbatim, exact, every-line, row, CSV/TSV/JSON-lines, or machine-readable requests, data-shaped rows, results with native truncation or spill evidence, and uncertain turn captures pass through unchanged. A backend may merge stderr into `output`; only a separate non-empty `stderr` field is detected, so identical consecutive stderr lines inside a merged output can be collapsed with an exact count. |
| `cross_tool_stuck_detection` | `false` | After three consecutive errors across at least two distinct tools in a scoped turn, sends bounded redacted error excerpts to Jev once (0.8 s budget) and appends recovery advice when strongly supported. Never blocks tools. |
| `browser_plan_cache` | `false` | Reuses successful public same-origin HTTPS link decisions in memory when goal, route, policy, and fresh page evidence match. Never caches `DONE` or certifies success. |

## Explicit tools and privacy

| Key | Default | What it does |
| --- | --- | --- |
| `public_or_sanitized_data_ack` | `true` | Your standing agreement that inputs to explicit Jev tools, default-on `predictive_field_projection`, `predictive_skill_staging`, `cache_locked_compaction` registration, and opt-in `speculative_verification`, `cohort_delegation_routing`, and `adaptive_reasoning_effort` are public or sanitized. `false` refuses all of those hosted Jev calls; also set `automatic_skill_public_or_sanitized_data_ack: false` (or `automatic_skill_routing_mode: local_only`) to stop hosted automatic skill routing. A tool caller can also refuse a single call. |
| `defer_switchyard_tool_schemas` | `false` | Experimental opt-in. When `true`, registers `llm_request` middleware (Hermes deep-copies requests per middleware) to hide the six decision-tool descriptions on turns that will not use them. Toggling tool schemas mid-session can invalidate provider prompt caches. Leave off unless you understand the trade-off. |

## Conversation deletion

When Hermes delivers `on_session_delete` after a committed removal in the same process and profile, Switchyard clears the removed sessions' in-memory state and cancels their queued background work. It ignores soft archives. The local writer attempts to save pending effort receipts in `effort-history.jsonl`. Lock contention or a write failure can leave gaps. Hermes owns conversation and provider storage. Switchyard retains its local histories.

When plugin hooks are enabled, standalone CLI deletes notify plugins in the CLI process only. Owner-routed bulk deletes and prunes can notify the gateway owner. Safe workers skip plugin dispatch. Cleanup depends on Hermes delivering the hook to the process holding Switchyard state.

After `/new`, `/resume` or `/branch`, background compaction scoring waits for Hermes to identify the replacement session. During a mid-turn rotation, the matching task and turn carry the effort capture to the new session.

If Hermes deletes a session before Switchyard finishes preparing an effort change, Switchyard keeps the requested level and records any completed Jev decision. Once Switchyard commits the request for return to Hermes, a deletion during receipt writing cannot change that request. The recorded effort describes what Switchyard returned to Hermes. It does not confirm provider delivery.

## Settings that do not exist

The Research Navigator (F1) and DOM Progress & Recovery (F2) prototypes failed their release evaluations and are **not** in this release. Do not copy their settings from the old pull requests.
