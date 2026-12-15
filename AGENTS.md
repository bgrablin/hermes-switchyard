# Hermes Switchyard — agent guide

Short rules for coding agents working in this public repository.
Read `CONTRIBUTING.md`, `SECURITY.md`, and `THREAT-MODEL.md` before changing behavior.
This file does not describe Hermes core.

## What this repo is

Hermes Switchyard is a standalone native plugin for
[Hermes Agent](https://github.com/NousResearch/hermes-agent).
It routes small structured decisions (field projection, skill routing/staging,
cache-locked compaction, and opt-in helpers) through Jev (direct TypeSafe or
OpenRouter), acts only inside documented Hermes controls, and writes local
receipts.

- Keep every change inside this repository. Never patch or monkeypatch Hermes core.
- Keep runtime code compatible with Python 3.11+ (`from __future__ import annotations`)
  and both Linux and Windows (CRLF normalization, private DACLs via `_win_acl.py`).
- Stable names: manifest `hermes-switchyard`, root `__init__.py`, package
  `hermes_switchyard`, Desktop renderer `desktop/plugin.js`.

## Architecture and runtime invariants

- **Zero default middleware & safe defaults (`tests/test_safe_defaults.py`):**
  Clean installs register zero `llm_request` or `tool_execution` middleware and
  zero blocking `pre_tool_call` / `transform_llm_output` hooks. New behavior stays
  opt-in (`default: false`) until frozen live evidence earns promotion.
- **Host seam isolation (`hermes_switchyard/host_compat.py` + `tests/test_host_compat.py`):**
  Never import private Hermes core symbols (`_...`) outside `host_compat.py`; an
  AST test fails if you do. Never assume `ctx.get_config` exists (older `0.19`
  hosts omit it — read settings through `host_compat.ctx_get_config`).
- **Credentials & multiplexed scoping:**
  Always read API keys through `agent.secret_scope.get_secret(...)` — never bare
  `os.environ` or direct `.env` / `auth.json` reads. Background tasks
  (`AsyncDecisionService`) must capture `contextvars.copy_context()` on submit,
  run inside `ctx.run(...)`, and clear job references in `finally:` so idle
  workers never retain credential scopes.
- **Zero third-party Python dependencies:**
  Plugin runtime code uses Python stdlib and Hermes host surfaces only. Do not add
  `pyproject.toml`, `requirements.txt`, or `python_dependencies` unless explicitly
  requested by a repository maintainer.
- **Local state & privacy boundaries:**
  Keep all runtime state outside the plugin source checkout. Store persistent
  state (receipts, JSONL histories, skill facet caches, and `projected-artifacts/`)
  under Hermes plugin data dirs (`0700` dirs, `0600` files / Windows private
  DACLs, atomic `O_NOFOLLOW` writes, symlink/hardlink rejection, and closed-set
  JSONL schemas with zero prompt or tool-result content); ephemeral browser
  profiles and speculative-verification snapshots use private temporary
  directories outside the checkout. Note that `plugin_data_dir()` creates the
  directory on every call, so read-only checks must avoid triggering creation
  when the directory does not exist.
- **Desktop renderer boundary (`desktop/plugin.js`):**
  Import only `@hermes/plugin-sdk` and `react/jsx-runtime`, clean up any
  injected scoped `<style>`, event subscriptions, and notice state in
  `ctx.onDispose`, and keep `source === ''` gating so model prose cannot spoof
  historical `switchyard-notice` directives.
- **Non-obvious internal coupling:**
  - `automatic._tokens()` output is consumed raw by `predictive_skill_stager`
    (facet keywords and zero-RTT token counts); do not stem or canonicalize it
    without updating both sides.
  - `hermes_cli.config.load_config()` has side effects (creates `SOUL.md` via
    `ensure_hermes_home()`); always isolate tests in a disposable `HERMES_HOME`.

## Manifest, README, and release coupling

- **Four-way version sync (`scripts/check_portability.py` + `tests/test_ci_contracts.py`):**
  `plugin.yaml`, `README.md` (`Version: X.Y.Z`),
  `hermes_switchyard/skills/hermes-switchyard-operations/SKILL.md`, and
  `.github/workflows/release-candidate.yml` (`--version`) must agree.
- **Manifest <-> README capability sync (`tests/test_readme_capabilities.py`):**
  Any added/changed tool, hook, middleware, or default-on feature must stay in
  sync across `plugin.yaml`, `README.md`, `after-install.md`, and
  `docs/CONFIGURATION.md`. Double-quote `config_schema` descriptions and string
  `choices` in `plugin.yaml`.
- **Explicit release allowlist (`RELEASE_FILES` in `scripts/build_release.py`):**
  Release ZIPs are built strictly from committed Git blobs listed in
  `RELEASE_FILES`. Add any new runtime module, asset, or doc linked from
  `README.md` to `RELEASE_FILES`, or release verification will fail.
- **Archive test pitfall (`tests/test_windows_installed_archive.py`):**
  Builds the archive from `git rev-parse HEAD` and compares installed `plugin.yaml`
  against the working tree, so uncommitted `plugin.yaml` edits fail that test
  until committed.
- **Changelog & scorecard policy (`docs/RELEASE.md`):**
  Fold every shipped bullet from `## Unreleased` into `## <version>` before
  tagging. Minor releases (`0.x.0`) re-measure the live scorecard; patch releases
  without a re-collection must state the last-measured release and commits in
  `README.md` and `docs/BENCHMARKS.md`.

## Hermes Plugin Catalog and Marketplace

The catalog listing lives upstream in `NousResearch/hermes-agent` at
`plugin-catalog/hermes-switchyard.yaml`. Do not bump or edit the upstream catalog
unless explicitly requested by a repository maintainer. When preparing a catalog PR:

- **Marketplace "About" comes from the catalog YAML, not `plugin.yaml`:**
  `https://hermesagent.com/marketplace/hermes-switchyard` renders its hero
  subtitle (`line-clamp-3`) and **About** section from `description:` in
  `plugin-catalog/hermes-switchyard.yaml`. Use a multiline YAML literal block
  (`description: |`) with a concise 1–2 sentence lead, blank-line paragraphs, and
  `- ` bullet lists (never one giant single-line string).
- **Preserve Rule 13 disclosures:**
  Never drop operator-facing egress bounds, no-redactor fallbacks, opt-out keys
  (`public_or_sanitized_data_ack`, `automatic_skill_public_or_sanitized_data_ack`,
  `automatic_skill_routing_mode`), advisory-only model routing, opt-in feature
  disclosures, or config-writing commands.
- **Catalog compliance checks:**
  Keep `capabilities` (`provides_tools`, `provides_hooks`, `provides_middleware`,
  `requires_env`), `requires_hermes`, and `version` aligned with `plugin.yaml`;
  pin `sha`, `docs_url`, `image`, and `screenshots` to the exact signed release
  commit SHA; never commit binaries, `.pyc`/`.pyo`, or archives; run
  `hermes plugins validate --json` against this checkout and
  `scripts/validate_plugin_catalog.py` inside the upstream
  `NousResearch/hermes-agent` checkout.
  Display-only catalog keys (`description`, `title`, `docs_url`, `image`,
  `screenshots`, `readme`, `known_issues`) can be updated via a catalog-only PR
  without cutting a new Switchyard release.

## CI, workflows, and Dependabot

- **Immutable and consistent Action pins (`tests/test_ci_contracts.py`):**
  Pin every remote GitHub Action or reusable-workflow `uses:` in
  `.github/workflows/*.{yml,yaml}` to a full 40-char commit SHA (plus `# vX.Y.Z`
  version comment on `astral-sh/setup-uv`), and pin any `docker://` action to a
  full 64-char `sha256:` image digest (local `./` references are allowed). Keep
  every shared remote action or image on one identical pin across all workflows.
  **Never hardcode specific GitHub Action commit SHAs inside tests** — enforce
  immutability and cross-workflow consistency dynamically so Dependabot updates
  pass CI without manual test commits.
- **Least-privilege workflows (`docs/CI.md`):**
  Keep workflows at `contents: read` with no `pull_request_target` write path and
  no secrets exposed to PR runs.
- **Hermes upstream pin (`HERMES_UPSTREAM_SHA`):**
  Duplicated across 4 workflows (`switchyard-compatibility.yml`, `live-jev.yml`,
  `release-candidate.yml`, `upstream-pin-drift.yml`), `scripts/ci/check_native_hermes.py`
  (`PINNED_HERMES_SHA` and `PINNED_HERMES_PYTHON`), and 3 docs (`docs/CI.md`,
  `docs/TEST-MATRIX.md`, `THIRD_PARTY.md`). Update all 8 places together and keep
  no other 40-char SHAs in those 3 docs.
- **Ruff pin:**
  `ruff.toml` (`required-version`) and `.github/workflows/switchyard-compatibility.yml`
  (`uvx --from ruff==...`) must match.
- **Dependabot PRs & releases:**
  Dependabot updates only `.github/workflows/*.yml` (excluded from `RELEASE_FILES`).
  Do not cut a Switchyard release for Dependabot PRs — merge them to `main` so
  they roll into the next release.

## Signed commits

Every commit on `hermes-switchyard` must be signed (`git commit -S`) and verified
by GitHub. Check locally with `git verify-commit HEAD` before pushing, then
confirm with the GitHub commit verification API for each SHA on the branch:

`gh api repos/bgrablin/hermes-switchyard/commits/<sha> --jq .commit.verification`

`verified` must be `true` and `reason` must be `valid`. A local `git` good
signature alone is not enough; replace any unverified commit immediately.

## Pull requests

- Open a ready-for-review pull request against `main` using
  `.github/PULL_REQUEST_TEMPLATE.md`. Do not open a draft unless requested.
- After opening a PR, comment exactly `@coderabbitai review` so CodeRabbit runs.
  CodeRabbit is incremental on new commits; `@coderabbitai full review` only
  applies when automatic reviews are paused.
- Branch protection on `main` requires: strict up-to-date `ubuntu-latest / Python 3.14 / native Hermes`,
  signed commits, linear history (squash-only merges), and **all review threads
  resolved** (including bot threads from CodeRabbit / Cubic).
- Watch CI checks (`Switchyard compatibility`, `Workflow lint`, `CodeQL`) and fix
  failures this change caused. Do not shrink or disable existing workflows to get
  green. Do not treat a bot review as the merge decision.
- Do not tag, release, or bump the Hermes catalog unless explicitly requested by
  a repository maintainer. Do not merge your own pull request unless explicitly
  asked by a repository maintainer (and never without required approvals).

## Prove value before a release candidate

New behavior stays opt-in, and out of the release claim, until a frozen check
shows it earns its place. Say when a result is synthetic, when a live check is
still missing, and when no comparison has been measured. Do not call a feature a
release candidate on a green unit run alone.

## Public text only

Source, tests, docs, commits, issues, and pull request text stay public-safe:

- no personal paths, private hostnames, or lab notes
- no API keys, tokens, or raw captures
- no claim the code does not establish

Security reports go through `SECURITY.md`, not a public issue.

## Checks

Run from the repository root with `"$HERMES_PYTHON"`, the Python of the pre-provisioned
pinned Hermes virtual environment (`docs/CI.md`); plain system Python lacks `hermes-agent`
and fails in cascades. Never use a real user profile: targeted runs need a disposable
`HOME` and `HERMES_HOME`.

- **Default gate:** `"$HERMES_PYTHON" scripts/dev_check.py --json`, as listed in the PR
  template. See `CONTRIBUTING.md` and `docs/CI.md` for setup and step selection.
- **While iterating:** `"$HERMES_PYTHON" -B -m unittest discover -s tests -p 'test_<area>*.py'`.
- **Bug reports:** follow "Fix a reported bug" in `CONTRIBUTING.md` (red replay, fix,
  independent replay, kept regression, post-release recheck).
- **Pull request vs release CI:** PRs run the offline compatibility matrix, Workflow lint,
  CodeQL, the PR changelog check, and the separate Tier 1 loopback job. Release verification
  (`release-candidate.yml`, run on demand) adds `"$HERMES_PYTHON" scripts/check_portability.py --history`
  (every commit, which can take many minutes in a multi-branch checkout, so run it on demand
  or rely on CI), the deterministic ZIP build, and the installed-archive checks.
- **Shipped changes:** when changing files in `RELEASE_FILES` or other shipped surfaces,
  build and verify the ZIP with
  `"$HERMES_PYTHON" scripts/build_release.py --source-sha "$(git rev-parse --verify HEAD)" --output-dir <tmp>`.
- **Changelog gate:** `"$HERMES_PYTHON" scripts/ci/check_pr_changelog.py --base <base-sha> --head HEAD`
  requires evidence only when the PR touches shipped surfaces (`hermes_switchyard/`, bundled
  skills, `__init__.py`, `plugin.yaml`, `desktop/`, install/setup/configuration guides). It reads
  only Git, not the PR description, so it cannot accept a `Changelog: internal-only` rationale;
  CI applies that rule from the PR body.
- **Workflow edits:** the pinned `actionlint` / `ShellCheck` job must pass.
- Tests use synthetic fixtures and must not call a live provider or a real desktop.
