# Local observation report (`wow`)

**In short:** a quick look at what Switchyard has been doing on this machine over the last week. It shows how many turns it saw, how often it picked or loaded a skill, how often it lowered effort, how many Jev calls it made, and how fast they were. It reads only local records, makes no network calls, and changes nothing. *New in 0.6.0; not in 0.5.6.*

It reports **what was recorded**, not whether Switchyard made things better. Every number comes with its denominator, so you can tell "zero" from "no data."

Switchyard can summarize **retained local records** without calling Jev or a provider. This is a read-only report, not a comparison with Switchyard off and not a measure of task quality or savings.

```text
hermes switchyard wow
hermes switchyard wow --days 14 --json
/switchyard wow
/hermes-switchyard wow --days 14 --json
```

## Options and output

The default window is the trailing 7 days. `--days N` accepts an integer from 1 to 3650. Both commands use the same report builder. JSON has `schema_version: 1` and top-level `plugin_state`, `window`, `coverage`, `sources`, `metrics`, and `recorded_cost`. The `window` object gives the UTC start and end. Each metric gives a `count` (or `value` for latency), its denominator `n`, and `status`. Text shows the window, each metric's denominator and status, and the recorded routing-receipt cost summary.

## Metrics

| Metric | Observation and denominator (`n`) |
| --- | --- |
| `observed_turns` | Valid retained skill-routing turn receipts in the window; `n` is those receipts. |
| `skills_selected` | Retained routing receipts with a selected skill; `n` is routing receipts. A selection is not a load. |
| `skills_loaded` | Retained routing receipts whose consumer says `loaded` and whose skill load is verified; `n` is routing receipts. A load is not a successful task. |
| `skills_refetched` | *(Added in 0.6.1)* Observed turns where Switchyard had put the selected skill in context and the model then loaded that same skill with `skill_view`; `n` is observed turns with a pre-loaded skill. `unknown` when no such turn was observed. A lost history write can undercount. |
| `staged_skill_hits` | *(Added in 0.7.0)* Retained routing receipts where predictive skill staging succeeded (`zero_rtt` unless observed as `skill_refetched: true` — unobserved `zero_rtt` turns carry no refetch record and still count — or `shortlist` that either selected a skill or was observed with `model_skill_views: []`); `n` is routing receipts carrying a staging record. |
| `below_cap_turns` | Distinct recorded effort `(session_id, turn_id)` pairs with `sent` below `cap` at least once; `n` is pairs with comparable levels. Missing IDs or levels are not counted as a known zero. |
| `light_turn_bypasses` | Routing receipts with the recorded `trivial_turn` or `light_no_skill` bypass reason; `n` is routing receipts. |
| `jev_calls` | Recorded routing request counts plus effort records with `jev_called: true`; `n` is routing receipts plus effort records. Explicit Jev tool calls are tracked separately under `sources.tools` and `recorded_cost`. |
| `median_latency_ms` | Standard p50 median (`statistics.median`, averaging the two middle samples on even counts) of recorded one-request routing latencies and effort Jev latencies; `n` is eligible latency samples. Multi-request routing totals are not per-call samples. |
| `explicit_tool_median_latency_ms` | *(Added in 0.7.0)* Standard p50 median latency of recorded one-request (`request_count == 1`) explicit `jev_*` tool calls in `tool-history.jsonl`; multi-request tool totals are excluded, and `n` is eligible one-request latency samples. |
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
| `effort_jev_cost` | Exact finite sum of provider-reported `jev_cost_usd` across costed adaptive-effort Jev calls in the window (`0.0` when available with zero calls; `null` when unavailable/partial-empty or none are costed). Shown in text as `Recorded adaptive-effort Jev cost (provider-reported): ...`. |
| `costed_effort_jev_calls` | Count of adaptive-effort Jev calls in the window carrying finite `jev_cost_usd`; `null` when effort history is unavailable or partial with zero retained records. |
| `uncosted_effort_jev_calls` | Count of adaptive-effort records in the window with `jev_called: true` and no recorded `jev_cost_usd` (for example older records or providers omitting cost); `null` when effort history is unavailable or partial with zero retained records in the window. |
| `uncosted_effort_jev_calls_status` | `"observed"`, `"partial"`, or `"unknown"` reflecting effort-history coverage for `uncosted_effort_jev_calls`. |
| `explicit_tool_jev_cost` | *(Added in 0.7.0)* Exact finite sum of provider-reported cost across explicit `jev_*` tool records in `tool-history.jsonl`, including known partial subtotals from `cost_incomplete` calls (`0.0` when available with zero calls; `null` when unavailable or no cost subtotal is recorded). `costed_explicit_tool_calls` counts only completely costed calls. |
| `costed_explicit_tool_calls`, `uncosted_explicit_tool_calls`, `incomplete_explicit_tool_calls`, `uncosted_explicit_tool_calls_status` | *(Added in 0.7.0)* Cost-accounting coverage counts and status for explicit `jev_*` tool calls retained in `tool-history.jsonl`. |

## Coverage and limits

The four sources (`routing`, `effort`, `projection`, and `tools`) report `available`, `partial`, or `unavailable`; `sources.effort` also reports `first_recorded_at`, `last_recorded_at`, and `truncated` (whether retention dropped records inside the requested window). `partial` means invalid records or a retention boundary prevent a complete view; counts then describe only valid retained observations. An unavailable source produces `null`/`unknown` for metrics that need it, not a guessed zero. A valid empty source can report zero observations with `n=0`, but this says nothing about turns the plugin did not observe. The routing writer retains at most 500 records or 1 MiB; the effort writer retains at most 2,000 records (compacted periodically with 250-record slack, up to 2 MiB); `projection-history.jsonl` and `tool-history.jsonl` are bounded `0600` local logs. A longer `--days` window cannot recover rotated or expired rows.

`plugin_state: not_registered_here` means this CLI process has not registered the plugin. It does not prove the plugin is off in another session. An enabled plugin's `/switchyard wow` command reports registration in that session; a disabled plugin has no in-session command. The report never reads a session store and never emits prompt text, selected skill names, provider messages, paths, or raw receipt rows. It cannot establish complete turn coverage, total spend across uncosted adaptive-effort calls or explicit Jev tools, avoided calls, savings, saved time or tokens, auto-approvals, or an improvement caused by Switchyard.

The offline synthetic contract and its limits were in `evaluation/wow/PLAN.md`, archived in git history at [v0.6.2](https://github.com/bgrablin/hermes-switchyard/blob/v0.6.2/evaluation/wow/PLAN.md); that file was never in the plugin archive. The comparative harness and any live outcome verdict remain separate and require their own authorization.
