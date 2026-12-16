# Hermes Switchyard benchmark results

The last live scorecard was collected for **v0.7.0**. It was not re-collected for **v0.7.1**. The table links each recorded plugin hash to matching source files. The [Phase 5 notes](#phase-5-provenance-and-reproduction) also identify the benchmark harness for each run.

| Measurement | Plugin source hash | Matching Switchyard revision |
| --- | --- | --- |
| Phase 3 and text tools | `569b2ee6a8e5…` (Phase 3), `a0cfc63dd0b4…` (text tools) | [`b97c461`](https://github.com/bgrablin/hermes-switchyard/commit/b97c4617d4114a8e3aff5f22e265273dc672e28d) |
| Phase 4 initial runs | `4afb64ac88c3…` | [`3605e39`](https://github.com/bgrablin/hermes-switchyard/commit/3605e3967034b6e12ee7d2e4ec05f26f32ce7b1d) |
| Phase 4 speculative verification with a 4 s deadline | `b021e90d9bd7…` | [`62b9915`](https://github.com/bgrablin/hermes-switchyard/commit/62b99155b0cf37894426ca8ee848bf91e412ff69) |
| Follow-up skill and Phase 4 runs | `4bbb1a1d147c…` | [`fcb5145`](https://github.com/bgrablin/hermes-switchyard/commit/fcb514520ebd3df9bf8183cb951db23c03b96cc9) |
| Skill staging and projection run 1 | `5dafc4b8e1c1…` | [`56daa66`](https://github.com/bgrablin/hermes-switchyard/commit/56daa662d216f3d8912f3c3a3679aec57bf03d00) |
| Cache compaction | `e3e56a876307…` | [`12af66e`](https://github.com/bgrablin/hermes-switchyard/commit/12af66e394efcbcff44cc6f2032b57793934afbc) with `hermes_switchyard/host_compat.py` from [`56daa66`](https://github.com/bgrablin/hermes-switchyard/commit/56daa662d216f3d8912f3c3a3679aec57bf03d00) |
| Projection run 2 and speculative verification v4a | `9abb1dc6f7b1…` | [`12af66e`](https://github.com/bgrablin/hermes-switchyard/commit/12af66e394efcbcff44cc6f2032b57793934afbc) |

The historical browser result dates to v0.5.0 at [`a8dae19`](https://github.com/bgrablin/hermes-switchyard/commit/a8dae196b0b9892eeb627829d97363ec3d4bb9c9).

## Proven vs. Stock Hermes v1.0.0? (live whole-turn A/B)

On December 8, 2026, Switchyard commit `b97c4617d4114a8e3aff5f22e265273dc672e28d` ran **177 live whole-turn Hermes Agent v1.0.0 turns across 165 hermetic sessions** (161 single-turn skill sessions and four 4-turn effort sessions; **336 main-model API calls**, **0 errors**, **100% complete token/cache usage**) through `evaluation/benchmark/native_ab.py --live` in temporary homes (`HERMES_DISABLE_LAZY_INSTALLS=1`, provider `nous` / model `openai/gpt-6.2-sol`, `reasoning_effort: high`, Jev via OpenRouter `typesafe/jev-1.13`).

**Scope of this re-baseline:** This pass re-baselined both the new whole-turn Hermes Agent v1.0.0 A/B suites (automatic skill routing across `large-72` / `scaled-247` and adaptive reasoning effort ABBA) and all four single-turn text microbenchmarks (`jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, and `jev_assess`, 35 live Jev 1.13 requests) against commit `b97c4617d4114a8e3aff5f22e265273dc672e28d`. Only the interactive browser/desktop computer-use row (`jev_computer_use`, now opt-in `computer_use_enabled: false`) remains at its historical `v0.5.0` / `a8dae19` measurement because no stock GUI comparison arm has run yet.

### Summary: what is proven vs. still opt-in

![Hermes Switchyard live A/B benchmark highlights vs. stock Hermes v1.0.0: predictive field projection (42.0%–49.5% fewer total tokens, 13.6%–21.9% faster), idle skill staging on the multi-turn large-72 workload (42.2% fewer total tokens, 27.0% faster, zero duplicate skill refetches), and cache-locked compaction on a shared 104K window (22.1% faster, +12.63 pp cache-read ratio, zero mid-session compactions).](assets/hermes-switchyard-performance.png)

| Feature | Live result vs. stock Hermes v1.0.0 | Default posture |
| --- | --- | --- |
| Predictive field projection (`predictive_field_projection`, Phase 4A + 5C) | **Decisive win across synthetic and real MCP / `data.web` contracts:** Cut total tokens **−42.0% to −49.5%** (`162k → 81.9k` in Phase 5C Run 2; **−59.3%** on Phase 4A GitHub issues) and total wall time **−13.6% to −21.9%** across `mcp__github__list_issues` and `mcp__docs__search_docs` (`data.web`) with **100% (`13/13`) recall**, `4/4` verified private archives, single-flight memoization, and `0 B` tool-arg/result egress. | **On by default (`true`)**; zero middleware, never waits for Jev |
| Automatic skill routing + predictive skill staging (`automatic_skill_recommendation`, `predictive_skill_staging`, `hosted_detail: descriptions`, `min_catalog_size: 40`, Phase 3 + 5A) | **Decisive win on large catalogs (`>= 40` skills):** On multi-turn `large-72` (`skill-staging`, 27 turns), beat both stock Hermes (**−42.2% total tokens**, **−49.0% median tokens**, **−27.0% wall time**, **−38.9% API calls**, **−88.5% `skill_view`**, `0.0%` refetch, `9/9` accuracy) and blocking Switchyard (**−32.6% tokens**, **−32.5% wall time**). With `expose_operations_skill: false`, `scaled-247` (`coding_context: focus`) also turned net positive (**−7.1% tokens**, **−3.0% median wall**, **−34.3% `skill_view`**, `0.0%` refetch). Small catalogs (`< 40`) skip with zero Jev calls. | **On by default (`true`)** gated at `>= 40` skills with `descriptions` + idle staging |
| Cache-locked compaction (`cache_locked_compaction` / `switchyard-cache-locked`, Phase 5B) | **Decisive warm-cache latency & deferral win:** At a shared 104K window (`cache-compaction`, 20 turns), eliminated both mid-session compactions (`0` vs. `2` stock via `12` warm deferrals), lifted prompt cache-read ratio **+12.63 pp** (`67.8% → 80.4%`, `97.7%` Turn 4), and cut wall time **−22.1%** (`95.5 → 74.4 s`) with `18/18` recall and flat uncached input (`+0.4%`). Total tokens incl. cached reads rose (`634K → 1.05M`); cold-phase extractive compaction remains unit-tested only. | **Registered by default (`true`)**; zero runtime overhead unless Hermes selects `context.engine: switchyard-cache-locked` |
| Automatic skill routing — `hosted_detail: compact_descriptions` | Preloaded only `26.3%` (`large-72`) and `27.3%` (`scaled-247`) vs. `57.9%–59.1%` for two-stage `descriptions`. Packing 72+ 120-char snippets into Stage 1 diluted Jev 1.13 confidence and increased abstentions. | **Not default**; `descriptions` is the default |
| Speculative verification (`speculative_verification`, Phase 4C + 5C) | **Decisive verification-latency win across V4A `patch`, omitted `workdir`, and Hermes finalizer:** Achieved **6/6 (100%) cache hits** (`speculative-v4a`, ignoring unrelated `NOTES.md` edits, `0` Jev errors, `0` policy fallthroughs), cutting `terminal` duration **−99.1%** (`7,979 → 71 ms`; **−47.3%** verify-turn wall time in Phase 4C) with `100%` pass rate and recall. | **Opt-in (`default: false`)**; requires explicit workspace root and recipes |
| Cohort subagent routing (`cohort_delegation_routing`, Phase 4B) | **Live routing verified; mixed wall time across batches:** Routed `3/3` batches (`9/9` tasks, `0` Jev errors) on both same-model effort tiers (**−17.4%** median wall, `+15.6%` sum due to upstream retries) and heterogeneous `Haiku + Sol` tiers (**89%** child calls offloaded to Haiku, `4.5×` subagent cache reads, **−2.6%** median wall / `+7.2%` sum, `8/9` vs. `9/9` recall). | **Opt-in (`default: false`)**; requires `delegation.backend: switchyard-cohort` and 2+ routes |
| Adaptive reasoning effort (`adaptive_reasoning_effort`, Phase 3 + 4) | **Mixed by context length.** Passed all 3 ABBA gates on short `<16K` sessions (`small-12`, 16 turns: **−9.8%** median wall time, **−47.7%** median reasoning tokens, **−0.5%** total tokens, cache-read ratio `−2.81 pp`). **Failed all 3 ABBA gates on `>=16K` warm-cache sessions** (`effort-warm`, 16 turns): even a single monotonic upward `low → high` raise invalidated the ~22K-token prompt cache (`−6.14 pp` cache-read ratio, `+26.7%` total tokens, `+22.4%` wall time) despite 18 `warm_cache_latched` holds and 0 downward drops. | **Opt-in (`default: false`)** |
| Paired `typesafe/jev-1.13` vs. `typesafe/jev-1.14` | **Not measured** (`TYPESAFE_API_KEY` not configured; OpenRouter workspace guardrails served only `typesafe/jev-1.13`). | Unmeasured boundary |

### Whole-turn skill routing: `large-72` (`general` cwd, 19 frozen tasks)

| Arm (`large-72`, `general`) | Skill load correct | Main API calls | Total tokens (sum / median) | Wall time (median / total) | Preload rate | `skill_view` calls | Refetch rate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `stock@60` (Hermes v1.0.0 default) | 17/19 (89.5%) | 38 | 172,969 / 8,976 | 9,512 ms / 173.5 s | 0.0% | 49 | — |
| `stock@256` | 17/19 (89.5%) | 38 | 228,773 / 11,933 | 8,097 ms / 155.4 s | 0.0% | 50 | — |
| `switchyard-names@60` | 17/19 (89.5%) | 36 | 187,859 / 9,344 | 8,712 ms / 172.2 s | 68.4% | 43 | **0.0%** |
| **`switchyard-descriptions@60`** | **17/19 (89.5%)** | **31 (−18.4%)** | **153,655 (−11.2%) / 9,079** | **8,510 ms (−10.5%) / 163.7 s** | **57.9%** | **35 (−28.6%)** | **0.0%** |
| `switchyard-compact-descriptions@60` | 17/19 (89.5%) | 36 | 184,206 / 9,549 | 8,324 ms / 171.7 s | 26.3% | 49 | **0.0%** |

`switchyard-descriptions@60` preloaded all 10 heldout single-skill tasks (6 finished in a single API call instead of 2) with 0 refetches and 0 false positives on `full-catalog-no-fit`. Both `stock@60` and all Switchyard arms missed the same 2 database-migration/PostgreSQL tasks (`clear_postgres_migration_001` and `multi_postgres_backup_001`); `stock@256` recovered `clear_postgres_migration_001` at +32.3% token cost but missed `full-catalog-issue-followup`.

### Scaled skill routing: `scaled-247` (`code` cwd, `coding_context: focus`, 22 frozen tasks)

In a code workspace with `agent.coding_context: focus`, Hermes v1.0.0 demoted 9 non-coding skill categories to names-only in the index.

| Arm (`scaled-247`, `code` / `focus`) | Skill load correct | Main API calls | Total tokens (sum / median) | Wall time (median / total) | Preload rate | `skill_view` calls | Refetch rate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `stock@60` | 19/22 (86.4%) | 44 | 335,832 / 15,168 | 7,905 ms / 170.0 s | 0.0% | 63 | — |
| `switchyard-compact-descriptions@60` | 19/22 (86.4%) | 41 (−6.8%) | 327,951 (−2.3%) / 15,547 | 8,665 ms / 193.7 s | 27.3% | 58 | **0.0%** |
| `switchyard-descriptions@60` | 19/22 (86.4%) | 40 (−9.1%) | 328,772 (−2.1%) / 15,242 | 8,138 ms / 210.1 s | 59.1% | 48 (−23.8%) | **0.0%** |

**Why the `scaled-247` net result stays mixed:** `switchyard-descriptions@60` saved a full LLM round-trip and `7,021–7,848` tokens on 9 individual tasks (`−66,705` tokens combined, including demoted non-coding skills `document-intelligence`, `smart-home-local-apis`, and `spreadsheet-delivery-certification`), with 0 refetches. Those gains were mostly offset in aggregate by two effects: (1) Hermes loaded Switchyard's own bundled `hermes-switchyard-operations` skill on the two Hermes-meta prompts (`+30,049` tokens that stock did not pay), and (2) the model ran 6–9 extra `skill_view` calls on two multi-skill release tasks (`+26,865` tokens).

### Adaptive reasoning effort ABBA (`small-12`, `general` cwd, 16 turns)

Four 4-turn sessions ran in balanced `A-B-B-A` order (`effort-off` vs. `effort-on`, `reasoning_effort: high`).

| Metric | `effort-off` (A, 2 blocks) | `effort-on` (B, 2 blocks) | Delta | ABBA gate |
| --- | ---: | ---: | ---: | --- |
| Wall time (median) | 27,044.2 ms | **24,389.7 ms** | **−9.8%** | Pass (`on <= off * 1.1`) |
| Reasoning tokens (median) | 162.5 | **85.0** | **−47.7%** | — |
| Total tokens (median) | 31,475.5 | **31,333.5** | **−0.5%** | Pass (`on <= off * 1.0`) |
| Cache-read ratio (median) | 0.2369 | 0.2088 | −2.81 pp | Pass (`on >= off - 0.05`) |
| Adapted requests / effort transitions | 0 / 0 | 12 / 2 | — | Observed |

**Cache-boundary finding:** Block 2 (`low` throughout, 0 transitions) matched stock's prompt-cache reads (`7,317` vs. `7,301–7,349` cached tokens) and finished in `23,303.5 ms` (`−13.8%` vs. stock median). Block 1 (`low → high → high → low`) lost `~1,730` cached tokens on Turn 3 (`3,502 → 1,797`) when effort dropped from `high` back to `low`, because the ~4K-token session was below `WARM_CACHE_LATCH_TOKENS` (`16,000`) even though `post_api_request` had already reported `1,046` live `cache_read_tokens` on Turn 1.

### Refreshed single-turn text microbenchmarks (`b97c461`, 35 live Jev 1.13 requests)

On December 8, 2026, all four text microbenchmarks also ran live against OpenRouter `typesafe/jev-1.13-20260917` at Switchyard commit `b97c4617d4114a8e3aff5f22e265273dc672e28d` (`value_report.py` `report_hash: 9cd01cf63b1673f8fadd52ba729f1f1fc341a4a296e08a1f842a7595adf1e55f`, selector `plugin_source_hash: a0cfc63dd0b4c840dbdc8f51a876cd1cb81efde3e669a3293d1181c6e704a38e`):

| Microbenchmark | Comparison arm | Live Switchyard (`b97c461`) | Latency (p50 / p95) | Provider cost |
| --- | --- | --- | ---: | ---: |
| Single-skill selector (`jev_skill_select`, 24 frozen cases) | Lexical: 7/12 top-1, 0/6 no-fit FP, 7/18 abstentions, 0/1 ambiguous | **12/12** top-1 (+41.67 pp), **0/6** no-fit FP, **3/18** abstentions, **1/1** ambiguous | **159.1 ms** / 209.1 ms | **$0.0013109** |
| Multi-skill selector (`jev_skill_select_many`, 5 required-set cases) | One-skill API: 0/5 complete | **5/5** complete (4 exact, 1 with 1 extra skill) | **160.2 ms** / 270.8 ms | *(per-call cost omitted by wrapper)* |
| Model route (`jev_model_route`, 3 terminal/web/vision smoke cases) | Local cheapest-eligible filter: 3/3 | **3/3** matched cheapest capable route (`applied: false`) | **157.5 ms** | **$0.0000800** |
| Typed assessment (`jev_assess`, 3 Choice smoke cases) | First-option baseline: 2/3 | **3/3** correct | **196.8 ms** | **$0.0000428** |

`jev_computer_use` (opt-in `computer_use_enabled: false`) was not re-run in this pass and remains at its historical `a8dae19` / `v0.5.0` section below.

### Whole-turn A/B provenance and reproduction

| Field | Value |
| --- | --- |
| Switchyard commit | `b97c4617d4114a8e3aff5f22e265273dc672e28d` |
| Plugin source hash (`native_ab.py` / `value_report.py`) | `569b2ee6a8e5aedcc56cfd51b90a04e7d71368a0bcc5d1b2f0c44ca89e7c8d10` / `a0cfc63dd0b4c840dbdc8f51a876cd1cb81efde3e669a3293d1181c6e704a38e` |
| Selector report hash (`value_report.py`) | `9cd01cf63b1673f8fadd52ba729f1f1fc341a4a296e08a1f842a7595adf1e55f` |
| Harness SHA-256 (`native_ab.py` at collection) | `1ffe5f6c7894ee1dbde7ae845223d63136ac58daf4510e271f79b79d85ecbcaf` (a post-collection follow-up added a `list_plugins()` load check for `effort-off` arms without changing runner behavior) |
| `fixtures.json` SHA-256 | `3b48ef771091ba8841f0d36dc51d99312b9da8d036c1c6cd7a6e256d7b648452` |
| `full_catalog_cases.json` SHA-256 | `859d9ac79283084c7cf603fcb7c60d1bda550dc375fae6e8812506bcb9cbc0a3` |
| Catalog hashes | `small-12`: `c57be9cc…`, `large-72`: `60ed9270…`, `scaled-247`: `39f93820…` |
| Host & models | Hermes Agent `v1.0.0`, Python `3.14.9`, provider `nous` (`openai/gpt-6.2-sol`), Jev via OpenRouter (`typesafe/jev-1.13-20260917`) |
| Boundaries | Public synthetic fixtures only; single-model main agent (`openai/gpt-6.2-sol`); Jev routing charges and provider latency vary by route; `typesafe/jev-1.14` unmeasured; interactive GUI `jev_computer_use` remains historical (`a8dae19`). |

**Reproduction prerequisites:** Run the commands below using `evaluation/benchmark/native_ab.py` from [PR #269](https://github.com/bgrablin/hermes-switchyard/pull/269) (or a later commit on `main` containing the `wire_effort` POST-body unwrap and `list_plugins()` load check — Switchyard commit `b97c4617` alone is insufficient because its base harness aborts on the zero-hook `effort-off` control arm). Pass `--repo` pointed at the tested tree (plugin source hash `569b2ee6…`). To reproduce the reported OpenRouter `typesafe/jev-1.13` route when both `TYPESAFE_API_KEY` and `OPENROUTER_API_KEY` exist in your Hermes profile, exclude or unset `TYPESAFE_API_KEY` from the active profile scope (otherwise `jev_provider: auto` selects direct TypeSafe).

```text
# 1. Adaptive reasoning effort ABBA (small-12, general)
python3 evaluation/benchmark/native_ab.py --suite effort-abba --live --public-synthetic-ack \
  --max-turns 16 --max-iterations 4 --abba-rounds 1 --cwd-mode general \
  --provider nous --model openai/gpt-6.2-sol --reasoning-effort high

# 2a. large-72 stock baselines (desc_limit 60 and 256)
python3 evaluation/benchmark/native_ab.py --suite skills --live --public-synthetic-ack \
  --max-turns 38 --max-iterations 4 --catalogs large-72 \
  --arms stock --desc-limits 60,256 --cwd-mode general \
  --provider nous --model openai/gpt-6.2-sol --reasoning-effort high

# 2b. large-72 Switchyard arms (desc_limit 60)
python3 evaluation/benchmark/native_ab.py --suite skills --live --public-synthetic-ack \
  --max-turns 57 --max-iterations 4 --catalogs large-72 \
  --arms switchyard-names,switchyard-descriptions,switchyard-compact-descriptions \
  --desc-limits 60 --cwd-mode general --provider nous --model openai/gpt-6.2-sol --reasoning-effort high

# 3. scaled-247 code workspace with coding_context=focus (stock + Switchyard arms)
python3 evaluation/benchmark/native_ab.py --suite skills --live --public-synthetic-ack \
  --max-turns 66 --max-iterations 4 --catalogs scaled-247 \
  --arms stock,switchyard-compact-descriptions,switchyard-descriptions --desc-limits 60 \
  --cwd-mode code --coding-context focus --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
```

## Phase 4 & warm-cache effort live A/B results

On December 9, 2026, `evaluation/benchmark/phase4_ab.py --live --public-synthetic-ack` ran **70 live whole-turn Hermes Agent v1.0.0 turns** across four hermetic suites (including a 12-turn verification re-run of `speculative` after fixing its cold-TLS background Jev deadline from `0.8 s` to `4.0 s`; **0 turn errors**, **100% complete usage**) on provider `nous` / model `openai/gpt-6.2-sol` (`reasoning_effort: high`) with Jev via OpenRouter (`typesafe/jev-1.13`). At collection time all four Phase 4 features were opt-in (`default: false`); after the Phase 5 real-Hermes contract runs below, `predictive_field_projection` was promoted to `default: true` while `adaptive_reasoning_effort`, `cohort_delegation_routing`, and `speculative_verification` remain opt-in (`default: false`).

### Phase 4A: Predictive field projection (`projection`, 24 turns, ~42 KB synthetic `github_list_issues`)

Four two-turn sessions per arm (`meta-a`, `meta-b`, `comments-a`, `comments-b`) called a benchmark-only read tool (`github_list_issues`, `450 ms` simulated API delay) returning a deterministic 25-issue public synthetic payload.

| Arm (`projection`, 8 turns / 16 API calls) | Fact recall | Total tokens (sum / median) | Prompt tokens | Wall time (median / total) | Errors |
| --- | ---: | ---: | ---: | ---: | ---: |
| `stock` | 10/10 (100%) | 141,709 / 17,712.0 | 141,312 | 7,655.7 ms / 54.8 s | 0 |
| `switchyard-off` | 10/10 (100%) | 141,758 / 17,717.0 (+0.03%) | 141,361 | 7,856.7 ms / 66.5 s | 0 |
| **`switchyard-projection`** | **10/10 (100%)** | **57,644 (−59.3%) / 7,661.5 (−56.7%)** | **57,228 (−59.5%)** | **4,722.5 ms (−38.3%) / 42.6 s (−22.4%)** | **0** |

Per-task combined tokens (t0 + t1, all `10/10` recall, `0` extra API calls, `0` tool-result bytes sent to Jev): `meta-a` `35,424 → 12,152` (**−65.7%**), `meta-b` `35,406 → 12,129` (**−65.7%**), `comments-a` `35,446 → 18,528` (**−47.7%**, Jev retained `comments`), `comments-b` `35,433 → 14,835` (**−58.1%**, Jev retained `comments`). *(At collection time `result["projection"]["calls"]` logged `0` because `tool_messages()` did not yet parse Responses-API `function_call_output` items; `prompt_tokens_sum` confirms projection fired on all four tasks, and `tool_messages()` was fixed immediately afterward.)*

### Phase 4B: Cohort subagent routing (`cohort`, 6 parent turns + 18 subagents)

Three parallel 3-subagent `delegate_task` batches per arm ran synchronously (`HERMES_SINGLE_QUERY_SESSION=1`, `oneshot_max_children: 12`), each mixing two simple file lookups and one Python bug diagnosis. Both tiers used `openai/gpt-6.2-sol` (`fast: low`, `deep: high`).

| Metric (3 batches / 9 subagents per arm) | `stock` (`default`, all `high`) | `switchyard-cohort` (`fast: low`, `deep: high`) | Delta |
| --- | ---: | ---: | ---: |
| Batches / tasks routed by Jev | 0 / 0 | **3/3 batches, 9/9 tasks** (0 Jev errors, 9 observations, 2 routes tracked) | Observed |
| Subagent wire efforts (attempts) | `high: 19` | **`low: 19, high: 2`** | Observed |
| Fact recall | 8/9 (88.9%) | **8/9 (88.9%)** | Tied |
| Wall time (median / total) | 19,137.4 ms / **53.1 s** | **15,800.7 ms (−17.4%)** / 61.4 s (+15.6%) | Mixed |
| Combined tokens (parent + subagents) | **80,895** (49 reasoning) | 81,384 (71 reasoning) | +0.6% |

Retry-free batches were faster (`cohort.0`: `20.5 → 15.8 s`, **−22.9%**; `cohort.2`: `19.1 → 15.3 s`, **−20.0%**), while `cohort.1` hit three upstream provider retries (`13.5 → 30.3 s`; 21 child attempts for 18 completed calls vs. 19/18 on stock). Same-model effort tiers saved no tokens on short file lookups; heterogeneous fast vs. deep models remain untested here.

### Phase 4C: Speculative verification (`speculative`, 12 turns across 6 isolated 2-turn sessions)

Each session fixed a synthetic off-by-one bug in `calc.py` on Turn 0 and ran `python3 test_calc.py` (`2.5 s` synthetic sleep) via `terminal` on Turn 1.

- **Initial live run (`0.8 s` background Jev deadline):** `1/3` cache hits (`33.3%`), `2` Jev timeout errors on cold OpenRouter TLS handshakes; `terminal_ms_sum` dropped `7,839 → 5,213 ms` (−33.5%) and total wall time `45.7 → 43.4 s` (−5.1%).
- **Verification re-run (`4.0 s` off-critical-path background Jev deadline):**

| Metric (3 isolated 2-turn sessions / 6 turns per arm) | `stock` | `switchyard-speculative` (`4.0 s` bg deadline) | Delta |
| --- | ---: | ---: | ---: |
| Cache hits / misses (`hit_rate`) | 0 / 0 | **3 / 0 (100.0%)** (`0` Jev errors, `6/6` bg runs) | Observed |
| `terminal` duration (median / sum) | 2,796.0 ms / 9,190 ms | **9.0 ms (−99.7%) / 24 ms (−99.7%)** | **−9,166 ms** |
| Verify-turn (`t1`) wall time (median / sum) | 11,185.1 ms / 30.9 s | **5,891.0 ms (−47.3%) / 17.0 s (−45.1%)** | **−13.9 s** |
| All-turn wall time (median / sum) | 9,294.9 ms / **56.0 s** | **7,337.6 ms (−21.1%)** / 64.8 s (+15.7%) | Mixed sum |
| Total tokens (sum) | 64,944 | 65,235 | +0.45% |
| `calc_pass_rate` / fact recall | 100% / 3/3 | **100% / 3/3** | Tied |

All-turn sum wall time on `switchyard-speculative` included a single `32.6 s` upstream provider latency spike on `speculative.0.t0` (unrelated to verification); all three verification turns (`t1`) ran faster than stock (`8.0 s`, `5.9 s`, `3.1 s` vs. `13.6 s`, `11.2 s`, `6.1 s`).

### Warm-cache `>=16K` adaptive reasoning effort ABBA (`effort-warm`, 16 turns)

Four 4-turn sessions ran in balanced `A-B-B-A` order after loading a ~73 KB (~18K-token) public synthetic API spec (`api_spec.md`) via `read_file` on Turn 0 (`effort-on` started at `low` on Turns 0–1, escalated monotonically `low → high` on Turn 2's root-cause task, and held `high` on Turn 3 via `warm_cache_latched`).

| Metric (ABBA median across 2 blocks/arm) | `effort-off` (`high` all turns) | `effort-on` (`low` T0–T1 → `high` T2–T3) | Delta | ABBA gate |
| --- | ---: | ---: | ---: | --- |
| Cache-read ratio | **0.7969** | 0.7355 | **−6.14 pp** | **Fail** (`on >= off - 0.05`) |
| Total tokens / block | **210,223.5** | 266,418.5 | **+26.7%** | **Fail** (`on <= off * 1.0`) |
| Wall time / block | **42,407.4 ms** | 51,902.35 ms | **+22.4%** | **Fail** (`on <= off * 1.1`) |
| Reasoning tokens / block | **350.5** | 584.5 | +66.8% | — |
| Main API calls / `search_files` (2 blocks) | **18 / 2** | 22 / 8 | +22.2% / 4× | — |
| `warm_cache_latched` holds / downward drops | 0 / 0 | **18 (`9 + 9`) / 0** | Latch fired | Observed |
| Fact recall | 14/14 (100%) | 14/14 (100%) | Tied | — |

**Honest conclusion:** `PR #268`'s warm-cache latch prevented every downward drop as designed, but on `openai/gpt-6.2-sol`, **even a single monotonic upward `low → high` transition invalidated the ~22K-token prompt cache** (`3,191.5 ms` median transition call latency, consistent `−6.14 pp` cache-read drop in both B blocks: `0.736` and `0.735` vs. `0.781` and `0.813` on A), and `effort-on` also issued more `search_files` follow-ups (`8` vs. `2`). Adaptive reasoning effort therefore remains **opt-in (`default: false`)**.

### Phase 4 provenance and reproduction

| Field | Value |
| --- | --- |
| Plugin source hash | `4afb64ac88c3…` (`3605e39`, used for `effort-warm`, `projection`, `cohort`, initial `speculative`); `b021e90d9bd7…` ([`62b9915`](https://github.com/bgrablin/hermes-switchyard/commit/62b99155b0cf37894426ca8ee848bf91e412ff69), `4.0 s` speculative background deadline fix) |
| Harness SHA-256 (`phase4_ab.py`) | `4ea5f874196b…` (`effort-warm`, `projection`); `717d01c77121…` (`cohort`, `speculative` after inline-join & Responses-API `tool_messages` fixes) |
| Host & models | Hermes Agent `v1.0.0`, Python `3.14.9`, provider `nous` (`openai/gpt-6.2-sol`, `reasoning_effort: high`), Jev via OpenRouter (`typesafe/jev-1.13`) |
| Boundaries | Public synthetic fixtures only; single-model main agent (`openai/gpt-6.2-sol`); small sample sizes (`n = 3–4` tasks per suite); `cohort` tested same-model effort tiers rather than heterogeneous models; `speculative` used a synthetic `2.5 s` test sleep. |

```text
# Offline dry-run check (no network or model calls)
python3 evaluation/benchmark/phase4_ab.py --suite all --dry-run

# Live Phase 4 suites (billed model + hosted Jev requests)
python3 evaluation/benchmark/phase4_ab.py --suite effort-warm --live --public-synthetic-ack --max-turns 16 --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
python3 evaluation/benchmark/phase4_ab.py --suite projection  --live --public-synthetic-ack --max-turns 24 --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
python3 evaluation/benchmark/phase4_ab.py --suite cohort      --live --public-synthetic-ack --max-turns 6  --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
python3 evaluation/benchmark/phase4_ab.py --suite speculative --live --public-synthetic-ack --max-turns 12 --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
```

## Phase 5 & real-Hermes v1.0.0 contract live A/B results

On December 9, 2026, Switchyard ran **215 additional live whole-turn Hermes Agent v1.0.0 turns** — **91 Phase 5 turns** across `evaluation/benchmark/phase5_ab.py` (`27` `skill-staging`, `20` `cache-compaction`, `32` `projection-real` across two `16`-turn runs, and `12` `speculative-v4a`) plus **124 `fcb5145` re-measurement turns** across `evaluation/benchmark/native_ab.py` and `evaluation/benchmark/phase4_ab.py` (`44` `scaled-247`, `38` `large-72`, `6` heterogeneous 4B parent turns + `18` subagents, `24` hardened 4A projection, and `12` hardened 4C speculative) — with `0` turn errors and `100%` complete token/cache usage (provider `nous` / model `openai/gpt-6.2-sol`, `reasoning_effort: high`, Jev via OpenRouter `typesafe/jev-1.13`). These measurements tested the hardened real-Hermes `v1.0.0` contracts (double-underscore `mcp__<server>__<tool>` names, native `data.web` search envelopes, V4A `patch` edits, omitted `workdir` resolution, Hermes `finalize_foreground_result`, `expose_operations_skill: false`, heterogeneous `delegate_task` tiers, post-turn predictive skill staging, and cache-phase-locked compaction) and established which features earn **on by default** promotion.

### Phase 5A: Predictive skill staging (`skill-staging`, 27 turns across 9 multi-turn `large-72` sessions)

Three 3-turn sessions per arm over the frozen 72-skill catalog (`skills.index_desc_limit: 60`, `6.0 s` idle window between turns outside `wall_ms`), comparing stock Hermes, blocking Switchyard (`descriptions`), and off-critical-path staged Switchyard (`predictive_skill_staging: true`).

| Arm (`skill-staging`, 9 turns / arm) | Skill accuracy | Main API calls | Total tokens (sum / median) | Wall time (total / median) | `skill_view` calls | Preload / refetch |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `stock` (`stock@60`) | 9/9 (100%) | 18 | 98,825 / 10,879.0 | 143.3 s / 11,788.7 ms | 26 | 0.0% / — |
| `switchyard-descriptions` (blocking) | 9/9 (100%) | 15 (−16.7%) | 84,726 (−14.3%) / 9,402.0 | 155.1 s (+8.3%) / 13,507.2 ms | 13 (−50.0%) | 100% / 33.3% |
| **`switchyard-staged` (5A)** | **9/9 (100%)** | **11 (−38.9%)** | **57,095 (−42.2%) / 5,549.0 (−49.0%)** | **104.6 s (−27.0%) / 11,383.7 ms (−3.4%)** | **3 (−88.5%)** | **100% / 0.0%** |

`switchyard-staged` beat both stock Hermes (**−42.2% total tokens**, **−49.0% median tokens**, **−27.0% wall time**, **−38.9% API calls**) and blocking Switchyard (**−32.6% tokens**, **−32.5% wall time**), recording `9` stage jobs, `9` fingerprint jobs, `36` cached skill facets, `4` shortlist hits, `2` pivot fallbacks, `0` Jev errors, and `0.0%` refetch rate.

### Phase 5B: Cache-phase-locked compaction (`cache-compaction`, 20 turns at shared 104K window)

Two 5-turn sessions per arm read a ~73 KB synthetic API spec followed by three ~53 KB structured logs (`log_1.txt`–`log_3.txt`) and answered a 5-fact recall turn without re-reading. Both arms shared the identical Hermes `v1.0.0` budget (`context_length: 104,000`, `threshold_tokens: 78,000`; `switchyard-cache-locked` hard ceiling `91,520`).

| Arm (`cache-compaction`, 10 turns / arm) | Compactions | Warm deferrals | Cache-read ratio (mean / Turn 4) | Warm requests (`>=16K`) | Wall time (total / median) | Fact recall |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `stock` (`compressor`) | 2 | — | 67.77% / 92.26% | 12 | 95.5 s / 7,942.1 ms | 18/18 (100%) |
| **`switchyard-cache-locked`** | **0** | **12** | **80.40% (+12.63 pp) / 97.72%** | **16** | **74.4 s (−22.1%) / 7,066.6 ms (−11.0%)** | **18/18 (100%)** |

On Turn 3, crossing `78,000` tokens caused stock `compressor` to compact mid-session on both sessions (adding auxiliary summarizer latency and lowering Turn 3 cache-read ratio to `71.2%` and Turn 4 cache read to `23.2K`), whereas `switchyard-cache-locked` deferred compaction while the prompt cache remained warm (`88.8%` cache-read ratio on Turn 3 and `97.7%` on Turn 4, `5` background Jev metadata calls / `6` blocks scored / `1` Jev error). **Trade-off disclosure:** deferring compaction kept the full ~85.6K warm transcript on Turns 3–4 (`1,047,198` total tokens including cached reads vs. `634,335` stock; `20` vs. `18` API calls because the model ran 2 extra `search_files` calls on Turn 3), while uncached prompt input stayed flat (`205,071` vs. `204,166`, `+0.4%`) and stock paid 2 unbilled-in-main-usage auxiliary summarizer calls plus `+21.1 s` of wall time. Cold-phase extractive compaction (`65%–75%`) is verified in unit tests and remains unmeasured live.

### Phase 5C: Real-Hermes MCP & `data.web` field projection (`projection-real`, 16 turns/run, two live runs)

Four 2-turn sessions per arm called benchmark-registered Hermes `v1.0.0` MCP-named tools returning public synthetic fixtures (`mcp__github__list_issues`, ~42 KB per repo, including a 2-repo multi-call turn testing P2 single-flight memoization; and `mcp__docs__search_docs` returning Hermes' native `{"success": true, "data": {"web": [...]}}` ~36 KB envelope) dispatched through Hermes' deferred `tool_call` bridge (`450 ms` simulated tool delay).

| Run & arm (`projection-real`, 8 turns / 16 API calls) | Fact recall | Total tokens (sum / median) | Wall time (total / median) | Hits / saved bytes / archives | Jev calls / errors |
| --- | ---: | ---: | ---: | ---: | ---: |
| Run 1 — `stock` | 13/13 (100%) | 162,338 / 18,582.5 | 55.6 s / 6,021.7 ms | 0 / 0 B / 0 | 0 / 0 |
| Run 1 — **`switchyard-projection`** | **13/13 (100%)** | **94,230 (−42.0%) / 11,617.5 (−37.5%)** | **43.4 s (−21.9%) / 4,956.1 ms (−17.7%)** | *(pre-counter harness)* | *(0 errors)* |
| Run 2 — `stock` | 12/13 (92.3%) | 162,321 / 18,579.5 | 57.6 s / 6,097.5 ms | 0 / 0 B / 0 | 0 / 0 |
| Run 2 — **`switchyard-projection`** | **13/13 (100%)** | **81,936 (−49.5%) / 9,349.0 (−49.7%)** | **49.7 s (−13.6%) / 5,620.0 ms (−7.8%)** | **4/5 (`3/3` GitHub, `1/2` Docs) / 122,180 B / 4** | **4 / 0** |

In Run 2, `mcp__github__list_issues` projected `3/3` calls (`122,409 → 13,699` chars, **−88.8%** payload bytes), `mcp__docs__search_docs` projected `1/2` calls (`12,426` bytes saved), `4` Jev calls covered `5` eligible tool calls (`0` errors, verifying P2 single-flight memoization on `gh-multi`), `4/4` private local full-result archives were verified on disk, and `0` bytes of tool arguments or tool results left the host. *(Hardened Phase 4A `github_list_issues` re-verification at `fcb5145`, 24 turns across 3 arms, similarly cut tokens **−42.2%**, `141,762 → 81,892`, with tied `10/10` recall.)*

### Phase 5C: Speculative verification with V4A `patch`, omitted `workdir`, and Hermes finalizer (`speculative-v4a`, 12 turns)

Three isolated 2-turn sessions per arm fixed `calc.py` with V4A `patch`, also edited an unrelated doc (`NOTES.md`, verifying non-input edits do not cancel in-flight runs), ran an interleaved approved lint recipe (`python3 check_style.py`) without `workdir`, then ran `python3 test_calc.py` (`2.5 s` synthetic sleep) without `workdir` on Turn 1. Reused results passed Hermes pre-dispatch authorization and Hermes' `finalize_foreground_result`.

| Metric (3 isolated 2-turn sessions / 6 turns per arm) | `stock` | `switchyard-speculative` (`finalizer: hermes`, `workdir` omitted) | Delta |
| --- | ---: | ---: | ---: |
| Cache hits / misses (`hit_rate`) | 0 / 0 | **6 / 0 (100.0%)** (`3` `calc.py` edits seen, `3` `NOTES.md` edits ignored, `3` Jev calls, `0` errors, `0` policy fallthroughs) | **6/6 hits** |
| `terminal` duration (sum / median) | 7,979 ms / 1,331.0 ms | **71 ms (−99.1%) / 10.5 ms (−99.2%)** | **−7,908 ms** |
| All-turn wall time (sum / median) | 72.3 s / 12,555.3 ms | **70.5 s (−2.4%) / 12,258.6 ms (−2.4%)** | −1.8 s |
| Total tokens (sum / median) | 102,798 / 16,399.0 | **98,301 (−4.4%) / 16,381.0** | −4.4% |
| `calc_pass_rate` / fact recall | 100% / 3/3 | **100% / 3/3** | Tied |

*(Hardened Phase 4C `speculative` re-verification at `fcb5145`, 12 turns across 2 arms, also achieved `3/3 (100%)` hits, cutting `terminal` median `2,596 → 8.0 ms` (−99.7%), all-turn median wall time `8,168 → 5,973 ms` (−26.9%), and total wall time `47.5 → 41.2 s` (−13.3%).)*

### Post-`expose_operations_skill: false` & heterogeneous Phase 4B re-measurements (`fcb5145`)

- **`scaled-247` (`code` / `coding_context: focus`, 22 tasks, `expose_operations_skill: false`):** Eliminating ambient operations-skill loads turned `switchyard-descriptions@60` net positive vs. `stock@60`: total tokens `329,756 → 306,462` (**−7.1%**, −23,294), median tokens `15,365 → 15,180.5` (**−1.2%**), median wall `10,252 → 9,940 ms` (**−3.0%**), `skill_view` calls `67 → 44` (**−34.3%**), `0.0%` refetch (`0/13`), recall `20/22` vs. `21/22` (`clear_postgres_migration_001` selected `database-migrations`).
- **`large-72` single-turn (`general`, 19 tasks, `expose_operations_skill: false`):** Tied `17/19` recall, `0.0%` refetch (`0/12`), `skill_view` `48 → 40` (**−16.7%**), total tokens flat (`167,490 → 168,561`, `+0.6%`; 6 single-skill wins cut ~50% tokens, offset by one 4-call exploration outlier). Pairing automatic routing with `predictive_skill_staging: true` (`skill-staging` above) removes the blocking pre-LLM tax on multi-turn sessions.
- **Phase 4B heterogeneous cohort (`fast: anthropic/claude-haiku-5.5` low + `deep: openai/gpt-6.2-sol` high, 3 batches / 9 children):** Routed `3/3` batches (`9/9` observations, `0` Jev errors), offloading **89% (`16/18`)** of child calls to Haiku with **4.5×** higher subagent cache reads (`9,667 → 43,708`); median wall `16,690 → 16,260 ms` (**−2.6%**; warm batches `−14.6%` & `−11.8%`), total wall `51.6 → 55.3 s` (`+7.2%` due to cold Batch 0), recall `8/9` vs. `9/9`.

### Phase 5 provenance and reproduction

| Runs | Plugin source hash | Matching source | `phase5_ab.py` SHA-256 |
| --- | --- | --- | --- |
| `scaled-247`, `large-72`, heterogeneous 4B and hardened 4A/4C | `4bbb1a1d147c…` | [`fcb5145`](https://github.com/bgrablin/hermes-switchyard/commit/fcb514520ebd3df9bf8183cb951db23c03b96cc9) | Used `native_ab.py` and `phase4_ab.py` |
| `skill-staging`, `projection-real` run 1 | `5dafc4b8e1c1…` | [`56daa66`](https://github.com/bgrablin/hermes-switchyard/commit/56daa662d216f3d8912f3c3a3679aec57bf03d00) | `f3037178d577…` (skill staging) |
| `cache-compaction` | `e3e56a876307…` | [`12af66e`](https://github.com/bgrablin/hermes-switchyard/commit/12af66e394efcbcff44cc6f2032b57793934afbc) with `hermes_switchyard/host_compat.py` from [`56daa66`](https://github.com/bgrablin/hermes-switchyard/commit/56daa662d216f3d8912f3c3a3679aec57bf03d00) | `0ed59e0cdec2…` |
| `projection-real` run 2, `speculative-v4a` | `9abb1dc6f7b1…` | [`12af66e`](https://github.com/bgrablin/hermes-switchyard/commit/12af66e394efcbcff44cc6f2032b57793934afbc) | `dda3581d3524…` |

**Reconstructing the cache-compaction run.** The recorded hashes match an intermediate snapshot. Start with the files at [`12af66e`](https://github.com/bgrablin/hermes-switchyard/commit/12af66e394efcbcff44cc6f2032b57793934afbc) and substitute `hermes_switchyard/host_compat.py` from [`56daa66`](https://github.com/bgrablin/hermes-switchyard/commit/56daa662d216f3d8912f3c3a3679aec57bf03d00). The historical `native_ab.plugin_source_hash` then returns `e3e56a876307a34183c59be246bed41a5d85b34a2c0068527d9af09d35257d0c`.

The harness is hashed separately. In `evaluation/benchmark/phase5_ab.py` at `12af66e`, use the `LiveRunner.open_arm`, `close_arm`, `_verify_projection_hooks` and `suite_speculative_v4a` definitions from `56daa66`. With the original LF line endings, the resulting file has SHA-256 `0ed59e0cdec27bba97736873d3f3f696bd83bb24a5e3f1812ab2c0504c5f7c6f`.

| Field | Value |
| --- | --- |
| Host & models | Hermes Agent `v1.0.0`, Python `3.14.9`, provider `nous` (`openai/gpt-6.2-sol`, `reasoning_effort: high`; plus `anthropic/claude-haiku-5.5` on `4B` hetero), Jev via OpenRouter (`typesafe/jev-1.13`) |
| Boundaries | Public synthetic fixtures only; single main model (`openai/gpt-6.2-sol`); `cache-compaction` measured warm-cache deferral (`compression_count: 0` vs. `2`) and did not exercise cold-phase extractive compaction live; `speculative-v4a` used a `2.5 s` synthetic test sleep; `skill-staging` inserted a `6.0 s` inter-turn idle window outside `wall_ms`. |

```text
# Offline dry-run check (no network or model calls)
python3 evaluation/benchmark/phase5_ab.py --suite all --dry-run

# Live Phase 5 suites (billed model + hosted Jev requests)
python3 evaluation/benchmark/phase5_ab.py --suite skill-staging    --live --public-synthetic-ack --max-turns 27 --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
python3 evaluation/benchmark/phase5_ab.py --suite cache-compaction --live --public-synthetic-ack --max-turns 20 --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
python3 evaluation/benchmark/phase5_ab.py --suite projection-real  --live --public-synthetic-ack --max-turns 16 --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
python3 evaluation/benchmark/phase5_ab.py --suite speculative-v4a  --live --public-synthetic-ack --max-turns 12 --provider nous --model openai/gpt-6.2-sol --reasoning-effort high
```

## Observational example: single-profile `/switchyard wow` snapshot (non-comparative)

Separate from the controlled A/B suites above (**not a headline benchmark, single run, or comparative result**), here is a compact public-safe aggregate subset from one user-supplied partial retained profile `/switchyard wow` snapshot taken on December 15, 2026 (no control arm, different retained time spans across sources, no device/session/path details, and no raw captures):

| Retained `/switchyard wow` counter | Observed value | What the counter measures (and its boundary) |
| --- | ---: | --- |
| Field projection (`projection_hits` / `projection_errors`) | **44 / 527** trimmed (`0` errors) | Retained `projection-history.jsonl` evaluations with `outcome == "projected"` and `0` `miss_error` worker failures. |
| Local payload omitted (`projection_omitted_bytes`) | **145,637 bytes** | Exact local bytes omitted across the 44 trimmed tool outputs (`/switchyard wow` reports omitted bytes, not raw payload denominators); local payload reduction only, not proven billed token savings. |
| Verified skill preloads (`skills_loaded` / `observed_turns`) | **20 / 500** routing turns | Valid retained routing turns with verified `loaded` status (`500` is the `receipt-history.jsonl` retention cap, so history is partial). |
| Preload refetches (`skills_refetched`) | **0 / 20** observed | Observed preloaded turns where the model later called `skill_view` for the same preloaded skill. |
| Hosted abstentions (`hosted_abstentions` / `hosted_attempts`) | **412 / 449** hosted turns | Hosted routing turns that abstained; `183 / 412` had a later model `skill_view` load (`hosted_abstentions_then_loaded`). |
| Later loads outside shortlist (`loads_outside_shortlist`) | **82 / 86** comparable turns | Among the 86 later-load turns whose offered shortlist was completely recorded, turns where **at least one** later `skill_view` was outside the offered list (not necessarily every later load, and not proof preloading would have helped). |

**Boundaries of this snapshot:** These aggregates come from partial retained logs covering different time spans on one profile rather than a single run or controlled A/B test. Session costs, latencies, cache-hit or compaction attribution, token savings, and task quality are intentionally omitted and cannot be inferred from a local `wow` report ([WOW-LOCAL-REPORT.md](WOW-LOCAL-REPORT.md)).

## v0.6.2 measurements

On December 2, 2026, the four text benchmarks made 35 requests to OpenRouter `typesafe/jev-1.13` at Switchyard commit `e0444349dfb92f1e19b3ba1b5fcb420d77343ea3`. The total provider-reported cost was **$0.001762568**.

| Task | Comparison on the same cases | Live Switchyard | Median provider latency |
| --- | --- | --- | ---: |
| Single-skill pick | Lexical match picked 7/12 correctly | Picked 12/12 correctly. Both arms abstained on all 6 no-fit tasks. | 149.7 ms |
| Multi-skill pick | Single-pick API covered 0/5 required sets | Covered all 5 sets. Four selections matched exactly, and one included an extra skill. | 136.6 ms |
| Model recommendation | Cheapest eligible local candidate matched 3/3 | Matched 3/3 | 130.8 ms |
| Typed assessment | First listed answer was correct on 2/3 | Answered 3/3 correctly | 138.4 ms |

The selector used all 24 frozen cases. Multi-skill used its five required-set cases and reused the single-pick observations. For model routing and assessment, the earlier artifact retained scenario descriptions and outcomes. This run reconstructed the inputs from those descriptions before collection. Those six cases are smoke tests. Computer use and whole-session outcomes were outside this run.

At commit `a2a2ae327255131daeeb954087c1057caa21ca6a`, the automatic skill recommender ran in `local_only` and `off` modes on the 24 frozen selector tasks with the same 12-skill catalog. With routing off, all 24 turns were silent. With local routing on, it selected the expected skill in 5 of 12 single-skill cases, abstained on the other 7, and stayed silent on all 6 no-fit tasks. On 3 of the 5 required-set tasks, it selected one of the required skills. It abstained on the other 2 and on the ambiguous task. Both arms ran without a provider call. The earlier three-task automatic-routing smoke used different inputs.

### Full-catalog automatic routing (#224)

At commit `69c436819f8ab63bc3cd12b5e1887539e5f91426`, OpenRouter Jev 1.13 received all 72 synthetic skill names on each of four requests. The router used its default selection thresholds. The expected skill was present in all three positive cases. Jev ranked a different skill first each time, and the router abstained on all three. It also correctly abstained on the no-fit control. Total provider-reported cost was **$0.000551460**.

| Public task | Expected skill | Highest-ranked skill | Router action |
| --- | --- | --- | --- |
| File or update an issue | `github` | `issue-triage` | Abstained |
| Update a plugin across profiles | `hermes-plugin-configuration` | `hermes-profiles` | Abstained |
| Explain the default slash commands | `hermes-agent` | `api-reference` | Abstained |
| Explain why a shadow changes length | None | `literature-review` | Abstained |

This run reproduces the missed selections on public paraphrases using a names-only catalog. The reporter's original catalog and an earlier Switchyard version were outside the measurement. [Issue #224](https://github.com/bgrablin/hermes-switchyard/issues/224)

#### Follow-up diagnosis and live paired validation (#224)

On the three frozen #224 examples, none of the names-only approaches tested selected all three expected skills.

- Jev 1.13 ranked the expected skill in its top 3 on all three cases (`github` #2 behind `issue-triage`, `hermes-plugin-configuration` #2 behind `hermes-profiles`, `hermes-agent` #3 behind `api-reference` and `hermes-skills`).
- Neither a cleaner names-only ballot with `__jev_none_of_these__`, nor an oracle-narrowed stage-2 recheck of only those 2–3 bare-name finalists, nor 72 independent `noul` questions resolves all three cases without descriptions.
- Lowering the `0.80` gates on names-only ballots is unsafe: wrong top-1 `issue-triage` (`0.69`, runner-up `0.31`, `needs_skill=0.82`) outscored valid top-1 `git-change-preparation` (`0.60`, runner-up `0.35`, `needs_skill=0.91`).
- The default `automatic_skill_hosted_detail=names` privacy boundary stays unchanged. Two general routing fixes were implemented instead: omitting redundant `"description": name` duplicates in `state["skills"]` for names-only direct requests (`hermes_switchyard/routing.py`), and adding local-description stage-2 finalist nomination (strictly bounded by `automatic_skill_recheck_top_k`, stage 1 still names-only, early-stop unchanged) plus accurate single-partition early-stop wording for opt-in `descriptions` and `excerpt` modes (`hermes_switchyard/two_stage_routing.py`).

On December 2, 2026, validation of the routing changes in `bd84b3a` ran against OpenRouter `typesafe/jev-1.13` (resolving to `typesafe/jev-1.13-20260917`) across four frozen public synthetic evaluations (**249 validation requests**, total provider-reported cost **$0.025310040**; separate diagnostic probes added 47 requests / **$0.00540**):

| Frozen 72-skill suite & arm | Positives hit | Positives abstained | Positives wrong | No-fit FP | Ambiguous abstained | Requests | Provider cost | Median latency |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `two_stage/fixtures.json` (18 pos, 16 no-fit incl. 4 name traps) — `names` (patched) | 8/18 | 10/18 | 0/18 | 0/16 (0/4 traps) | n/a | 33 | $0.004588500 | 162.6 ms |
| `two_stage/fixtures.json` — opt-in `descriptions` (unmodified `f213672`) | 15/18 | 3/18 | 0/18 | 0/16 (0/4 traps) | n/a | 48 | $0.004976412 | 147.6 ms |
| `two_stage/fixtures.json` — opt-in `descriptions` (patched, local nomination) | **16/18** | **2/18** | **0/18** | **0/16** (0/4 traps) | n/a | 49 | $0.004999386 | 149.6 ms |
| `benchmark/fixtures.json` in 72 skills (12 single, 6 no-fit, 1 ambig) — `names` (patched) | 7/12 | 4/12 | 1/12 | 0/6 | 1/1 | 19 | $0.002040570 | 144.8 ms |
| `benchmark/fixtures.json` in 72 skills — opt-in `descriptions` (patched) | **11/12** | **0/12** | 1/12 | **0/6** | 1/1 | 32 | $0.002374596 | 139.9 ms |
| `full_catalog_cases.json` (3 bare-name pos, 1 no-fit, no descriptions) — `names` (patched) | 0/3 | 3/3 | 0/3 | 0/1 | n/a | 4 | $0.000424284 | — |
| Enriched 72-skill #224 + 8 frozen controls (3 #224 pos, 5 ctrl pos, 4 no-fit) — `names` (unmodified `f213672`) | 4/8 (0/3 #224, 4/5 ctrl) | 4/8 | 0/8 | 0/4 | n/a | 12 | $0.001654170 | 168.6 ms |
| Enriched 72-skill #224 + 8 frozen controls — `names` (patched) | 4/8 (0/3 #224, 4/5 ctrl) | 4/8 | 0/8 | 0/4 | n/a | 12 | $0.001272642 | 154.6 ms |
| Enriched 72-skill #224 + 8 frozen controls — opt-in `descriptions` (unmodified `f213672`) | **8/8** (3/3 #224, 5/5 ctrl) | **0/8** | **0/8** | **0/4** | n/a | 20 | $0.001484238 | 144.6 ms |
| Enriched 72-skill #224 + 8 frozen controls — opt-in `descriptions` (patched) | **8/8** (3/3 #224, 5/5 ctrl) | **0/8** | **0/8** | **0/4** | n/a | 20 | $0.001495242 | 140.7 ms |

**Key deltas and limits:**

- **Names-only token/cost reduction:** Removing duplicate `"description": name` from `state["skills"]` cut input tokens and provider-reported cost by **23.1%** across all three `names`-only evaluations (`full_catalog_cases.json`: `3,279–3,286` → `2,522–2,529` input tokens/request, **$0.000551460** → **$0.000424284**; 19-case selector suite: **$0.002652640** → **$0.002040570**; 12-case enriched #224 + controls suite: `39,385` → `30,301` input tokens, **$0.001654170** → **$0.001272642**), with identical accuracy and `0` no-fit false positives.
- **Default `names` vs opt-in `descriptions` on the enriched 72-skill #224 + controls suite:** With neutral local descriptions attached to all 72 names, default `names` egress still abstained on all 3 #224 positives plus `ctrl_ci_workflow` (`4/8` hits, `0/8` wrong, `0/4` no-fit FP across `no-fit`, slash punctuation, painted side profile, and ambiguous generic ticket). Opt-in `descriptions` recovered all 8 positives (`3/3` #224 + `5/5` independent controls at `0.98–1.00` confidence, `0/8` wrong) while early-stopping all 4 no-fits at stage 1 (`needs_skill` `0.03–0.27`, `0` descriptions sent).
- **Opt-in `descriptions` with local-description nomination:** In the 72-skill `benchmark/fixtures.json` suite, opt-in `descriptions` recovered all 4 names-only abstentions (`7/12` → `11/12`, `0/6` no-fit FP, all 6 no-fits early-stopped at stage 1 with 0 descriptions sent; the sole wrong pick was `clear_postgres_migration_001` matching added filler `database-migrations`, whose task does not name PostgreSQL). In the 72-skill `two_stage/fixtures.json` suite, local-description nomination rescued opaque skill `himalaya` (`p01`) from `no_stage1_candidate` to an exact hit (`15/18` → `16/18`, `0/16` no-fit FP, `0/4` adversarial trap FP). The remaining 2 misses (`p02` `himalaya`, `p05` `qmd`) stopped at stage-1 `needs_skill_early_stop` (`0.24` and `0.29 < 0.30`) because stage 1 sees bare names only.
- **Offline 403-skill simulation (non-claimable):** On `evaluation/two_stage/benchmark.py` (`FieldBoundOracle`, 18 positives / 16 no-fits across 403 skills), local-description nomination raised `two_stage_descriptions` hit rate from `11/18` (`0.6111`) to `15/18` (`0.8333`) and `two_stage_excerpt` from `13/18` (`0.7222`) to `18/18` (`1.0000`), with `0/16` false loads and `0` description bytes sent in `names` arms.
- **Remaining boundary:** All measurements use public synthetic fixtures and single-turn routing calls; whole-agent session outcomes and real private catalogs remain unmeasured, `issue-followup` still omits an explicit "GitHub" mention in its prompt (relying on `github`'s description covering filing/commenting on issues versus `issue-triage` categorizing/labeling), and default names-only routing still abstained on all three #224 examples.

## Historical scorecard through v0.6.1

**In plain words:**

- **Picking the right skill:** Jev chose correctly in **12 of 12** single-skill cases, against **7 of 12** for simple word matching. A decision took about **152 ms** at the median and cost roughly **$0.00006**.
- **Picking several skills for one task:** Jev covered **5 of 5** required sets. The single-pick tool covered none of them, as expected.
- **Model recommendations and typed checks:** Jev passed small smoke tests (3 of 3). These are too small to generalize.
- **Computer use:** there's no fair comparison against stock Hermes yet.
- **What this does *not* show:** that a whole Hermes session gets better. No scorecard row was re-collected for **0.6.1**: single-skill and multi-skill picking were last collected for **0.6.0**, and all other rows date from **0.5.0**.

The detailed tables, sources, and reproduction steps follow.

**Scorecard currency (0.6.1):** Although `0.6.1` changed scored features (`#227`/`#231` on `client.py` alias resolution on the selector's request path, plus `#232`–`#235` on automatic skill routing and effort), no scorecard row was re-collected for **0.6.1**. The single-skill (`jev_skill_select`) and multi-skill (`jev_skill_select_many`) rows were last collected for **0.6.0** against public commit `04786f3427625784a3568757a974b52009a63724` (#214) plus release-prep edits (`dd4477a` was an unpublished local `release/v0.6.0` prep commit containing release-prep edits only—version bumps and release notes, with no plugin code change—over `04786f3427625784a3568757a974b52009a63724`). Plugin code changed after that measurement (#215, plus 0.6.1 changes `#227`/`#231` and `#232`–`#235`), so the 0.6.1 plugin source hash differs from the measured one. The selector baseline used OpenRouter `typesafe/jev-1.13-20260917` (and the multi-skill artifact recorded `requested_model: typesafe/jev-1.13` via OpenRouter without a resolved slug); direct TypeSafe `jev-latest` resolving to `jev-1.14.0` and OpenRouter `typesafe/jev-1.14` are unmeasured. The other feature-battery rows below—model route, assess, automatic skill routing, and computer use—remain **0.5.0-only**: their feature-battery measurements were collected at `c8e6008c6314e182fd7b100a30efb384db542ee8`, and computer-use DOM was re-bound to tip-main commit `a8dae196b0b9892eeb627829d97363ec3d4bb9c9` after #57+#58. Those rows were **not re-collected for 0.5.1 through 0.6.1**. Comparison arms vary by row. Human-readable benefits first. Hashes and reproduce steps are under [Proof](#proof). This page does not claim whole-agent improvement.

## Per-feature scorecard

| Feature | What this row measures | Comparison arm | Measured arm | Latency / cost (measured) | Fair A/B? |
| --- | --- | ---: | ---: | --- | --- |
| Skill pick | One right specialist skill for a task (`jev_skill_select`; refreshed for 0.6.0) | Lexical: 7/12 | **12/12** | p50 **151.7 ms**, p95 **216.6 ms**; **~$0.000055**/decision | Yes — frozen 24-task lexical vs live Jev |
| Multi-skill pick | Finish a task that needs several skills (`jev_skill_select_many`; refreshed for 0.6.0) | One-skill API (`jev_skill_select`): 0/5 sets | **5/5** sets (mean coverage 1.0) | p50 **154 ms**, p95 **338 ms**; **$0.000347** for 5 | Yes — same 5 frozen multi-skill tasks; comparison arm is still a Switchyard API |
| Model route | Recommend a model + auditable receipt (`jev_model_route`); ships in 0.5.0 | no Switchyard recommendation | **3/3** recommend; `applied: false` (Hermes does not switch yet) | p50 **164 ms**; **$0.000067** for 3 | Partial — agrees with code-owned local filter; not a Hermes auto-picker |
| Assess | Small typed multiple-choice check (`jev_assess`) | First-option baseline: 2/3 | **3/3** | p50 **212 ms**; **$0.000040** for 3 | Weak baseline only (n=3 smoke) |
| Automatic skill routing | Pre-model skill hint, local match on vs off | silent when off | 1/2 needed; no-fit stays silent | ~1–2 ms local | Yes for hook on/off; not whole-agent |
| Computer use | Browser/desktop goal progress (`jev_computer_use` DOM) | stock A/B **pending** Session-1 GUI | Felidae: 1 click; local `url_contains` ok; **`goal_verified: false`** (dual-gate) | Jev **365 ms**; ~**$0.00021** | **Unavailable** — stock Session-1 GUI arm pending; do not treat Switchyard-only as A/B |

Rows kept off the install scorecard: **needed-skill failures 11→5** is reported within the refreshed selector benchmark; **false skill suggestions 0→0** is a no-delta safety check. The model-route, assess, automatic-routing, and computer-use measurements in the feature battery are historical **0.5.0-only** evidence. Hermes does not apply the model-route recommendation in that feature-battery measurement (`applied: false`).

## Skill select (frozen 24-task live value bench)

**Plain English:** Jev got **12 of 12** single-skill decisions right. The local word matcher got **7 of 12**. On positive-skill tasks, Jev missed **5/18** (lexical: **11/18**) and abstained **4/18** times (lexical: **7/18**). No-fit false positives were **0/6 for both arms**. Required-set and ambiguous cases remain separate measures; one-skill pick is not a multi-skill set-completion test.

| Metric | Local lexical | Live Switchyard | Paired change |
| --- | ---: | ---: | ---: |
| Strict single-skill top-1 | 7/12 (58.33%) | 12/12 (100.00%) | +41.67 pp |
| Failed to pick a needed skill | 11/18 (61.11%) | 5/18 (27.78%) | −33.33 pp |
| Positive abstentions | 7/18 (38.89%) | 4/18 (22.22%) | −16.67 pp |
| No-fit false positives | 0/6 (0.00%) | 0/6 (0.00%) | no change |
| Candidate coverage | 18/18 | 18/18 | no change |
| Ambiguous accepted | 0/1 | 1/1 | +1 case |

Observed Switchyard provider timing/usage (claimable; every case has a live receipt):

- Provider p50: **151.7 ms** · p95: **216.6 ms**
- Total provider time: **3,981.4 ms** · wall: **3,988.69 ms**
- Tokens: **31,212** in / **3,972** out
- Jev PAYG: **$0.0013109** for 24 cases (~**$0.000055**/decision)

**Interpretation:** live Switchyard improves strict single-skill selection and reduces times a needed skill was missed versus the local lexical fallback without raising no-fit false positives. Multi-skill tasks are measured under [`jev_skill_select_many`](#multi-skill-jev_skill_select_many), not by scoring one-skill pick on set completion.

The dataset hash is unchanged from the historical public freeze (`97a7702c…`). The plugin and collector hashes in [Proof](#proof) bind this 0.6.0 selector measurement to public commit `04786f3427625784a3568757a974b52009a63724` plus release-prep edits (unpublished local prep commit `dd4477a`, no plugin code change). The 0.6.1 plugin hash differs from the one below: after the measurement, #215 changed the approval gate code (`hermes_switchyard/approval_review.py`) and operations skill body, and 0.6.1 added `#227`/`#231` (`hermes_switchyard/client.py` alias resolution, on the selector's request path) and `#232`–`#235`. Direct TypeSafe `jev-latest` (`jev-1.14.0`) and OpenRouter `typesafe/jev-1.14` have not been measured against the `typesafe/jev-1.13-20260917` baseline. These rows were not re-collected for 0.6.1.

## Multi-skill (`jev_skill_select_many`)

Same **5** frozen required-set tasks as the selector bench, last measured for **0.6.0** on public commit `04786f3427625784a3568757a974b52009a63724` plus release-prep edits (local prep `dd4477a`, no plugin code change; not re-collected for **0.6.1**). The comparison arm is the `jev_skill_select` result for the same 5 tasks in the 24-task selector run, so it needs no extra provider calls.

| Arm | Multi-skill sets complete | Mean coverage | p50 latency | Total cost |
| --- | ---: | ---: | ---: | ---: |
| Comparison: one-skill API (`jev_skill_select`, still Switchyard) | **0/5** | 0.10 | 194 ms | $0.000273 |
| Measured: `jev_skill_select_many` | **5/5** | **1.00** | **154 ms** | $0.000347 |

**Interpretation:** when a task needs several skills together, `select_many` completes the set (**5/5**). One-skill pick is the wrong tool for that job (**0/5** on the same tasks) — that contrast is why this row exists, not a claim that one-skill pick will ever score set completion.

A first live run on the same commit selected the same sets for every task. That run did not record timing or cost, so the table shows the second run.

## Model pick (`jev_model_route`)

Three public-synthetic routing tasks (terminal / web / vision) with an explicit approved candidate set.

| Arm | Correct | Notes |
| --- | ---: | --- |
| Without: local cheapest-qualified filter | 3/3 | Code-owned metadata filter; ~0.01 ms; no provider call |
| With: `route_model` + Jev capability fit | 3/3 | p50 **164 ms**; **$0.000067** total |
| `recommend_model_route` adapter receipt | selected/abstain varies by registry shape | **`applied: false`** always on this Hermes generation |

**Caveat:** when candidate metadata already encodes cost and capabilities completely, the local filter and Jev agree. This microbench does **not** show Jev beating Hermes’ default model picker (that picker was not the without arm). The install value is an auditable recommendation that will not silently change the active model (`applied: false` until an apply seam exists).

## Assess (`jev_assess`)

Tiny typed Choice smoke (n=3: sky color, 2+2, Earth-is-planet).

| Arm | Correct | p50 latency | Total cost |
| --- | ---: | ---: | ---: |
| Without: first-criteria baseline | 2/3 | n/a | $0 |
| With: live Jev Choice | **3/3** | **212 ms** | $0.000040 |

**Caveat:** weak without baseline; shows the tool answers, not that assess beats every alternative model.

## Automatic skill routing

Install-default path: `AutomaticSkillRecommender` **`local_only`** vs **`off`** on three public tasks (docker, postgres, no-fit). No hosted Jev.

| Arm | Behavior |
| --- | --- |
| Without (`off`) | Always silent (3/3) — never invents a skill |
| With (`local_only`) | docker matched; postgres abstained; no-fit stayed silent (1/2 positives) |

**Caveat:** not a counterbalanced Hermes-session outcome study. Hosted `hosted_sanitized` + `load` adoption additionally needs acknowledgement and a host `turn_egress_policy` allow envelope.

## Computer use (`jev_computer_use`)

### Switchyard DOM (re-measured on tip-main dual-gate)

Public Cat → Felidae Wikipedia race via `run_browser_goal` on tip-main `a8dae19` (includes [PR #57](https://github.com/bgrablin/hermes-switchyard/pull/57) dual-gate + #58).

| Field | Value |
| --- | --- |
| tip | `a8dae19` (`origin/main`) |
| status | `completion_candidate` |
| clicks / Jev requests | 1 / 1 |
| Jev latency | **365.0 ms** |
| operation elapsed | **2232.0 ms** |
| Jev cost | ~**$0.00021** |
| `computer_use_dispatches` | **0** (DOM path; no Hermes `computer_use` between clicks) |
| `goal_verified` / `verified` | **false** / **false** |
| `verification_owner` | `coordinator` |
| `completion_source` | `local_predicate` |
| completion predicate | `url_contains: Felidae` satisfied locally |
| dual-gate note | Local-predicate early-stop does **not** self-certify. Dual-gate requires Hermes `DONE` (`provider_decision`) **and** a satisfied local condition → `verification_owner: hermes_and_url`. |

### Stock Hermes `computer_use` A/B

**Pending** a fair Session-1 interactive GUI run of stock Hermes `computer_use` on the same Cat→Felidae public goal. Do not invent a latency/cost delta. Fair A/B is **unavailable** until that stock arm runs. Switchyard DOM arm above is measured with **`goal_verified: false`** under dual-gate.

### Windows headed operator notes (qualitative + short-race receipt)

A concurrent Windows validation (Hermes 0.21.x) showed `jev_computer_use` callable when toolsets are pinned. Short Cat → Felidae race recorded in the feature battery: **1 click**, final URL Felidae, status `completion_candidate`, **`goal_verified: false`** / **`verified: false`** (do not conflate with the Linux tip-main DOM receipt above). Pinning only `computer_use` without `hermes_switchyard` produced `Unknown toolsets: hermes_switchyard`. A longer scenic Pizza → United Nations race was operator-observed to run many clicks then stall before UN; that long-race receipt was **not** retained on this metrics box, so it is **not** hash-bound here.

## Proof

### Live selector value report (0.6.0: `04786f3` + release-prep edits, local prep `dd4477a`)

| Field | Value |
| --- | --- |
| Report hash | `33fdf9abc371109505df813663c8bcd6ad691f43dee651c3ecf45af898194cfd` |
| Plugin source hash | `350abb3f31f162fc53fa352cc051ab989de4ec53f866a83c38dbd8194cff8495` |
| Collector source hash | `f9027bc10c214ba744a1aecaeeb388a00cef28c08e0c1ba410ade4c9d539d07b` |
| Dataset hash | `97a7702c0fa0474a8b13e8b018f4a1c86d4b9f84cbe5cba4c5d7122df73b6c28` |
| Catalog hash | `d16e9d6e2c6850b9624083f7102004bea3ba9f6b3c0db8dd51988b544df8c070` |
| Report source hash | `0a83cac98482aaded5ae87dc707bdb97236c99f8e3dabcbaf31d8721cc20f466` |
| Jev model | `typesafe/jev-1.13-20260917` via OpenRouter |
| Provider calls | 24; report status `ok` |

The v0.6.0 multi-skill test used five calls to `routing.select_skills` with the same frozen 12-skill catalog, default threshold and provider as the single-skill test. The older v0.5.0 feature measurements used `c8e6008` for the selector and `a8dae19` for the DOM run.

### Reproduce selector value report

```text
python3 evaluation/benchmark/collect_switchyard.py \
  --live \
  --public-synthetic-ack \
  --max-requests 24 \
  --plugin-path . \
  --output switchyard.records.json

PYTHONPATH=evaluation/benchmark:. python3 evaluation/benchmark/value_report.py \
  --plugin-path . \
  --switchyard-input switchyard.records.json \
  --public-synthetic-ack \
  --max-requests 24 \
  --output value-report.json
```

The report refuses partial case sets, missing acknowledgement, dataset/catalog/source mismatches, failed provider rows, simulated rows, missing provider timing, or request-cap violations. Keep generated reports local. Publish summary findings in this document.

## Boundaries

- Selector and feature microbenches are not proof of whole-agent task improvement.
- The lexical / first-option / local-filter arms are deterministic local baselines, not competing hosted models (except where noted).
- Strict top-1, multi-skill, no-fit, ambiguity, model-route, assess, automatic, and computer-use metrics stay separate. No aggregate “awesomeness score.”
- Provider confidence is uncalibrated and is not correctness probability.
- Dual-gate: `goal_verified` / `verified` are **true** only when Hermes agreed `DONE` (`completion_source: provider_decision`) **and** a local completion condition is satisfied (`verification_owner: hermes_and_url`). A `local_predicate` early-stop may still be `completion_candidate` but keeps both flags **false**. Provider `DONE` without a satisfied condition stays unverified (`verification_owner: coordinator`).
- Results bind to the hashes above. Re-run when plugin source hash drifts.
