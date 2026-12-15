# Local observation report (`wow`)

Use `wow` to see a plain-language summary of recorded Switchyard activity alongside diagnostics for skill routing, field projection, effort, compaction, elapsed time, and provider-reported costs. It reads retained local records without creating plugin data directories, contacting a provider or opening the session store. The requested seven days may contain much less history. Check each source's first and last observations before interpreting a rate.

```text
hermes switchyard wow
hermes switchyard wow --days 14 --json
/switchyard wow
/hermes-switchyard wow --days 14 --json
```

## Options and output

The default window is the trailing 7 days. `--days N` accepts an integer from 1 to 3650. Both commands share the same report builder and summary renderer. Interactive terminals and `/switchyard wow` show a compact dashboard; redirected, dumb, and non-Unicode CLI output stays plain ASCII. Human output opens with the requested window, partial-history scope when applicable, measured plain-language highlights (such as verified skill preloads, trimmed tool results, below-cap effort turns, light-turn bypasses, extractive compactions, and provider-reported routing cost), and nonzero failures, followed by diagnostic sections for measured figures only. Missing metrics, unknown error/mode placeholders, and empty sections are omitted rather than substituting zeros; empty or missing profiles point to `hermes switchyard status` or a wider `--days` window. JSON (`--json`) keeps `schema_version: 1` and the complete set of top-level `plugin_state`, `window`, `coverage`, `sources`, `metrics`, and `recorded_cost` fields, including `unknown` statuses and `null` values where a source has no evidence.

## Metrics

| Metric | Observation and denominator (`n`) |
| --- | --- |
| `observed_turns` | Valid retained skill-routing turn receipts in the window; `n` is those receipts. |
| `skills_selected` | Retained routing receipts with a selected skill; `n` is routing receipts. A selection is not a load. |
| `skills_loaded` | Retained routing receipts whose consumer says `loaded` and whose skill load is verified; `n` is routing receipts. A load is not a successful task. |
| `skills_deferred`, `skills_setup_needed`, `skill_load_failures` | Consumer outcomes among selected turns. A deferred load or a setup prompt does not verify a preload. |
| `hosted_attempts`, `hosted_successes` | Attempts among routing receipts and successful provider responses among attempts. The dashboard shows abstentions per hosted attempt. |
| `hosted_abstentions_then_loaded` | Turns with a later model skill load among hosted abstentions with observed follow-up. An explicitly empty follow-up counts in the denominator. A missing observation does not. |
| `loads_outside_shortlist` | At least one later load outside the offered list, among those later-load turns with a complete recorded shortlist. This can flag a case to investigate. It cannot establish that preloading would have helped. |
| `compaction_scoring_failures` | Failed score batches divided by attempted batches. `sources.compaction` groups recorded causes in `by_error_detail` and attempts and failures in `by_payload_mode`. Older records can have unknown causes or modes. |
| `compaction_preflight_errors`, `compaction_batches_dropped`, `extractive_compactions`, `fallback_compactions` | Separate events among retained compaction records. Preflight errors and dropped batches are excluded from the scoring failure rate. |
| `skills_refetched` | *(Added in 0.6.1)* Observed turns where Switchyard had put the selected skill in context and the model then loaded that same skill with `skill_view`; `n` is observed turns with a pre-loaded skill. `unknown` when no such turn was observed. A lost history write can undercount. |
| `staged_skill_hits` | *(Added in 0.7.0)* Retained routing receipts where predictive skill staging succeeded (`zero_rtt` unless observed as `skill_refetched: true` — unobserved `zero_rtt` turns carry no refetch record and still count — or `shortlist` that either selected a skill or was observed with `model_skill_views: []`); `n` is routing receipts carrying a staging record. |
| `below_cap_turns` | Distinct recorded effort `(session_id, turn_id)` pairs with `sent` below `cap` at least once; `n` is pairs with comparable levels. Missing IDs or levels are not counted as a known zero. |
| `light_turn_bypasses` | Routing receipts with the recorded `trivial_turn` or `light_no_skill` bypass reason; `n` is routing receipts. |
| `jev_calls` | Recorded routing request counts plus effort records with `jev_called: true`; `n` is routing receipts plus effort records. Explicit Jev tool calls are tracked separately under `sources.tools` and `recorded_cost`. |
| `median_latency_ms` | Standard p50 median (`statistics.median`, averaging the two middle samples on even counts) of recorded one-request routing latencies and effort Jev latencies; `n` is eligible latency samples. Multi-request routing totals are not per-call samples. |
| `explicit_tool_median_latency_ms` | *(Added in 0.7.0)* Standard p50 median latency of recorded one-request (`request_count == 1`) explicit `jev_*` tool calls in `tool-history.jsonl`; multi-request tool totals are excluded, and `n` is eligible one-request latency samples. |
| `costed_explicit_tool_median_latency_ms` | Median elapsed time of fully costed single-request explicit calls, including reported zero cost. Both tool medians are elapsed time, which can include local work. |
| `projection_hits`, `projection_errors`, `projection_omitted_bytes` | *(Added in 0.7.0)* Retained `projection-history.jsonl` counts of projected tool outputs (`outcome == "projected"`), background worker failures (`outcome == "miss_error"`), and exact local payload bytes omitted (`saved_bytes`); `n` is retained projection records in the window. |
| `hosted_failures`, `hosted_abstentions` | Typed routing terminal states; `n` is routing receipts. |

## Recorded cost (`recorded_cost`, added in 0.6.1)

Top-level `recorded_cost.value` sums finite provider-reported `total_usage.cost` values across completed retained automatic skill-routing receipts in the window (`scope: "automatic_skill_routing_receipts"`, `unit: "provider_reported"`), keeping full precision in JSON and rounding only for text display. Adaptive-effort and explicit `jev_*` tool costs are reported separately in `effort_jev_cost` and `explicit_tool_jev_cost` rather than merged into `value`.

| Field | Meaning and `null` / window rules |
| --- | --- |
| `value` | Exact finite sum of `total_usage.cost` across costed completed hosted routing turns in the window; `0.0` when routing history is available with zero hosted turns; `null` when routing history is unavailable/partial-empty, when hosted turns exist with none fully costed, or if the sum overflows float precision. |
| `status` | `"observed"` when all hosted routing turns in the window carry full cost (or there are none in an available source), `"partial"` when only some hosted turns carry cost or routing history is partial, or `"unknown"` when routing history is unavailable/partial-empty, no hosted turn carries full cost, or the sum is non-finite. |
| `n` | Count of valid retained routing receipts in the window (`0` when unavailable or partial with zero retained records). |
| `hosted_turns` | Hosted routing turns in the window (`hosted_attempted: true` or `request_count > 0`); `null` (not `0`) when routing history is unavailable or partial with `n: 0`. |
| `costed_hosted_turns` | Completed hosted routing turns in the window with finite `total_usage.cost`; `null` when routing history is unavailable or partial with `n: 0`. |
| `unknown_cost_turns` | Incomplete, failed, or uncosted hosted routing turns in the window (including failed multi-request turns with partial subtotals or `request_count: 0`, never coerced to `0.0`); `null` when routing history is unavailable or partial with `n: 0`. |
| `effort_jev_cost` | Exact finite sum of provider-reported `jev_cost_usd` across costed adaptive-effort Jev calls in the window (`0.0` when available with zero calls; `null` when unavailable/partial-empty or none are costed). Shown in text under `Recorded Jev cost` as `Effort ...` (and in the top summary when no routing cost is recorded). |
| `costed_effort_jev_calls` | Count of adaptive-effort Jev calls in the window carrying finite `jev_cost_usd`; `null` when effort history is unavailable or partial with zero retained records. |
| `uncosted_effort_jev_calls` | Count of adaptive-effort records in the window with `jev_called: true` and no recorded `jev_cost_usd` (for example older records or providers omitting cost); `null` when effort history is unavailable or partial with zero retained records in the window. |
| `uncosted_effort_jev_calls_status` | `"observed"`, `"partial"`, or `"unknown"` reflecting effort-history coverage for `uncosted_effort_jev_calls`. |
| `explicit_tool_jev_cost` | *(Added in 0.7.0)* Exact finite sum of provider-reported cost across explicit `jev_*` tool records in `tool-history.jsonl`, including known partial subtotals from `cost_incomplete` calls (`0.0` when available with zero calls; `null` when unavailable or no cost subtotal is recorded). `costed_explicit_tool_calls` counts only completely costed calls. |
| `costed_explicit_tool_calls`, `uncosted_explicit_tool_calls`, `incomplete_explicit_tool_calls`, `uncosted_explicit_tool_calls_status` | *(Added in 0.7.0)* Cost-accounting coverage counts and status for explicit `jev_*` tool calls retained in `tool-history.jsonl`. |

## Coverage and limits

Each of `routing`, `effort`, `projection`, `tools` and `compaction` reports a state and UTC `first_recorded_at` and `last_recorded_at` bounds for valid records in the requested window. `partial` warns of invalid rows, a changing file or a possible retention boundary. `unavailable` means no readable source. A valid empty history can report zero observations. A rate with no eligible sample is unknown.

Counts between 500 and 564 (or between 2,000 and 2,250 for effort) in `/switchyard wow` or `stats` are normal between compaction rewrites: append-slack histories keep appending in place up to their row slack and byte cap, and readers return every valid row in the bounded tail that falls inside the requested `--days` window. `wow` computes `partial` against the whole retained file rather than only rows inside the requested window—flagging `partial` once valid retained rows reach the rewrite target (`500` or `2,000`), once file size reaches `1 MiB` (routing) or the `7/8` rewrite target (the other four), or when invalid lines or concurrent writes are seen.

Retention bounds by history file: `receipt-history.jsonl` holds at most 500 valid records and 1 MiB (16 KiB per line, with no append slack and no `7/8` rewrite target leaving `1/8` free; repeated non-null `(session_id, turn_id)` appends replace the prior row and in-place updates preserve position). `projection-history.jsonl`, `tool-history.jsonl`, and `compaction-history.jsonl` compact to at most 500 valid records and a `7/8` byte target (`224 KiB`, leaving `1/8` free), while appending through 564 rows (`+64` slack) within 256 KiB between rewrites using a cached raw line count on the fast path (re-reading the bounded tail on cache misses). `effort-history.jsonl` compacts to at most 2,000 valid records and a `7/8` byte target (`1.75 MiB`, leaving `1/8` free), while appending through 2,250 rows (`+250` slack) within 2 MiB and its 4,096-character line cap on the same fast path. `sources.effort.truncated` flags possible truncation inside the queried window, `sources.effort.adapter_here` describes the current process when known, and historical activity can persist after disabling the adapter. A recorded payload mode describes that attempt only. Longer lookbacks cannot recover rotated records.

Cost covers provider-reported routing, effort and explicit tool amounts only. Compaction and unpriced calls are outside that sum. Omitted bytes measure local payload reduction. They cannot establish a change in billed tokens.

`plugin_state: not_registered_here` means this CLI process has not registered the plugin. It does not prove the plugin is off in another session. An enabled plugin's `/switchyard wow` command reports registration in that session; a disabled plugin has no in-session command. The report never reads a session store and never emits prompt text, selected skill names, provider messages, paths, or raw receipt rows. It cannot establish complete turn coverage, total spend across uncosted adaptive-effort calls or explicit Jev tools, avoided calls, savings, saved time or tokens, auto-approvals, or an improvement caused by Switchyard.

The offline synthetic contract and its limits were in `evaluation/wow/PLAN.md`, archived in git history at [v0.6.2](https://github.com/bgrablin/hermes-switchyard/blob/v0.6.2/evaluation/wow/PLAN.md); that file was never in the plugin archive. The comparative harness and any live outcome verdict remain separate and require their own authorization.
