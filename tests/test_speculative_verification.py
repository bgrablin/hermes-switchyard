"""Offline checks for speculative verification and terminal reuse."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hermes_switchyard import speculative_verification as spec

COMMAND = "python check.py"
ENV_KEY = "SWITCHYARD_TEST_MODE"
AMBIENT_KEY = "OPENROUTER_API_KEY"


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.input = self.root / "sample.txt"
        self.input.write_text("one", encoding="utf-8")
        (self.root / "check.py").write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "assert 'OPENROUTER_API_KEY' not in os.environ\n"
            "assert Path(os.environ['HOME']).parent == Path.cwd().parent\n"
            "Path('run-marker').touch()\n"
            "print(Path('sample.txt').read_text(), os.getenv('SWITCHYARD_TEST_MODE'))\n"
            "sys.exit(3)\n",
            encoding="utf-8",
        )
        self.recipe = {
            "id": "check", "version": "1", "description": "Check the sample",
            "command": COMMAND, "argv": [sys.executable, "check.py"],
            "inputs": ["**/*.txt", "check.py"], "env_keys": [ENV_KEY],
        }
        self.allowed = True
        self.client = mock.Mock(spec=("decide", "close"))
        self.client.decide.return_value = {"answers": {"affected_0": {"noul": 0.8}, "acceptance_0": {"score": 3}}}
        self.factory = mock.Mock(return_value=self.client)
        self.enterContext(mock.patch.object(spec, "redact_for_jev", side_effect=lambda text: (text, None)))
        self.enterContext(mock.patch.dict(os.environ, {ENV_KEY: "normal", AMBIENT_KEY: "fixture"}))

    def create(self, *raw):
        verifier = spec.SpeculativeVerifier(
            self.factory, root=self.root, recipes=spec.parse_recipes(list(raw) or [self.recipe], self.root),
            enabled=lambda: self.allowed,
        )
        self.addCleanup(verifier.close)
        return verifier

    def edit(self, verifier, **kwargs):
        self.assertIsNone(verifier.post_tool_call(**{
            "tool_name": "write_file", "args": {"path": str(self.input), "content": "edit contents"},
            "result": '{"ok": true, "output": "edit output"}', "status": "success", **kwargs,
        }))

    def wait(self, verifier):
        deadline = time.monotonic() + 5
        while verifier._service.stats()["pending"]:
            self.assertLess(time.monotonic(), deadline, "worker did not finish")
            threading.Event().wait(0.005)

    def terminal(self, verifier, session_id="s1", **kwargs):
        args = {"command": f"  {COMMAND}  ", "workdir": str(self.root), **kwargs}
        downstream = mock.Mock(return_value="native")
        result = verifier.tool_execution("terminal", args, downstream, session_id=session_id)
        if result == "native":
            downstream.assert_called_once_with(args)
        else:
            downstream.assert_not_called()
        return result

    def link(self, path, target):
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")

    def test_manifest_checks_paths_types_uniqueness_and_caps(self):
        for changes in (
            {"id": "bad id"}, {"version": ""}, {"description": "x" * 201},
            {"inputs": ["../sample.txt"]}, {"inputs": [str(self.input)]}, {"inputs": [""]},
            {"inputs": ["C:outside.txt"]}, {"argv": "python check.py"},
            {"argv": [""]}, {"env_keys": ["bad=key"]}, {"env_keys": [AMBIENT_KEY]},
            {"timeout_seconds": float("inf")}, {"timeout_seconds": True},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(spec.parse_recipes([{**self.recipe, **changes}], self.root), ())
        duplicates = [self.recipe, {**self.recipe, "id": "other", "command": f" {COMMAND} "},
                      {**self.recipe, "command": "different"}]
        self.assertEqual(len(spec.parse_recipes(duplicates, self.root)), 1)
        # Preserve inner whitespace (distinct quoted args do not collide).
        spaced = [
            {**self.recipe, "id": "one", "command": "python check.py 'a  b'"},
            {**self.recipe, "id": "two", "command": "python check.py 'a b'"},
        ]
        self.assertEqual(len(spec.parse_recipes(spaced, self.root)), 2)
        # Consecutive ** patterns are bounded and fail closed if traversal budget is exhausted.
        self.assertEqual(len(spec.parse_recipes([{**self.recipe, "inputs": ["**/**/**/sample.txt"]}], self.root)), 1)
        with mock.patch.object(spec, "MAX_TRAVERSAL_VISITS", 1):
            self.assertEqual(spec.parse_recipes([{**self.recipe, "inputs": ["**/*.txt"]}], self.root), ())
        many = [{**self.recipe, "id": f"check-{i}", "command": f"check {i}", "timeout_seconds": 100}
                for i in range(25)]
        recipes = spec.parse_recipes(many, self.root)
        self.assertEqual(len(recipes), 24)
        self.assertEqual(recipes[-1].timeout_seconds, 60.0)
        self.assertEqual(spec.parse_recipes([self.recipe], "relative"), ())

    def test_symlink_inputs_and_edits_fail_closed(self):
        verifier = self.create()
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (outside / "external.txt").touch()
        link = self.root / "link"
        self.link(link, outside)
        for root, pattern in ((self.root, "link/external.txt"), (link, "external.txt")):
            self.assertEqual(spec.parse_recipes([{**self.recipe, "inputs": [pattern]}], root), ())
        self.assertEqual(spec.parse_recipes([self.recipe], self.root), ())
        self.edit(verifier, args={"path": str(link / "external.txt")})
        self.factory.assert_not_called()
        self.edit(verifier)
        self.wait(verifier)
        self.assertEqual(verifier.status()["runs_failed"], 1)
        self.assertEqual(self.terminal(verifier), "native")

    def test_cached_result_binds_to_copied_bytes_and_environment(self):
        verifier = self.create()
        real_run = spec._run_bounded

        def run(argv, **kwargs):
            self.assertEqual(argv, tuple(self.recipe["argv"]))
            self.assertNotIn(AMBIENT_KEY, kwargs["env"])
            self.assertTrue(kwargs["cwd"].parent.name.startswith("switchyard-spec-"))
            if os.name == "posix":
                self.assertEqual(kwargs["cwd"].parent.stat().st_mode & 0o777, 0o700)
            self.input.write_text("two", encoding="utf-8")
            return real_run(argv, **kwargs)

        with mock.patch.object(spec, "_run_bounded", side_effect=run) as runner:
            self.edit(verifier)
            self.wait(verifier)
            runner.assert_called_once()
        self.client.decide.assert_called_once()
        self.client.close.assert_called_once_with()
        state, questions = self.client.decide.call_args.args
        self.assertEqual(state, {"edited_paths": ["sample.txt"],
                                 "recipes": [{"id": "check", "description": "Check the sample"}]})
        self.assertEqual({key: question["type"] for key, question in questions.items()},
                         {"affected_0": "noul", "acceptance_0": "score"})
        self.assertFalse((self.root / "run-marker").exists())
        self.assertEqual(self.terminal(verifier), "native")
        self.input.write_text("one", encoding="utf-8")
        self.assertEqual(json.loads(self.terminal(verifier)), {"output": "one normal\n", "exit_code": 3})
        with mock.patch.dict(os.environ, {ENV_KEY: "different"}):
            self.assertEqual(self.terminal(verifier), "native")
        with mock.patch.dict(os.environ, {AMBIENT_KEY: "different"}):
            self.assertNotEqual(self.terminal(verifier), "native")
        for args in (
            {"background": True}, {"pty": True}, {"timeout": 1},
            {"workdir": None}, {"workdir": "."}, {"workdir": str(self.root.parent)},
        ):
            self.assertEqual(self.terminal(verifier, **args), "native")
        self.assertEqual(self.terminal(verifier, session_id="s-other", command="python  check.py"), "native")
        with mock.patch.object(spec.time, "monotonic", return_value=time.monotonic() + 181):
            self.assertEqual(self.terminal(verifier), "native")
        self.assertEqual(verifier.status()["stale_misses"], 2)
        self.assertEqual(verifier.status()["cache_hits"], 2)
        self.assertEqual(verifier.status()["cache_misses"], 1)

    def test_neither_hook_nor_terminal_waits_for_the_worker(self):
        verifier = self.create()
        entered, release = threading.Event(), threading.Event()

        def run(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release the worker")
            return 0, "done"

        with mock.patch.object(spec, "_run_bounded", side_effect=run):
            self.edit(verifier)
            self.assertTrue(entered.wait(5))
            try:
                started = time.monotonic()
                self.assertEqual(self.terminal(verifier), "native")
                self.assertLess(time.monotonic() - started, 0.5)
            finally:
                release.set()
            self.wait(verifier)
        self.assertEqual(json.loads(self.terminal(verifier))["output"], "done")

    def test_edit_failure_outside_root_or_blocked_path_never_calls_jev(self):
        verifier = self.create()
        for changes in (
            {"status": "blocked"}, {"error_type": "failed"}, {"result": '{"success": false}'},
            {"result": '{"error": "edit failed"}'}, {"args": {"path": str(self.root.parent / "outside")}},
            {"args": {"path": "../outside"}}, {"args": {"path": "proprietary/sample.txt"}},
        ):
            with self.subTest(changes=changes):
                self.edit(verifier, **changes)
        with mock.patch.object(spec, "redact_for_jev", return_value=("[REDACTED]", None)):
            self.edit(verifier)
        self.assertEqual(verifier.status()["edits_seen"], 0)
        self.factory.assert_not_called()

    def test_consent_is_rechecked_immediately_before_jev(self):
        verifier = self.create()

        def revoke():
            self.allowed = False
            return self.client

        self.factory.side_effect = revoke
        self.edit(verifier)
        self.wait(verifier)
        self.client.decide.assert_not_called()
        self.client.close.assert_called_once_with()
        self.assertFalse(verifier.status()["enabled"])

    def test_malformed_jev_answers_and_timeout_leave_no_cached_result(self):
        verifier = self.create()
        for probability, score in ((float("nan"), 3), (True, 3), (1.2, 3), (0.8, False), (0.8, 4)):
            self.client.decide.return_value["answers"] = {
                "affected_0": {"noul": probability}, "acceptance_0": {"score": score},
            }
            self.edit(verifier)
            self.wait(verifier)
        self.client.decide.side_effect = TimeoutError
        self.edit(verifier)
        self.wait(verifier)
        self.assertEqual(verifier.status()["jev_errors"], 6)
        self.assertEqual(self.client.close.call_count, 6)
        self.assertEqual(self.terminal(verifier), "native")

    def test_lookup_error_fails_open_and_downstream_error_propagates_once(self):
        verifier = self.create()
        args = {"command": COMMAND}
        next_call = mock.Mock(side_effect=RuntimeError("downstream failed"))
        with mock.patch.object(spec, "_workspace_digest", side_effect=ValueError("lookup failed")):
            with self.assertRaisesRegex(RuntimeError, "downstream failed"):
                verifier.tool_execution("terminal", args, next_call)
        next_call.assert_called_once_with(args)

    def test_at_most_two_affected_recipes_run_in_weighted_order(self):
        candidates = [(1.0, 0), (0.49, 3), (0.7, 3), (0.9, 2)]
        verifier = self.create(*(
            {**self.recipe, "id": f"check-{i}", "command": f"check {i}", "argv": [sys.executable, str(i)]}
            for i in range(len(candidates))
        ))
        self.client.decide.return_value = {"answers": {
            f"{name}_{i}": {key: value}
            for i, (affected, score) in enumerate(candidates)
            for name, key, value in (("affected", "noul", affected), ("acceptance", "score", score))
        }}
        with mock.patch.object(spec, "_run_bounded", return_value=(0, "")) as run:
            self.edit(verifier, tool_name="patch", args={"file_path": "sample.txt"}, result="Patched sample.txt")
            self.wait(verifier)
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["2", "3"])

    def test_screened_descriptions_mode_bits_output_cap_dirty_session_and_win311_junction(self):
        flagged = self.create({**self.recipe, "description": "Proprietary internal check"})
        self.edit(flagged)
        self.wait(flagged)
        self.factory.assert_not_called()

        # Execute mode bits are preserved in snapshots and invalidate cache on chmod.
        helper = self.root / "helper.py"
        helper.write_text("print('exec-ok')\n", encoding="utf-8")
        if os.name == "posix":
            os.chmod(helper, 0o700)
            mode_recipe = {
                **self.recipe,
                "inputs": ["helper.py", "sample.txt"],
                "argv": [sys.executable, "-c", "import os; print(os.access('helper.py', os.X_OK))"],
            }
            verifier = self.create(mode_recipe)
            self.edit(verifier)
            self.wait(verifier)
            self.assertEqual(json.loads(self.terminal(verifier))["output"].strip(), "True")
            os.chmod(helper, 0o600)
            self.assertEqual(self.terminal(verifier), "native")

        # Non-recipe terminal call taints that session's persistent env without blocking other sessions.
        verifier = self.create()
        self.edit(verifier)
        self.wait(verifier)
        self.assertEqual(self.terminal(verifier, session_id="s-dirty", command="export SWITCHYARD_TEST_MODE=two"), "native")
        self.assertEqual(self.terminal(verifier, session_id="s-dirty"), "native")
        self.assertEqual(json.loads(self.terminal(verifier, session_id="s-clean"))["exit_code"], 3)

        # Oversized subprocess output aborts without caching; CRLF output normalizes to LF.
        crlf = self.create({**self.recipe, "argv": [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok\\r\\n')"]})
        self.edit(crlf)
        self.wait(crlf)
        self.assertEqual(json.loads(self.terminal(crlf)), {"output": "ok\n", "exit_code": 0})
        noisy = self.create({**self.recipe, "argv": [sys.executable, "-c", "print('x' * 4096)"]})
        with mock.patch.object(spec, "MAX_OUTPUT_BYTES", 512):
            self.edit(noisy)
            self.wait(noisy)
        self.assertEqual(noisy.status()["runs_failed"], 1)
        self.assertEqual(self.terminal(noisy), "native")

        # Python 3.11 Windows reparse-point fallback detects junctions when Path.is_junction is absent.
        fake_path = mock.Mock(spec=["is_symlink"])
        fake_path.is_symlink.return_value = False
        fake_stat = mock.Mock(st_file_attributes=0x400)
        with mock.patch.object(spec.os, "name", "nt"), mock.patch.object(spec.os, "lstat", return_value=fake_stat):
            self.assertTrue(spec._is_link_or_junction(fake_path))

        # Off-critical-path background Jev deadline defaults to 4.0 s and clamps to [0.1, 8.0].
        recipes = spec.parse_recipes([self.recipe], self.root)
        default_v = spec.SpeculativeVerifier(self.factory, root=self.root, recipes=recipes, enabled=lambda: True)
        high_v = spec.SpeculativeVerifier(self.factory, root=self.root, recipes=recipes, enabled=lambda: True, deadline_seconds=99.0)
        low_v = spec.SpeculativeVerifier(self.factory, root=self.root, recipes=recipes, enabled=lambda: True, deadline_seconds=0.01)
        try:
            self.assertEqual((default_v._deadline, high_v._deadline, low_v._deadline), (4.0, 8.0, 0.1))
        finally:
            default_v.close()
            high_v.close()
            low_v.close()
