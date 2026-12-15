# Setup guide

This guide takes you from nothing to a working Switchyard, and explains how to check that a Hermes session can actually use it. If you just want the short version, the [README quickstart](../README.md#quickstart) has it. If terms like "toolset" or "profile" are new, skim the [Concepts primer](CONCEPTS.md) first.

**Overview:**

1. Install and enable the plugin. No GitHub account is needed.
2. Save one Jev key, for TypeSafe or OpenRouter.
3. Start a fresh session and confirm the tools are visible.

## Before you start

You need:

- **Hermes Agent** **0.21.3 or newer** with native plugin support. Adaptive reasoning effort also needs Hermes **0.21.4 or newer**, and `hermes plugins config` / Desktop **Settings → Plugins** require **0.21.6 or newer**. On older versions, those newer host features stay inactive.
- **Network access** to the Hermes plugin catalog (or `github.com/bgrablin/hermes-switchyard` for source installs). The repository is public, so no token is needed. Never put a token in a Git URL.
- **One Jev API key:** either `TYPESAFE_API_KEY` (direct TypeSafe) or `OPENROUTER_API_KEY` (OpenRouter), with enough credit on that account.
- **For browser goals:** a Chromium-family browser (Chrome, Chromium, or Edge). **For desktop apps:** Hermes' `computer_use` tool with its configured driver (Cua Driver by default) on Windows, macOS, or Linux.
- **For contributors only:** Python 3.11+ to run the repository's offline checks.

> **Billing note:** Jev calls are billed by TypeSafe or OpenRouter. A ChatGPT or Codex subscription does not pay for them, even if Codex supplies your main Hermes model.

## Step 1: Install and enable

Install and enable from the reviewed Hermes catalog:

```text
hermes plugins install hermes-switchyard --enable
```

Or use the Desktop one-click link: `hermes://plugin/install?catalog=hermes-switchyard` (installs the latest reviewed catalog release). To inspect before enabling, install disabled first, then enable without allowing built-in tool overrides:

```text
hermes plugins install hermes-switchyard --no-enable
hermes plugins enable hermes-switchyard --no-allow-tool-override
```

To install directly from the public GitHub repository instead (or pin an exact reviewed commit):

```text
hermes plugins install bgrablin/hermes-switchyard --no-enable
hermes plugins enable hermes-switchyard --no-allow-tool-override
# or pin an exact commit SHA:
hermes plugins install bgrablin/hermes-switchyard --ref <SHA> --enable
```

Hermes security-scans GitHub source installs first. If the scan blocks the install, read the findings. Don't use `--force` just to get past it.

Installation does not ask for a key, because either provider works. You'll add one next.

> **Already have Hermes open?** Running sessions and TUI windows keep the plugin code they started with. Close and reopen them after installing or updating.

## Step 2: Add a Jev key

Run **one** of these and type the key into the masked prompt:

```text
hermes switchyard setup --provider typesafe
# or
hermes switchyard setup --provider openrouter
```

Setup also runs `hermes switchyard ensure-toolsets`, which adds the `hermes_switchyard` toolset to your CLI toolset list (`platform_toolsets.cli`) without enabling anything else. If Hermes' coding focus mode (`agent.coding_context: focus`) is active, it takes precedence for sessions started without `-t`. In that case, pin `-t hermes_switchyard`, or leave focus mode, and confirm with `hermes switchyard status --json` (it reports `source: coding_posture`).

On Hermes 0.21.6+, you can also save `TYPESAFE_API_KEY` or `OPENROUTER_API_KEY` in Desktop **Settings → Plugins** or `hermes plugins config hermes-switchyard` (both write to your profile `.env`, never `config.yaml`). When you save a key outside `setup`, run `hermes switchyard ensure-toolsets` yourself, then start a fresh session (and restart any running gateway).

If another installed plugin (such as `nvidia-switchyard`) also claims `hermes switchyard`, run `hermes hermes-switchyard <subcommand>` instead (for example `hermes hermes-switchyard status --json` or `hermes hermes-switchyard setup --provider typesafe`; available in `0.6.1+` — if your catalog install predates `0.6.1`, update or install from the GitHub source above).

Never put a key in `hermes auth add`, a command argument, a URL, a test fixture, a repository file, or an issue report.

Keys belong to a **profile**. If you use several Hermes profiles, run setup in each one. After adding or changing a key, start a fresh session.

## Step 3: Start fresh and check

Start a new Hermes session, then:

```text
hermes plugins list --enabled          # is the plugin enabled?
hermes switchyard status --json        # is a key present, and can a session call the tools?
```

`status` runs locally with no network access and never prints your key. Its `status` field should be `ready`. If it says something else, see [Confirm what a session exposes](#confirm-what-a-session-exposes) below.

**Optional: test the plugin loader without touching your real profile.** Run Plugin Doctor against a local checkout in a throwaway Hermes home:

```text
HERMES_HOME="$(mktemp -d)" hermes plugins doctor . --ci
```

On Windows, set `HERMES_HOME` to a new temporary folder using your shell's syntax.

To check your **installed** plugin instead, note that `hermes plugins doctor hermes-switchyard --ci` resolves local paths before installed plugin IDs — so a separate `./hermes-switchyard` folder in your current directory intercepts it. Run Doctor from a neutral directory without `./hermes-switchyard`, or pass your active profile's explicit installed path:

```text
# POSIX (uses HERMES_HOME when set, otherwise $HOME/.hermes):
hermes plugins doctor "${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-switchyard" --ci

# Windows PowerShell:
$hermesHome = if ($env:HERMES_HOME) { $env:HERMES_HOME } else { Join-Path $HOME ".hermes" }
hermes plugins doctor (Join-Path $hermesHome "plugins\hermes-switchyard") --ci
```

If `./hermes-switchyard` shadows the installed plugin, both `hermes switchyard status` (text and `cwd_shadow_warning` in `--json`) and `hermes switchyard cleanup` report it with safely parsed version details and reversible manual rename steps (`mv ./hermes-switchyard ./hermes-switchyard.bak`). `cleanup` keeps external checkouts strictly informational and never moves or deletes them, even with `--apply`.

Plugin Doctor really imports and runs the plugin's registration code. It is not a sandbox, so only run it on code you've reviewed. A pass proves the plugin loads and registers. It does **not** prove answer quality, browser success, permission to send private data, or that a particular session can call the tools.

## Confirm what a session exposes

Two separate facts decide whether a session can use a Switchyard tool:

- **Registered:** Hermes' registry holds this plugin's registration for the tool. Plugin Doctor checks this.
- **Callable:** the tool is in the catalog Hermes builds for *this* session. That depends on which toolsets are selected. Only `hermes switchyard status` checks this.

### Which toolset holds which tool

- All seven Switchyard tools (`jev_assess`, `jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_model_route_approved`, `jev_session_search_rerank`, and `jev_computer_use`) live in the **`hermes_switchyard`** toolset.
- `jev_computer_use` is **opt-in (default off)**: it stays hidden (`reason: opt_in_disabled`) with no system-prompt text until you set `computer_use_enabled: true` and start a fresh session. Desktop runs still dispatch Hermes' own `computer_use` tool.

### How Hermes picks toolsets for a session

- **No `--toolsets` flag:** Hermes uses its default CLI selection. Under a default configuration, that includes `hermes_switchyard`.
- **With `--toolsets` / `-t`:** your list **replaces** the defaults. It does not add to them. To expose Switchyard tools (including `jev_computer_use` when `computer_use_enabled: true`), name `hermes_switchyard`:

  ```text
  hermes -t hermes_switchyard chat
  ```

  In PowerShell, quote multi-toolset lists (for example `-t "hermes_switchyard,terminal"`), because an unquoted comma means something else there.
- **`agent.disabled_toolsets` always wins.** Hermes subtracts this list from every CLI session, even one with an explicit pin. To undo it, remove the name from `agent.disabled_toolsets` in `config.yaml`, or enable the toolset in `hermes tools`.

### Checking with `status`

```text
hermes switchyard status --json                                    # a session started with no -t flag
hermes switchyard status --json --toolsets hermes_switchyard       # a session started with that exact pin
```

`status` loads saved settings in a fresh CLI process and asks Hermes' own catalog builder what a **fresh** session would get. It cannot inspect an already-running gateway or open chat; see [When saved settings take effect](CONFIGURATION.md#when-saved-settings-take-effect) for per-call vs. reload vs. fresh-session steps. Without `--check`, the status report exits with code 0, so read the JSON. `status --json` also includes `toolset_composition` and `settings_activation`.

Use `--check` to set the exit code from the same local-readiness report:

```text
hermes switchyard status --check
hermes switchyard status --json --check --toolsets hermes_switchyard
```

- **0:** the top-level status is exactly `ready`.
- **1:** the status is not ready, missing, or unknown.
- **2:** invalid command usage, as reported by the argument parser.

Text and JSON output do not change with `--check`. Legacy warnings remain advisory.
If you also specify `--browser`, code 0 requires the browser diagnostic's outcome
to be `started`. A failed, missing, or unknown outcome gives code 1. A fallback
that then starts the browser passes. `--check` alone does not start a browser,
call a provider, write configuration, or enable tools.

This checks local readiness for a fresh session only. A present key does not
prove that the key is valid or that the account has access or balance. The check
does not verify a running session, inference quality, all feature settings,
approval safety, or browser-task completion.

The top-level `status` field names the **first** problem it found:

| `status` | Meaning | What to do |
| --- | --- | --- |
| `tools_not_registered` | Hermes doesn't hold this plugin's registration for at least one tool. | Read that tool's `reason` (table below). |
| `tools_not_callable` | Everything is registered, but at least one tool isn't in this session's catalog. | Read that tool's `reason`. |
| `credential_required` | Tools are fine, but there's no key for the provider Switchyard will actually use (`effective_provider`). A key for the *other* provider doesn't count. | Run `hermes switchyard setup --provider …` for the effective provider, or set `jev_provider` to the provider whose key you have. |
| `exposure_unverified` | A key exists, but Hermes' registry, catalog, or disabled list couldn't be read, so callability is unknown. | See `tool_exposure.unavailable_reason`. Nothing is assumed to work. |
| `ready` | Key present, and all active tools are registered and callable (`jev_computer_use` reports `opt_in_disabled` when `computer_use_enabled` is `false`). | Nothing. You're set. |

**Which provider is "effective"?** With `jev_provider: auto`, it's TypeSafe if a TypeSafe key exists, otherwise OpenRouter. If you set `jev_provider` or `api_endpoint` explicitly, that wins. `effective_provider` is `null` when the route is invalid or the plugin didn't register in this process; `status` then accepts a key for either provider.

Each entry in `tool_exposure.tools` has `expected_toolset`, `registered`, `registry_toolset`, `callable`, and `reason`. A `null` means "couldn't tell," and is never treated as available. `tool_exposure.selection` shows what was evaluated:

- `source`: `explicit_toolsets`, `platform_default`, or `coding_posture`
- `enabled_toolsets`
- `disabled_toolsets`: read from `agent.disabled_toolsets`
- `unknown_toolsets`: names Hermes ignores, such as a misspelled `computer-use`

Per-tool `reason` codes:

| `reason` | Stage | Meaning | Fix |
| --- | --- | --- | --- |
| `not_registered` | registration | Hermes has no entry for the tool. | `hermes plugins enable hermes-switchyard`, then start a fresh session. |
| `owned_by_another_registration` | registration | Another registration already owns that tool name, usually a duplicate or pre-rename legacy copy of this plugin. Hermes silently refuses the second registration. `registry_toolset` names the owner. | Remove the duplicate or legacy copy, then start a fresh session. |
| `toolset_not_selected` | exposure | The session's toolsets don't include `registry_toolset`. | Add it to `--toolsets`, or enable it in `hermes tools`. |
| `toolset_disabled` | exposure | The toolset is in `agent.disabled_toolsets`, which overrides even an explicit pin. This is reported before `toolset_not_selected`, because adding it to `--toolsets` won't help. | Remove it from `agent.disabled_toolsets`, or enable it in `hermes tools`. |
| `availability_check_failed` | exposure | The toolset is selected, but the tool's own availability check returned false. For decision tools, `jev_provider` or `api_endpoint` is invalid. For `jev_computer_use`, the platform is unsupported. | Fix the setting, then start a fresh session. |
| `opt_in_disabled` | exposure | `jev_computer_use` is registered under `hermes_switchyard`, on a supported platform, and intentionally hidden because `computer_use_enabled` is `false`. | Leave off unless needed; set `computer_use_enabled: true` and start a fresh session to expose it. |
| `not_in_catalog` | exposure | Selected and available, yet Hermes still left the tool out. | Open an issue with your `status --json` output. The plugin can't see Hermes' reason. |

If tools go missing after setup, re-run `hermes switchyard ensure-toolsets`.

## Choosing a provider and model

Switchyard talks to exactly two fixed endpoints:

- Direct TypeSafe: `https://api.typesafe.ai/v1/systemone`
- OpenRouter: `https://openrouter.ai/api/alpha/decisions`

With the default `jev_provider: auto`, TypeSafe is preferred when its key exists. To choose explicitly:

```text
hermes config set plugins.entries.hermes-switchyard.settings.jev_provider auto
```

Leave `jev_model` empty to use each provider's default. Admitted `jev_model` values are endpoint-specific:

| Provider | Endpoint | Default (`jev_model: ""`) | Admitted `jev_model` aliases / pins |
| --- | --- | --- | --- |
| Direct TypeSafe | `https://api.typesafe.ai/v1/systemone` | `jev-latest` (resolves to admitted concrete slugs, including `jev-1.14.0`) | `jev-latest`, `jev-1.13`, `jev-1.13.0`, `jev-1.14`, `jev-1.14.0` |
| OpenRouter | `https://openrouter.ai/api/alpha/decisions` | `typesafe/jev-1.13` (evaluated baseline in [BENCHMARKS.md](BENCHMARKS.md)) | `typesafe/jev-1.13`, `typesafe/jev-1.13-20260917`, `typesafe/jev-1.14`, `typesafe/jev-1.14-20261014` |

No 1.13-vs-1.14 evaluation has been run on either provider. If you have `TYPESAFE_API_KEY` saved and set an OpenRouter `typesafe/...` model explicitly, also set `jev_provider` to `openrouter`, because `auto` prefers TypeSafe and rejects OpenRouter slugs. If an older setup pinned a provider-specific alias while using `auto`, clear it:

```text
hermes config unset plugins.entries.hermes-switchyard.settings.jev_model
```

**Jev is not your main model.** Jev makes the small decisions, and your configured Hermes model does everything else. A Codex login can supply Hermes' main model, but it does not give you TypeSafe or OpenRouter access, a key, or credit.

All other settings: [Configuration reference](CONFIGURATION.md).

## Adaptive reasoning effort, briefly

Adaptive effort is **opt-in (default off)** because registering `llm_request` middleware adds per-call work and changing effort across turns can invalidate warm provider prompt caches. When you enable `adaptive_reasoning_effort: true` (and start a fresh session), it starts in `auto` mode with one decision per turn (`adaptive_reasoning_effort_step_adaptation` is also off by default):

- **Your `/reasoning` level is the cap.** Jev may pick a lower level for routine steps. It never goes higher unless you enable `adaptive_reasoning_effort_allow_raise`, and then only by one level after a failed tool call.
- **What Jev sees:** a bounded, scrubbed excerpt of your **current message** only. It never sees history, memory, plugin context, or tool results.
- **Timing:** Jev gets `0.7 s` on OpenRouter and `0.4 s` on direct TypeSafe by default (`0.0` selects the route default; explicit values from `0.1` to `1.5 s` override every route). On timeout or any failure, your level is sent unchanged.
- **Changing `/reasoning` mid-session** sets a new cap. It does not pin the session.
- **Excluded models and OpenRouter Claude verbosity:** `adaptive_reasoning_effort_exclude_models` defaults to `["typesafe/jev-router*"]` (set `[]` to include every model). On OpenRouter Chat Completions routes for reasoning-mandatory Claude models (Claude 4.6+, 5, 5.5, Fable/Mythos, and newer), Switchyard reads and rewrites top-level `verbosity` without adding `reasoning` keys (verified offline with synthetic fixtures; no live OpenRouter run yet).
- **Clean replies, cache trade-off:** Switchyard does not append `Reasoning: …` lines to assistant replies (use `/switchyard effort status` or `summary`). Normal message text is never rewritten (aside from stripping legacy persisted Switchyard receipt lines from older histories while adaptive-effort middleware is active), though changing effort/verbosity parameters can still invalidate warm provider prompt caches.

Session commands:

```text
/switchyard effort status | summary | pin | auto
```

Common settings:

```text
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort true
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_mode pinned
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_exclude_models '["typesafe/jev-router*", "*astra*"]'
hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort_allow_raise true
```

On a Hermes without `register_middleware`, the feature records `noop_seam_unavailable` and changes nothing. Full behavior: [ADAPTIVE-REASONING-EFFORT.md](ADAPTIVE-REASONING-EFFORT.md).

## What each tool does

- **`jev_assess`** asks Jev typed questions—Choice (pick one), Score (rate on a scale), or Noul (yes/no)—and validates the answers. Large sets of independent questions are split into bounded batches.
- **`jev_skill_select`** searches the catalog you give it and returns the single best skill (or abstains). It does **not** load the skill.
- **`jev_skill_select_many`** selects multiple relevant skills for a multi-part task using a threshold and optional `max_selections`. It does **not** load the skills.
- **`jev_model_route`** filters and ranks explicit model candidates you supply. It is advisory only and does **not** change the active model or use a fallback provider.
- **`jev_model_route_approved`** routes against your profile's versioned, unexpired `approved_model_registry` with fail-closed empty/stale/budget outcomes. It is also advisory only (`applied: false`).
- **`jev_session_search_rerank`** re-ranks a compact, redacted shortlist of Hermes `session_search` cards for past-session recall questions, failing open to stock FTS order if Jev is unavailable or below confidence thresholds.
- **`jev_computer_use`** runs bounded steps toward a goal: in a fresh browser for public web pages, or through Hermes' configured computer-use driver for desktop apps. It rechecks targets before acting. A finished run is a *completion candidate* with `verified: false`, until something else independently checks the result. Desktop receipts are always unverified. The browser receipt's dual-gate verified state isn't reached by the current loop; see [Action evidence](DOM-BROWSER-BACKEND.md#action-evidence).

Jev may abstain. A confidence number is not a correctness guarantee.

For text fields, `jev_computer_use` uses only values the caller supplies in `text_inputs`. It never asks a chat model to make up field text between steps, so supply any needed values up front.

## Privacy requirements

`public_or_sanitized_data_ack` and `automatic_skill_public_or_sanitized_data_ack` are on after install, so default-on features and explicit tools work without extra flags. To refuse a single explicit tool call, the caller passes `false`. To stop all hosted Jev calls globally, set both `public_or_sanitized_data_ack` and `automatic_skill_public_or_sanitized_data_ack` to `false`.

This flag is your attestation, not a scanner. It doesn't redact anything, doesn't act as DLP, and doesn't override any other control. Hermes owns data classification.

For desktop computer use, Switchyard builds a bounded snapshot from the goal, target app, window title, safe controls, visible context, and recent actions. Text entry types only the values the caller supplies in `text_inputs`. No Hermes text model is asked to compose field text. **Before calling it, make sure none of that contains** private, employer, regulated, credential, password, API-key, token, payment, or verification-code data.

## If your key is missing

The tools still appear, but every call fails safely until you add a key. Install prints `after-install.md`; `hermes switchyard guide` shows it again.

To fix it:

1. Run `hermes switchyard setup --provider typesafe` (or `--provider openrouter`) and enter the key in the masked prompt — or, on Hermes 0.21.6+, save the key in Desktop **Settings → Plugins** or `hermes plugins config hermes-switchyard` and then run `hermes switchyard ensure-toolsets`.
2. Start a fresh Hermes session (and run `hermes gateway restart` if you use the gateway).
3. Run `hermes plugins list --enabled`.
4. If discovery still looks wrong, run Plugin Doctor against the installed plugin from a neutral directory (`hermes plugins doctor hermes-switchyard --ci`), pass your active profile's installed path (`hermes plugins doctor "${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-switchyard" --ci`), or run `hermes plugins doctor . --ci` from inside the plugin folder.

A Codex login, a different `jev_model`, or a key for the *other* provider won't fix a missing key. Use the provider whose key you actually saved.

## Limits

- Automatic skill routing is **on by default on large catalogs** (`automatic_skill_recommendation: true`, `predictive_skill_staging: true`, `automatic_skill_min_catalog_size: 40`, `automatic_skill_hosted_detail: descriptions`). Auto-discovered catalogs under 40 skills skip routing with zero Jev calls unless explicit `automatic_skill_candidates` are configured. On `>= 40`-skill catalogs it defaults to `hosted_sanitized` + `load` and loads at most one accepted skill per turn through Hermes' normal `skill_view` loader. Naming a skill yourself, an abstention, an invalid answer, or a loader rejection all prevent the automatic load. If a framed `SKILL.md` would exceed Hermes' `hooks.output_spill.max_chars` limit (10,000 characters by default), Switchyard sends a short pointer instead and records `load_deferred`; skills that still need setup are not pre-loaded and fall back to advisory context. For stricter privacy, switch to `automatic_skill_hosted_detail: names`, `automatic_skill_routing_mode: local_only`, `automatic_skill_consumer_mode: advisory`, or disable `automatic_skill_recommendation: false`.
- Switchyard never changes your active Hermes model, never uses provider fallback, and doesn't claim calibrated correctness or independently certify that a GUI task finished.
- For desktop work, the configured Hermes driver (Cua Driver by default) remains Hermes' own executor. Switchyard adds the decision layer on top and does not bypass its approvals or platform limits. A driver that cannot perform an action, or that exposes no supported controls, ends the run with `unsupported_capability`; see [Desktop runs](DOM-BROWSER-BACKEND.md#desktop-runs-and-the-configured-driver).

## Optional: automatic source prefetch

To have Switchyard fetch an exact passage from a file you name before Hermes answers, see [SOURCE-FINDER.md](SOURCE-FINDER.md). It adds no tool and needs no toolset.
