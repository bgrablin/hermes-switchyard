## Summary

<!-- Describe the behavior changed and why. -->

## Checks run

- [ ] `"$HERMES_PYTHON" scripts/dev_check.py --json` (offline compile, portability, pinned Ruff, native `validate` / `doctor --ci` / schema & handler checks, parallel unit suite, and `evaluation/evaluate.py --validate`)
- [ ] `python3 scripts/check_portability.py --history` and `python3 scripts/build_release.py --source-sha "$(git rev-parse --verify HEAD)" --output-dir <tmp>` (when touching `RELEASE_FILES` or release verification)
- [ ] Other checks (list below, e.g. targeted `unittest`, `actionlint` / `shellcheck` for workflow edits):

## Evidence and test boundaries

<!-- Be explicit about what was verified and what remains unmeasured:
- Note when a result is synthetic only.
- Note when a live provider or real GUI check is still pending.
- Note when no comparative benchmark has been measured.
-->

## Public-safe check

- [ ] No API keys, tokens, credentials, raw UI captures, personal paths, private hostnames, or lab notes are included.
- [ ] Every commit is signed and GitHub-verified, and no claim exceeds what the code and checks establish.
