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

- **Offline developer runner (`scripts/dev_check.py`):** Verifies the pinned Hermes SHA, Python range, sibling `hermes` CLI inside the virtual environment (never a `PATH` bootstrapper), and offline pinned `ruff==0.11.13` (capturing `UV_CACHE_DIR` before isolation and setting `UV_OFFLINE=1`). It runs `compileall`, `scripts/check_portability.py`, `ruff`, `hermes plugins validate --json`, `hermes plugins doctor --ci`, `scripts/ci/check_native_hermes.py`, `scripts/ci/check_native_tool_invocation.py`, `scripts/run_tests_parallel.py` (verifying `ran > 0`, `ran + not_run == collected`, and zero failures/errors), and `evaluation/evaluate.py --validate` inside a fresh disposable `HOME`/`USERPROFILE`/`HERMES_HOME` with `HERMES_DISABLE_LAZY_INSTALLS=1`, `SWITCHYARD_REQUIRE_HERMES=1`, stripped credentials, `PYTHONDONTWRITEBYTECODE=1`, and `PYTHONPYCACHEPREFIX` plus tool outputs redirected into its temporary scratch directory, returning a redacted summary (no local paths or raw logs).
- **Unit tests** run offline with synthetic fixtures in an isolated `HERMES_HOME` so host config reads cannot touch a user profile. Some tests skip, with a stated reason, when no Hermes runtime can be imported.
- **CI runs the same suite in parallel** with `python scripts/run_tests_parallel.py -v`. It collects tests exactly as `unittest discover -s tests` does, packs them into balanced shards (one per worker by default), runs each shard in one isolated `unittest` child process (own temp directory and a copy of `HERMES_HOME` without its installed runtimes, caches, sessions, or logs), and fails unless every collected test is accounted for. By default it uses one worker per CPU minus one, at most three (three on a four-CPU CI runner), so the runner and host keep a CPU free; under it, the real-Hermes exposure tests start their nested Hermes probes one at a time. Use `--workers N` or `--shards N` to change the worker or shard count.
- **The evaluator** uses public synthetic fixtures. It never calls the live Decisions service or drives a real GUI.
- **The portability check** scans for private paths, credentials, and stale branding. `--history` walks the Git history as well and is part of release verification (`release-candidate.yml`).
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

## Pull requests

Use the repository pull request template (`.github/PULL_REQUEST_TEMPLATE.md`) when opening a PR, and the GitHub issue templates (`.github/ISSUE_TEMPLATE/`) when filing bugs or feature requests (bug reports include an optional field for sanitized `hermes switchyard status --json` output).

In the description:

- describe the behavior you changed and the checks you ran;
- state any test boundary that remains;
- for every PR that changes user-visible behavior (including operator-facing docs or behavior outside code paths), add or update a brief user-oriented bullet under `## Unreleased` in `CHANGELOG.md` in the same PR.

Changes strictly to tests, CI/workflows, contributor docs, or internal scripts do not need filler changelog bullets. When a PR touches shipped plugin surfaces (`hermes_switchyard/`, bundled skills, `__init__.py`, `plugin.yaml`, `desktop/`, or install/setup/configuration guides) without changing user-visible behavior, include one visible standalone line in the PR description explaining why (`Changelog: internal-only — <specific reason>`). The standalone read-only `PR changelog check` workflow (`scripts/ci/check_pr_changelog.py`) mechanically verifies changelog evidence (or that internal-only rationale) on pull request updates and description edits when a PR touches those shipped surfaces; user-visible changes outside those paths (such as `README.md` or other docs) remain covered by the PR template and PR review.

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
