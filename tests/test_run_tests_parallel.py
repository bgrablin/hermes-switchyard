"""Contracts for the parallel offline test runner used by CI."""
from __future__ import annotations

import ast
import io
import os
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from scripts import run_tests_parallel as runner
from scripts.build_release import RELEASE_FILES
from scripts.run_tests_parallel import Shard, Target, TestRef, account, build_shards, build_targets, parse_counts

SYNTHETIC_MODULE = textwrap.dedent('''
    import os
    import tempfile
    import unittest
    from pathlib import Path


    class Heavy(unittest.TestCase):
        def test_a(self):
            pass

        def test_a_more(self):
            pass

        def test_b(self):
            pass

        def test_c(self):
            pass


    class Light(unittest.TestCase):
        def test_temp(self):
            record = os.environ["SYNTHETIC_RECORD"]
            with open(record, "a", encoding="utf-8") as handle:
                handle.write("|".join([tempfile.gettempdir(), os.environ.get("HERMES_HOME", ""),
                                       os.environ.get("SWITCHYARD_PARALLEL_WORKERS", "")]) + "\\n")
            Path(os.environ["HERMES_HOME"], "written-by-test").write_text("x", encoding="utf-8")

        @unittest.skip("synthetic skip")
        def test_skipped(self):
            pass


    class SkippedClass(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            raise unittest.SkipTest("synthetic class skip")

        def test_never(self):
            pass
''')

FAILING_MODULE = textwrap.dedent('''
    import unittest


    class Broken(unittest.TestCase):
        def test_fails(self):
            print("synthetic stdout marker")
            self.fail("synthetic failure marker")
''')


def _refs(module, cls, *methods):
    return [TestRef(module, cls, method) for method in methods]


def _shard(refs):
    refs = tuple(refs)
    return Shard("s", (Target("t", refs[0].module, refs),), refs)


class ScheduleTests(unittest.TestCase):
    def test_installed_replay_finishes_before_parallel_work_and_runs_exactly_once(self):
        replay = _refs("test_live_effort_replay", "Case", "test_wire", "test_environment")
        others = _refs("test_a", "Case", "test_a") + _refs("test_b", "Case", "test_b")
        refs = others + replay
        first, rest = runner.execution_batches(refs, build_targets(refs), 2)
        self.assertEqual(len(first), 1)
        self.assertEqual(list(first[0].tests), replay)
        self.assertEqual(len(rest), 2)
        self.assertCountEqual([ref for shard in first + rest for ref in shard.tests], refs)
        self.assertEqual(len(runner.execution_batches(refs, build_targets(refs), 1)), 1)

    def test_every_collected_test_is_scheduled_once_and_heavy_targets_start_first(self):
        refs = (
            _refs("test_mod", "Heavy", "test_slow", "test_a", "test_b", "test_c")
            + _refs("test_mod", "Light", "test_x")
            + _refs("test_other", "Other", "test_y")
        )
        split = {("test_mod", "Heavy"): (2, {"test_slow": 500.0}, {})}
        targets = build_targets(refs, split)
        scheduled = [ref for target in targets for ref in target.tests]
        self.assertCountEqual(scheduled, refs)
        names = [target.name for target in targets]
        self.assertEqual(names[0], "test_mod.Heavy[1/3]")
        self.assertEqual([ref.method for ref in targets[0].tests], ["test_slow"])
        heavy = [target for target in targets if target.name.startswith("test_mod.Heavy")]
        self.assertEqual([len(target.tests) for target in heavy], [1, 2, 1])
        rest = next(target for target in targets if target.name == "test_mod[rest]")
        self.assertEqual(rest.tests, tuple(_refs("test_mod", "Light", "test_x")))
        weights = [target.weight for target in targets]
        self.assertEqual(weights, sorted(weights, reverse=True))

    def test_known_slow_modules_are_ordered_before_unknown_ones(self):
        refs = _refs("test_unknown", "A", "test_a") + _refs("test_ux_setup_manifest", "B", "test_b")
        self.assertEqual([target.name for target in build_targets(refs, {})],
                         ["test_ux_setup_manifest", "test_unknown"])

    def test_the_configured_split_classes_exist_in_the_suite(self):
        root = Path(__file__).resolve().parent
        for module, cls in runner.SPLIT_CLASSES:
            source = (root / f"{module}.py").read_text(encoding="utf-8")
            self.assertIn(f"\nclass {cls}(", source, f"{module}.{cls} no longer exists")
            _size, known, fixed = runner.SPLIT_CLASSES[(module, cls)]
            named = [*known, *(method for methods in fixed for method in methods)]
            for method in named:
                self.assertIn(f"def {method}(", source, f"{module}.{cls}.{method} no longer exists")
            self.assertEqual(len(named), len(set(named)), f"{module}.{cls} names a method twice")

    def test_fixed_method_groups_run_together_in_one_target(self):
        refs = _refs("test_mod", "Heavy", "test_a", "test_b", "test_c", "test_d", "test_e")
        split = {("test_mod", "Heavy"): (2, {"test_e": 90.0}, {("test_a", "test_c"): 40.0, ("test_missing",): 5.0})}
        targets = build_targets(refs, split)
        by_methods = {tuple(ref.method for ref in target.tests): target for target in targets}
        self.assertEqual(set(by_methods), {("test_e",), ("test_b", "test_d"), ("test_a", "test_c")})
        self.assertEqual(by_methods[("test_a", "test_c")].weight, 40.0)
        self.assertEqual(by_methods[("test_e",)].weight, 90.0)
        self.assertCountEqual([ref for target in targets for ref in target.tests], refs)

    def test_real_exposure_class_is_covered_by_three_balanced_groups_with_shared_probes_together(self):
        root = Path(__file__).resolve().parent
        tree = ast.parse((root / "test_toolset_exposure.py").read_text(encoding="utf-8"))
        cls = next(node for node in tree.body
                   if isinstance(node, ast.ClassDef) and node.name == "RealHermesExposureTests")
        methods = [node.name for node in cls.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")]
        refs = _refs("test_toolset_exposure", "RealHermesExposureTests", *methods)
        targets = [target for target in build_targets(refs) if ".RealHermesExposureTests[" in target.name]
        self.assertEqual(len(targets), 3)
        self.assertCountEqual([ref for target in targets for ref in target.tests], refs)
        shared = {
            "test_the_real_loader_registers_every_declared_tool_under_its_documented_toolset",
            "test_explicit_toolset_pins_match_hermes_own_catalog",
            "test_a_misspelled_toolset_in_a_pin_is_named",
            "test_registered_tools_that_a_pin_leaves_out_are_not_reported_ready",
            "test_the_default_selection_matches_hermes_own_catalog",
            "test_the_documented_composition_is_ready_with_a_credential_and_needs_one",
            "test_check_exit_codes_propagate_through_the_native_cli",
        }
        homes = [target for target in targets if shared & {ref.method for ref in target.tests}]
        self.assertEqual(len(homes), 1)
        self.assertEqual({ref.method for ref in homes[0].tests}, shared)

    def test_default_workers_leave_one_cpu_free_and_cap_at_three(self):
        for cpus, expected in ((1, 1), (2, 1), (3, 2), (4, 3), (16, 3)):
            with self.subTest(cpus=cpus):
                self.assertEqual(runner.default_workers(cpus), expected)
        with mock.patch.object(runner.os, "cpu_count", return_value=None):
            self.assertEqual(runner.default_workers(), 1)

    def test_default_shard_count_is_one_per_worker(self):
        captured = {}

        def fake_build_shards(refs, targets, count):
            captured["count"] = count
            return []

        with mock.patch.object(runner, "collect", return_value=_refs("test_mod", "Case", "test_a")), \
                mock.patch.object(runner, "build_shards", side_effect=fake_build_shards), \
                mock.patch.object(runner, "ThreadPoolExecutor"), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            runner.main(["--workers", "3"])
        self.assertEqual(captured["count"], 3)

    def test_split_classes_keep_setup_heavy_classes_in_few_groups(self):
        # Reading the release blobs in one batch makes the archive build cheap enough that each
        # of these classes stays one item, so it pays its setUpClass archive build once.
        self.assertNotIn(("test_release", "ReleaseArchiveTests"), runner.SPLIT_CLASSES)
        self.assertNotIn(("test_windows_installed_archive", "WindowsInstalledArchiveTests"), runner.SPLIT_CLASSES)
        refs = _refs("test_windows_installed_archive", "WindowsInstalledArchiveTests", "test_a", "test_b")
        self.assertEqual([target.name for target in build_targets(refs)], ["test_windows_installed_archive"])

    def test_items_are_packed_longest_first_into_a_bounded_number_of_balanced_shards(self):
        refs = []
        for number in range(40):
            refs += _refs(f"test_m{number:02d}", "Case", "test_one", "test_two")
        refs += _refs("test_big", "Case", "test_slow")
        weights = {"test_big": 50.0, **{f"test_m{number:02d}": 1.0 + number % 3 for number in range(40)}}
        targets = [Target(module, module, tuple(ref for ref in refs if ref.module == module), weight)
                   for module, weight in weights.items()]
        shards = build_shards(refs, targets, 8)
        self.assertEqual(len(shards), 8)
        scheduled = [ref for shard in shards for ref in shard.tests]
        self.assertEqual(len(scheduled), len(refs))
        self.assertCountEqual(scheduled, refs)
        # The heaviest item sits alone and every other shard is within one light item of the rest.
        self.assertEqual(shards[0].weight, 50.0)
        self.assertEqual([item.name for item in shards[0].items], ["test_big"])
        light = [shard.weight for shard in shards[1:]]
        self.assertLessEqual(max(light) - min(light), 3.0)
        order = {ref: index for index, ref in enumerate(refs)}
        for shard in shards:
            self.assertEqual(list(shard.tests), sorted(shard.tests, key=order.__getitem__))
        few = [ref for target in targets[:3] for ref in target.tests]
        self.assertEqual(len(build_shards(few, targets[:3], 8)), 3)
        with self.assertRaises(runner.RunnerError):
            build_shards(refs, targets[:3], 8)

    def test_the_child_command_runs_this_script_on_a_shard_manifest(self):
        shard = _shard(_refs("test_mod", "Heavy", "test_a"))
        manifest = Path("manifest.json")
        self.assertEqual(shard.argv("python", manifest),
                         ["python", str(runner.SCRIPT), "--run-shard", str(manifest)])

    def test_the_child_hermes_home_keeps_profile_state_and_drops_installed_runtimes(self):
        with tempfile.TemporaryDirectory(prefix="switchyard-parallel-home-test-") as tmp:
            home = Path(tmp) / "home"
            skill = home / "skills" / "devops" / "docker-management" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("fixture skill", encoding="utf-8")
            (home / "config.yaml").write_text("model: fixture\n", encoding="utf-8")
            for heavy in ("installs/fake-hash/environments/fake-env/venv", "environments/fake-env",
                          "cache/x", "sessions/x", "logs/x", "skills/devops/__pycache__",
                          "runtime/x", "tools/x", "backups/x", "audio_cache/x", "image_cache/x"):
                (home / heavy).mkdir(parents=True)
                (home / heavy / "bad.txt").write_text("must not be copied", encoding="utf-8")
            (home / "skills" / "logs").mkdir()
            (home / "skills" / "logs" / "SKILL.md").write_text("nested name kept", encoding="utf-8")

            environment = runner._child_environment({"HERMES_HOME": str(home)}, Path(tmp) / "child")
            self.assertEqual(environment["PYTHONIOENCODING"], "utf-8")
            private = Path(environment["HERMES_HOME"])
            self.assertNotEqual(private, home)
            self.assertEqual((private / skill.relative_to(home)).read_text(encoding="utf-8"), "fixture skill")
            self.assertTrue((private / "config.yaml").is_file())
            self.assertTrue((private / "skills" / "logs" / "SKILL.md").is_file())
            for name in ("installs", "environments", "cache", "sessions", "logs",
                         "runtime", "tools", "backups", "audio_cache", "image_cache"):
                self.assertFalse((private / name).exists(), name)
            self.assertFalse((private / "skills" / "devops" / "__pycache__").exists())
            self.assertEqual(environment["TMPDIR"], str(Path(tmp) / "child"))
            self.assertEqual(environment["HERMES_DISABLE_LAZY_INSTALLS"], "1")
            self.assertEqual(environment["HERMES_SKIP_UPDATE_CHECK"], "1")

            missing = runner._child_environment({"HERMES_HOME": str(Path(tmp) / "absent")}, Path(tmp) / "other")
            self.assertTrue(Path(missing["HERMES_HOME"]).is_dir())

    def test_scratch_cleanup_line_reports_time_and_leftovers(self):
        with tempfile.TemporaryDirectory(prefix="switchyard-parallel-scratch-test-") as tmp:
            scratch = Path(tmp) / "scratch"
            (scratch / "a").mkdir(parents=True)
            (scratch / "a" / "file.txt").write_text("x", encoding="utf-8")
            self.assertRegex(runner._remove_scratch(scratch), r"^scratch cleanup: \d+\.\ds \(leftover=0\)$")
            self.assertFalse(scratch.exists())
            scratch.mkdir()
            (scratch / "stuck.txt").write_text("x", encoding="utf-8")
            with mock.patch.object(runner.shutil, "rmtree"):
                self.assertRegex(runner._remove_scratch(scratch), r"\(leftover=1\)$")

    def test_the_runner_is_a_repository_script_not_a_release_file(self):
        self.assertNotIn("scripts/run_tests_parallel.py", RELEASE_FILES)


class AccountingTests(unittest.TestCase):
    TARGET = _shard(_refs("test_mod", "A", "test_one", "test_two"))

    def test_unicode_shard_output_keeps_failure_summary_on_redirected_windows_streams(self):
        outcome = runner.Outcome(self.TARGET, 1, "╭─╱ Switchyard\n", "│  failure · marker\n", 1.0, errors=1)
        for encoding in ("cp1252", "utf-8"):
            with self.subTest(encoding=encoding), io.TextIOWrapper(io.BytesIO(), encoding=encoding) as stream:
                with redirect_stdout(stream):
                    runner._print_output(outcome)
                    code = runner.summarize(list(self.TARGET.tests), [self.TARGET], [outcome], 1.0, 1)
                stream.flush()
                output = stream.buffer.getvalue().decode(encoding)
                self.assertEqual(code, 1)
                for line in (outcome.stdout, outcome.stderr):
                    self.assertIn(line.strip().encode(encoding, "backslashreplace").decode(encoding), output)
                self.assertIn("FAILED (errors=1)", output)

    def test_parse_counts_reads_ok_and_failed_summaries(self):
        self.assertEqual(parse_counts("Ran 3 tests in 0.1s\n\nOK (skipped=1)\n"),
                         {"ran": 3, "skipped": 1, "failures": 0, "errors": 0, "ok": 1})
        counts = parse_counts("Ran 1 test in 0.1s\n\nFAILED (failures=2, errors=1, skipped=4)\n")
        self.assertEqual((counts["ran"], counts["failures"], counts["errors"], counts["skipped"], counts["ok"]),
                         (1, 2, 1, 4, 0))
        self.assertIsNone(parse_counts("no summary at all"))

    def test_a_clean_child_that_named_every_test_is_ok(self):
        stderr = ("test_one (test_mod.A.test_one) ... ok\n"
                  "test_two (test_mod.A.test_two)\nA docstring line ... ok\n\n"
                  "Ran 2 tests in 0.01s\n\nOK\n")
        outcome = account(self.TARGET, 0, "", stderr, 0.1)
        self.assertTrue(outcome.ok, outcome.problems)
        self.assertEqual(outcome.ran, 2)

    def test_a_test_that_never_ran_fails_the_target_even_with_exit_zero(self):
        stderr = "test_one (test_mod.A.test_one) ... ok\n\nRan 1 test in 0.01s\n\nOK\n"
        outcome = account(self.TARGET, 0, "", stderr, 0.1)
        self.assertFalse(outcome.ok)
        self.assertIn("never ran", " ".join(outcome.problems))

    def test_a_missing_summary_or_nonzero_exit_fails_the_target(self):
        self.assertFalse(account(self.TARGET, 0, "", "test_one (test_mod.A.test_one) ... ok\n", 0.1).ok)
        stderr = ("test_one (test_mod.A.test_one) ... ok\ntest_two (test_mod.A.test_two) ... ok\n"
                  "Ran 2 tests in 0.01s\n\nOK\n")
        self.assertFalse(account(self.TARGET, 1, "", stderr, 0.1).ok)
        self.assertFalse(account(self.TARGET, None, "", stderr, 0.1).ok)

    def test_more_runs_than_named_tests_is_an_accounting_failure(self):
        stderr = ("test_one (test_mod.A.test_one) ... ok\ntest_two (test_mod.A.test_two) ... ok\n"
                  "Ran 3 tests in 0.01s\n\nOK\n")
        self.assertFalse(account(self.TARGET, 0, "", stderr, 0.1).ok)

    def test_a_class_level_skip_accounts_for_its_tests_only(self):
        stderr = "setUpClass (test_mod.A) ... skipped 'no runtime'\n\nRan 0 tests in 0.0s\n\nOK (skipped=1)\n"
        outcome = account(self.TARGET, 0, "", stderr, 0.1)
        self.assertTrue(outcome.ok, outcome.problems)
        self.assertEqual(outcome.not_run, 2)
        other = _shard(_refs("test_mod", "B", "test_one"))
        self.assertFalse(account(other, 0, "", stderr, 0.1).ok)


class EndToEndTests(unittest.TestCase):
    """Run the real collector and child processes against a synthetic suite."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="switchyard-parallel-runner-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        (self.root / "tests").mkdir(parents=True)
        (self.root / "tests" / "test_synthetic.py").write_text(SYNTHETIC_MODULE, encoding="utf-8")
        self.scratch = Path(self.tmp.name) / "scratch"
        self.scratch.mkdir()
        self.home = Path(self.tmp.name) / "hermes-home"
        (self.home / "skills").mkdir(parents=True)
        (self.home / "skills" / "SKILL.md").write_text("fixture", encoding="utf-8")
        self.record = Path(self.tmp.name) / "record.txt"
        patched = {"HERMES_HOME": str(self.home), "SYNTHETIC_RECORD": str(self.record)}
        patcher = mock.patch.dict(os.environ, patched)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_all(self, split, shards):
        refs = runner.collect(sys.executable, self.root, self.scratch)
        planned = build_shards(refs, build_targets(refs, split), shards)
        outcomes = [runner.run_shard_process(shard, sys.executable, self.root, self.scratch, 120, workers=2)
                    for shard in planned]
        return refs, planned, outcomes

    def test_shards_run_exactly_their_tests_in_isolated_temp_and_home(self):
        split = {("test_synthetic", "Heavy"): (2, {"test_a": 99.0}, {})}
        refs, shards, outcomes = self.run_all(split, 2)
        self.assertEqual(len(refs), 7)
        self.assertEqual(len(shards), 2)
        for outcome in outcomes:
            self.assertTrue(outcome.ok, (outcome.shard.name, outcome.problems, outcome.stderr))
            self.assertGreater(outcome.subprocess_seconds, 0.0)
            self.assertGreaterEqual(outcome.setup_seconds, 0.0)
            self.assertGreaterEqual(outcome.cleanup_seconds, 0.0)
            phases = outcome.setup_seconds + outcome.subprocess_seconds + outcome.cleanup_seconds
            self.assertLessEqual(phases, outcome.seconds + 0.05)
            self.assertRegex(runner.shard_line(1, 2, outcome),
                             r"^\[1/2\] \S+: ok \(\d+ tests, ran=\d+ skipped=\d+\) in \d+\.\ds "
                             r"\(setup=\d+\.\ds subproc=\d+\.\ds rmtree=\d+\.\ds\)$")
        # The heaviest shard holds exactly Heavy.test_a, which must not also select test_a_more.
        self.assertEqual([ref.id for ref in outcomes[0].shard.tests], ["test_synthetic.Heavy.test_a"])
        self.assertEqual(outcomes[0].ran, 1)
        self.assertEqual(sum(outcome.ran for outcome in outcomes), 6)
        self.assertEqual(sum(outcome.not_run for outcome in outcomes), 1)
        self.assertEqual(sum(outcome.skipped for outcome in outcomes), 2)

        temp, home, workers = self.record.read_text(encoding="utf-8").strip().split("|")
        self.assertEqual(workers, "2")
        self.assertTrue(Path(temp).is_relative_to(self.scratch), temp)
        self.assertFalse(Path(temp).exists(), "the per-target temp directory was not cleaned up")
        self.assertNotEqual(Path(home), self.home)
        self.assertFalse((self.home / "written-by-test").exists(), "a child wrote to the shared HERMES_HOME")
        self.assertEqual(list(self.scratch.iterdir()), [self.scratch / "collected.json"])

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = runner.summarize(refs, shards, outcomes, 1.0, 3)
        self.assertEqual(code, 0)
        self.assertRegex(stdout.getvalue(), r"(?m)^Ran 6 tests in 1\.000s$")
        self.assertRegex(stdout.getvalue(), r"(?m)^OK \(skipped=2\)$")

    def test_a_failing_child_fails_the_run_and_keeps_its_full_output(self):
        (self.root / "tests" / "test_broken.py").write_text(FAILING_MODULE, encoding="utf-8")
        refs, shards, outcomes = self.run_all({}, 2)
        broken = next(outcome for outcome in outcomes
                      if any(ref.module == "test_broken" for ref in outcome.shard.tests))
        self.assertFalse(broken.ok)
        self.assertIn("synthetic stdout marker", broken.stdout)
        self.assertIn("synthetic failure marker", broken.stderr)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            runner._print_output(broken)
            code = runner.summarize(refs, shards, outcomes, 1.0, 10)
        self.assertEqual(code, 1)
        self.assertIn("synthetic failure marker", stdout.getvalue())
        self.assertIn(f"Failed shards: {broken.shard.name}", stdout.getvalue())
        self.assertRegex(stdout.getvalue(), r"(?m)^FAILED \(failures=1, skipped=2\)$")

    def test_a_shard_that_cannot_load_a_manifest_test_fails_closed(self):
        ghost = TestRef("test_synthetic", "Heavy", "test_ghost")
        outcome = runner.run_shard_process(_shard([ghost]), sys.executable, self.root, self.scratch, 120)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.returncode, 3)
        self.assertIn("loaded tests differ from the manifest", outcome.stderr)

    def test_an_import_error_fails_collection(self):
        (self.root / "tests" / "test_unimportable.py").write_text("import not_a_real_module_xyz\n", encoding="utf-8")
        with self.assertRaises(runner.RunnerError) as caught:
            runner.collect(sys.executable, self.root, self.scratch)
        self.assertIn("not_a_real_module_xyz", str(caught.exception))

    def test_collection_timeout_fails_closed(self):
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=runner.subprocess.TimeoutExpired(["python"], 5.0)):
            with self.assertRaisesRegex(runner.RunnerError, "timed out after 5s"):
                runner.collect(sys.executable, self.root, self.scratch, timeout=5.0)

    def test_shard_runner_exception_still_prints_aggregate_failed_summary(self):
        refs = _refs("test_mod", "A", "test_one", "test_two")
        shards = [
            _shard([refs[0]]),
            runner.Shard("shard-2", (), (refs[1],), 1.0),
        ]
        ok_outcome = runner.account(
            shards[0], 0, "", "test_one (test_mod.A.test_one) ... ok\n\nRan 1 test in 0.01s\n\nOK\n", 0.1
        )
        seen_timeouts = []

        def fake_run(shard, _python, _root, _scratch, timeout, _workers):
            seen_timeouts.append(timeout)
            if shard.name == "shard-2":
                raise OSError("vanished HERMES_HOME entry")
            return ok_outcome

        stdout = io.StringIO()
        with mock.patch.object(runner, "collect", return_value=refs), \
             mock.patch.object(runner, "build_targets", return_value=[]), \
             mock.patch.object(runner, "build_shards", return_value=shards), \
             mock.patch.object(runner, "run_shard_process", side_effect=fake_run), \
             redirect_stdout(stdout):
            code = runner.main(["-v", "--workers", "1", "--shards", "2"])
        self.assertEqual(code, 1)
        self.assertEqual(seen_timeouts, [900.0, 900.0])
        text = stdout.getvalue()
        self.assertIn("runner error: OSError: vanished HERMES_HOME entry", text)
        self.assertIn("Failed shards: shard-2", text)
        self.assertTrue(text.rstrip().endswith("FAILED"), text[-200:])


if __name__ == "__main__":
    unittest.main()
