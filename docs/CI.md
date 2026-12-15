# CI and release verification

**In short:** there are three layers of checks.

1. **Offline checks** run on Ubuntu and Windows for every pull request without calling Jev.
2. **Native compatibility:** loads the plugin into a pinned, real Hermes checkout.
3. **Live Jev checks:** manual only, behind a protected environment.

Report-only jobs watch for upstream Hermes drift without blocking anything.

This repository has three separate CI boundaries. Offline checks never call OpenRouter. Native compatibility uses the pinned Hermes checkout and the real loader. Live Jev checks are manual, source-allowlisted, and require a protected GitHub environment. A report-only job in the compatibility workflow checks upstream HEAD; a separate workflow checks pin drift. Neither report gates a change.

## Offline compatibility

`.github/workflows/switchyard-compatibility.yml` runs the pinned native Hermes suite on Python 3.14. The pinned Hermes range `>=3.11,<3.15` describes the package metadata. Its runtime dependencies require Python 3.14. Pull requests, pushes to `main`, weekly scheduled runs and manual dispatches share the same Ubuntu and Windows matrix.

The parallel runner runs the installed synthetic effort replay once before starting the other workers. The middleware deadline excludes request construction. A timeout reports the elapsed time, limit and request construction time in milliseconds. The job fails on a deadline miss.

Every compatibility run also checks out current Hermes `main` on Ubuntu, records its SHA in the job summary, and runs the approval-review and OpenRouter model-alias suites against that checkout. A failing approval test fails the workflow.

- **Lint** runs in every compatibility cell with the pinned runner and config: `uvx --from ruff==0.11.13 ruff check .` reads `ruff.toml`. Both files carry the same version, and `tests/test_ci_contracts.py` fails when the two drift.
- **Tier 1 loopback E2E** (`Tier 1 loopback E2E / Python 3.14 / native Hermes` in `.github/workflows/switchyard-compatibility.yml`) runs as a separate non-required Linux job using the same pinned Hermes environment (`HERMES_UPSTREAM_SHA`). It executes `tests/e2e/loopback_scenarios.py` (which delegates to `tests/e2e/notice_http_regression.py` and runs additional offline loopback `AIAgent` scenarios for abstention/no-skill gate, Jev `5xx`/malformed fault injection, and adaptive effort wire off/on) against a localhost `127.0.0.1` Chat Completions server and a synthetic `HTTPSConnection` Jev seam with zero live keys, writing a sanitized JSON receipt (`retention-days: 7`) and Markdown summary table. This remains synthetic-only and does not replace live Jev checks or promote `#300` to required CI.
- **PR changelog check** (`.github/workflows/pr-changelog.yml`) is a standalone read-only `pull_request` workflow (`opened`, `reopened`, `synchronize`, `edited`) using `contents: read`, `fetch-depth: 3`, `persist-credentials: false`, and stdlib-only `scripts/ci/check_pr_changelog.py` with no secrets, network calls, or shell interpolation of PR-controlled fields. It diffs the PR test merge commit against its first parent (verifying commit identity against `GITHUB_EVENT_PATH`, including GitHub native stacked-PR merge parents) so fork PRs, stacked PRs, and PR description edits are checked without re-running the native compatibility matrix; adding it does not change repository branch protection or claim a new GitHub-required check.

Superseded runs for the same pull request or branch are cancelled. Maintainers can still use `workflow_dispatch` for an explicit full-matrix rerun on any branch.

The `upstream-head` job in the same compatibility workflow runs only on the weekly schedule or manual dispatch, never on a pull request or push. It fetches the public Hermes default-branch HEAD, records its exact SHA, and runs the native loader, seven-handler dispatch, hygiene checks, unit suite, and evaluation validation in one Ubuntu/Python 3.14 cell. The cell uploads per-step logs and receipts and writes the upstream SHA, exit codes, and unit-test count to its summary. Its failures are advisory. Dispatch `Switchyard compatibility` on the candidate ref to inspect this broader report before merge.

Each pinned compatibility matrix job:

1. Fetches Hermes Agent at `2e0157dd930767521e3f9ed1a7f61a7b59a0576d` into the runner's temporary directory outside the candidate workspace.
2. Creates a venv outside the Hermes checkout with `uv venv`.
3. Installs the pinned checkout from the upstream lockfile with `uv sync --frozen --extra all --extra anthropic`.
4. Runs `hermes plugins validate --json` and `scripts/ci/check_plugin_doctor.py --no-raw-output` against this candidate. The Doctor drift check calls Hermes' public `hermes_cli.plugin_dev.doctor_plugin` once, verifies the imported Doctor module comes from the checked-out pin, suppresses direct Doctor stdout/stderr/logging during the call in CI mode, prints and writes only a closed-set JSON receipt (fixed codes, bounded counts, known identifiers, and the four known opt-in hook warnings) to `plugin-doctor.json`, and fails on Doctor errors, unexpected warnings, or default hook count drift. Omit `--no-raw-output` (or pass `--log`) locally when you want raw Doctor text for diagnostics.
5. Runs `scripts/ci/check_native_hermes.py`, which uses Hermes' real manifest parser, directory loader, registration path, registry entries, and tool schemas. This proves every declared tool is registered with a well-formed schema; it does not call a handler.
6. Runs `scripts/ci/check_native_tool_invocation.py`, which loads the same real registry entries and calls all seven registered handlers (`jev_skill_select`, `jev_skill_select_many`, `jev_model_route`, `jev_assess`, `jev_model_route_approved`, `jev_session_search_rerank`, and `jev_computer_use`). Jev decisions use a synthetic HTTPS transport; computer-use actions use an in-memory synthetic native dispatcher that rejects every unexpected target instead of forwarding it to the host. No live network call, GUI action, credential, or cost; it exercises the real handler closures and validates meaningful terminal outcomes. A synthetic fixture does not prove live Jev or desktop behavior; those remain separate manual contracts.
7. Runs the plugin's offline tests with that native Hermes Python, so the native parser test cannot become a green import skip.

Routine compatibility and upstream-HEAD receipts expire after seven days; manually built release candidates retain their existing 14-day window. The native receipt is uploaded as a workflow artifact. It contains the candidate source SHA, pinned Hermes SHA, manifest identity, registered tool names, schema fields, and interpreter version. It never contains credentials or model requests.

Local equivalent from the Switchyard checkout with the pinned Hermes source at an explicit path:

```text
SWITCHYARD_ROOT="$(pwd)"
HERMES_SOURCE_ROOT="/path/to/hermes-agent"
HERMES_VENV="$(mktemp -d)/hermes-switchyard-ci-venv"
uv venv "$HERMES_VENV" --python 3.14
UV_NO_CONFIG=1 UV_PROJECT_ENVIRONMENT="$HERMES_VENV" uv sync --project "$HERMES_SOURCE_ROOT" --frozen --python 3.14 --extra all --extra anthropic
HERMES_HOME="$(mktemp -d)" "$HERMES_VENV/bin/hermes" plugins validate --json "$SWITCHYARD_ROOT"
DOCTOR_REPORT="$(mktemp)"
HERMES_HOME="$(mktemp -d)" "$HERMES_VENV/bin/python" "$SWITCHYARD_ROOT/scripts/ci/check_plugin_doctor.py" \
  --plugin-root "$SWITCHYARD_ROOT" \
  --upstream-root "$HERMES_SOURCE_ROOT" \
  --upstream-sha 2e0157dd930767521e3f9ed1a7f61a7b59a0576d \
  --no-raw-output \
  --report "$DOCTOR_REPORT"
REPORT="$(mktemp)"
HERMES_HOME="$(mktemp -d)" "$HERMES_VENV/bin/python" "$SWITCHYARD_ROOT/scripts/ci/check_native_hermes.py" \
  --plugin-root "$SWITCHYARD_ROOT" \
  --upstream-root "$HERMES_SOURCE_ROOT" \
  --upstream-sha 2e0157dd930767521e3f9ed1a7f61a7b59a0576d \
  --source-sha "$(git -C "$SWITCHYARD_ROOT" rev-parse --verify HEAD)" \
  --report "$REPORT"
```

The upstream setup deliberately keeps the venv outside the source checkout. This prevents a relative cleanup command from deleting the active interpreter and matches the pinned Hermes contributor guidance.

Run `"$HERMES_VENV/bin/python" scripts/dev_check.py --json --workers 1` from the checkout for the offline developer gate. It runs the strict Doctor check with the resolved upstream checkout and pinned SHA, and validates the redacted receipt. On Linux it also runs all four Tier 1 loopback scenarios once, with a 90-second deadline per child, and requires successful teardown with zero leaks, skips, retries, or external calls. Other platforms run the remaining checks, including strict Doctor.

A dirty checkout is checked through a temporary clean Git snapshot of the working files. It includes tracked files and nonignored `.py`, `.js`, `.mjs`, `.cjs`, `.md`, `.sh`, and `.ps1` files under `desktop/`, `docs/`, `evaluation/`, `hermes_switchyard/`, `scripts/`, and `tests/`, plus workflow `.yml` and `.yaml` files. Data fixtures such as JSON are included once Git tracks their paths. The runner uses a private index and preserves the caller's index and working files.

## Live Jev contract

`.github/workflows/live-jev.yml` is `workflow_dispatch` only and must be dispatched from the finalized `main` workflow source. It does not use `pull_request_target`, does not run for forks, and does not read a repository secret. The live job declares the protected environment `jev-live`; `OPENROUTER_API_KEY` must be defined only in that environment, with the environment's required reviewers and branch restrictions configured by the repository owner. If the secret is absent, the job fails with an error. It never reports a skipped live test as success.

The manual inputs are both required:

- `trusted_ref`: exactly `main` or `bgrablin/release-packaging`.
- `trusted_sha`: the exact 40-character lowercase commit checked out from that ref.

The source gate checks the canonical repository, the explicit ref allowlist, and the exact checked-out SHA before a live request. Update the allowlist only through a reviewed workflow change; do not turn it into a free-form branch selector.

The live job registers the candidate through the real Hermes plugin loader and calls the real plugin tools with public fixed cases:

- one selected skill,
- one selected model route,
- one explicit skill abstention.

The script requires the client-validated response schema and an allowed resolved Jev model. Every case emits a latency and numeric provider-usage receipt bound to the exact candidate source SHA. The plugin's fixed Decisions endpoint and `allow_fallbacks: false` policy remain in force; the workflow does not add a provider or paid fallback. The receipt is uploaded only as the artifact of that manually authorized run and contains no API key.

Local native scoped hydration uses Hermes' profile secret scope. It does not write a key, change a profile, or print a key:

```text
SWITCHYARD_ROOT="$(pwd)"
HERMES_SOURCE_ROOT="/path/to/hermes-agent"
HERMES_HOME="$(mktemp -d)" \
  /path/to/hermes-python "$SWITCHYARD_ROOT/scripts/ci/live_jev_contract.py" \
  --plugin-root "$SWITCHYARD_ROOT" \
  --upstream-root "$HERMES_SOURCE_ROOT" \
  --source-sha "$(git -C "$SWITCHYARD_ROOT" rev-parse --verify HEAD)" \
  --upstream-sha 2e0157dd930767521e3f9ed1a7f61a7b59a0576d \
  --secret-home "$HOME/.hermes" \
  --report "$(mktemp)"
```

Use an authorized local Hermes profile only. Do not place a key in a command argument, fixture, repository file, artifact, or report.

## Release candidate

`.github/workflows/release-candidate.yml` remains `workflow_dispatch` only. It checks the dispatched SHA, runs the offline checks, builds the source-bound archive, and invokes `scripts/ci/verify_release_candidate.py` under the pinned Hermes environment. That verifier checks the exact Git blobs, extracts the archive, confirms the README setup and branding links resolve to packaged files, and runs the actual Hermes loader and tool-schema check on the extracted plugin.

The workflow uploads the candidate ZIP and verification receipt as short-lived artifacts. It never creates tags, publishes releases, changes repository settings, or enables a plugin in a user profile. A successful archive build without source verification or native loader evidence is not a release claim.

## Hermes upstream pin

The current pin includes upstream plugin-guard v8's context-aware treatment of
inert test fixtures and detection regexes. The earlier v4 scanner marked these
as executable threats and blocked installation of the feature regression corpus.
The full repository is still scanned, all findings are retained, and the required
verdict remains `safe`. No local scanner rule is suppressed. Native loader and
schema checks pass against the selected upstream source; its Python range is
unchanged. Older scanners may reject this repository's inert attack fixtures.

One full commit SHA pins the Hermes upstream source for every workflow that uses it: `switchyard-compatibility.yml`, `live-jev.yml`, `release-candidate.yml`, and `upstream-pin-drift.yml`. The value is the `HERMES_UPSTREAM_SHA` environment entry in each file, and the documented references in `docs/CI.md`, `docs/TEST-MATRIX.md`, and `THIRD_PARTY.md` must name the same commit. The native checker also holds `PINNED_HERMES_SHA` and `PINNED_HERMES_PYTHON`; the SHA must match the workflows so the pinned `requires-python` check cannot be skipped. `tests/test_ci_contracts.py` fails if these pins or the documented Python range diverge.

To re-pin:

1. Select the reviewed upstream commit.
2. Update `HERMES_UPSTREAM_SHA` in every pinned workflow in one change.
3. Update both `PINNED_HERMES_SHA` and `PINNED_HERMES_PYTHON` in `scripts/ci/check_native_hermes.py`. Read the new commit's `pyproject.toml` for its exact `project.requires-python` value; do not infer it from the matrix.
4. Update the SHA text in `docs/CI.md`, `docs/TEST-MATRIX.md`, and `THIRD_PARTY.md`, and the pinned Python range in `docs/CI.md` if it changed.
5. Run `python -m unittest tests.test_ci_contracts -v` and the native compatibility check against the selected upstream commit.

`upstream-pin-drift.yml` runs monthly and on manual dispatch. It compares the pin with the current `NousResearch/hermes-agent` default-branch head through `git ls-remote`, records the status and a compare link in the run summary, and never writes to the repository. Read a drift report as a prompt to re-pin deliberately; it is not a release gate.

## Action and credential boundary

Workflow actions are pinned to full commit SHAs and jobs use `contents: read`. No workflow writes GitHub secrets, environments, tags, releases, or comments. Keep local evidence outside the repository; only the declared CI receipts and candidate archive are uploaded by their respective workflows.

## Workflow dependency pins

The existing required native Hermes job runs a dependency-pin contract in
`tests/test_ci_contracts.py`. Every remote `uses:` reference in every `.yml` and
`.yaml` workflow must use a full 40-character commit SHA. This includes reusable
workflows and actions in subdirectories. A Docker action must use a full
`sha256:` image digest; local `./` references are allowed. YAML is parsed, so
quoted keys, flow mappings, and aliases are checked without mistaking comments
or shell text for dependencies.

This catches a concrete regression: replacing `actions/checkout@<full SHA>`
with `actions/checkout@v7` or `@main` fails the required check. The regression
fixtures exercise mutable tags, branches, abbreviated SHAs, reusable workflows,
and Docker tags, plus accepted immutable and local references. The contract
runs offline inside the existing test suite: no extra runner job, API request,
dependency installation, scheduled scan, model call, or permission is added.
Workflow lint still validates syntax and embedded shell; the workflow
pin-consistency contracts verify that every shared action stays on one
consistent full-SHA pin across jobs (including `setup-uv`'s version label)
without hardcoding specific commit SHAs in tests, so uniform Dependabot updates
pass required checks without manual test edits. Dependabot proposes GitHub Actions version updates weekly after a 7-day
cooldown (security updates bypass cooldown), grouping routine minor and patch
updates while keeping major updates separate. The five-PR cap applies to
version updates; GitHub manages up to 10 open security-update PRs separately.

A pin prevents a referenced tag or branch from moving underneath CI. It does
not prove that the selected commit is trustworthy or vulnerability-free, inspect
an action's nested dependencies, or pin tools downloaded in shell commands.

### Advisory coverage boundary

This repository currently has no Python dependency manifest or lockfile.
GitHub's dependency inventory contains SHA-pinned Actions, and GitHub documents
Actions advisory matching for semantic versions rather than SHA references.
A successful dependency graph comparison therefore does not establish useful
vulnerability coverage for the current dependency surface. There is no separate
dependency-review workflow adding such a check to every Action change.

CI installs Hermes from an external pinned checkout and installs tools through
shell commands. Their resolved Python dependencies are not inventoried by this
repository's graph. CodeQL's existing Python/Actions scans and Dependabot updates
remain separate controls. When a supported versioned manifest or lockfile is
introduced, evaluate dependency review against a known vulnerable dependency
change before adding a path-filtered high/critical advisory check. Do not add a
placeholder manifest that misrepresents the external Hermes environment.

See GitHub's [dependency graph ecosystem support](https://docs.github.com/en/code-security/reference/supply-chain-security/dependency-graph-supported-package-ecosystems).

## Receipt retention and AI review usage

Keep local fixes in one tested checkpoint before pushing. Request an AI review
on a coherent, locally validated head; request another review when a material
change needs it. Avoid repeated AI review requests for unchanged code or routine
CI reruns. Draft status alone may not prevent a personal automatic-review setting
from requesting Copilot.

Copilot review runs are generated by GitHub, outside these workflow files.
Automatic draft and new-push reviews are controlled by personal Copilot settings
or repository/organization rulesets. This change does not modify those settings,
required reviews, branch protection, or code-scanning workflows. See GitHub's
[automatic review configuration](https://docs.github.com/en/copilot/how-tos/copilot-on-github/set-up-copilot/configure-code-review).

This is a public repository using standard GitHub-hosted runners. Its runner
minutes do not consume the private-repository included-minute allowance; reducing
the main matrix would trade away immediate version coverage without saving paid
Actions minutes. Main tests both supported operating systems on Python 3.14. See [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions).

Routine receipt retention is seven days. Compared with 14 days, that should
roughly halve retained receipt bytes at a stable run rate. This is a storage
lifecycle estimate, not a claim of paid runner-minute savings. Existing artifacts
retain their current expiration dates, and manual release artifacts are unchanged.
