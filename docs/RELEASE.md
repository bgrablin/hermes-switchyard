# Release instructions

**In short:** a release candidate is a ZIP built from one exact, clean Git commit. It contains a fixed list of files, embedded checksums, and a manifest. Automation builds and verifies it. Tagging, publishing a GitHub Release, and catalog submission are always manual steps the maintainer takes.

This repository publishes a release candidate artifact for human review. The workflow does not create a tag, publish a GitHub Release, or change repository settings.

## Prepare a candidate

1. Start from the exact source commit intended for review and keep the checkout clean.
2. Run the offline tests, synthetic evaluator, current-tree hygiene check, and history check.
3. Build the archive with the exact source commit:

```text
set -euo pipefail
SOURCE_ROOT="$(git rev-parse --show-toplevel)"
SOURCE_SHA="$(git rev-parse --verify HEAD)"
test -z "$(git status --porcelain --untracked-files=all)"
git cat-file -e "$SOURCE_SHA^{commit}"
python scripts/build_release.py --source-sha "$SOURCE_SHA" --output-dir dist
```

The builder reads every release file from an ordinary Git blob in the exact source commit. It does not use dirty worktree bytes, and it rejects a missing commit, missing allowlisted file, symlink, or submodule. It writes `SOURCE-MANIFEST.json` with the plugin ID, manifest version, exact source SHA, and SHA-256 hash for each payload file. `SHA256SUMS` is embedded in the ZIP; it is not a detached checksum file. The builder extracts the archive into a fresh directory and verifies the manifest, entrypoint, Python parsing, file sizes, hashes, and the external Git source reference.

To verify an existing archive against the actual checkout, use the same exact source identity:

```text
set -- dist/hermes-switchyard-*.zip
test "$#" -eq 1
ARCHIVE="$1"
python scripts/build_release.py --verify "$ARCHIVE" --source-root "$SOURCE_ROOT" --expected-source-sha "$SOURCE_SHA"
```

This prints `source-verified` only after each archive payload member matches the corresponding blob in the expected commit. Running `--verify` without `--source-root` and `--expected-source-sha` checks only internal archive integrity; it does not prove the archive came from a source checkout.

## Candidate workflow

Run the `Release candidate` workflow with `workflow_dispatch` on the exact reviewed commit. The Ubuntu job checks out that commit, confirms the checkout is clean, runs the repository checks, builds the archive, verifies it against that checkout's Git blobs, and uploads the ZIP, an outer ZIP SHA-256 receipt, and the native-loader receipt as a short-lived workflow artifact. The embedded source manifest and `SHA256SUMS` identify and check the source SHA inside the ZIP.

A dependent Windows Python 3.14 job downloads **that same artifact**, checks its outer SHA-256 and every payload byte against the Git objects at the dispatched commit, installs the extracted ZIP under a disposable runner-only `HERMES_HOME/plugins/hermes-switchyard`, and starts a fresh pinned Hermes process. It verifies installed-path discovery and calls the registered `jev_assess` handler against a synthetic transport with real socket connections denied. Its sanitized receipt is uploaded even when the job fails; neither a missing receipt nor a failed job passes the gate. This checks a downloaded archive on hosted Windows, not a real user profile, live provider, natural browser recovery, or the source-checkout compatibility matrix. Run the full Ubuntu and Windows matrix separately against the exact reviewed commit.

A workflow artifact is not a public release. Inspect the downloaded ZIP, its outer checksum, the Windows installed-archive receipt and both job conclusions, then retain the exact workflow run and source SHA as review evidence.

## Changelog and scorecard policy

Every pull request that changes user-visible behavior adds or updates a brief user-oriented bullet under `## Unreleased` in `CHANGELOG.md` in the same PR (or, for genuine internal-only changes touching shipped surfaces, states an explicit one-line `Changelog: internal-only — <reason>` rationale in the PR description). At tag time, fold every shipped bullet from `## Unreleased` into the matching `## <version>` section. Keep `## Unreleased` empty of shipped work; release-preparation folds into a new version heading matching `plugin.yaml` do not need filler bullets under `## Unreleased`. Check each moved bullet against the introducing commit and the tags that contain it. Do not tag while shipped bullets remain under `## Unreleased`.

Re-measure the feature scorecard for each minor-version release candidate (`0.x.0`) before its tag. The release owner runs the collection or records a named benchmark operator in the release evidence. Patch releases do not trigger a new collection unless the feature or benchmark harness changes. When a release is not re-measured, `README.md` and `docs/BENCHMARKS.md` must name the last-collected release, list the exact measured commits, and state that the scorecard was not re-collected for the intervening releases.

## Manual native Hermes gate

Before publication, run the native Hermes gate against the exact upstream commit named in [docs/TEST-MATRIX.md](TEST-MATRIX.md). The gate must use a fresh `HERMES_HOME`, no plugin credentials, the real `hermes plugins validate --json` command, and the actual Hermes manifest parser. Use the dependency setup documented by that exact upstream checkout and keep the source checkout pinned to the full SHA. A dependency-install failure is a release blocker, not a passing substitute.

The gate is separate from offline synthetic tests. It must not call OpenRouter, enable the plugin in a user's profile, or drive a real GUI.

## Human publication boundary

The repository owner decides whether a candidate is ready for publication. That decision includes an exact source SHA, a reviewed archive, completed required CI, a completed native Hermes gate, and a review of unresolved test boundaries. Creating an exact-SHA tag, publishing a GitHub Release, submitting a catalog entry, or changing repository settings is a separate human action. Nothing in this repository performs those writes automatically.

## Installation choices

The normal install command uses the reviewed Hermes catalog entry (pinned to a human-reviewed exact commit). No GitHub login or token is required:

```text
hermes plugins install hermes-switchyard --enable
```

Desktop users can also install from the one-click link: `hermes://plugin/install?catalog=hermes-switchyard`. To inspect before enabling, use `--no-enable`, then run `hermes plugins list` and `hermes plugins enable hermes-switchyard --no-allow-tool-override`.

To install directly from this public GitHub repository instead (for example to pin an exact reviewed commit, or if a catalog release predates `0.6.1` and you need the `hermes hermes-switchyard` CLI alias):

```text
hermes plugins install bgrablin/hermes-switchyard --enable
```

For a reproducible source install from a reviewed commit, first verify the current checkout, then pass its exact SHA:

```text
RELEASE_SHA="$(git rev-parse --verify HEAD)"
git cat-file -e "$RELEASE_SHA^{commit}"
hermes plugins install bgrablin/hermes-switchyard --ref "$RELEASE_SHA" --enable
```

This uses a commit SHA, not a moving branch or tag. Do not put a token in a URL, command, or issue report. The plugin ID is `hermes-switchyard` for enable, disable, list, update, and configuration commands (`hermes plugins config hermes-switchyard`).

## OpenRouter and Jev access

Live Jev decisions require either a TypeSafe API key (`TYPESAFE_API_KEY`) or an OpenRouter API key (`OPENROUTER_API_KEY`) stored through Hermes' secret flow, enough account allowance, and access to the exact provider-specific alias requested by the plugin. `jev_provider: auto` prefers direct TypeSafe when available.

A Codex subscription pays for Codex usage. It does not pay Jev fees. The plugin accepts only the fixed direct TypeSafe or OpenRouter endpoints; do not put any API key in a command, URL, repository file, or issue report.

## Hermes guidance comparison

The layout follows the Hermes native plugin contract: `plugin.yaml`, root `__init__.py`, `register(ctx)`, explicit capability declarations, and host-owned context APIs. The plugin does not modify Hermes core or use a private host integration. The catalog trust model is separate: catalog admission requires a human-reviewed exact SHA and is not implied by a repository release.
