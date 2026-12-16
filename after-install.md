# Hermes Switchyard is installed

1. **Save one Jev key** (masked prompt — never put keys in args, URLs, or chat):

   ```text
   hermes switchyard setup --provider typesafe
   # or: hermes switchyard setup --provider openrouter
   ```

   Setup also runs `hermes switchyard ensure-toolsets` for `hermes_switchyard` (coding focus mode overrides that; pin `-t hermes_switchyard`). On Hermes 0.21.6+, you can also save a key in Desktop **Settings → Plugins** or `hermes plugins config hermes-switchyard` (stored in `.env`, never `config.yaml`), then run `hermes switchyard ensure-toolsets`.

2. **Start a fresh Hermes session** (and run `hermes gateway restart` if using the gateway).

## Defaults and privacy

- **On by default (zero middleware):** 6 explicit Jev tools (`jev_model_route*` only recommends), background **predictive field projection** for bulky GitHub/web/MCP JSON (`0 B` tool-result egress), **automatic skill routing + predictive staging** on large auto-discovered catalogs (`>= 40` skills, `descriptions` detail; smaller auto-discovered catalogs skip with zero Jev calls unless explicit `automatic_skill_candidates` are set), and `switchyard-cache-locked` engine registration (inactive unless `context.engine: switchyard-cache-locked` is set).
- **Local activity notices are on by default.** Verified preloads and other activity appear inline in Desktop/Web or as Hermes notifications in CLI/TUI, with zero extra provider calls or transcript rows. Set `activity_notice_enabled: false` in **Settings → Plugins**, or run `hermes config set plugins.entries.hermes-switchyard.settings.activity_notice_enabled false` and apply it in a fresh session. Restart the gateway first if it hosts your sessions.
- **Opt-in (default off):** `adaptive_reasoning_effort` (can bust warm prompt caches), `cache_cost_protection` (local cold-input cost check for advisory model routing and sub-16k effort), `computer_use_enabled`, `speculative_verification`, `cohort_delegation_routing`, and `expose_operations_skill`.
- **Conversation deletion:** Switchyard clears in-memory state when Hermes delivers a committed delete in that process and profile. [See which deletions deliver the hook](docs/CONFIGURATION.md#conversation-deletion).
- **What goes to Jev:** Explicit `jev_*` tools send caller inputs (`jev_session_search_rerank` redacts cards/query). Field projection sends up to 4,000 scrubbed current-message characters plus fixed field-group labels (never tool arguments or results). Longer scrubbed messages skip projection. Skill routing + staging (on `>= 40`-skill auto-discovered catalogs or explicit candidate lists) send up to 4,000 scrubbed current-message chars (or the host allow-envelope payload), skill names, bounded scanned descriptions, and post-turn ≤500-char redacted summaries with up to 8 generic `tool:` / `ext:` signals. Public or sanitized inputs only; Hermes owns data classification.
- **Privacy controls (start a fresh session after changing):**

  ```text
  # keep automatic skill routing local-only (zero hosted skill calls):
  hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only
  # ensure adaptive effort stays off:
  hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort false
  # refuse ALL hosted Jev calls (tools/projection/staging/compaction AND automatic skill routing):
  hermes config set plugins.entries.hermes-switchyard.settings.public_or_sanitized_data_ack false
  hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_public_or_sanitized_data_ack false
  ```

## Handy commands

- `hermes switchyard status --json` — local readiness (if another plugin claims `switchyard`, use `hermes hermes-switchyard ...`)
- `hermes switchyard wow` / `hermes switchyard receipt --human` — retained activity, scoring failures and readable routing receipts
- `hermes switchyard stats --human` — readable local counts. Set `NO_COLOR=1` for monochrome terminal output.
- `/switchyard effort status | pin | auto` — inspect or pin session effort (when adaptive effort is opted in)
- `hermes switchyard guide` — show this guide again (`README.md`, `docs/SETUP.md`, `docs/README.md` in the plugin folder)
