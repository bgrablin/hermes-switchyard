## Summary

<!-- Describe the behavior changed and why. -->

## Checks run

- [ ] `python3 -m unittest discover -s tests -v`
- [ ] `python3 evaluation/evaluate.py --validate`
- [ ] `python3 scripts/check_portability.py` and `python3 scripts/check_portability.py --history`
- [ ] Other checks (list below, e.g. `hermes plugins validate --json .`, `hermes plugins doctor --ci .`, `ruff`, `actionlint` / `shellcheck`, release build/verify):

## Evidence and test boundaries

<!-- Be explicit about what was verified and what remains unmeasured:
- Note when a result is synthetic only.
- Note when a live provider or real GUI check is still pending.
- Note when no comparative benchmark has been measured.
-->

## Public-safe check

- [ ] No API keys, tokens, credentials, raw UI captures, personal paths, private hostnames, or lab notes are included.
- [ ] Every commit is signed and GitHub-verified, and no claim exceeds what the code and checks establish.
