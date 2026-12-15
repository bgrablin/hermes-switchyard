# Switchyard documentation map

Find the right page for what you want to do. Pages near the top are for everyone. Pages further down get more technical.

## Getting started

| Page | Read it when… |
| --- | --- |
| [Project README](../README.md) | You want the overview, the quickstart, and the common settings. |
| [Concepts](CONCEPTS.md) | Hermes, Jev, skills, toolsets, or receipts are new to you. |
| [Setup guide](SETUP.md) | You are installing, adding a key, or checking that tools show up in a session. |
| [Configuration reference](CONFIGURATION.md) | You want to change any setting. |

## Feature guides

| Page | Feature | On by default? |
| --- | --- | --- |
| [Adaptive reasoning effort](ADAPTIVE-REASONING-EFFORT.md) | Lowers `/reasoning` on easy turns, never above your cap; inspect with `/switchyard effort status` | No (opt-in) |
| [Automatic skill routing: setup](AUTOMATIC-SETUP.md) | Picks, pre-loads, and stages matching skills on `>= 40`-skill auto-discovered catalogs | Yes (auto-discovered `>= 40` skills; idle below 40 unless explicit candidates set) |
| [Automatic skill routing: how it works](AUTOMATIC-INTEGRATION.md) | The full flow, privacy gates, receipts, and diagnostics | — (reference) |
| [Browser and desktop computer use](DOM-BROWSER-BACKEND.md) | `jev_computer_use` for public web pages and desktop apps | No (opt-in tool; `computer_use_enabled: true`) |
| [Automatic source prefetch](SOURCE-FINDER.md) | Finds an exact passage in a file you name | No (opt-in pilot) |
| [Tool review, screening, output handling, and browser cache](FEATURE-EXPANSION.md) | Consequential tool gate (experimental), smart approval provider (experimental), retrieval screening, repeated-line compaction, cross-tool stuck advice, browser plan cache, and `scan-catalog` | No (opt-in) |
| [Approved model routing](MODEL-ROUTING.md) | Recommends a model from your approved list; never switches | Tool only; advisory |
| [Session search re-rank](SESSION-SEARCH-RERANK.md) | Reorders past-session search results | Tool only |
| [Skill description lint](LINT-SKILLS.md) | Flags skills whose descriptions are too similar to tell apart | Command only |
| [Local observation report (`wow`)](WOW-LOCAL-REPORT.md) | Summarizes what Switchyard recorded locally, including `skills_refetched` and `recorded_cost` | Command only |
| [Offline outcome labels](OUTCOME-LABELS.md) | Labels retained receipts for offline analysis | Command only |
| [Record triage demo](RECORD-TRIAGE.md) | A library example that triages bug reports with `jev_assess` | Library only |

## Evidence and evaluation

| Page | What it covers |
| --- | --- |
| [Benchmarks](BENCHMARKS.md) | Measured accuracy, latency, and cost, with their limits |
| [First-run check](FIRST-RUN.md) | Historical 0.5.4 source-install timing baseline on a clean profile |
| [Awesome-Jev experiments](AWESOME-JEV-EVALUATION.md) | Ideas borrowed from community Jev projects and how they tested |
| [Value evaluation policy](VALUE-EVALUATION.md) | The rules a new feature must pass before it ships |
| [Feature and test matrix](TEST-MATRIX.md) | What each test suite does and does not prove |

## For maintainers and contributors

| Page | What it covers |
| --- | --- |
| [Contributing](../CONTRIBUTING.md) | Local checks and pull-request expectations |
| [CI](CI.md) | What each CI workflow runs and why |
| [Release process](RELEASE.md) | How a release candidate archive is built and verified |
| [Changelog](../CHANGELOG.md) | What changed in each version |
| [Security](../SECURITY.md) | How to report a vulnerability |
| [Threat model](../THREAT-MODEL.md) | Trust boundaries, threat surfaces, mitigations, and residual risks |
| [Third-party references](../THIRD_PARTY.md) | Upstream guidance this plugin follows |
