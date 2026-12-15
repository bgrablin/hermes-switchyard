# Threat Model

This document describes the security boundaries, assets, threat surfaces, mitigations, and residual risks of **Hermes Switchyard** (`hermes-switchyard`), a standalone native plugin for Hermes Agent.

For vulnerability reporting instructions, see [SECURITY.md](SECURITY.md).

## Scope and Trust Boundaries

Hermes Switchyard routes bounded structured decisions (`choice`, `score`, and `noul` questions) to a fixed Jev endpoint (direct TypeSafe or OpenRouter), acts only inside existing Hermes Agent plugin hooks and controls, and writes closed-set local telemetry receipts.

```mermaid
flowchart LR
    U["User & Host Hermes Profile"] <--> P["Hermes Switchyard Plugin"]
    P <-->|"Fixed HTTPS endpoint only<br/>(redacted & bounded inputs)"| J["Jev Decision API<br/>(TypeSafe / OpenRouter)"]
    P <-->|"0600 / private DACL<br/>closed-set local state"| D["Local Plugin Data<br/>(receipts, histories, archives)"]
    P -.->|"Opt-in only (default OFF)<br/>public HTTPS / Hermes dispatch"| E["External Targets<br/>(Ephemeral Browser / Desktop)"]
```

**Core design rule:** *A Jev verdict is not proof.* Switchyard treats every hosted Jev response as a bounded, untrusted probabilistic signal that must pass local schema, probability, and host policy gates before affecting context or actions.

## Assets

1. **Provider credentials:** `TYPESAFE_API_KEY` and `OPENROUTER_API_KEY` stored in Hermes' secret store.
2. **User and workspace data:** Prompts, conversation history, local files, tool arguments, and tool results.
3. **Local plugin state:** `receipt.json`, `receipt-history.jsonl`, `effort-history.jsonl`, `projection-history.jsonl`, `tool-history.jsonl`, `compaction-history.jsonl`, `skill-facets.json`, and `projected-artifacts/`.
4. **Host execution integrity:** Hermes tool dispatch, shell/command execution, browser profiles, and desktop UI controls.
5. **Plugin distribution integrity:** Release archive contents, `SOURCE-MANIFEST.json`, and `SHA256SUMS`.

## Threat Surfaces and Mitigations

| ID | Threat | Primary Mitigations in Code | Residual Risk & Operator Controls |
| --- | --- | --- | --- |
| **T1** | **Unintended data egress or secret leakage** to external decision endpoints | Fixed endpoint allowlist (`api.typesafe.ai`, `openrouter.ai`) with HTTP redirects disabled and OpenRouter provider fallback disabled (`client.py`); fixed model alias allowlist; `public_or_sanitized_data_ack` attestation gate; mandatory Hermes host redactor fail-closed (`egress_redaction.py`); local pre-send blocklist scan for restricted markings, payment/verification patterns, control chars, and prompt injection; host `turn_egress_policy` allow/deny envelope enforcement (honoring narrow `allowed_payload` in routing and staging); `0 B` tool-argument/tool-result egress for predictive field projection (`predictive_projection.py`); hard input length caps (`4,000` chars routing/projection, `500` chars staging summary, `800` chars opt-in compaction excerpts). | Local scans are heuristic blocklists, **not DLP**. Operators handling regulated, employer-confidential, or private data should set `public_or_sanitized_data_ack: false`, use `local_only` mode, or enforce a host `turn_egress_policy`. |
| **T2** | **Prompt injection & untrusted tool/web output** steering plugin behavior | Jev answers are strictly validated against closed-set `choice` keys, bounded `score` values, or finite `[0, 1]` `noul` values; free-text instructions from Jev are never executed; preloaded `SKILL.md` framing explicitly subordinates preloaded skills to user instructions, mandatory skills, and safety controls (`automatic.py`); optional `<untrusted_tool_result>` wrappers are parsed in linear `O(n)` time and preserved verbatim (`predictive_projection.py`); opt-in retrieval screening (`retrieved_screen.py`) flags suspicious pages before action. | A maliciously crafted skill description or webpage can still influence model reasoning once loaded into context. Only install trusted skills and review unfamiliar catalogs with `hermes switchyard scan-catalog`. |
| **T3** | **Unsafe tool, shell, browser, or desktop actions** | Default install registers zero `llm_request` / `tool_execution` middleware and zero `pre_tool_call` / `transform_llm_output` hooks (`test_safe_defaults.py`). Opt-in `jev_computer_use` (`computer_use_enabled: false`) runs DOM browser loops in an ephemeral throwaway profile restricted to public `https` destinations (blocking private/loopback/link-local/metadata IPs, HTTP downgrades, credentialed URLs, and child-target escapes in `destination_policy.py`), and desktop loops go through Hermes' own dispatch and approval controls while filtering sensitive/destructive controls. Opt-in `speculative_verification` fails closed on host refusal scopes, hardline commands, non-pass-through `pre_tool_call` hooks, symlink/path traversal, and persistent shell-state tainting, and routes cached results through foreground redaction. | Opt-in automation features widen host interaction surface. Keep `computer_use_enabled`, `speculative_verification`, and `approval_review` disabled unless explicitly needed, and keep Hermes' native approval guards enabled. |
| **T4** | **Local state tampering, symlink/junction attacks, and telemetry leaks** | Private data directories (`0700`) and private files (`0600` POSIX / private DACL via `_win_acl.py` on Windows); atomic temp-file writes with `O_NOFOLLOW`. Runtime history readers and writers (`receipt-history.jsonl`, `effort-history.jsonl`, `projection-history.jsonl`, `tool-history.jsonl`, and `compaction-history.jsonl`) refuse symlinks, hardlinks (`st_nlink != 1`), a history file that is a Windows reparse point (`_WINDOWS_REPARSE_POINT`), and a data directory that is a symlink or reparse point; `receipt-history.jsonl` also checks intermediate parent ancestors below trusted roots and avoids directory creation on read-only lookups (the explicit-path `--history-dir` CLI in `outcome_labels.py` uses its own `O_NOFOLLOW` single-link reader without reparse-point or parent-directory checks). All five history readers (`receipt-history.jsonl`, `projection-history.jsonl`, `tool-history.jsonl`, `compaction-history.jsonl`, and `effort-history.jsonl`) keep only records that pass strict closed-schema validators (`validate_history_record`, `validate_projection_record`, `validate_tool_record`, `validate_compaction_record`, `validate_effort_record`), and compaction re-validates retained records on rewrite (`compaction-history.jsonl` accepts older schema-1 rows without `payload_mode` or `hosted_error_detail`; `effort-history.jsonl` keeps its 4,096-character line cap, accepts valid schema-1 records including legacy `v0.5.4` records without `stakes` and optional `v0.7.0` accounting/cache fields, enforces `session_id` cap 128 and `turn_id` cap 256, and avoids directory creation on read-only lookups). All JSONL histories store zero prompt, state, tool-argument, or tool-result content. Only `projected-artifacts/` stores full raw tool results locally for local recovery, bounded by `MAX_ARTIFACTS` and private permissions. | Local processes running as the same OS user share access to the Hermes profile directory. `projected-artifacts/` contains local tool outputs until rotated out; disable `predictive_field_projection` if local archival of raw tool JSON is undesired. |
| **T5** | **Budget exhaustion, hangs, and algorithmic complexity (DoS)** | Per-operation request caps (`MAX_DECISION_REQUESTS`, `request_budget_scope`), wall-clock deadlines (`automatic_skill_deadline_seconds`, `adaptive_reasoning_effort_deadline_seconds`, `DEFAULT_OPERATION_DEADLINE_SECONDS`), bounded HTTP request/response sizes (`MAX_REQUEST_BYTES`, `MAX_RESPONSE_BYTES`, `MAX_RESULT_BYTES`), bounded LRU caches and bounded JSONL retention across all five local histories (see [Local History Retention Bounds](#local-history-retention-bounds): `500` valid records / `1 MiB` strict with no append slack for routing receipts; `500` retained on rewrite with up to `564` rows appended within `256 KiB` for projection, explicit-tool, and compaction histories; `2,000` retained on rewrite with up to `2,250` rows appended within `2 MiB` for effort history), linear `O(n)` parsing of tool envelopes and conversation markers, and off-critical-path non-blocking `AsyncDecisionService` pools that fail open when busy or late. | High-volume automated loops with explicit `jev_*` tools still consume provider quota; monitor spend with `hermes switchyard wow` and `hermes switchyard stats`. |
| **T6** | **Supply-chain drift, shadowed checkouts, and host-seam breakage** | Deterministic release ZIP builds from an explicit Git blob allowlist (`scripts/build_release.py`) verified with `SOURCE-MANIFEST.json` and `SHA256SUMS`; signed commits verified by GitHub; bounded, non-executing CWD-shadow inspection in `hermes switchyard status` (`cwd_shadow_warning`) and `hermes switchyard cleanup` (aligned with Hermes' path-first `plugin_dev` resolver, never following symlinked/reparse-point manifests or echoing arbitrary CWD text, and keeping external checkouts strictly informational/manual even under `--apply`); legacy artifact inspection and safe `$HERMES_HOME`-scoped archival (`hermes switchyard cleanup`); AST guard tests forbidding direct private Hermes imports outside `host_compat.py` (`tests/test_host_compat.py`). | Installing directly from an unpinned mutable branch bypasses archive hash verification; prefer tagged releases or pinned commits verified against `SHA256SUMS`. |

### Local History Retention Bounds

Between compaction rewrites, `O(1)` append-slack histories can hold more rows than their post-rewrite target while still staying within their file byte cap. Readers skip malformed or oversized lines on every read, and rewrites drop invalid lines while preserving valid older schema-1 records:

| History file | Rewrite target (valid rows) | Append allowance between rewrites | File / read-tail byte cap | Rewrite byte target & per-record cap | Valid-row & replacement semantics |
| --- | --- | --- | --- | --- | --- |
| `receipt-history.jsonl` | `<= 500` | None (`0` slack) | `1 MiB` | `1 MiB` (no `7/8` headroom); `16 KiB` per line | Parses every append; any malformed line, non-private POSIX mode, missing trailing newline, or limit crossing triggers immediate rewrite. A later append for the same non-null `(session_id, turn_id)` replaces the earlier row at the tail; `update_turn_receipt` updates a retained turn in place (keeping position, `recorded_at`, and `platform`) without creating new rows. |
| `projection-history.jsonl` | `<= 500` | `+64` rows (through `564` raw lines while `<= 256 KiB`) | `256 KiB` | `7/8` (`224 KiB`, preserving the new line); `<= 256 KiB` per line | Append-only (no turn replacement). `O(1)` append counts raw lines; malformed lines are skipped on read and dropped on rewrite. |
| `tool-history.jsonl` | `<= 500` | `+64` rows (through `564` raw lines while `<= 256 KiB`) | `256 KiB` | `7/8` (`224 KiB`, preserving the new line); `<= 256 KiB` per line | Append-only (no turn replacement). `O(1)` append counts raw lines; malformed lines are skipped on read and dropped on rewrite. |
| `compaction-history.jsonl` | `<= 500` | `+64` rows (through `564` raw lines while `<= 256 KiB`) | `256 KiB` | `7/8` (`224 KiB`, preserving the new line); `<= 256 KiB` per line | Append-only (no turn replacement). `O(1)` append counts raw lines; malformed lines are skipped on read and dropped on rewrite (keeps older schema-1 rows without `payload_mode` or `hosted_error_detail`). |
| `effort-history.jsonl` | `<= 2,000` | `+250` rows (through `2,250` raw lines while `<= 2 MiB`) | `2 MiB` | `7/8` (`1.75 MiB`, preserving the new line); `4,096` chars per line | Append-only (no turn replacement). `O(1)` append counts raw lines; malformed or `> 4,096`-char lines are skipped on read and dropped on rewrite (keeps legacy `v0.5.4` rows without `stakes` and optional `v0.7.0` fields). |

## Explicit Non-Goals

- **Not a DLP engine:** Switchyard's redaction hooks and local pattern scans reduce accidental leakage, but do not certify compliance for PII, PHI, PCI, or classified workloads.
- **Not a host sandbox:** Switchyard never replaces Hermes Agent's OS/container sandbox, tool approval prompts, or secret store boundaries.
- **Not silent fallback or silent switching:** Model advice tools never mutate Hermes' active model; failed or timed-out Jev decisions fail open to stock Hermes behavior and record a local receipt.
- **No Hermes core patching:** All integration stays strictly inside documented Hermes plugin hooks, CLI registration, and `host_compat.py` seams.

## Security Verification

Offline automated tests covering these boundaries live in the source repository (see [docs/TEST-MATRIX.md](docs/TEST-MATRIX.md)):

- `tests/test_safe_defaults.py` — default-off opt-ins and zero default middleware/blocking hooks
- `tests/test_browser_destination.py` — public-`https`-only confinement, IP/redirect/worker guards
- `tests/test_host_compat.py` — AST boundary keeping private Hermes imports isolated to `host_compat.py`
- `tests/test_predictive_projection.py` — zero tool-arg/result egress, linear envelope parsing, private `0600` archives/histories, symlink rejection
- `tests/test_predictive_skill_stager.py` — host `turn_egress_policy` allow/deny and `allowed_payload` enforcement
- `tests/test_release.py` and `tests/test_windows_installed_archive.py` — deterministic release archive & manifest hash integrity
- `scripts/check_portability.py` — public hygiene and portability checks
- GitHub Actions **CodeQL** (`Analyze (python)`, `Analyze (actions)`) and **Workflow lint** (`actionlint` + `ShellCheck`)
