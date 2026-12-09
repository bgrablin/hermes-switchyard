"""Contracts for the parallel offline test runner used by CI."""
from __future__ import annotations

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
from scripts.run_tests_parallel import TestRef, Target, account, build_targets, parse_counts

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
                handle.write(tempfile.gettempdir() + "|" + os.environ.get("HERMES_HOME", "") + "\\n")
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


class ScheduleTests(unittest.TestCase):
    def test_every_collected_test_is_scheduled_once_and_heavy_targets_start_first(self):
        refs = (
            _refs("test_mod", "Heavy", "test_slow", "test_a", "test_b", "test_c")
            + _refs("test_mod", "Light", "test_x")
            + _refs("test_other", "Other", "test_y")
        )
        split = {("test_mod", "Heavy"): (2, {"test_slow": 500.0})}
        targets = build_targets(refs, split)
        scheduled = [ref for target in targets for ref in target.tests]
        self.assertCountEqual(scheduled, refs)
        names = [target.name for target in targets]
        self.assertEqual(names[0], "test_mod.Heavy[1/3]")
        self.assertEqual([ref.method for ref in targets[0].tests], ["test_slow"])
        heavy = [target for target in targets if target.name.startswith("test_mod.Heavy")]
        self.assertEqual([len(target.tests) for target in heavy], [1, 2, 1])
        self.assertEqual(heavy[0].patterns, ("*test_mod.Heavy.test_slow",))
        rest = next(target for target in targets if target.name == "test_mod[rest]")
        self.assertEqual(rest.patterns, ("*test_mod.Light.*",))
        other = next(target for target in targets if target.name == "test_other")
        self.assertEqual(other.patterns, ())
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
            _size, known = runner.SPLIT_CLASSES[(module, cls)]
            for method in known:
                self.assertIn(f"def {method}(", source, f"{module}.{cls}.{method} no longer exists")

    def test_child_command_uses_unittest_discover_with_exact_method_patterns(self):
        target = Target("t", "test_mod", tuple(_refs("test_mod", "Heavy", "test_a")),
                        patterns=("*test_mod.Heavy.test_a",))
        self.assertEqual(
            target.argv("python"),
            ["python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_mod.py", "-v",
             "-k", "*test_mod.Heavy.test_a"],
        )

    def test_the_runner_is_a_repository_script_not_a_release_file(self):
        self.assertNotIn("scripts/run_tests_parallel.py", RELEASE_FILES)


class AccountingTests(unittest.TestCase):
    TARGET = Target("t", "test_mod", tuple(_refs("test_mod", "A", "test_one", "test_two")))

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
        other = Target("t", "test_mod", tuple(_refs("test_mod", "B", "test_one")))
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

    def run_all(self, split):
        refs = runner.collect(sys.executable, self.root, self.scratch)
        targets = build_targets(refs, split)
        outcomes = [runner.run_target(target, sys.executable, self.root, self.scratch, 120) for target in targets]
        return refs, targets, outcomes

    def test_split_chunks_run_exactly_their_methods_in_isolated_temp_and_home(self):
        split = {("test_synthetic", "Heavy"): (2, {"test_a": 99.0})}
        refs, targets, outcomes = self.run_all(split)
        self.assertEqual(len(refs), 7)
        for outcome in outcomes:
            self.assertTrue(outcome.ok, (outcome.target.name, outcome.problems, outcome.stderr))
        by_name = {outcome.target.name: outcome for outcome in outcomes}
        # "*...Heavy.test_a" must not also select test_a_more.
        self.assertEqual(by_name["test_synthetic.Heavy[1/3]"].ran, 1)
        self.assertEqual(sum(outcome.ran for outcome in outcomes), 6)
        self.assertEqual(sum(outcome.not_run for outcome in outcomes), 1)
        self.assertEqual(sum(outcome.skipped for outcome in outcomes), 2)

        temp, home = self.record.read_text(encoding="utf-8").strip().split("|")
        self.assertTrue(Path(temp).is_relative_to(self.scratch), temp)
        self.assertFalse(Path(temp).exists(), "the per-target temp directory was not cleaned up")
        self.assertNotEqual(Path(home), self.home)
        self.assertFalse((self.home / "written-by-test").exists(), "a child wrote to the shared HERMES_HOME")
        self.assertEqual(list(self.scratch.iterdir()), [self.scratch / "collected.json"])

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = runner.summarize(refs, targets, outcomes, 1.0, 3)
        self.assertEqual(code, 0)
        self.assertRegex(stdout.getvalue(), r"(?m)^Ran 6 tests in 1\.000s$")
        self.assertRegex(stdout.getvalue(), r"(?m)^OK \(skipped=2\)$")

    def test_a_failing_child_fails_the_run_and_keeps_its_full_output(self):
        (self.root / "tests" / "test_broken.py").write_text(FAILING_MODULE, encoding="utf-8")
        refs, targets, outcomes = self.run_all({})
        broken = next(outcome for outcome in outcomes if outcome.target.module == "test_broken")
        self.assertFalse(broken.ok)
        self.assertIn("synthetic stdout marker", broken.stdout)
        self.assertIn("synthetic failure marker", broken.stderr)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            runner._print_output(broken)
            code = runner.summarize(refs, targets, outcomes, 1.0, 10)
        self.assertEqual(code, 1)
        self.assertIn("synthetic failure marker", stdout.getvalue())
        self.assertIn("Failed targets: test_broken", stdout.getvalue())
        self.assertRegex(stdout.getvalue(), r"(?m)^FAILED \(failures=1, skipped=2\)$")

    def test_an_import_error_fails_collection(self):
        (self.root / "tests" / "test_unimportable.py").write_text("import not_a_real_module_xyz\n", encoding="utf-8")
        with self.assertRaises(runner.RunnerError) as caught:
            runner.collect(sys.executable, self.root, self.scratch)
        self.assertIn("not_a_real_module_xyz", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
