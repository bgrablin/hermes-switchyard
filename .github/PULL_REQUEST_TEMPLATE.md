## Summary

<!-- Describe the behavior changed and why. -->

## Changelog

- [ ] Added/updated a brief user-oriented bullet under `CHANGELOG.md` `## Unreleased` (for any user-visible change, even if only docs or scripts changed), folded `## Unreleased` for a release, or confirmed this PR is internal-only.

<!-- If touching shipped files with no user-visible change, add one visible standalone line below (no placeholders):
Changelog: internal-only — <specific reason user behavior is unchanged>
-->

## Checks run

- [ ] `"$HERMES_PYTHON" scripts/dev_check.py --json` (see `docs/CI.md` for step selection)
- [ ] `python3 scripts/check_portability.py --history` and `python3 scripts/build_release.py --source-sha "$(git rev-parse --verify HEAD)" --output-dir <tmp>` (when touching `RELEASE_FILES` or release verification)
- [ ] Other checks (list below, e.g. targeted `unittest`, `actionlint` / `shellcheck` for workflow edits):

## Evidence and test boundaries

<!-- Be explicit about what was verified and what remains unmeasured:
- Note when a result is synthetic only.
- Note when a live provider or real GUI check is still pending.
- Note when no comparative benchmark has been measured.
- For a bug fix (skip otherwise): the failing check red before the change, the same check green after, the regression test kept, and, when a loopback script covers it, its sanitized `--json` fields (see `CONTRIBUTING.md`).
-->

## Public-safe check

- [ ] No API keys, tokens, credentials, raw UI captures, personal paths, private hostnames, or lab notes are included.
- [ ] Every commit is signed and GitHub-verified, and no claim exceeds what the code and checks establish.
