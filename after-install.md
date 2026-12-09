# Hermes Switchyard is installed

1. **Save one Jev key** (masked prompt — never put keys in args, URLs, or chat):

   ```text
   hermes switchyard setup --provider typesafe
   # or: hermes switchyard setup --provider openrouter
   ```

   Setup also runs `hermes switchyard ensure-toolsets` for `hermes_switchyard` (coding focus mode overrides that; pin `-t hermes_switchyard`). On Hermes 0.21.6+, you can also save a key in Desktop **Settings → Plugins** or `hermes plugins config hermes-switchyard` (stored in `.env`, never `config.yaml`), then run `hermes switchyard ensure-toolsets`.

2. **Start a fresh Hermes session** (and run `hermes gateway restart` if using the gateway).

## Defaults and privacy

- **Clean install defaults:** 6 explicit Jev decision tools are ready when `hermes_switchyard` is selected (`jev_model_route*` only recommends). Zero hooks, zero `llm_request` middleware, and no computer-use prompt text run by default.
- **Opt-in features (default off):** `adaptive_reasoning_effort` (can bust warm prompt caches), `automatic_skill_recommendation` (adds pre-LLM latency), and `computer_use_enabled` (exposes `jev_computer_use` + prompt guidance). Turn them on only if you want their trade-offs, then start a fresh session.
- **What goes to Jev:** Explicit `jev_*` tools run no local scan and send caller inputs (`jev_session_search_rerank` redacts search cards and the recall question). When opted in, adaptive effort sends up to 1,200 scrubbed chars of your **current message**, and automatic routing (`hosted_sanitized` + `load`) sends up to 4,000 scrubbed chars plus skill names (or a host allow-envelope payload). Public or sanitized inputs only; Hermes owns data classification.
- **Privacy controls:**

  ```text
  # if automatic routing is enabled, keep it local (no hosted Jev calls):
  hermes config set plugins.entries.hermes-switchyard.settings.automatic_skill_routing_mode local_only
  # ensure adaptive effort stays off (sends no message text for effort decisions):
  hermes config set plugins.entries.hermes-switchyard.settings.adaptive_reasoning_effort false
  # refuse all explicit Jev tool calls and adaptive-effort message egress:
  hermes config set plugins.entries.hermes-switchyard.settings.public_or_sanitized_data_ack false
  ```

## Handy commands

- `hermes switchyard status --json` — local readiness (if another plugin claims `switchyard`, use `hermes hermes-switchyard ...`)
- `hermes switchyard wow` / `hermes switchyard receipt --human` — 7-day local summary and readable routing receipt
- `/switchyard effort status | pin | auto` — inspect or pin session effort (when adaptive effort is opted in)
- `hermes switchyard guide` — show this guide again (`README.md`, `docs/SETUP.md`, `docs/README.md` in the plugin folder)
