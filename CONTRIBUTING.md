# Contributing

Thanks for helping out. Hermes Switchyard is a standalone native Hermes plugin. Keep every change inside this repository, and use only the documented Hermes plugin context. Don't modify Hermes core to support this plugin.

New to the project? The [Concepts primer](docs/CONCEPTS.md) and [documentation map](docs/README.md) are the quickest way in.

## Keep these stable

- the manifest name `hermes-switchyard`
- the root `__init__.py` entrypoint
- the `hermes_switchyard` package path

Preserve `bgrablin` attribution and any genuine third-party attribution.

Never add any of the following to source, tests, docs, or issue reports:

- personal paths or private hostnames
- lab details or operational handoffs
- credentials
- raw UI captures

## Run the local checks

From the repository root using the Python executable from a pre-provisioned pinned native Hermes virtual environment (see [CI setup](docs/CI.md#offline-compatibility) to provision the pinned checkout and environment outside `~/.hermes` and the repository):

```text
"$HERMES_PYTHON" scripts/dev_check.py --json
```

Omit `--json` for concise per-step pass/fail lines. For targeted runs and release packaging checks:

```text
"$HERMES_PYTHON" -B -m unittest discover -s tests -v
"$HERMES_PYTHON" -B evaluation/evaluate.py --validate
"$HERMES_PYTHON" -B scripts/check_portability.py
"$HERMES_PYTHON" -B scripts/check_portability.py --history
"$HERMES_PYTHON" -B scripts/build_release.py --source-sha "$(git rev-parse --verify HEAD)" --output-dir <tmp>
```

What these do:

- **Offline developer runner (`scripts/dev_check.py`).** The runner verifies the pinned Hermes SHA and Python range and uses offline `ruff==0.11.13`. Checks use disposable `HOME`, `USERPROFILE`, and `HERMES_HOME` with credentials stripped. The default run uses strict Plugin Doctor on each supported platform (`scripts/ci/check_plugin_doctor.py` with the pinned checkout, its SHA, and `--no-raw-output`). On Linux it also runs native Tier 1 loopback. Step selection and receipt details are in [CI](docs/CI.md).
- **Unit tests** run offline with synthetic fixtures in an isolated `HERMES_HOME` so host config reads cannot touch a user profile. Some tests skip, with a stated reason, when no Hermes runtime can be imported.
- **CI runs the same suite in parallel** with `python scripts/run_tests_parallel.py -v`. It collects tests exactly as `unittest discover -s tests` does, packs them into balanced shards (one per worker by default), runs each shard in one isolated `unittest` child process (own temp directory and a copy of `HERMES_HOME` without its installed runtimes, caches, sessions, or logs), and fails unless every collected test is accounted for. By default it uses one worker per CPU minus one, at most three (three on a four-CPU CI runner), so the runner and host keep a CPU free; under it, the real-Hermes exposure tests start their nested Hermes probes one at a time. Use `--workers N` or `--shards N` to change the worker or shard count.
- **The evaluator** uses public synthetic fixtures. It never calls the live Decisions service or drives a real GUI.
- **The portability check** runs in `dev_check.py` and pull request CI. It scans the current tree for private paths, credentials, and stale branding. `--history` also walks every commit, so it can take many minutes in a multi-branch checkout. Run it on demand, or rely on release verification (`release-candidate.yml`), which runs it.
- **The release builder** reads its fixed file allowlist from Git at the given commit and writes a deterministic ZIP outside the checkout. It then verifies extraction, hashes, the manifest, the entrypoint, and the source reference. If you add a doc that the README links to, add it to `RELEASE_FILES` in `scripts/build_release.py`.

Don't commit `dist/`, test results, caches, logs, or local evidence. Keep behavior tests under `tests/`, and focus them on observable contracts rather than source-text snapshots.

For GitHub Actions changes, run `actionlint -color` from the repository root with
[actionlint 1.7.12](https://github.com/rhysd/actionlint/blob/v1.7.12/docs/install.md).
Install ShellCheck as well to include checks of embedded shell scripts. The
`Workflow lint` workflow checks every workflow on pull requests and main pushes
using a version-pinned, SHA-256-verified actionlint download and the Ubuntu
runner's ShellCheck. It complements Ruff, CodeQL, and the compatibility suite;
it needs no model calls, service credentials, or additional GitHub App.

CodeRabbit's path instructions in `.coderabbit.yaml` focus reviews on native
plugin compatibility, authorization and redaction boundaries, offline regression
tests, CI coverage, and honest evaluation claims. Keep this guidance aligned with
the contracts above and `SECURITY.md`.

## Fix a reported bug

Use the existing commands below, offline, from the repository root with the pinned `"$HERMES_PYTHON"`. The aim is a fix that leaves a guard behind.

1. **Replay.** Turn the sanitized reproduction into the smallest failing check. Use a test under `tests/` or a loopback script under `tests/e2e/` when reproducing the bug needs native Hermes and HTTP. Run it before changing code and confirm it is red for the reported reason. Note the test name and failing line.
2. **Fix** the smallest cause, with no unrelated edits.
3. **Independent replay.** Confirm the reproducer passes and cross-check the behavior at another layer. Run `"$HERMES_PYTHON" scripts/dev_check.py --json`. Use its Linux Tier 1 result when it covers the needed HTTP replay. Run the standalone replay when you still need that coverage.
4. **Keep the regression.** The step 1 test stays in the pull request. For a repeat bug class, add an assertion to the existing test or loopback script instead of a new tool.
5. **Post-release.** After a release, clone the repository, check out the release tag or commit, and rerun steps 1 and 3. If anything is red, open a new issue that links the original. Never move a published tag.

For example, check that a Switchyard activity notice stays out of the next model request. Start with the focused unit tests.

```text
"$HERMES_PYTHON" -B -m unittest discover -s tests -p test_activity_notice.py
```

The Linux Tier 1 step includes the notice HTTP replay. For the standalone JSON report, run the harness from a clean Git checkout.

```text
"$HERMES_PYTHON" -B tests/e2e/notice_http_regression.py --json --python "$HERMES_PYTHON"
```

For a notice leak, the standalone harness exits nonzero with `FAIL:` and emits no JSON. The unit module can still pass. Record the Tier 1 result in the pull request, or report these sanitized fields from a successful standalone replay.

- `ok: true`, `skips: 0`, and `retries: 0`.
- `latest.emitted_notice_count: 1` and `latest.http_requests: 2`.
- `latest.http_requests_with_negative_control: 3` and `latest.live_http_negative_control.failed_as_expected: true`, with its `detected_markers`. The third loopback request deliberately replays the first turn's notice and the detector flags it.
- `latest.turn2_forbidden_markers_found: 0` and `latest.teardown.marker_leak_matches: 0`.

The harness uses synthetic fixtures, the native Hermes plugin loader, stubbed Jev transport, and a stubbed gateway event sink. HTTP stays on loopback and the process cleanup check runs on Linux.

## Pull requests

Use the repository pull request template (`.github/PULL_REQUEST_TEMPLATE.md`) when opening a PR, and the GitHub issue templates (`.github/ISSUE_TEMPLATE/`) when filing bugs or feature requests (bug reports include an optional field for sanitized `hermes switchyard status --json` output).

In the description:

- describe the behavior you changed and the checks you ran;
- state any test boundary that remains;
- for every PR that changes user-visible behavior (including operator-facing docs or behavior outside code paths), add or update a brief user-oriented bullet under `## Unreleased` in `CHANGELOG.md` in the same PR.

Changes strictly to tests, CI/workflows, contributor docs, or internal scripts do not need filler changelog bullets. When a PR touches shipped plugin surfaces (`hermes_switchyard/`, bundled skills, `__init__.py`, `plugin.yaml`, `desktop/`, or install/setup/configuration guides) without changing user-visible behavior, include one visible standalone line in the PR description explaining why (`Changelog: internal-only — <specific reason>`). The standalone read-only `PR changelog check` workflow (`scripts/ci/check_pr_changelog.py`) mechanically verifies changelog evidence (or that internal-only rationale) on pull request updates and description edits when a PR touches those shipped surfaces; user-visible changes outside those paths (such as `README.md` or other docs) remain covered by the PR template and PR review. To run the same gate locally against your base, use `"$HERMES_PYTHON" scripts/ci/check_pr_changelog.py --base <base-sha> --head HEAD`. That form reads only Git, not the pull request description, so it cannot accept a `Changelog: internal-only` rationale; CI reads that from the description.

Be explicit when:

- a result is synthetic;
- a real GUI check is still pending;
- comparative benchmark results aren't available.

Don't claim calibration, task completion, or security properties the code doesn't establish.

## Writing style

All project-facing text and examples are in English.

- **Lead with what the reader can do or will see,** then the details. For a new feature guide, open with a short "In short" paragraph, and put exhaustive rules in a clearly marked reference section.
- **Use concrete limits and real configuration names.**
- **Never include tokens** in commands or URLs.
