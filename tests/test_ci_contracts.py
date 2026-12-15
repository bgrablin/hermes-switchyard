"""Invariant tests for the CI source gate, the upstream pin, and live usage receipts."""
from __future__ import annotations

import io
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts.ci import check_native_hermes, check_plugin_doctor
from scripts.ci.live_jev_contract import LiveContractError, _usage_receipt
from scripts.ci.validate_live_source import (
    TrustedSourceError,
    main,
    validate_trusted_source,
)


class CiContractTests(unittest.TestCase):
    @staticmethod
    def _workflow_text() -> str:
        return (
            Path(__file__).resolve().parent.parent
            / ".github"
            / "workflows"
            / "switchyard-compatibility.yml"
        ).read_text(encoding="utf-8")

    def _unit_summary_pattern(self) -> re.Pattern[str]:
        """Return the exact unit-suite summary regex the upstream-head job runs."""
        match = re.search(r're\.findall\(r"((?:[^"\\]|\\.)+)",text,re\.M\)', self._workflow_text())
        self.assertIsNotNone(match, "upstream-head unit summary regex not found")
        return re.compile(match.group(1), re.M)

    def test_upstream_unit_summary_matches_every_runner_completion_line(self):
        pattern = self._unit_summary_pattern()
        lines = ("Ran 2065 tests in 46.800s", "FAILED", "FAILED (failures=1)", "OK", "OK (skipped=2)")
        for newline in ("\n", "\r\n"):
            for line in lines:
                with self.subTest(line=line, newline=repr(newline)):
                    self.assertEqual(pattern.findall(f"noise{newline}{line}{newline}tail{newline}"), [line])

    def test_upstream_unit_summary_reports_a_final_bare_failure(self):
        """A bare FAILED from the parallel runner must not fall back to a child's OK."""
        pattern = self._unit_summary_pattern()
        for newline in ("\n", "\r\n"):
            log = newline.join([
                "Ran 12 tests in 0.400s", "", "OK",
                "Ran 30 tests in 1.200s", "", "OK (skipped=2)",
                "child timed out", "Ran 2065 tests in 46.800s", "", "FAILED", "",
            ])
            with self.subTest(newline=repr(newline)):
                self.assertEqual(pattern.findall(log)[-2:], ["Ran 2065 tests in 46.800s", "FAILED"])

    def test_compatibility_workflow_avoids_duplicate_feature_push_runs(self):
        workflow = self._workflow_text()

        push_stanza = re.search(
            r"(?m)^  push:\n(?: {4,}.*\n)*",
            workflow,
        )
        if push_stanza is None:
            self.fail("compatibility workflow is missing the push trigger")
        self.assertEqual(
            push_stanza.group(0),
            "  push:\n    branches:\n      - main\n",
        )
        self.assertIn("  pull_request:\n", workflow)
        self.assertIn("  workflow_dispatch:\n", workflow)
        schedule_stanza = re.search(r"(?m)^  schedule:\n(?: {4,}.*\n)*", workflow)
        if schedule_stanza is None:
            self.fail("compatibility workflow is missing the weekly schedule trigger")
        self.assertRegex(
            schedule_stanza.group(0),
            r"- cron: '\d{1,2} \d{1,2} \* \* [0-6]'",
        )
        self.assertIn("  cancel-in-progress: true\n", workflow)

    def test_pull_requests_and_main_run_the_same_native_matrix(self):
        """Windows failures must be visible before merge. Keep both jobs blocking."""
        from ruamel.yaml import YAML

        workflow = YAML(typ="safe", pure=True).load(self._workflow_text())
        self.assertIsNone(workflow["on"]["pull_request"])
        self.assertEqual(workflow["on"]["push"]["branches"], ["main"])
        job = workflow["jobs"]["compatibility"]
        self.assertNotIn("if", job)
        self.assertFalse(job.get("continue-on-error"))
        self.assertEqual(job["runs-on"], "${{ matrix.os }}")
        self.assertIs(job["strategy"]["fail-fast"], False)
        self.assertEqual(job["strategy"]["matrix"], {
            "os": ["ubuntu-latest", "windows-latest"],
            "python-version": ["3.14"],
        })
        offline, = [step for step in job["steps"] if step.get("name") == "Run offline plugin checks"]
        self.assertNotIn("if", offline)
        self.assertFalse(offline.get("continue-on-error"))
        self.assertIn("scripts/run_tests_parallel.py -v", offline["run"])

    def test_ruff_pin_matches_the_lint_configuration(self):
        """The lint runner version lives in two files; they must not drift.

        `ruff.toml` pins the version a developer's local runner must match,
        and the compatibility workflow pins the version CI installs. A
        mismatch means CI and local runs check different rule sets.
        """
        workflow = self._workflow_text()
        config = (Path(__file__).resolve().parent.parent / "ruff.toml").read_text(encoding="utf-8")
        required = re.search(r'required-version = "==([0-9][0-9.]*)"', config)
        runner = re.search(r"uvx --from ruff==([0-9][0-9.]*) ruff check", workflow)
        if required is None or runner is None:
            self.fail(
                "ruff pin missing: ruff.toml or the compatibility workflow "
                "does not pin a ruff version"
            )
        self.assertEqual(
            runner.group(1),
            required.group(1),
            "ruff pin drift between ruff.toml and the compatibility workflow",
        )

    SETUP_UV_USE = re.compile(
        r"""(?m)^[ \t]*(?:-[ \t]+)?(?:uses|'uses'|"uses"):[ \t]*
        (?P<quote>['"]?)(?P<ref>astral-sh/setup-uv@[^ \t'"#\r\n]+)
        (?P=quote)[ \t]*(?:\#[ \t]*(?P<note>[^\r\n]*))?[ \t]*$""",
        re.VERBOSE,
    )
    SETUP_UV_PIN = re.compile(
        r"^astral-sh/setup-uv@[0-9a-f]{40} # v[0-9]+(?:\.[0-9]+)*(?:-[0-9A-Za-z.-]+)?$"
    )
    EXPECTED_SETUP_UV_COUNTS = {
        "live-jev.yml": 1,
        "release-candidate.yml": 2,
        "switchyard-compatibility.yml": 4,
    }

    def _assert_setup_uv_pins(self, workflows: Path) -> str:
        """Require every setup-uv use to share one immutable SHA and version label."""
        actual: dict[str, list[str]] = {}
        for path in sorted(workflows.iterdir()):
            if path.suffix not in {".yml", ".yaml"}:
                continue
            uses = []
            for match in self.SETUP_UV_USE.finditer(path.read_text(encoding="utf-8")):
                use = match.group("ref")
                if match.group("note") is not None:
                    use += f" # {match.group('note').strip()}"
                uses.append(use)
            if uses:
                actual[path.name] = uses
        parsed_counts: dict[str, int] = {}
        for filename, _location, ref in self._workflow_uses_entries(workflows):
            if isinstance(ref, str) and ref.startswith("astral-sh/setup-uv@"):
                parsed_counts[filename] = parsed_counts.get(filename, 0) + 1
        regex_counts = {name: len(uses) for name, uses in actual.items()}
        self.assertEqual(
            regex_counts,
            parsed_counts,
            f"setup-uv YAML uses do not match line-level pin annotations: regex={actual} yaml={parsed_counts}",
        )
        self.assertEqual(
            regex_counts,
            self.EXPECTED_SETUP_UV_COUNTS,
            f"unexpected setup-uv call-site counts across workflows: {actual}",
        )
        unique_pins = sorted({use for uses in actual.values() for use in uses})
        self.assertEqual(
            len(unique_pins),
            1,
            f"setup-uv pins diverged across workflows: {actual}",
        )
        pin = unique_pins[0]
        self.assertRegex(
            pin,
            self.SETUP_UV_PIN,
            f"setup-uv pin must use a 40-char SHA and version comment: {pin!r}",
        )
        return pin

    def test_setup_uv_is_pinned_consistently_in_all_workflows(self):
        """Keep every setup-uv use on one immutable SHA and matching version label."""
        workflows = Path(__file__).resolve().parent.parent / ".github" / "workflows"
        self._assert_setup_uv_pins(workflows)

    @staticmethod
    def _workflow_uses_entries(workflows: Path) -> list[tuple[str, str, object]]:
        """Return (filename, location, uses_value) tuples across every workflow YAML file."""
        from ruamel.yaml import YAML

        entries: list[tuple[str, str, object]] = []
        for path in sorted(workflows.iterdir()):
            if path.suffix not in {".yml", ".yaml"}:
                continue
            workflow = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))
            if not isinstance(workflow, dict):
                continue
            jobs = workflow.get("jobs")
            if not isinstance(jobs, dict):
                continue
            for job_name, job in jobs.items():
                if not isinstance(job, dict):
                    continue
                locations = [(f"jobs.{job_name}", job)]
                locations.extend(
                    (f"jobs.{job_name}.steps[{index}]", step)
                    for index, step in enumerate(job.get("steps", []))
                    if isinstance(step, dict)
                )
                for location, entry in locations:
                    if "uses" in entry:
                        entries.append((path.name, location, entry["uses"]))
        return entries

    @classmethod
    def _unpinned_workflow_dependencies(cls, workflows: Path) -> list[str]:
        """Inspect YAML uses fields, including reusable workflows, without network access."""
        failures = []
        for filename, location, ref in cls._workflow_uses_entries(workflows):
            if isinstance(ref, str) and (
                ref.startswith("./")
                or re.fullmatch(r"docker://[^\s@]+@sha256:[0-9a-f]{64}", ref)
                or re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref)
            ):
                continue
            failures.append(f"{filename}: {location}.uses must be immutable: {ref!r}")
        return failures

    @classmethod
    def _divergent_workflow_action_pins(cls, workflows: Path) -> list[str]:
        """Report any remote GitHub Action or Docker reference pinned to multiple digests."""
        pins_by_target: dict[str, dict[str, list[str]]] = {}
        for filename, location, ref in cls._workflow_uses_entries(workflows):
            if not isinstance(ref, str) or ref.startswith("./") or "@" not in ref:
                continue
            target, pin = ref.rsplit("@", 1)
            pins_by_target.setdefault(target, {}).setdefault(pin, []).append(
                f"{filename}:{location}"
            )
        failures = []
        for target, pins in sorted(pins_by_target.items()):
            if len(pins) > 1:
                summary = ", ".join(
                    f"{pin} ({', '.join(locs)})" for pin, locs in sorted(pins.items())
                )
                failures.append(f"{target} has divergent workflow pins: {summary}")
        return failures

    def test_all_workflow_dependencies_use_immutable_references(self):
        """Reject mutable dependency references in every current workflow."""
        workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        self.assertEqual(self._unpinned_workflow_dependencies(workflows), [])

    def test_shared_workflow_actions_use_consistent_pins(self):
        """Every shared remote action across workflows must stay on a single commit SHA."""
        workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        self.assertEqual(self._divergent_workflow_action_pins(workflows), [])

    def test_shared_action_pin_guard_rejects_drift_and_accepts_uniform_bumps(self):
        """Uniform Dependabot SHA bumps pass while partial pin drift fails."""
        source = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        bumped_checkout = "f" * 40
        drifted_checkout = "e" * 40
        bumped_download = "d" * 40
        with tempfile.TemporaryDirectory() as temp:
            workflows = Path(temp)
            for path in source.iterdir():
                if path.suffix in {".yml", ".yaml"}:
                    text = path.read_text(encoding="utf-8")
                    text = re.sub(
                        r"actions/checkout@[0-9a-f]{40}",
                        f"actions/checkout@{bumped_checkout}",
                        text,
                    )
                    text = re.sub(
                        r"actions/download-artifact@[0-9a-f]{40}",
                        f"actions/download-artifact@{bumped_download}",
                        text,
                    )
                    (workflows / path.name).write_text(text, encoding="utf-8")
            self.assertEqual(self._unpinned_workflow_dependencies(workflows), [])
            self.assertEqual(self._divergent_workflow_action_pins(workflows), [])

            lint_workflow = workflows / "workflow-lint.yml"
            lint_workflow.write_text(
                lint_workflow.read_text(encoding="utf-8").replace(
                    f"actions/checkout@{bumped_checkout}",
                    f"actions/checkout@{drifted_checkout}",
                    1,
                ),
                encoding="utf-8",
            )
            failures = self._divergent_workflow_action_pins(workflows)
            self.assertEqual(len(failures), 1)
            self.assertIn("actions/checkout", failures[0])
            self.assertIn("workflow-lint.yml", failures[0])

    def test_dependency_guard_rejects_mutable_actions_and_reusable_workflows(self):
        """A future tag/branch/short-SHA regression must fail the existing native CI gate."""
        refs = (
            "actions/checkout@v7",
            "actions/checkout@main",
            "actions/checkout@3d3c42e",
            "owner/repo/subdir/action@v1.2.3",
            "owner/repo/.github/workflows/build.yml@main",
            "docker://alpine:latest",
            "docker://alpine@sha256:1234",
        )
        with tempfile.TemporaryDirectory() as temp:
            workflows = Path(temp)
            for suffix in ("yml", "yaml"):
                path = workflows / f"candidate.{suffix}"
                for ref in refs:
                    for placement in ("step", "reusable"):
                        with self.subTest(ref=ref, placement=placement, suffix=suffix):
                            body = (
                                f"    steps:\n      - 'uses': '{ref}'\n"
                                if placement == "step"
                                else f"    'uses': '{ref}'\n"
                            )
                            path.write_text("jobs:\n  candidate:\n" + body, encoding="utf-8")
                            failures = self._unpinned_workflow_dependencies(workflows)
                            self.assertEqual(len(failures), 1)
                            self.assertIn(ref, failures[0])
                path.unlink()

    def test_dependency_guard_accepts_pins_local_uses_and_ignores_run_text(self):
        """Accept supported immutable references without treating shell text as YAML uses."""
        pin = "3d3c42e5aac5ba805825da76410c181273ba90b1"
        digest = "a" * 64
        with tempfile.TemporaryDirectory() as temp:
            workflows = Path(temp)
            (workflows / "accepted.yaml").write_text(
                "jobs:\n"
                f"  reusable: {{uses: 'owner/repo/.github/workflows/build.yml@{pin}'}}\n"
                "  local: {uses: './.github/workflows/local.yml'}\n"
                "  candidate:\n"
                "    steps:\n"
                f"      - &checkout {{uses: 'actions/checkout@{pin}'}}\n"
                "      - *checkout\n"
                f"      - uses: owner/repo/subdir/action@{pin}\n"
                "      - uses: ./local-action\n"
                f"      - uses: docker://alpine@sha256:{digest}\n"
                "      # - uses: actions/checkout@main\n"
                "      - run: |\n"
                "          echo 'uses: actions/checkout@main'\n",
                encoding="utf-8",
            )
            self.assertEqual(self._unpinned_workflow_dependencies(workflows), [])

    def test_approval_suite_gates_current_hermes_main(self):
        from ruamel.yaml import YAML

        workflow = YAML(typ="safe", pure=True).load(self._workflow_text())
        job = workflow["jobs"]["approval-main"]
        self.assertNotIn("if", job)
        self.assertFalse(job.get("continue-on-error"))
        for step in job["steps"]:
            self.assertFalse(step.get("continue-on-error"))
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("--branch main", commands)
        self.assertIn("-m unittest tests.test_approval_review tests.test_openrouter_model_aliases", commands)

    def test_upstream_head_report_runs_only_weekly_and_manually(self):
        """Keep the optional upstream report out of PR and main-push usage."""
        from ruamel.yaml import YAML

        path = Path(__file__).resolve().parents[1] / ".github/workflows/switchyard-compatibility.yml"
        workflow = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(workflow["on"]),
            {"push", "pull_request", "schedule", "workflow_dispatch"},
        )
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(
            set(workflow["jobs"]),
            {"compatibility", "loopback-e2e", "approval-main", "upstream-head"},
        )
        job = workflow["jobs"]["upstream-head"]
        self.assertEqual(
            job["if"],
            "${{ github.event_name == 'schedule' || github.event_name == 'workflow_dispatch' }}",
        )
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["strategy"]["matrix"]["python-version"], ["3.14"])
        self.assertIs(job["strategy"]["fail-fast"], False)
        self.assertIs(job["continue-on-error"], True)
        self.assertNotIn("needs", job)
        uses = [step["uses"] for step in job["steps"] if "uses" in step]
        self.assertTrue(uses)
        self.assertTrue(all(re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", use) for use in uses))
        self.assertTrue(any(use.startswith("actions/upload-artifact@") for use in uses))
        self.assertEqual(
            [step["if"] for step in job["steps"] if "if" in step],
            ["always()", "always()"],
        )
        gate = next(step for step in job["steps"] if step["name"].startswith("Run isolated"))
        for check in (
            "check_native_hermes.py",
            "check_native_tool_invocation.py",
            "scripts/run_tests_parallel.py -v",
            '"$receipts/steps.tsv"',
        ):
            self.assertIn(check, gate["run"])
        self.assertIn("$GITHUB_STEP_SUMMARY", job["steps"][-2]["run"])
        self.assertNotIn("secrets.", path.read_text(encoding="utf-8"))

    def test_setup_uv_guard_covers_quoted_new_jobs_and_yaml_files(self):
        """Verify setup-uv consistency allows uniform bumps and rejects drift or unpinned refs."""
        source = Path(__file__).resolve().parent.parent / ".github" / "workflows"
        old = "astral-sh/setup-uv@c771a70e6277c0a99b617c7a806ffedaca235ff9"
        bumped = "astral-sh/setup-uv@" + ("b" * 40)
        with tempfile.TemporaryDirectory() as temp:
            workflows = Path(temp)
            for path in source.iterdir():
                if path.suffix in {".yml", ".yaml"}:
                    (workflows / path.name).write_text(
                        path.read_text(encoding="utf-8"), encoding="utf-8"
                    )

            current_pin = self._assert_setup_uv_pins(workflows)
            current_ref, current_label = current_pin.split(" # ", 1)

            extra = workflows / "extra.yaml"
            extra.write_text(
                "name: comments-only\non: push\njobs:\n  benign:\n"
                "    runs-on: ubuntu-latest\n    steps:\n"
                f"      # - uses: '{old}' # v9.0.0\n"
                f"      - run: echo ok # uses: '{old}' # v9.0.0\n",
                encoding="utf-8",
            )
            self._assert_setup_uv_pins(workflows)
            extra.unlink()

            live = workflows / "live-jev.yml"
            original = live.read_text(encoding="utf-8")
            self.assertIn(f"uses: {current_ref} # {current_label}", original)
            for quote in ("'", '"'):
                live.write_text(
                    original.replace(
                        f"uses: {current_ref} # {current_label}",
                        f"uses: {quote}{current_ref}{quote} # {current_label}",
                        1,
                    ),
                    encoding="utf-8",
                )
                self._assert_setup_uv_pins(workflows)

            # Divergent SHA in an existing workflow must fail even when call counts match.
            live.write_text(
                original.replace(
                    f"uses: {current_ref} # {current_label}",
                    f"uses: {old} # v9.0.0",
                    1,
                ),
                encoding="utf-8",
            )
            with self.assertRaises(AssertionError):
                self._assert_setup_uv_pins(workflows)

            # Divergent version label for the same SHA must fail.
            live.write_text(
                original.replace(
                    f"uses: {current_ref} # {current_label}",
                    f"uses: {current_ref} # v9.0.0",
                    1,
                ),
                encoding="utf-8",
            )
            with self.assertRaises(AssertionError):
                self._assert_setup_uv_pins(workflows)

            # Inline flow-mapping syntax cannot bypass line-level pin comment validation.
            live.write_text(
                original.replace(
                    f"      - name: Set up uv\n"
                    f"        uses: {current_ref} # {current_label}\n"
                    f"        with:\n"
                    f"          enable-cache: false",
                    f"      - {{name: Set up uv, uses: '{current_ref}', with: {{enable-cache: false}}}}",
                    1,
                ),
                encoding="utf-8",
            )
            self.assertNotIn(f"uses: {current_ref} # {current_label}", live.read_text(encoding="utf-8"))
            with self.assertRaises(AssertionError):
                self._assert_setup_uv_pins(workflows)
            live.write_text(original, encoding="utf-8")

            for suffix, quote in (("yml", "'"), ("yaml", '"')):
                extra = workflows / f"extra.{suffix}"
                extra.write_text(
                    "name: new-old-pin\non: push\njobs:\n  new-job:\n"
                    "    runs-on: ubuntu-latest\n    steps:\n"
                    f"      - uses: {quote}{old}{quote} # v9.0.0\n",
                    encoding="utf-8",
                )
                with self.assertRaises(AssertionError):
                    self._assert_setup_uv_pins(workflows)
                extra.unlink()

            # A uniform Dependabot SHA + version bump across every workflow must pass.
            originals = {
                path.name: path.read_text(encoding="utf-8")
                for path in workflows.iterdir()
                if path.suffix in {".yml", ".yaml"}
            }
            for name, text in originals.items():
                (workflows / name).write_text(
                    text.replace(
                        f"{current_ref} # {current_label}",
                        f"{bumped} # v10.99.0",
                    ),
                    encoding="utf-8",
                )
            self.assertEqual(
                self._assert_setup_uv_pins(workflows),
                f"{bumped} # v10.99.0",
            )

            # Dropping the version label or using a mutable tag uniformly must still fail.
            for bad_pin in (bumped, "astral-sh/setup-uv@v10.99.0 # v10.99.0"):
                for name, text in originals.items():
                    (workflows / name).write_text(
                        text.replace(f"{current_ref} # {current_label}", bad_pin),
                        encoding="utf-8",
                    )
                with self.assertRaises(AssertionError):
                    self._assert_setup_uv_pins(workflows)

    def test_compatibility_step_sequence_is_not_duplicated_across_lanes(self):
        """Both operating systems use the same compatibility steps on every event."""
        workflow = self._workflow_text()
        self.assertEqual(
            workflow.count("- name: Run offline plugin checks"),
            1,
            "the offline-checks step must appear exactly once; a second "
            "occurrence means the compatibility steps were duplicated into "
            "a separate job instead of driven by one shared matrix",
        )
        jobs_section = workflow.split("\njobs:\n", 1)[1]
        job_names = re.findall(r"(?m)^  ([a-zA-Z0-9_-]+):\n", jobs_section)
        self.assertEqual(
            job_names,
            ["compatibility", "loopback-e2e", "approval-main", "upstream-head"],
            "the pinned compatibility sequence must remain one job; loopback-e2e "
            "and the upstream report are separate non-required jobs",
        )

    def test_loopback_e2e_job_stays_separate_from_required_compatibility_lane(self):
        """Tier 1 loopback E2E runs as a separate Linux job reusing the workflow pin without secrets."""
        from ruamel.yaml import YAML

        raw = self._workflow_text()
        workflow = YAML(typ="safe", pure=True).load(raw)
        self.assertEqual(len(self.HERMES_UPSTREAM_PIN.findall(raw)), 1)
        job = workflow["jobs"]["loopback-e2e"]
        self.assertEqual(job["name"], "Tier 1 loopback E2E / Python 3.14 / native Hermes")
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertNotIn("if", job)
        self.assertNotIn("needs", job)
        self.assertFalse(job.get("continue-on-error"))
        checkout = job["steps"][0]
        self.assertIs(checkout["with"]["persist-credentials"], False)
        commands = "\n".join(step.get("run", "") for step in job["steps"] if isinstance(step, dict))
        self.assertIn("$HERMES_UPSTREAM_SHA", commands)
        self.assertIn("tests/e2e/loopback_scenarios.py", commands)
        self.assertIn("--summary-markdown", commands)
        self.assertIn("unset OPENROUTER_API_KEY TYPESAFE_API_KEY", commands)
        upload = job["steps"][-1]
        self.assertEqual(upload.get("if"), "always()")
        self.assertEqual(upload.get("with", {}).get("retention-days"), 7)
        self.assertNotIn("secrets.", raw)
        self.assertNotIn("github.event.pull_request", raw)

    def test_release_candidate_windows_job_consumes_the_ubuntu_artifact(self):
        """The Windows release job installs the Ubuntu-built archive."""
        from ruamel.yaml import YAML

        workflow = (
            Path(__file__).resolve().parent.parent / ".github/workflows/release-candidate.yml"
        ).read_text(encoding="utf-8")
        parsed = YAML(typ="safe", pure=True).load(workflow)
        ubuntu, windows = workflow.split("\n  windows-installed-archive:\n", 1)
        for job in (ubuntu, windows):
            self.assertIn('uv sync --project "$hermes_root" --frozen --python 3.14 --extra all --extra anthropic', job)
        self.assertIn("--source-sha \"$SWITCHYARD_SOURCE_SHA\"", workflow)
        self.assertIn("--version 0.7.0", workflow)
        self.assertIn("archive-sha256.json", workflow)
        self.assertIn("\n  windows-installed-archive:\n", workflow)
        windows = workflow.split("\n  windows-installed-archive:\n", 1)[1]
        self.assertIn("needs: build-verify-upload", windows)
        self.assertIn("runs-on: windows-latest", windows)
        self.assertIn("timeout-minutes: 30", windows)
        self.assertIn("python-version: '3.14'", windows)
        windows_steps = parsed["jobs"]["windows-installed-archive"]["steps"]
        download_steps = [
            step
            for step in windows_steps
            if isinstance(step, dict)
            and isinstance(step.get("uses"), str)
            and re.fullmatch(r"actions/download-artifact@[0-9a-f]{40}", step["uses"])
        ]
        self.assertEqual(
            len(download_steps),
            1,
            "windows-installed-archive must download the candidate with a SHA-pinned actions/download-artifact",
        )
        self.assertEqual(
            download_steps[0].get("with", {}).get("name"),
            "hermes-switchyard-candidate-${{ github.sha }}",
        )
        self.assertIn('test "$(git rev-parse --verify HEAD)" = "$GITHUB_SHA"', windows)
        self.assertIn('test "$(git -C "$hermes_root" rev-parse --verify HEAD)" = "$HERMES_UPSTREAM_SHA"', windows)
        self.assertIn("check_windows_installed_archive.py", windows)
        self.assertIn("--artifact-dir", windows)
        self.assertIn("--source-sha \"$GITHUB_SHA\"", windows)
        self.assertIn("--report", windows)
        self.assertIn("if: always()", windows)
        self.assertIn("if-no-files-found: error", windows)
        self.assertNotIn("continue-on-error", windows)

    def test_dependabot_config_groups_routine_actions_with_cooldown(self):
        """Keep Dependabot github-actions updates batched with a cooldown and separate majors."""
        from ruamel.yaml import YAML

        config_path = Path(__file__).resolve().parents[1] / ".github" / "dependabot.yml"
        config = YAML(typ="safe", pure=True).load(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config.get("version"), 2)
        updates = config.get("updates", [])
        actions_rules = [
            rule
            for rule in updates
            if isinstance(rule, dict) and rule.get("package-ecosystem") == "github-actions"
        ]
        self.assertEqual(len(actions_rules), 1)
        rule = actions_rules[0]
        self.assertEqual(rule.get("directory"), "/")
        self.assertEqual(rule.get("schedule", {}).get("interval"), "weekly")
        cooldown = rule.get("cooldown", {})
        self.assertIsInstance(cooldown.get("default-days"), int)
        self.assertNotIsInstance(cooldown.get("default-days"), bool)
        self.assertEqual(cooldown["default-days"], 7)
        for unsupported in ("semver-major-days", "semver-minor-days", "semver-patch-days"):
            self.assertNotIn(unsupported, cooldown)
        groups = rule.get("groups", {})
        self.assertIn("github-actions-minor-and-patch", groups)
        group = groups["github-actions-minor-and-patch"]
        self.assertEqual(group.get("applies-to"), "version-updates")
        self.assertEqual(group.get("patterns"), ["*"])
        self.assertEqual(sorted(group.get("update-types", [])), ["minor", "patch"])
        self.assertEqual(rule.get("commit-message", {}).get("prefix"), "chore(deps)")
        self.assertEqual(rule.get("labels"), ["dependencies", "github_actions"])

    PINNED_WORKFLOWS = (
        "switchyard-compatibility.yml",
        "live-jev.yml",
        "release-candidate.yml",
        "upstream-pin-drift.yml",
    )
    PINNED_DOCS = ("docs/CI.md", "docs/TEST-MATRIX.md", "THIRD_PARTY.md")
    HERMES_UPSTREAM_PIN = re.compile(r"(?m)^\s*HERMES_UPSTREAM_SHA:\s*([0-9a-f]{40})\s*$")

    def _workflow_pins(self) -> dict[str, str]:
        root = Path(__file__).resolve().parent.parent
        pins: dict[str, str] = {}
        for name in self.PINNED_WORKFLOWS:
            text = (root / ".github" / "workflows" / name).read_text(encoding="utf-8")
            match = self.HERMES_UPSTREAM_PIN.search(text)
            if match is None:
                self.fail(f"{name} is missing the HERMES_UPSTREAM_SHA environment pin")
            pins[name] = match.group(1)
        return pins

    def test_pinned_workflows_agree_on_one_hermes_upstream_sha(self):
        """The pin is duplicated by design, so equality is the only guard.

        Workflows stay self-contained, which means the SHA is copied into
        each file; this test is what catches a silent divergence.
        """
        pins = self._workflow_pins()
        unique = sorted(set(pins.values()))
        self.assertEqual(len(unique), 1, f"pinned workflows disagree: {pins}")

    def test_native_checker_pin_and_range_match_the_pinned_contract(self):
        pin = self._workflow_pins()[self.PINNED_WORKFLOWS[0]]
        self.assertEqual(
            check_native_hermes.PINNED_HERMES_SHA,
            pin,
            "the native checker must recognize the workflow pin to enforce requires-python",
        )
        ci_docs = (Path(__file__).resolve().parents[1] / "docs/CI.md").read_text(
            encoding="utf-8"
        )
        documented_range = re.search(r"pinned Hermes range `([^`]+)`", ci_docs)
        if documented_range is None:
            self.fail("docs/CI.md must state the pinned Hermes Python range")
        self.assertEqual(
            check_native_hermes.PINNED_HERMES_PYTHON,
            documented_range.group(1),
            "the native checker's requires-python range must match the documented pin",
        )

    def test_pinned_compatibility_uses_single_doctor_drift_gate_without_changing_upstream_head(self):
        """Pinned compatibility runs the structured Doctor drift gate once; upstream-head stays unchanged."""
        from ruamel.yaml import YAML

        workflow = YAML(typ="safe", pure=True).load(self._workflow_text())
        compat_steps = workflow["jobs"]["compatibility"]["steps"]
        doctor_step = next(
            step
            for step in compat_steps
            if step.get("name") == "Validate registration through Hermes Plugin Doctor"
        )
        doctor_run = doctor_step["run"]
        self.assertIn("scripts/ci/check_plugin_doctor.py", doctor_run)
        self.assertIn('--upstream-root "$RUNNER_TEMP/hermes-agent"', doctor_run)
        self.assertIn('--upstream-sha "$HERMES_UPSTREAM_SHA"', doctor_run)
        self.assertIn("--no-raw-output", doctor_run)
        self.assertIn('--report "$RUNNER_TEMP/switchyard-receipts/plugin-doctor.json"', doctor_run)
        self.assertNotIn("--log", doctor_run)
        self.assertNotIn("plugin-doctor.log", doctor_run)

        compat_commands = "\n".join(step.get("run", "") for step in compat_steps)
        self.assertEqual(compat_commands.count("check_plugin_doctor.py"), 1)
        self.assertNotIn("hermes plugins doctor", compat_commands)

        upstream_gate = next(
            step
            for step in workflow["jobs"]["upstream-head"]["steps"]
            if step.get("name", "").startswith("Run isolated")
        )
        self.assertIn('run_gate doctor hermes plugins doctor --ci "$GITHUB_WORKSPACE"', upstream_gate["run"])
        self.assertNotIn("check_plugin_doctor.py", upstream_gate["run"])

        ci_docs = (Path(__file__).resolve().parents[1] / "docs/CI.md").read_text(encoding="utf-8")
        self.assertIn("scripts/ci/check_plugin_doctor.py", ci_docs)

        pin = self._workflow_pins()[self.PINNED_WORKFLOWS[0]]
        self.assertEqual(check_plugin_doctor.PINNED_HERMES_SHA, pin)
        doctor_script = (
            Path(__file__).resolve().parents[1] / "scripts/ci/check_plugin_doctor.py"
        ).read_text(encoding="utf-8")
        self.assertEqual(
            re.findall(r"\b[0-9a-f]{40}\b", doctor_script),
            [],
            "check_plugin_doctor.py must reuse check_native_hermes.PINNED_HERMES_SHA instead of duplicating the SHA",
        )

    def test_documented_hermes_upstream_references_match_the_pin(self):
        """Documented references must name the pinned commit and nothing else."""
        pins = self._workflow_pins()
        pin = pins[self.PINNED_WORKFLOWS[0]]
        root = Path(__file__).resolve().parent.parent
        for relative in self.PINNED_DOCS:
            text = (root / relative).read_text(encoding="utf-8")
            found = sorted(set(re.findall(r"\b[0-9a-f]{40}\b", text)))
            self.assertEqual(
                found,
                [pin],
                f"{relative} must reference only the pinned commit; found {found}",
            )

    def test_live_source_requires_canonical_repo_allowlisted_ref_and_exact_head(self):
        source_sha = "a" * 40
        result = validate_trusted_source(
            repository="bgrablin/hermes-switchyard",
            ref="bgrablin/release-packaging",
            requested_sha=source_sha,
            checked_out_sha=source_sha,
        )
        self.assertEqual(result["source_sha"], source_sha)

        with self.assertRaises(TrustedSourceError):
            validate_trusted_source(
                repository="someone/fork",
                ref="main",
                requested_sha=source_sha,
                checked_out_sha=source_sha,
            )
        with self.assertRaises(TrustedSourceError):
            validate_trusted_source(
                repository="bgrablin/hermes-switchyard",
                ref="feature/unreviewed",
                requested_sha=source_sha,
                checked_out_sha=source_sha,
            )
        with self.assertRaises(TrustedSourceError):
            validate_trusted_source(
                repository="bgrablin/hermes-switchyard",
                ref="main",
                requested_sha=source_sha,
                checked_out_sha="b" * 40,
            )

    def test_live_source_cli_does_not_echo_source_sha(self):
        source_sha = "a" * 40
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                main(
                    [
                        "--repository",
                        "bgrablin/hermes-switchyard",
                        "--ref",
                        "bgrablin/release-packaging",
                        "--source-sha",
                        source_sha,
                        "--selector-only",
                    ]
                ),
                0,
            )
        self.assertEqual(output.getvalue(), "trusted live-contract source validated\n")
        self.assertNotIn(source_sha, output.getvalue())

    def test_pr_changelog_workflow_stays_read_only_safe_and_handles_pr_edits(self):
        """PR changelog check runs cheaply on PR edits without secrets or PR-field interpolation."""
        from ruamel.yaml import YAML

        workflow_path = (
            Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pr-changelog.yml"
        )
        raw = workflow_path.read_text(encoding="utf-8")
        workflow = YAML(typ="safe", pure=True).load(raw)

        self.assertEqual(set(workflow["on"]), {"pull_request"})
        self.assertNotIn("pull_request_target", workflow["on"])
        pr_types = set(workflow["on"]["pull_request"]["types"])
        self.assertEqual(pr_types, {"opened", "reopened", "synchronize", "edited"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertIs(workflow["concurrency"]["cancel-in-progress"], True)

        self.assertEqual(set(workflow["jobs"]), {"changelog"})
        job = workflow["jobs"]["changelog"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertFalse(job.get("continue-on-error"))

        steps = job["steps"]
        checkout_steps = [
            step
            for step in steps
            if isinstance(step, dict)
            and isinstance(step.get("uses"), str)
            and step["uses"].startswith("actions/checkout@")
        ]
        self.assertEqual(len(checkout_steps), 1)
        checkout_with = checkout_steps[0].get("with", {})
        self.assertEqual(checkout_with.get("fetch-depth"), 3)
        self.assertIs(checkout_with.get("persist-credentials"), False)

        commands = "\n".join(step.get("run", "") for step in steps if isinstance(step, dict))
        self.assertIn("scripts/ci/check_pr_changelog.py", commands)
        self.assertIn('"$GITHUB_WORKSPACE"', commands)
        self.assertIn('"$GITHUB_EVENT_PATH"', commands)
        self.assertIn('"$GITHUB_SHA"', commands)

        # Never expose secrets or interpolate PR-controlled event fields in workflow shell.
        self.assertNotIn("secrets.", raw)
        self.assertNotIn("github.event.pull_request", raw)
        self.assertNotIn("github.head_ref", raw)
        self.assertNotIn("github.base_ref", raw)

    def test_live_receipt_requires_numeric_provider_usage(self):
        receipt = _usage_receipt({"cost": 0.01, "total_tokens": 12, "ignored": "not emitted"})
        self.assertEqual(receipt, {"cost": 0.01, "total_tokens": 12})
        with self.assertRaises(LiveContractError):
            _usage_receipt({})
        with self.assertRaises(LiveContractError):
            _usage_receipt({"cost": -1})


if __name__ == "__main__":
    unittest.main()
