#!/usr/bin/env python3
"""Run the offline unit suite in a few parallel ``unittest`` shard processes, fail closed.

The suite is collected exactly as ``python -m unittest discover -s tests`` collects it.
Every test module becomes one work item; the few classes that spawn many cold Hermes or
release-builder processes are split into method groups so a single slow module cannot
stall the tail. Methods that share a lazily cached probe stay together in one item.
The installed effort replay checks wall-clock deadlines and runs alone before fan-out.
Remaining work items are packed longest-first into balanced shards, one per worker
by default, so the run pays one cold Python start per shard rather than one per module.
The default worker count leaves one CPU free and stays at three or fewer. Each shard runs in one child process with its own
temporary directory and its own lightweight copy of ``HERMES_HOME``, and loads only the
exact test ids in its manifest.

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
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).resolve()
START_DIR = "tests"
WORKERS_VARIABLE = "SWITCHYARD_PARALLEL_WORKERS"

# Estimated single-threaded seconds on the slowest CI host (Windows), after the batched
# release blob read and the shared exposure probes. Only relative size matters: heavier items
# are packed first, unknown modules count as light.
MODULE_WEIGHTS = {
    "test_toolset_exposure": 150.0,
    "test_ux_setup_manifest": 61.0,
    "test_two_stage_routing": 40.0,
    "test_two_stage_wiring": 40.0,
    "test_live_effort_replay": 30.0,
    "test_native_ab_harness": 30.0,
    "test_reasoning_effort_hermes_integration": 25.0,
    "test_reasoning_effort_task_isolation": 25.0,
    "test_windows_installed_archive": 25.0,
    "test_browser_use": 15.0,
    "test_native_tool_invocation": 15.0,
    "test_release": 12.0,
}

# Classes split into method groups: (group size, per-method weights for known-slow tests,
# fixed groups). A known-slow method always gets an item of its own; a fixed group is one
# item whose methods always run in the same child, so the lazy probes they share launch once;
# the rest are grouped by size, because every group that lands in another shard pays the
# class's setUpClass again.
SPLIT_CLASSES = {
    ("test_toolset_exposure", "RealHermesExposureTests"): (3, {}, {
        # Read-only status commands on the unmodified default profile: two shared cold Hermes
        # probes (without and with a credential) plus the injected catalog-fault launch.
        (
            "test_the_real_loader_registers_every_declared_tool_under_its_documented_toolset",
            "test_explicit_toolset_pins_match_hermes_own_catalog",
            "test_a_misspelled_toolset_in_a_pin_is_named",
            "test_registered_tools_that_a_pin_leaves_out_are_not_reported_ready",
            "test_the_default_selection_matches_hermes_own_catalog",
            "test_the_documented_composition_is_ready_with_a_credential_and_needs_one",
            "test_check_exit_codes_propagate_through_the_native_cli",
        ): 70.0,
        # Four cold starts: the ensure-toolsets pair and the two readiness launches.
        (
            "test_ensure_toolsets_cli_seeds_defaults_and_exposes_required_toolsets",
            "test_readiness_follows_the_key_of_the_provider_the_configured_route_uses",
        ): 88.0,
        # Five cold starts, one per scenario with its own profile.
        (
            "test_a_default_install_hides_jev_computer_use_and_is_ready",
            "test_a_saved_toolset_list_that_declined_the_plugin_toolset_is_reported",
            "test_a_registration_another_owner_already_holds_is_a_registration_failure",
            "test_a_failed_availability_check_is_reported_with_its_own_reason",
            "test_a_globally_disabled_toolset_is_not_reported_callable_even_when_pinned",
        ): 110.0,
    }),
}
DEFAULT_METHOD_WEIGHT = 20.0

# Top-level HERMES_HOME entries a child never gets a copy of. Installed runtimes and
# virtual environments are large and record absolute paths that break once relocated;
# caches, sessions, logs, backups, and the runtime and tool trees that ``hermes plugins
# validate`` creates are not profile state the suite relies on.
HOME_COPY_EXCLUDES = frozenset({
    "installs", "environments", "venv", ".venv", "cache", ".cache", "sessions", "logs",
    "runtime", "tools", "backups", "audio_cache", "image_cache",
})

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
    """One work item: a whole module, or a group of methods from a split class."""

    name: str
    module: str
    tests: tuple[TestRef, ...]
    weight: float = 0.0


@dataclass
class Shard:
    """The tests one child process runs, in collection order."""

    name: str
    items: tuple[Target, ...]
    tests: tuple[TestRef, ...]
    weight: float = 0.0

    def argv(self, python: str, manifest: Path) -> list[str]:
        return [python, str(SCRIPT), "--run-shard", str(manifest)]


@dataclass
class Outcome:
    shard: Shard
    returncode: int | None
    stdout: str
    stderr: str
    seconds: float
    ran: int = 0
    skipped: int = 0
    failures: int = 0
    errors: int = 0
    not_run: int = 0
    setup_seconds: float = 0.0
    subprocess_seconds: float = 0.0
    cleanup_seconds: float = 0.0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.problems


DEFAULT_SHARD_TIMEOUT_SECONDS = 900.0
COLLECT_TIMEOUT_SECONDS = 120.0


def collect(python: str, root: Path, scratch: Path, *, timeout: float = COLLECT_TIMEOUT_SECONDS) -> list[TestRef]:
    """Collect the suite in a child exactly as ``unittest discover -s tests`` would."""
    output = scratch / "collected.json"
    try:
        environment = _child_environment(os.environ, scratch / "collect")
        try:
            completed = subprocess.run(
                [python, "-c", COLLECT_CODE, START_DIR, str(output)],
                cwd=root, env=environment, capture_output=True, encoding="utf-8", errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RunnerError(f"test collection timed out after {timeout:.0f}s") from exc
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
    """Group tests into module items, splitting configured classes, heaviest first."""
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
            size, known, fixed = split_classes[(module, cls)]
            members = [ref for ref in tests if ref.cls == cls]
            fixed_chunks = []
            for methods, weight in fixed.items():
                chunk = [ref for ref in members if ref.method in methods]
                if chunk:
                    fixed_chunks.append((chunk, weight))
            taken = {ref for chunk, _weight in fixed_chunks for ref in chunk}
            solo = [ref for ref in members if ref not in taken and ref.method in known]
            grouped = [ref for ref in members if ref not in taken and ref.method not in known]
            chunks = [([ref], known[ref.method]) for ref in solo]
            chunks += [(grouped[index:index + max(1, size)], None) for index in range(0, len(grouped), max(1, size))]
            chunks += fixed_chunks
            for number, (chunk, weight) in enumerate(chunks, start=1):
                targets.append(Target(
                    f"{module}.{cls}[{number}/{len(chunks)}]",
                    module,
                    tuple(chunk),
                    weight=weight if weight is not None
                    else sum(known.get(ref.method, DEFAULT_METHOD_WEIGHT) for ref in chunk),
                ))
        if rest:
            targets.append(Target(f"{module}[rest]", module, tuple(rest),
                                  weight=max(1.0, module_weight / 10)))
    scheduled = [ref for target in targets for ref in target.tests]
    if sorted(scheduled, key=lambda ref: ref.id) != sorted(refs, key=lambda ref: ref.id):
        raise RunnerError("the schedule does not cover every collected test exactly once")
    return sorted(targets, key=lambda target: (-target.weight, target.name))


def build_shards(refs: list[TestRef], targets: list[Target], count: int) -> list[Shard]:
    """Pack items longest-processing-time first into at most ``count`` balanced shards.

    Each shard lists its tests in collection order, so a class or module that lands in one
    shard keeps its tests together and runs its setUpClass and setUpModule once there.
    """
    count = max(1, min(count, len(targets)))
    bins: list[list[Target]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for target in sorted(targets, key=lambda target: (-target.weight, target.name)):
        index = min(range(count), key=lambda number: (loads[number], number))
        bins[index].append(target)
        loads[index] += target.weight
    order = {ref: index for index, ref in enumerate(refs)}
    shards = []
    for index, items in enumerate(bins):
        if not items:
            continue
        tests = sorted((ref for item in items for ref in item.tests), key=order.__getitem__)
        shards.append(Shard(f"shard-{index + 1}", tuple(items), tuple(tests), loads[index]))
    scheduled = [ref for shard in shards for ref in shard.tests]
    if len(scheduled) != len(refs) or set(scheduled) != set(refs):
        raise RunnerError("the shards do not cover every collected test exactly once")
    return sorted(shards, key=lambda shard: (-shard.weight, shard.name))


def execution_batches(refs: list[TestRef], targets: list[Target], count: int) -> list[list[Shard]]:
    """Run the deadline-sensitive installed replay without competing suite workers."""
    module = "test_live_effort_replay"
    isolated = [ref for ref in refs if ref.module == module]
    if count <= 1 or not isolated or len(isolated) == len(refs):
        return [build_shards(refs, targets, count)]
    replay, = build_shards(isolated, [item for item in targets if item.module == module], 1)
    replay.name = "installed-replay"
    remaining = build_shards([ref for ref in refs if ref.module != module],
                             [item for item in targets if item.module != module], count)
    return [[replay], remaining]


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


def account(shard: Shard, returncode: int | None, stdout: str, stderr: str, seconds: float) -> Outcome:
    """Check that one child ran exactly the tests it was given."""
    outcome = Outcome(shard, returncode, stdout, stderr, seconds)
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

    expected = {ref.id: ref for ref in shard.tests}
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
    if len(started) + len(not_run) != len(expected):
        outcome.problems.append(f"{len(started)} ran + {len(not_run)} not run != {len(expected)} scheduled")
    return outcome


def _ignore_heavy_home_entries(home: Path):
    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = {name for name in names if name == "__pycache__"}
        if Path(directory) == home:
            skipped |= {name for name in names if name in HOME_COPY_EXCLUDES}
        return skipped
    return ignore


def _child_environment(base: os._Environ | dict[str, str], temp: Path) -> dict[str, str]:
    """Give one child its own temp directory and, when set, its own copy of HERMES_HOME.

    Only lightweight profile state is copied (skills, config, plugins, plugin data);
    installed runtimes, caches, sessions, and logs stay behind.
    """
    temp.mkdir(parents=True, exist_ok=True)
    environment = dict(base)
    for name in TEMP_VARIABLES:
        environment[name] = str(temp)
    # The parent decodes both captured pipes as UTF-8, including on Windows.
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    environment["HERMES_SKIP_UPDATE_CHECK"] = "1"
    home = base.get("HERMES_HOME")
    if home:
        private = temp / "hermes-home"
        source = Path(home)
        if source.is_dir():
            shutil.copytree(source, private, symlinks=True, ignore=_ignore_heavy_home_entries(source))
        private.mkdir(parents=True, exist_ok=True)
        environment["HERMES_HOME"] = str(private)
    return environment


def run_shard_process(shard: Shard, python: str, root: Path, scratch: Path, timeout: float,
                      workers: int = 1) -> Outcome:
    temp = Path(tempfile.mkdtemp(prefix="shard-", dir=scratch))
    started = time.monotonic()
    ran_from = ran_until = started
    try:
        manifest = temp / "manifest.json"
        manifest.write_text(json.dumps({"start_dir": START_DIR, "tests": [ref.id for ref in shard.tests]}),
                            encoding="utf-8")
        environment = _child_environment(os.environ, temp / "tmp")
        environment[WORKERS_VARIABLE] = str(workers)
        ran_from = time.monotonic()
        try:
            completed = subprocess.run(
                shard.argv(python, manifest), cwd=root, env=environment, capture_output=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
            returncode, stdout, stderr = completed.returncode, completed.stdout, completed.stderr
        except subprocess.TimeoutExpired as exc:
            returncode = None
            stdout = _text(exc.stdout)
            stderr = _text(exc.stderr) + f"\n[runner] timed out after {timeout:.0f}s\n"
        ran_until = time.monotonic()
    finally:
        cleaning = time.monotonic()
        shutil.rmtree(temp, ignore_errors=True)
        finished = time.monotonic()
    outcome = account(shard, returncode, stdout, stderr, finished - started)
    outcome.setup_seconds = ran_from - started
    outcome.subprocess_seconds = max(0.0, ran_until - ran_from)
    outcome.cleanup_seconds = finished - cleaning
    if returncode is None:
        outcome.problems.insert(0, f"timed out after {timeout:.0f}s")
    return outcome


def shard_line(number: int, total: int, outcome: Outcome) -> str:
    """One progress line per finished shard, with where its wall time went."""
    state = "ok" if outcome.ok else "FAILED"
    return (f"[{number}/{total}] {outcome.shard.name}: {state} "
            f"({len(outcome.shard.tests)} tests, ran={outcome.ran} skipped={outcome.skipped}) "
            f"in {outcome.seconds:.1f}s (setup={outcome.setup_seconds:.1f}s "
            f"subproc={outcome.subprocess_seconds:.1f}s rmtree={outcome.cleanup_seconds:.1f}s)")


def _remove_scratch(scratch: Path) -> str:
    """Delete the run's scratch tree and describe how long that took and what is left."""
    started = time.monotonic()
    shutil.rmtree(scratch, ignore_errors=True)
    seconds = time.monotonic() - started
    try:
        leftover = sum(1 for _ in scratch.rglob("*")) if scratch.exists() else 0
    except OSError:
        leftover = -1
    return f"scratch cleanup: {seconds:.1f}s (leftover={leftover})"


def _flatten(node) -> list[unittest.TestCase]:
    tests = []
    for item in node:
        tests.extend(_flatten(item) if isinstance(item, unittest.TestSuite) else [item])
    return tests


def run_shard(manifest: Path) -> int:
    """Child side: load exactly the manifest's test ids and run them like ``discover -s``."""
    data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    # Match ``python -m unittest discover -s tests``: the start directory first, then the
    # working directory, and not this script's own directory.
    script_dir = SCRIPT.parent
    sys.path[:] = [entry for entry in sys.path if Path(entry or os.curdir).resolve() != script_dir]
    sys.path.insert(0, os.getcwd())
    sys.path.insert(0, os.path.abspath(data["start_dir"]))
    names = list(data["tests"])
    suite = unittest.TestLoader().loadTestsFromNames(names)
    loaded = [test.id() for test in _flatten(suite)]
    if loaded != names:
        unexpected = sorted(set(loaded) - set(names))[:5]
        absent = sorted(set(names) - set(loaded))[:5]
        print(f"[shard] loaded tests differ from the manifest; unexpected {unexpected}, absent {absent}",
              file=sys.stderr, flush=True)
        return 3
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def _text(value) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def _print_output(outcome: Outcome, *, stream=None) -> None:
    stream = stream or sys.stdout
    for label, data in (("stdout", outcome.stdout), ("stderr", outcome.stderr)):
        text = f"\n===== {outcome.shard.name}: {label} =====\n{data}"
        try:
            stream.write(text)
        except UnicodeEncodeError:
            # A redirected legacy Windows stream can reject a child's terminal graphics.
            stream.write(text.encode(stream.encoding, "backslashreplace").decode(stream.encoding))
    stream.write("\n")
    stream.flush()


def default_workers(cpu_count: int | None = None) -> int:
    """Leave one CPU for the runner and the host; never more than three by default."""
    cpus = os.cpu_count() if cpu_count is None else cpu_count
    return min(3, max(1, (cpus or 2) - 1))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, default=default_workers(),
                        help="concurrent shard processes (default: CPU count minus one, at most 3)")
    parser.add_argument("--shards", type=int, default=0, metavar="N",
                        help="shards for the parallel batch (default: one per worker)")
    parser.add_argument("-v", "--verbose", action="store_true", help="print every child's full output")
    parser.add_argument("--top-slow", type=int, default=10, metavar="N")
    parser.add_argument("--timeout", type=float, default=DEFAULT_SHARD_TIMEOUT_SECONDS,
                        help="seconds allowed per shard (default: 900)")
    parser.add_argument("--run-shard", type=Path, metavar="MANIFEST", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.run_shard is not None:
        return run_shard(args.run_shard)
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.shards < 0:
        parser.error("--shards must not be negative")

    python = sys.executable
    wall = time.monotonic()
    scratch = Path(tempfile.mkdtemp(prefix="switchyard-parallel-tests-"))
    try:
        try:
            refs = collect(python, ROOT, scratch)
            targets = build_targets(refs)
            batches = execution_batches(refs, targets, args.shards or args.workers)
            shards = [shard for batch in batches for shard in batch]
        except RunnerError as exc:
            print(f"run_tests_parallel: {exc}", file=sys.stderr)
            return 2
        print(f"Collected {len(refs)} tests in {len({ref.module for ref in refs})} modules; "
              f"packed {len(targets)} items into {len(shards)} shards on {args.workers} workers", flush=True)
        outcomes: list[Outcome] = []
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for batch in batches:
                workers = min(args.workers, len(batch))
                futures = {pool.submit(run_shard_process, shard, python, ROOT, scratch, args.timeout, workers): shard
                           for shard in batch}
                for future in as_completed(futures):
                    try:
                        outcome = future.result()
                    except Exception as exc:  # noqa: BLE001 -- report as a failed shard, keep the summary
                        outcome = Outcome(futures[future], None, "", f"[runner] {type(exc).__name__}: {exc}\n", 0.0)
                        outcome.problems.append(f"runner error: {type(exc).__name__}: {exc}")
                    outcomes.append(outcome)
                    print(shard_line(len(outcomes), len(shards), outcome), flush=True)
                    if args.verbose or not outcome.ok:
                        _print_output(outcome)
                    if not outcome.ok:
                        print(f"[runner] {outcome.shard.name}: " + "; ".join(outcome.problems), flush=True)
    finally:
        print(_remove_scratch(scratch), flush=True)

    seconds = time.monotonic() - wall
    return summarize(refs, shards, outcomes, seconds, args.top_slow)


def summarize(refs, shards, outcomes, seconds, top_slow) -> int:
    failed = [outcome for outcome in outcomes if not outcome.ok]
    if len(outcomes) != len(shards):
        failed.append(None)
    ran = sum(outcome.ran for outcome in outcomes)
    skipped = sum(outcome.skipped for outcome in outcomes)
    failures = sum(outcome.failures for outcome in outcomes)
    errors = sum(outcome.errors for outcome in outcomes)
    not_run = sum(outcome.not_run for outcome in outcomes)
    print("\n" + "=" * 70)
    print(f"Slowest {min(top_slow, len(outcomes))} shards:")
    for outcome in sorted(outcomes, key=lambda item: -item.seconds)[:max(0, top_slow)]:
        print(f"  {outcome.seconds:8.1f}s  {outcome.shard.name} ({len(outcome.shard.tests)} tests, "
              f"{len(outcome.shard.items)} items)")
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
        names = [outcome.shard.name for outcome in failed if outcome is not None]
        print("Failed shards: " + (", ".join(names) or "accounting"))
        print("FAILED" + (f" ({', '.join(details)})" if details else ""))
        return 1
    print("OK" + (f" ({', '.join(details)})" if details else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
