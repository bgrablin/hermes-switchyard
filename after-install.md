# Hermes Switchyard is installed

1. **Save one Jev key** (masked prompt — never put keys in args, URLs, or chat):

   ```text
   hermes switchyard setup --provider typesafe
   # or: hermes switchyard setup --provider openrouter
   ```

   Setup also runs `hermes switchyard ensure-toolsets` for `computer_use` and `hermes_switchyard` (coding focus mode overrides that; pin `-t computer_use,hermes_switchyard`). On Hermes 0.21.6+, you can also save a key in Desktop **Settings → Plugins** or `hermes plugins config hermes-switchyard` (stored in `.env`, never `config.yaml`), then run `hermes switchyard ensure-toolsets`.

2. **Start a fresh Hermes session** (and run `hermes gateway restart` if using the gateway).

## Defaults and privacy

- **On by default:** adaptive reasoning effort (`/reasoning` stays your cap; needs Hermes 0.21.4+), automatic skill routing (`hosted_sanitized` + `load`), and 7 Jev tools (`jev_model_route*` only recommends).
- **What goes to Jev:** adaptive effort sends up to 1,200 secret-scrubbed chars of your **current message**; automatic routing sends up to 4,000 scrubbed chars of your current message (or, when Hermes supplies an allow envelope, its redacted, non-re-scanned `allowed_payload`, up to 4,000 chars) plus skill names (descriptions/excerpts require opt-in `automatic_skill_hosted_detail`). Explicit `jev_*` tools run no local scan and send the inputs passed to them (`jev_session_search_rerank` sends redacted search-result cards). Public or sanitized inputs only; Hermes owns data classification.
- **Opt out anytime:**

  ```text
  # keep automatic skill routing local (no hosted Jev calls):
  hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only
  # suggest skills without auto-loading (suppresses hosted routing):
  hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_consumer_mode advisory
  # stop adaptive effort (sends no message text for effort decisions):
  hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort false
  # refuse all explicit Jev tool calls and adaptive-effort message egress:
  hermes config set plugins.entries.hermes-switchyard.settings.public_or_sanitized_data_ack false
  ```

## Handy commands

- `hermes switchyard status --json` — local readiness (if another plugin claims `switchyard`, use `hermes hermes-switchyard ...`)
- `hermes switchyard wow` / `hermes switchyard receipt --human` — 7-day local summary and readable routing receipt
- `/switchyard effort status | pin | auto` — inspect or pin session effort
- `hermes switchyard guide` — show this guide again (`README.md`, `docs/SETUP.md`, `docs/README.md` in the plugin folder)
