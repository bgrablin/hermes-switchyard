# Hermes Switchyard benchmark results

## v0.6.2 measurements

On December 2, 2026, the four text benchmarks made 35 requests to OpenRouter `typesafe/jev-1.13` at Switchyard commit `e0444349dfb92f1e19b3ba1b5fcb420d77343ea3`. The total provider-reported cost was **$0.001762568**.

| Task | Comparison on the same cases | Live Switchyard | Median provider latency |
| --- | --- | --- | ---: |
| Single-skill pick | Lexical match picked 7/12 correctly | Picked 12/12 correctly. Both arms abstained on all 6 no-fit tasks. | 149.7 ms |
| Multi-skill pick | Single-pick API covered 0/5 required sets | Covered all 5 sets. Four selections matched exactly, and one included an extra skill. | 136.6 ms |
| Model recommendation | Cheapest eligible local candidate matched 3/3 | Matched 3/3 | 130.8 ms |
| Typed assessment | First listed answer was correct on 2/3 | Answered 3/3 correctly | 138.4 ms |

The selector used all 24 frozen cases. Multi-skill used its five required-set cases and reused the single-pick observations. For model routing and assessment, the earlier artifact retained scenario descriptions and outcomes. This run reconstructed the inputs before collection and records them with the results. Those six cases are smoke tests. Computer use and whole-session outcomes were outside this run. [Selector report](benchmarks/live-selector-e044434.json) · [Supplemental cases, selections and costs](benchmarks/text-scorecard-e044434.json)

At commit `a2a2ae327255131daeeb954087c1057caa21ca6a`, the automatic skill recommender ran in `local_only` and `off` modes on the 24 frozen selector tasks with the same 12-skill catalog. With routing off, all 24 turns were silent. With local routing on, it selected the expected skill in 5 of 12 single-skill cases, abstained on the other 7, and stayed silent on all 6 no-fit tasks. On 3 of the 5 required-set tasks, it selected one of the required skills. It abstained on the other 2 and on the ambiguous task. Both arms ran without a provider call. The earlier three-task automatic-routing smoke used different inputs. [Per-case results](benchmarks/automatic-routing-a2a2ae3.json)

### Full-catalog automatic routing (#224)

At commit `69c436819f8ab63bc3cd12b5e1887539e5f91426`, OpenRouter Jev 1.13 received all 72 synthetic skill names on each of four requests. The router used its default selection thresholds. The expected skill was present in all three positive cases. Jev ranked a different skill first each time, and the router abstained on all three. It also correctly abstained on the no-fit control. Total provider-reported cost was **$0.000551460**. [Per-case rankings, gate reasons and usage](benchmarks/full-catalog-69c4368.json)

| Public task | Expected skill | Highest-ranked skill | Router action |
| --- | --- | --- | --- |
| File or update an issue | `github` | `issue-triage` | Abstained |
| Update a plugin across profiles | `hermes-plugin-configuration` | `hermes-profiles` | Abstained |
| Explain the default slash commands | `hermes-agent` | `api-reference` | Abstained |
| Explain why a shadow changes length | None | `literature-review` | Abstained |

This run reproduces the missed selections on public paraphrases using a names-only catalog. The reporter's original catalog and an earlier Switchyard version were outside the measurement. [Issue #224](https://github.com/bgrablin/hermes-switchyard/issues/224)

## Historical scorecard through v0.6.1

**In plain words:**

- **Picking the right skill:** Jev chose correctly in **12 of 12** single-skill cases, against **7 of 12** for simple word matching. A decision took about **152 ms** at the median and cost roughly **$0.00006**.
- **Picking several skills for one task:** Jev covered **5 of 5** required sets. The single-pick tool covered none of them, as expected.
- **Model recommendations and typed checks:** Jev passed small smoke tests (3 of 3). These are too small to generalize.
- **Computer use:** there's no fair comparison against stock Hermes yet.
- **What this does *not* show:** that a whole Hermes session gets better. No scorecard row was re-collected for **0.6.1**: single-skill and multi-skill picking were last collected for **0.6.0**, and all other rows date from **0.5.0**.

The detailed tables, sources, and reproduction steps follow.

**Scorecard currency (0.6.1):** Although `0.6.1` changed scored features (`#227`/`#231` on `client.py` alias resolution on the selector's request path, plus `#232`–`#235` on automatic skill routing and effort), no scorecard row was re-collected for **0.6.1** (re-collection remains pending). The single-skill (`jev_skill_select`) and multi-skill (`jev_skill_select_many`) rows were last collected for **0.6.0** against public commit `04786f3427625784a3568757a974b52009a63724` (#214) plus release-prep edits (`dd4477a` in the artifact filenames below was an unpublished local `release/v0.6.0` prep commit containing release-prep edits only—version bumps and release notes, with no plugin code change—over `04786f3427625784a3568757a974b52009a63724`). Plugin code changed after that measurement (#215, plus 0.6.1 changes `#227`/`#231` and `#232`–`#235`), so the 0.6.1 plugin source hash differs from the measured one. The selector baseline used OpenRouter `typesafe/jev-1.13-20260917` (and the multi-skill artifact recorded `requested_model: typesafe/jev-1.13` via OpenRouter without a resolved slug); direct TypeSafe `jev-latest` resolving to `jev-1.14.0` and OpenRouter `typesafe/jev-1.14` are unmeasured. The other feature-battery rows below—model route, assess, automatic skill routing, and computer use—remain **0.5.0-only**: their feature-battery measurements were collected at `c8e6008c6314e182fd7b100a30efb384db542ee8`, and computer-use DOM was re-bound to tip-main commit `a8dae196b0b9892eeb627829d97363ec3d4bb9c9` after #57+#58. Those rows were **not re-collected for 0.5.1 through 0.6.1**. Comparison arms vary by row. Human-readable benefits first. Hashes and reproduce steps are under [Proof](#proof). This page does not claim whole-agent improvement.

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

Public Cat → Felidae Wikipedia race via `run_browser_goal` on tip-main `a8dae19` (includes [PR #57](https://github.com/bgrablin/hermes-switchyard/pull/57) dual-gate + #58). Artifact: [`computer-use-goal-verified-felidae.json`](benchmarks/computer-use-goal-verified-felidae.json).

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
| Report | [`live-selector-dd4477a.json`](benchmarks/live-selector-dd4477a.json) |
| Report hash | `33fdf9abc371109505df813663c8bcd6ad691f43dee651c3ecf45af898194cfd` |
| Plugin source hash | `350abb3f31f162fc53fa352cc051ab989de4ec53f866a83c38dbd8194cff8495` |
| Collector source hash | `f9027bc10c214ba744a1aecaeeb388a00cef28c08e0c1ba410ade4c9d539d07b` |
| Dataset hash | `97a7702c0fa0474a8b13e8b018f4a1c86d4b9f84cbe5cba4c5d7122df73b6c28` |
| Catalog hash | `d16e9d6e2c6850b9624083f7102004bea3ba9f6b3c0db8dd51988b544df8c070` |
| Report source hash | `0a83cac98482aaded5ae87dc707bdb97236c99f8e3dabcbaf31d8721cc20f466` |
| Jev model | `typesafe/jev-1.13-20260917` via OpenRouter |
| Provider calls | 24; report status `ok` |

Earlier selector summaries remain available for historical comparison: [`live-selector-7dc77c8.json`](benchmarks/live-selector-7dc77c8.json) (0.5.4), [`live-selector-c8e6008.json`](benchmarks/live-selector-c8e6008.json), and [`live-selector-c6d9b28.json`](benchmarks/live-selector-c6d9b28.json). Each report is bound to its own plugin/collector hashes; do not mix hashes when citing results.

### Multi-skill artifact (0.6.0: `04786f3` + release-prep edits, local prep `dd4477a`)

[`multi-skill-dd4477a.json`](benchmarks/multi-skill-dd4477a.json) holds the per-task selections, scores, provider latency, and reported cost for the 5 required-set tasks. It records the same plugin source, dataset, and catalog hashes as the selector report above. The repository has no collector script for this row. The artifact states the method: call `routing.select_skills` with the frozen 12-skill catalog and the default threshold, through the same client and secret scope as the selector collector. 5 provider calls.

### Feature battery artifact

[`feature-battery-c8e6008.json`](benchmarks/feature-battery-c8e6008.json) holds the historical **0.5.0-only** multi-skill, model-route, assess, automatic, and computer-use rows. Its multi-skill row is superseded by the `dd4477a` artifact above. Its `plugin_tips` metadata records the selector/feature-microbench source tip as `c8e6008` and computer-use DOM tip as `a8dae19` (see the artifact).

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

The report refuses partial case sets, missing acknowledgement, dataset/catalog/source mismatches, failed provider rows, simulated rows, missing provider timing, or request-cap violations. Collectors resolve `OPENROUTER_API_KEY` through Hermes’ secret scope and never print it.

## Boundaries

- Selector and feature microbenches are not proof of whole-agent task improvement.
- The lexical / first-option / local-filter arms are deterministic local baselines, not competing hosted models (except where noted).
- Strict top-1, multi-skill, no-fit, ambiguity, model-route, assess, automatic, and computer-use metrics stay separate. No aggregate “awesomeness score.”
- Provider confidence is uncalibrated and is not correctness probability.
- Dual-gate: `goal_verified` / `verified` are **true** only when Hermes agreed `DONE` (`completion_source: provider_decision`) **and** a local completion condition is satisfied (`verification_owner: hermes_and_url`). A `local_predicate` early-stop may still be `completion_candidate` but keeps both flags **false**. Provider `DONE` without a satisfied condition stays unverified (`verification_owner: coordinator`).
- Results bind to the hashes above. Re-run when plugin source hash drifts.
