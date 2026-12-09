#!/usr/bin/env python3
"""Run the offline unit suite in parallel ``unittest`` child processes, fail closed.

The suite is collected exactly as ``python -m unittest discover -s tests`` collects it.
Every test module becomes one target; the few classes that spawn many cold Hermes or
release-builder processes are split into small method chunks so a single slow module
cannot stall the tail. Targets run longest-first in ``python -m unittest discover``
children, each with its own temporary directory and its own copy of ``HERMES_HOME``.

The run passes only when every child exits 0 and every collected test is accounted for:
each one either ran (``-v`` names it) or belongs to a class or module whose setup skipped.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
START_DIR = "tests"

# Measured single-threaded seconds on the slowest CI host. Only the order matters:
# heavier targets start first, unknown targets count as light.
MODULE_WEIGHTS = {
    "test_toolset_exposure": 625.0,
    "test_windows_installed_archive": 164.0,
    "test_release": 106.0,
    "test_ux_setup_manifest": 61.0,
    "test_two_stage_routing": 40.0,
    "test_two_stage_wiring": 40.0,
    "test_live_effort_replay": 30.0,
    "test_native_ab_harness": 30.0,
    "test_reasoning_effort_task_isolation": 25.0,
    "test_routing_value_fixtures": 25.0,
}

# Classes split into method chunks: (chunk size, per-method weights for known-slow tests).
# A known-slow method always gets a chunk of its own; the rest are grouped by chunk size,
# because every chunk pays the class's setUpClass again.
SPLIT_CLASSES = {
    ("test_toolset_exposure", "RealHermesExposureTests"): (3, {
        "test_check_exit_codes_propagate_through_the_native_cli": 182.0,
        "test_a_saved_toolset_list_that_declined_the_plugin_toolset_is_reported": 144.0,
        "test_explicit_toolset_pins_match_hermes_own_catalog": 68.0,
        "test_the_documented_composition_is_ready_with_a_credential_and_needs_one": 53.0,
        "test_readiness_follows_the_key_of_the_provider_the_configured_route_uses": 40.0,
        "test_ensure_toolsets_cli_seeds_defaults_and_exposes_required_toolsets": 40.0,
    }),
    ("test_windows_installed_archive", "WindowsInstalledArchiveTests"): (3, {}),
    ("test_release", "ReleaseArchiveTests"): (3, {}),
}
DEFAULT_METHOD_WEIGHT = 20.0

TEMP_VARIABLES = ("TMPDIR", "TEMP", "TMP")
RAN_LINE = re.compile(r"^Ran (\d+) tests? in ", re.M)
RESULT_LINE = re.compile(r"^(OK|FAILED)(?: \(([^)\n]*)\))?\s*$", re.M)
STARTED_LINE = re.compile(r"^(\w+) \(([\w.]+)\)", re.M)
SETUP_SKIP_LINE = re.compile(r"^(setUpClass|setUpModule) \(([\w.]+)\) \.\.\. skipped", re.M)

COLLECT_CODE = r"""
import json, sys, unittest
loader = unittest.TestLoader()
suite = loader.discover(sys.argv[1])
tests = []
def walk(node):
    for item in node:
        if isinstance(item, unittest.TestSuite):
            walk(item)
        else:
            kind = type(item)
            tests.append([kind.__module__, kind.__qualname__, getattr(item, "_testMethodName", ""), item.id()])
walk(suite)
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump({"tests": tests, "errors": [str(error) for error in loader.errors]}, handle)
"""


class RunnerError(RuntimeError):
    """The suite could not be collected or accounted for; the run must fail."""


@dataclass(frozen=True)
class TestRef:
    module: str
    cls: str
    method: str

    @property
    def id(self) -> str:
        return f"{self.module}.{self.cls}.{self.method}"


@dataclass
class Target:
    name: str
    module: str
    tests: tuple[TestRef, ...]
    patterns: tuple[str, ...] = ()
    weight: float = 0.0

    def argv(self, python: str) -> list[str]:
        command = [python, "-m", "unittest", "discover", "-s", START_DIR, "-p", f"{self.module}.py", "-v"]
        for pattern in self.patterns:
            command.extend(["-k", pattern])
        return command


@dataclass
class Outcome:
    target: Target
    returncode: int | None
    stdout: str
    stderr: str
    seconds: float
    ran: int = 0
    skipped: int = 0
    failures: int = 0
    errors: int = 0
    not_run: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.problems


def collect(python: str, root: Path, scratch: Path) -> list[TestRef]:
    """Collect the suite in a child exactly as ``unittest discover -s tests`` would."""
    output = scratch / "collected.json"
    try:
        environment = _child_environment(os.environ, scratch / "collect")
        completed = subprocess.run(
            [python, "-c", COLLECT_CODE, START_DIR, str(output)],
            cwd=root, env=environment, capture_output=True, encoding="utf-8", errors="replace",
        )
    finally:
        shutil.rmtree(scratch / "collect", ignore_errors=True)
    if completed.returncode != 0 or not output.is_file():
        raise RunnerError(f"test collection failed ({completed.returncode}):\n{completed.stdout}{completed.stderr}")
    data = json.loads(output.read_text(encoding="utf-8"))
    if data["errors"]:
        raise RunnerError("test collection reported import errors:\n" + "\n".join(data["errors"]))
    refs = []
    for module, cls, method, test_id in data["tests"]:
        ref = TestRef(module, cls, method)
        if module.startswith("unittest.") or "." in module or ref.id != test_id:
            raise RunnerError(f"cannot schedule collected test {test_id!r} by module and method name")
        refs.append(ref)
    if not refs:
        raise RunnerError("collection found no tests")
    if len(set(refs)) != len(refs):
        raise RunnerError("collection returned the same test id twice")
    return refs


def build_targets(refs: list[TestRef], split_classes=None) -> list[Target]:
    """Group tests into module targets, chunking split classes, heaviest first."""
    split_classes = SPLIT_CLASSES if split_classes is None else split_classes
    by_module: dict[str, list[TestRef]] = {}
    for ref in refs:
        by_module.setdefault(ref.module, []).append(ref)
    targets = []
    for module, tests in by_module.items():
        module_weight = MODULE_WEIGHTS.get(module, 1.0)
        split = {cls for (mod, cls) in split_classes if mod == module}
        rest = [ref for ref in tests if ref.cls not in split]
        if not split:
            targets.append(Target(module, module, tuple(tests), weight=module_weight))
            continue
        for cls in sorted(split):
            size, known = split_classes[(module, cls)]
            members = [ref for ref in tests if ref.cls == cls]
            solo = [ref for ref in members if ref.method in known]
            grouped = [ref for ref in members if ref.method not in known]
            chunks = [[ref] for ref in solo]
            chunks += [grouped[index:index + max(1, size)] for index in range(0, len(grouped), max(1, size))]
            for number, chunk in enumerate(chunks, start=1):
                targets.append(Target(
                    f"{module}.{cls}[{number}/{len(chunks)}]",
                    module,
                    tuple(chunk),
                    patterns=tuple(f"*{ref.id}" for ref in chunk),
                    weight=sum(known.get(ref.method, DEFAULT_METHOD_WEIGHT) for ref in chunk),
                ))
        if rest:
            classes = sorted({ref.cls for ref in rest})
            targets.append(Target(
                f"{module}[rest]",
                module,
                tuple(rest),
                patterns=tuple(f"*{module}.{cls}.*" for cls in classes),
                weight=max(1.0, module_weight / 10),
            ))
    scheduled = [ref for target in targets for ref in target.tests]
    if sorted(scheduled, key=lambda ref: ref.id) != sorted(refs, key=lambda ref: ref.id):
        raise RunnerError("the schedule does not cover every collected test exactly once")
    return sorted(targets, key=lambda target: (-target.weight, target.name))


def parse_counts(text: str) -> dict[str, int] | None:
    """Return ran/skipped/failures/errors from a unittest summary, or None when absent."""
    ran = RAN_LINE.findall(text)
    results = RESULT_LINE.findall(text)
    if not ran or not results:
        return None
    counts = {"ran": int(ran[-1]), "skipped": 0, "failures": 0, "errors": 0}
    status, detail = results[-1]
    for part in filter(None, (piece.strip() for piece in detail.split(","))):
        key, _, value = part.partition("=")
        key = key.strip().replace(" ", "_")
        if key in counts and value.strip().isdigit():
            counts[key] = int(value)
        elif key in {"expected_failures", "unexpected_successes"}:
            counts.setdefault(key, int(value))
    counts["ok"] = int(status == "OK")
    return counts


def account(target: Target, returncode: int | None, stdout: str, stderr: str, seconds: float) -> Outcome:
    """Check that one child ran exactly the tests it was given."""
    outcome = Outcome(target, returncode, stdout, stderr, seconds)
    if returncode != 0:
        outcome.problems.append(f"exit code {returncode}")
    counts = parse_counts(stderr)
    if counts is None:
        outcome.problems.append("no unittest summary ('Ran N tests' and OK/FAILED) in the child output")
        return outcome
    outcome.ran, outcome.skipped = counts["ran"], counts["skipped"]
    outcome.failures, outcome.errors = counts["failures"], counts["errors"]
    if not counts["ok"]:
        outcome.problems.append("unittest reported FAILED")

    expected = {ref.id: ref for ref in target.tests}
    started = {test_id for method, test_id in STARTED_LINE.findall(stderr)
               if test_id in expected and test_id.endswith(f".{method}")}
    skipped_scopes = {scope for _kind, scope in SETUP_SKIP_LINE.findall(stderr)}
    not_run = {test_id for test_id, ref in expected.items()
               if test_id not in started and ({f"{ref.module}.{ref.cls}", ref.module} & skipped_scopes)}
    missing = set(expected) - started - not_run
    outcome.not_run = len(not_run)
    if missing:
        outcome.problems.append(f"{len(missing)} scheduled test(s) never ran: {', '.join(sorted(missing)[:5])}")
    if counts["ran"] != len(started):
        outcome.problems.append(f"child ran {counts['ran']} tests but {len(started)} scheduled tests were named")
    return outcome


def _child_environment(base: os._Environ | dict[str, str], temp: Path) -> dict[str, str]:
    """Give one child its own temp directory and, when set, its own copy of HERMES_HOME."""
    temp.mkdir(parents=True, exist_ok=True)
    environment = dict(base)
    for name in TEMP_VARIABLES:
        environment[name] = str(temp)
    home = base.get("HERMES_HOME")
    if home:
        private = temp / "hermes-home"
        if Path(home).is_dir():
            shutil.copytree(home, private, symlinks=True)
        environment["HERMES_HOME"] = str(private)
    return environment


def run_target(target: Target, python: str, root: Path, scratch: Path, timeout: float) -> Outcome:
    temp = Path(tempfile.mkdtemp(prefix="target-", dir=scratch))
    started = time.monotonic()
    try:
        environment = _child_environment(os.environ, temp / "tmp")
        try:
            completed = subprocess.run(
                target.argv(python), cwd=root, env=environment, capture_output=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
            returncode, stdout, stderr = completed.returncode, completed.stdout, completed.stderr
        except subprocess.TimeoutExpired as exc:
            returncode = None
            stdout = _text(exc.stdout)
            stderr = _text(exc.stderr) + f"\n[runner] timed out after {timeout:.0f}s\n"
    finally:
        shutil.rmtree(temp, ignore_errors=True)
    outcome = account(target, returncode, stdout, stderr, time.monotonic() - started)
    if returncode is None:
        outcome.problems.insert(0, f"timed out after {timeout:.0f}s")
    return outcome


def _text(value) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def _print_output(outcome: Outcome, *, stream=None) -> None:
    stream = stream or sys.stdout
    stream.write(f"\n===== {outcome.target.name}: stdout =====\n{outcome.stdout}")
    stream.write(f"\n===== {outcome.target.name}: stderr =====\n{outcome.stderr}\n")
    stream.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, default=min(4, max(1, os.cpu_count() or 2)))
    parser.add_argument("-v", "--verbose", action="store_true", help="print every child's full output")
    parser.add_argument("--top-slow", type=int, default=10, metavar="N")
    parser.add_argument("--timeout", type=float, default=1800.0, help="seconds allowed per target")
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be at least 1")

    python = sys.executable
    wall = time.monotonic()
    scratch = Path(tempfile.mkdtemp(prefix="switchyard-parallel-tests-"))
    try:
        try:
            refs = collect(python, ROOT, scratch)
            targets = build_targets(refs)
        except RunnerError as exc:
            print(f"run_tests_parallel: {exc}", file=sys.stderr)
            return 2
        print(f"Collected {len(refs)} tests in {len({ref.module for ref in refs})} modules; "
              f"running {len(targets)} targets on {args.workers} workers", flush=True)
        outcomes: list[Outcome] = []
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(run_target, target, python, ROOT, scratch, args.timeout) for target in targets]
            for future in as_completed(futures):
                outcome = future.result()
                outcomes.append(outcome)
                state = "ok" if outcome.ok else "FAILED"
                print(f"[{len(outcomes)}/{len(targets)}] {outcome.target.name}: {state} "
                      f"(ran={outcome.ran} skipped={outcome.skipped}) in {outcome.seconds:.1f}s", flush=True)
                if args.verbose or not outcome.ok:
                    _print_output(outcome)
                if not outcome.ok:
                    print(f"[runner] {outcome.target.name}: " + "; ".join(outcome.problems), flush=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    seconds = time.monotonic() - wall
    return summarize(refs, targets, outcomes, seconds, args.top_slow)


def summarize(refs, targets, outcomes, seconds, top_slow) -> int:
    failed = [outcome for outcome in outcomes if not outcome.ok]
    if len(outcomes) != len(targets):
        failed.append(None)
    ran = sum(outcome.ran for outcome in outcomes)
    skipped = sum(outcome.skipped for outcome in outcomes)
    failures = sum(outcome.failures for outcome in outcomes)
    errors = sum(outcome.errors for outcome in outcomes)
    not_run = sum(outcome.not_run for outcome in outcomes)
    print("\n" + "=" * 70)
    print(f"Slowest {min(top_slow, len(outcomes))} targets:")
    for outcome in sorted(outcomes, key=lambda item: -item.seconds)[:max(0, top_slow)]:
        print(f"  {outcome.seconds:8.1f}s  {outcome.target.name} ({len(outcome.target.tests)} tests)")
    print(f"Collected {len(refs)} tests; ran {ran}, skipped {skipped}, failures {failures}, errors {errors}, "
          f"not run under a skipped setUpClass/setUpModule {not_run}")
    if ran + not_run != len(refs) and not failed:
        failed.append(None)
        print(f"[runner] accounting mismatch: {ran} ran + {not_run} not run != {len(refs)} collected")
    print("-" * 70)
    print(f"Ran {ran} tests in {seconds:.3f}s")
    print()
    details = [f"{name}={value}" for name, value in (("failures", failures), ("errors", errors),
                                                     ("skipped", skipped)) if value]
    if failed:
        names = [outcome.target.name for outcome in failed if outcome is not None]
        print("Failed targets: " + (", ".join(names) or "accounting"))
        print("FAILED" + (f" ({', '.join(details)})" if details else ""))
        return 1
    print("OK" + (f" ({', '.join(details)})" if details else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
