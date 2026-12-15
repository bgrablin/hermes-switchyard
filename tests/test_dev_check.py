"""Offline contract tests for scripts/dev_check.py."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from scripts import dev_check

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_fake_repo(root: Path, *, hermes_sha: str = "a" * 40, python_spec: str = ">=3.11,<3.15", ruff_ver: str = "0.11.13") -> Path:
    """Create a minimal synthetic repository tree with pinned native and ruff metadata."""
    (root / "scripts" / "ci").mkdir(parents=True)
    (root / "scripts" / "ci" / "check_native_hermes.py").write_text(
        f'PINNED_HERMES_SHA = "{hermes_sha}"\nPINNED_HERMES_PYTHON = "{python_spec}"\n',
        encoding="utf-8",
    )
    (root / "ruff.toml").write_text(f'target-version = "py311"\nrequired-version = "=={ruff_ver}"\n', encoding="utf-8")
    skill = root / "evaluation" / "automatic_e2e" / "fixtures" / "skills" / "devops" / "docker-management" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Synthetic skill\n", encoding="utf-8")
    return root


def _make_fake_venv(
    root: Path, *, with_hermes: bool = True, windows_layout: bool | None = None
) -> tuple[Path, Path]:
    """Create a synthetic venv layout on POSIX or Windows."""
    use_windows = dev_check._is_windows() if windows_layout is None else windows_layout
    venv = root / "venv"
    bin_dir = venv / ("Scripts" if use_windows else "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
    python_name = "python.exe" if use_windows else "python"
    python_exe = bin_dir / python_name
    python_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python_exe.chmod(0o755)
    hermes_cli = bin_dir / ("hermes.exe" if use_windows else "hermes")
    if with_hermes:
        hermes_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        hermes_cli.chmod(0o755)
    return python_exe, hermes_cli


def _make_fake_tool(directory: Path, name: str, *, windows: bool | None = None) -> Path:
    """Create a synthetic CLI executable matching POSIX or Windows PATHEXT resolution."""
    use_windows = dev_check._is_windows() if windows is None else windows
    filename = f"{name}.exe" if use_windows else name
    exe = directory / filename
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _base_env(**extra: str) -> dict[str, str]:
    """Return a synthetic caller env preserving SystemRoot and PATHEXT on Windows."""
    env: dict[str, str] = {}
    if dev_check._is_windows():
        env["SystemRoot"] = os.environ.get("SystemRoot") or "WindowsRootFixture"
        env["PATHEXT"] = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    env.update(extra)
    return env


def _same_cmd_exe(actual: str, expected: Path) -> bool:
    """Compare executable paths case-insensitively on Windows and exact on POSIX."""
    return os.path.normcase(actual) == os.path.normcase(str(expected))


def _completed(cmd: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    """Construct a synthetic CompletedProcess return value."""
    return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout=stdout, stderr=stderr)


class DevCheckTests(unittest.TestCase):
    """Contract tests for offline runner isolation, failure modes, and output redaction."""

    def setUp(self) -> None:
        """Create an isolated temporary test directory."""
        self.tmp = tempfile.TemporaryDirectory(prefix="switchyard-dev-check-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_rejects_non_venv_interpreter(self) -> None:
        """Reject a plain system Python interpreter with exit code 2."""
        repo = _make_fake_repo(self.base / "repo")
        plain_bin = self.base / "plain-bin"
        plain_bin.mkdir()
        plain_python = plain_bin / "python3"
        plain_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        plain_python.chmod(0o755)

        code, summary = dev_check.run_dev_checks(
            repo_root=repo,
            python_executable=plain_python,
            base_env=_base_env(PATH=str(plain_bin)),
        )
        self.assertEqual(code, 2)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["failed_step"], "preflight")
        self.assertEqual(summary["failure_reason"], "not_venv_interpreter")

    def test_requires_venv_hermes_cli_and_ignores_path_bootstrapper(self) -> None:
        """Require sibling venv hermes CLI and never fall back to a PATH executable."""
        repo = _make_fake_repo(self.base / "repo")
        python_exe, _ = _make_fake_venv(self.base, with_hermes=False)
        poison_dir = self.base / "poison-bin"
        poison_dir.mkdir()
        _make_fake_tool(poison_dir, "hermes")

        invoked: list[list[str]] = []

        def fake_runner(cmd, _env, _cwd, _timeout):
            invoked.append(cmd)
            return _completed(cmd)

        code, summary = dev_check.run_dev_checks(
            repo_root=repo,
            python_executable=python_exe,
            base_env=_base_env(PATH=str(poison_dir)),
            runner=fake_runner,
        )
        self.assertEqual(code, 2)
        self.assertEqual(summary["failed_step"], "preflight")
        self.assertEqual(summary["failure_reason"], "missing_venv_hermes_cli")
        self.assertEqual(invoked, [])

    def test_windows_venv_cli_and_system_root_isolation(self) -> None:
        """Resolve Windows venv hermes.exe and enforce SystemRoot preservation."""
        python_exe, hermes_cli = _make_fake_venv(self.base, with_hermes=True, windows_layout=True)
        with mock.patch.object(dev_check, "_is_windows", return_value=True):
            resolved_py, resolved_cli = dev_check.resolve_venv_paths(python_exe)
            self.assertEqual(resolved_py, Path(os.path.abspath(python_exe)))
            self.assertEqual(resolved_cli, hermes_cli)

            scratch = self.base / "scratch-win"
            with self.assertRaises(dev_check.PrerequisiteError) as exc_ctx:
                dev_check.build_isolated_env(
                    scratch,
                    base_env={"PATH": str(python_exe.parent)},
                    bin_dir=python_exe.parent,
                    uv_cache_dir=None,
                )
            self.assertEqual(exc_ctx.exception.reason, "missing_windows_system_root")

            env = dev_check.build_isolated_env(
                scratch,
                base_env={"PATH": str(python_exe.parent), "SystemRoot": "WindowsRootFixture"},
                bin_dir=python_exe.parent,
                uv_cache_dir=None,
            )
            self.assertEqual(env["SystemRoot"], "WindowsRootFixture")

    def test_sparse_environment_isolation_strips_secrets_and_hermes_path(self) -> None:
        """Verify secrets and .hermes PATH entries are stripped while temp/cache vars stay isolated."""
        python_exe, _ = _make_fake_venv(self.base)
        scratch = self.base / "scratch-env"
        uv_cache = self.base / "uv-cache"
        uv_cache.mkdir()
        hermes_bin = self.base / "user" / ".hermes" / "hermes-agent" / "bin"
        hermes_bin.mkdir(parents=True)
        other_bin = self.base / "system-bin"
        other_bin.mkdir()

        base_env = _base_env(
            PATH=os.pathsep.join([str(hermes_bin), str(other_bin)]),
            HOME=str(self.base / "real-home"),
            USERPROFILE=str(self.base / "real-home"),
            HERMES_HOME=str(self.base / "real-hermes-home"),
            OPENROUTER_API_KEY="fixture-key-value",
            TYPESAFE_API_KEY="fixture-key-value",
            OPENAI_API_KEY="fixture-key-value",
            ANTHROPIC_API_KEY="fixture-key-value",
            GH_TOKEN="fixture-key-value",
            GITHUB_TOKEN="fixture-key-value",
            LANG="C.UTF-8",
        )
        isolated = dev_check.build_isolated_env(
            scratch,
            base_env=base_env,
            bin_dir=python_exe.parent,
            uv_cache_dir=uv_cache,
        )
        for secret_key in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
            self.assertNotIn(secret_key, isolated)

        path_parts = isolated["PATH"].split(os.pathsep)
        self.assertEqual(path_parts[0], str(python_exe.parent))
        self.assertNotIn(str(hermes_bin), path_parts)
        self.assertIn(str(other_bin), path_parts)
        self.assertEqual(isolated["HOME"], str(scratch / "home"))
        self.assertEqual(isolated["USERPROFILE"], str(scratch / "home"))
        self.assertEqual(isolated["HERMES_HOME"], str(scratch / "hermes-home"))
        self.assertEqual(isolated["HERMES_BUNDLED_PLUGINS"], str(scratch / "bundled-plugins"))
        self.assertEqual(isolated["TMPDIR"], str(scratch / "tmp"))
        self.assertEqual(isolated["TEMP"], str(scratch / "tmp"))
        self.assertEqual(isolated["TMP"], str(scratch / "tmp"))
        self.assertEqual(isolated["PYTHONPYCACHEPREFIX"], str(scratch / "pycache"))
        self.assertEqual(isolated["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(isolated["HERMES_DISABLE_LAZY_INSTALLS"], "1")
        self.assertEqual(isolated["HERMES_SKIP_UPDATE_CHECK"], "1")
        self.assertEqual(isolated["SWITCHYARD_REQUIRE_HERMES"], "1")
        self.assertEqual(isolated["UV_NO_CONFIG"], "1")
        self.assertEqual(isolated["UV_OFFLINE"], "1")
        self.assertEqual(isolated["UV_CACHE_DIR"], str(uv_cache))
        self.assertEqual(isolated["LANG"], "C.UTF-8")

    def test_uv_cache_dir_captured_before_home_isolation_and_ruff_strictly_offline(self) -> None:
        """Verify UV_CACHE_DIR is captured pre-isolation and Ruff never bypasses --offline."""
        repo = _make_fake_repo(self.base / "repo")
        python_exe, _ = _make_fake_venv(self.base)
        uv_cache = self.base / "pre-uv-cache"
        uv_cache.mkdir()
        tool_bin = self.base / "tools-bin"
        tool_bin.mkdir()
        for tool_name in ("uv", "uvx", "ruff"):
            _make_fake_tool(tool_bin, tool_name)

        seen_cmds: list[tuple[list[str], dict[str, str]]] = []

        def probe_runner(cmd, env, _cwd, _timeout):
            seen_cmds.append((list(cmd), dict(env)))
            tool_stem = Path(cmd[0]).stem.casefold()
            if tool_stem == "uv" and cmd[1:] == ["cache", "dir"]:
                return _completed(cmd, stdout=f"{uv_cache}\n")
            if tool_stem == "uvx":
                return _completed(cmd, returncode=1, stderr="offline cache miss")
            if tool_stem == "ruff":
                return _completed(cmd, stdout="ruff 0.15.0\n")
            return _completed(cmd, returncode=1)

        code, summary = dev_check.run_dev_checks(
            repo_root=repo,
            python_executable=python_exe,
            base_env=_base_env(PATH=str(tool_bin), HOME=str(self.base / "caller-home")),
            runner=probe_runner,
        )
        self.assertEqual(code, 2)
        self.assertEqual(summary["failure_reason"], "missing_offline_pinned_ruff")
        uv_calls = [entry for entry in seen_cmds if Path(entry[0][0]).stem.casefold() == "uv"]
        uvx_calls = [entry for entry in seen_cmds if Path(entry[0][0]).stem.casefold() == "uvx"]
        self.assertEqual(len(uv_calls), 1)
        self.assertEqual(uv_calls[0][1]["HOME"], str(self.base / "caller-home"))
        self.assertEqual(len(uvx_calls), 1)
        self.assertIn("--offline", uvx_calls[0][0])
        self.assertEqual(uvx_calls[0][1]["UV_CACHE_DIR"], str(uv_cache))
        self.assertEqual(uvx_calls[0][1]["UV_OFFLINE"], "1")
        self.assertNotEqual(uvx_calls[0][1]["HOME"], str(self.base / "caller-home"))

    def test_preflight_reasons_for_missing_runtime_and_sha_mismatch(self) -> None:
        """Propagate closed-set preflight failure reasons with exit code 2."""
        repo = _make_fake_repo(self.base / "repo")
        python_exe, _ = _make_fake_venv(self.base)
        tool_bin = self.base / "tools"
        tool_bin.mkdir()
        uvx = _make_fake_tool(tool_bin, "uvx")
        uv_cache = self.base / "cache"
        uv_cache.mkdir()

        for reason in ("missing_hermes_runtime", "python_version_out_of_range", "hermes_sha_unverified", "hermes_sha_mismatch"):
            with self.subTest(reason=reason):
                def preflight_fail_runner(cmd, _env, _cwd, _timeout, reason=reason):
                    if _same_cmd_exe(cmd[0], uvx) and len(cmd) > 1 and cmd[1] == "--offline":
                        return _completed(cmd, stdout="ruff 0.11.13\n")
                    if len(cmd) >= 3 and cmd[1:3] == ["-B", "-c"]:
                        return _completed(cmd, returncode=2, stdout=json.dumps({"ok": False, "reason": reason}) + "\n")
                    return _completed(cmd)

                code, summary = dev_check.run_dev_checks(
                    repo_root=repo,
                    python_executable=python_exe,
                    base_env=_base_env(PATH=str(tool_bin), UV_CACHE_DIR=str(uv_cache)),
                    runner=preflight_fail_runner,
                )
                self.assertEqual(code, 2)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["failed_step"], "preflight")
                self.assertEqual(summary["failure_reason"], reason)

    def test_real_preflight_script_detects_missing_runtime_and_sha_mismatch(self) -> None:
        """Exercise the real child preflight snippet against missing runtime and mismatched SHA."""
        scratch = self.base / "real-preflight"
        home = scratch / "home"
        hermes_home = scratch / "hermes-home"
        home.mkdir(parents=True)
        hermes_home.mkdir(parents=True)
        env = _base_env(
            PATH=os.environ.get("PATH", ""),
            HOME=str(home),
            USERPROFILE=str(home),
            HERMES_HOME=str(hermes_home),
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-S",
                "-B",
                "-c",
                dev_check._PREFLIGHT_SCRIPT,
                ">=3.11,<3.15",
                "a" * 40,
                "",
                str(home),
                str(hermes_home),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout.strip())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "missing_hermes_runtime")

        fake_upstream = scratch / "fake-upstream"
        fake_upstream.mkdir()
        subprocess.run(["git", "-C", str(fake_upstream), "init", "--quiet"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(fake_upstream), "config", "user.name", "Fixture User"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(fake_upstream), "config", "user.email", "fixture@example.invalid"], check=True, capture_output=True)
        (fake_upstream / "README.md").write_text("fixture\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(fake_upstream), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(fake_upstream), "commit", "--no-gpg-sign", "--quiet", "-m", "fixture"], check=True, capture_output=True)
        proc_sha = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                dev_check._PREFLIGHT_SCRIPT,
                ">=3.11,<3.15",
                "a" * 40,
                str(fake_upstream),
                str(home),
                str(hermes_home),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc_sha.returncode, 2)
        sha_payload = json.loads(proc_sha.stdout.strip())
        self.assertFalse(sha_payload["ok"])
        self.assertIn(sha_payload["reason"], {"missing_hermes_runtime", "hermes_sha_mismatch"})

    def test_happy_path_step_order_seeding_cleanup_and_json_contract(self) -> None:
        """Verify step order, relative upstream resolution, fixture seeding, test counts, and cleanup."""
        pinned_sha = "b" * 40
        repo = _make_fake_repo(self.base / "repo", hermes_sha=pinned_sha)
        python_exe, hermes_cli = _make_fake_venv(self.base)
        upstream = self.base / "hermes-upstream"
        upstream.mkdir()
        uv_cache = self.base / "uv-cache"
        uv_cache.mkdir()
        tool_bin = self.base / "tool-bin"
        tool_bin.mkdir()
        uvx = _make_fake_tool(tool_bin, "uvx")

        seen_steps: list[list[str]] = []
        observed_scratch: list[Path] = []
        fixture_seeded_before_units = False

        def ok_runner(cmd, env, _cwd, _timeout):
            nonlocal fixture_seeded_before_units
            seen_steps.append(list(cmd))
            observed_scratch.append(Path(env["HOME"]).parent)
            if _same_cmd_exe(cmd[0], uvx) and "--version" in cmd:
                return _completed(cmd, stdout="ruff 0.11.13\n")
            if _same_cmd_exe(cmd[0], uvx) and "check" in cmd:
                self.assertIn("--no-cache", cmd)
                return _completed(cmd)
            if len(cmd) >= 3 and cmd[1:3] == ["-B", "-c"]:
                return _completed(
                    cmd,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "python_version": "3.14.9",
                            "hermes_sha": pinned_sha,
                            "upstream_root": str(upstream),
                        }
                    )
                    + "\n",
                )
            if _same_cmd_exe(cmd[0], hermes_cli) and cmd[1:3] == ["plugins", "validate"]:
                return _completed(cmd, stdout=json.dumps({"ok": True}))
            if len(cmd) >= 3 and cmd[2] == "scripts/run_tests_parallel.py":
                self.assertEqual(cmd[3:], ["--workers", "2"])
                self.assertEqual(env.get("SWITCHYARD_REQUIRE_HERMES"), "1")
                self.assertEqual(env.get("UV_OFFLINE"), "1")
                seeded = Path(env["HERMES_HOME"]) / "skills" / "devops" / "docker-management" / "SKILL.md"
                fixture_seeded_before_units = seeded.is_file()
                return _completed(
                    cmd,
                    stdout=(
                        "Collected 120 tests; ran 118, skipped 1, failures 0, errors 0, "
                        "not run under a skipped setUpClass/setUpModule 2\nRan 118 tests in 1.234s\n\nOK (skipped=1)\n"
                    ),
                )
            if len(cmd) >= 3 and cmd[2] == "evaluation/evaluate.py":
                out_path = Path(cmd[cmd.index("--output") + 1])
                out_path.write_text(json.dumps({"status": "ok", "policy_pass": True}), encoding="utf-8")
                return _completed(cmd)
            return _completed(cmd)

        code, summary = dev_check.run_dev_checks(
            repo_root=repo,
            python_executable=python_exe,
            upstream_root=Path("relative-upstream"),
            workers=2,
            base_env=_base_env(PATH=str(tool_bin), UV_CACHE_DIR=str(uv_cache)),
            runner=ok_runner,
        )
        preflight_cmd = seen_steps[1]
        self.assertEqual(preflight_cmd[5], pinned_sha)
        self.assertEqual(preflight_cmd[6], str(Path(os.path.abspath("relative-upstream"))))
        self.assertEqual(code, 0)
        self.assertTrue(fixture_seeded_before_units)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["hermes_sha"], pinned_sha)
        self.assertEqual(summary["python_version"], "3.14.9")
        self.assertEqual(summary["ruff_version"], "0.11.13")
        self.assertEqual(
            [step["name"] for step in summary["steps"]],
            [
                "preflight",
                "compileall",
                "portability",
                "ruff",
                "validate",
                "doctor",
                "native_hermes",
                "native_tool_invocation",
                "unit_tests",
                "eval_validate",
            ],
        )
        self.assertTrue(all(step["ok"] and step["exit_code"] == 0 and step["duration_ms"] >= 0 for step in summary["steps"]))
        self.assertEqual(
            summary["tests"],
            {"collected": 120, "ran": 118, "skipped": 1, "failures": 0, "errors": 0, "not_run": 2},
        )
        self.assertFalse(observed_scratch[0].exists(), "scratch workspace was not cleaned up")

    def test_step_failure_propagates_nonzero_redacts_sensitive_output_and_cleans_up(self) -> None:
        """Propagate step failure as exit 1 without leaking paths or raw output in JSON."""
        pinned_sha = "c" * 40
        repo = _make_fake_repo(self.base / "repo", hermes_sha=pinned_sha)
        python_exe, _ = _make_fake_venv(self.base)
        upstream = self.base / "hermes-upstream"
        upstream.mkdir()
        uv_cache = self.base / "uv-cache"
        uv_cache.mkdir()
        tool_bin = self.base / "tool-bin"
        tool_bin.mkdir()
        uvx = _make_fake_tool(tool_bin, "uvx")

        observed_scratch: list[Path] = []
        sensitive_canary = "canary-private-detail-xyz"

        def failing_runner(cmd, env, _cwd, _timeout):
            observed_scratch.append(Path(env["HOME"]).parent)
            if _same_cmd_exe(cmd[0], uvx) and "--version" in cmd:
                return _completed(cmd, stdout="ruff 0.11.13\n")
            if len(cmd) >= 3 and cmd[1:3] == ["-B", "-c"]:
                return _completed(
                    cmd,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "python_version": "3.14.9",
                            "hermes_sha": pinned_sha,
                            "upstream_root": str(upstream),
                        }
                    )
                    + "\n",
                )
            if _same_cmd_exe(cmd[0], uvx) and "check" in cmd:
                return _completed(
                    cmd,
                    returncode=2,
                    stdout=f"{self.base}/secret/file.py:1: F401 {sensitive_canary}\n",
                    stderr=f"trace: {sensitive_canary}\n",
                )
            return _completed(cmd)

        code, summary = dev_check.run_dev_checks(
            repo_root=repo,
            python_executable=python_exe,
            base_env=_base_env(PATH=str(tool_bin), UV_CACHE_DIR=str(uv_cache)),
            runner=failing_runner,
        )
        self.assertEqual(code, 1)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["failed_step"], "ruff")
        self.assertEqual(summary["failure_reason"], "step_failed")
        self.assertEqual(summary["steps"][-1]["exit_code"], 2)
        serialized = json.dumps(summary)
        self.assertNotIn(sensitive_canary, serialized)
        self.assertNotIn(str(self.base), serialized)
        self.assertFalse(observed_scratch[0].exists())

    def test_rejects_invalid_validate_and_missing_unit_summary(self) -> None:
        """Fail closed when validate output is invalid or parallel test counts are absent."""
        pinned_sha = "e" * 40
        repo = _make_fake_repo(self.base / "repo", hermes_sha=pinned_sha)
        python_exe, hermes_cli = _make_fake_venv(self.base)
        upstream = self.base / "hermes-upstream"
        upstream.mkdir()
        uv_cache = self.base / "uv-cache"
        uv_cache.mkdir()
        tool_bin = self.base / "tool-bin"
        tool_bin.mkdir()
        uvx = _make_fake_tool(tool_bin, "uvx")

        def base_handle(cmd):
            if _same_cmd_exe(cmd[0], uvx) and "--version" in cmd:
                return _completed(cmd, stdout="ruff 0.11.13\n")
            if len(cmd) >= 3 and cmd[1:3] == ["-B", "-c"]:
                return _completed(
                    cmd,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "python_version": "3.14.9",
                            "hermes_sha": pinned_sha,
                            "upstream_root": str(upstream),
                        }
                    )
                    + "\n",
                )
            return None

        def bad_validate_runner(cmd, _env, _cwd, _timeout):
            handled = base_handle(cmd)
            if handled is not None:
                return handled
            if _same_cmd_exe(cmd[0], hermes_cli) and cmd[1:3] == ["plugins", "validate"]:
                return _completed(cmd, stdout=json.dumps({"ok": False}))
            return _completed(cmd)

        code, summary = dev_check.run_dev_checks(
            repo_root=repo,
            python_executable=python_exe,
            base_env=_base_env(PATH=str(tool_bin), UV_CACHE_DIR=str(uv_cache)),
            runner=bad_validate_runner,
        )
        self.assertEqual(code, 1)
        self.assertEqual(summary["failed_step"], "validate")
        self.assertEqual(summary["failure_reason"], "validate_output_invalid")

        def missing_summary_runner(cmd, _env, _cwd, _timeout):
            handled = base_handle(cmd)
            if handled is not None:
                return handled
            if _same_cmd_exe(cmd[0], hermes_cli) and cmd[1:3] == ["plugins", "validate"]:
                return _completed(cmd, stdout=json.dumps({"ok": True}))
            if len(cmd) >= 3 and cmd[2] == "scripts/run_tests_parallel.py":
                return _completed(cmd, stdout="OK without collected counts\n")
            return _completed(cmd)

        code, summary = dev_check.run_dev_checks(
            repo_root=repo,
            python_executable=python_exe,
            base_env=_base_env(PATH=str(tool_bin), UV_CACHE_DIR=str(uv_cache)),
            runner=missing_summary_runner,
        )
        self.assertEqual(code, 1)
        self.assertEqual(summary["failed_step"], "unit_tests")
        self.assertEqual(summary["failure_reason"], "test_summary_missing")

    def test_unit_test_summary_invariants_guard_false_success_and_allow_skips(self) -> None:
        """Reject exit-zero summaries with ran=0, broken totals, or failures while allowing class and method skips."""
        pinned_sha = "f" * 40
        repo = _make_fake_repo(self.base / "repo", hermes_sha=pinned_sha)
        python_exe, hermes_cli = _make_fake_venv(self.base)
        upstream = self.base / "hermes-upstream"
        upstream.mkdir()
        uv_cache = self.base / "uv-cache"
        uv_cache.mkdir()
        tool_bin = self.base / "tool-bin"
        tool_bin.mkdir()
        uvx = _make_fake_tool(tool_bin, "uvx")

        def run_with_unit_stdout(unit_stdout: str) -> tuple[int, dict[str, object]]:
            def summary_runner(cmd, _env, _cwd, _timeout):
                if _same_cmd_exe(cmd[0], uvx) and "--version" in cmd:
                    return _completed(cmd, stdout="ruff 0.11.13\n")
                if len(cmd) >= 3 and cmd[1:3] == ["-B", "-c"]:
                    return _completed(
                        cmd,
                        stdout=json.dumps(
                            {
                                "ok": True,
                                "python_version": "3.14.9",
                                "hermes_sha": pinned_sha,
                                "upstream_root": str(upstream),
                            }
                        )
                        + "\n",
                    )
                if _same_cmd_exe(cmd[0], hermes_cli) and cmd[1:3] == ["plugins", "validate"]:
                    return _completed(cmd, stdout=json.dumps({"ok": True}))
                if len(cmd) >= 3 and cmd[2] == "scripts/run_tests_parallel.py":
                    return _completed(cmd, stdout=unit_stdout)
                if len(cmd) >= 3 and cmd[2] == "evaluation/evaluate.py":
                    out_path = Path(cmd[cmd.index("--output") + 1])
                    out_path.write_text(json.dumps({"status": "ok", "policy_pass": True}), encoding="utf-8")
                    return _completed(cmd)
                return _completed(cmd)

            return dev_check.run_dev_checks(
                repo_root=repo,
                python_executable=python_exe,
                base_env=_base_env(PATH=str(tool_bin), UV_CACHE_DIR=str(uv_cache)),
                runner=summary_runner,
            )

        invalid_cases = [
            (
                "all_not_run_ran_zero",
                "Collected 120 tests; ran 0, skipped 3, failures 0, errors 0, "
                "not run under a skipped setUpClass/setUpModule 120\nOK (skipped=3)\n",
            ),
            (
                "zero_collected",
                "Collected 0 tests; ran 0, skipped 0, failures 0, errors 0, "
                "not run under a skipped setUpClass/setUpModule 0\nOK\n",
            ),
            (
                "short_totals_mismatch",
                "Collected 120 tests; ran 100, skipped 2, failures 0, errors 0, "
                "not run under a skipped setUpClass/setUpModule 10\nOK (skipped=2)\n",
            ),
            (
                "over_totals_mismatch",
                "Collected 120 tests; ran 115, skipped 2, failures 0, errors 0, "
                "not run under a skipped setUpClass/setUpModule 10\nOK (skipped=2)\n",
            ),
            (
                "nonzero_failures_exit_zero",
                "Collected 120 tests; ran 119, skipped 1, failures 1, errors 0, "
                "not run under a skipped setUpClass/setUpModule 1\nOK\n",
            ),
            (
                "nonzero_errors_exit_zero",
                "Collected 120 tests; ran 119, skipped 1, failures 0, errors 2, "
                "not run under a skipped setUpClass/setUpModule 1\nOK\n",
            ),
        ]
        for label, unit_stdout in invalid_cases:
            with self.subTest(case=label):
                code, summary = run_with_unit_stdout(unit_stdout)
                self.assertEqual(code, 1)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["failed_step"], "unit_tests")
                self.assertEqual(summary["failure_reason"], "test_summary_invalid")
                self.assertIn("tests", summary)

        valid_cases = [
            (
                "real_class_and_method_skips_crlf",
                "Collected 2221 tests; ran 2202, skipped 20, failures 0, errors 0, "
                "not run under a skipped setUpClass/setUpModule 19\r\nOK (skipped=20)\r\n",
                {"collected": 2221, "ran": 2202, "skipped": 20, "failures": 0, "errors": 0, "not_run": 19},
            ),
            (
                "skipped_exceeds_ran_when_classes_skip",
                "Collected 25 tests; ran 2, skipped 5, failures 0, errors 0, "
                "not run under a skipped setUpClass/setUpModule 23\nOK (skipped=5)\n",
                {"collected": 25, "ran": 2, "skipped": 5, "failures": 0, "errors": 0, "not_run": 23},
            ),
        ]
        for label, unit_stdout, expected_tests in valid_cases:
            with self.subTest(case=label):
                code, summary = run_with_unit_stdout(unit_stdout)
                self.assertEqual(code, 0)
                self.assertTrue(summary["ok"])
                self.assertEqual(summary["tests"], expected_tests)

    def test_windows_end_to_end_simulation_with_mocked_os(self) -> None:
        """Simulate the full Windows runner path on any host OS using mocked Windows detection."""
        pinned_sha = "1" * 40
        repo = _make_fake_repo(self.base / "repo", hermes_sha=pinned_sha)
        python_exe, hermes_cli = _make_fake_venv(self.base, with_hermes=True, windows_layout=True)
        uv_exe = _make_fake_tool(python_exe.parent, "uv", windows=True)
        uvx_exe = _make_fake_tool(python_exe.parent, "uvx", windows=True)
        uv_cache = self.base / "uv-cache"
        uv_cache.mkdir()
        upstream = self.base / "hermes-upstream"
        upstream.mkdir()

        def win_runner(cmd, env, _cwd, _timeout):
            if _same_cmd_exe(cmd[0], uv_exe) and cmd[1:] == ["cache", "dir"]:
                return _completed(cmd, stdout=f"{uv_cache}\r\n")
            if _same_cmd_exe(cmd[0], uvx_exe) and "--version" in cmd:
                self.assertEqual(env.get("UV_OFFLINE"), "1")
                self.assertEqual(env.get("UV_CACHE_DIR"), str(uv_cache))
                return _completed(cmd, stdout="ruff 0.11.13\r\n")
            if len(cmd) >= 3 and cmd[1:3] == ["-B", "-c"]:
                self.assertEqual(env.get("SystemRoot"), "WindowsRootFixture")
                self.assertNotIn("OPENAI_API_KEY", env)
                return _completed(
                    cmd,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "python_version": "3.14.9",
                            "hermes_sha": pinned_sha,
                            "upstream_root": str(upstream),
                        }
                    )
                    + "\r\n",
                )
            if _same_cmd_exe(cmd[0], hermes_cli) and cmd[1:3] == ["plugins", "validate"]:
                return _completed(cmd, stdout=json.dumps({"ok": True}))
            if len(cmd) >= 3 and cmd[2] == "scripts/run_tests_parallel.py":
                self.assertEqual(env.get("SWITCHYARD_REQUIRE_HERMES"), "1")
                return _completed(
                    cmd,
                    stdout=(
                        "Collected 100 tests; ran 98, skipped 3, failures 0, errors 0, "
                        "not run under a skipped setUpClass/setUpModule 2\r\nOK (skipped=3)\r\n"
                    ),
                )
            if len(cmd) >= 3 and cmd[2] == "evaluation/evaluate.py":
                out_path = Path(cmd[cmd.index("--output") + 1])
                out_path.write_text(json.dumps({"status": "ok", "policy_pass": True}), encoding="utf-8")
                return _completed(cmd)
            return _completed(cmd)

        with mock.patch.object(dev_check, "_is_windows", return_value=True):
            code, summary = dev_check.run_dev_checks(
                repo_root=repo,
                python_executable=python_exe,
                base_env={
                    "PATH": str(python_exe.parent),
                    "SystemRoot": "WindowsRootFixture",
                    "OPENAI_API_KEY": "secret-should-be-stripped",
                },
                runner=win_runner,
            )
        self.assertEqual(code, 0)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["tests"]["ran"], 98)

    def test_main_json_and_human_output_paths(self) -> None:
        """Verify CLI output formatting and exit codes for JSON and human modes."""
        sample = {
            "ok": True,
            "hermes_sha": "d" * 40,
            "python_version": "3.14.9",
            "ruff_version": "0.11.13",
            "duration_ms": 42,
            "steps": [{"name": "preflight", "ok": True, "exit_code": 0, "duration_ms": 10}],
            "tests": {"collected": 5, "ran": 5, "skipped": 0, "failures": 0, "errors": 0, "not_run": 0},
        }
        with mock.patch.object(dev_check, "run_dev_checks", return_value=(0, sample)):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = dev_check.main(["--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue()), sample)

            human_out = io.StringIO()
            with redirect_stdout(human_out):
                rc = dev_check.main([])
            self.assertEqual(rc, 0)
            self.assertIn("[PASS] preflight", human_out.getvalue())
            self.assertIn("Tests: collected=5 ran=5", human_out.getvalue())

        fail_sample = {
            "ok": False,
            "hermes_sha": "",
            "python_version": "",
            "ruff_version": "0.11.13",
            "duration_ms": 5,
            "steps": [{"name": "preflight", "ok": False, "exit_code": 2, "duration_ms": 5}],
            "failed_step": "preflight",
            "failure_reason": "not_venv_interpreter",
        }
        with mock.patch.object(dev_check, "run_dev_checks", return_value=(2, fail_sample)):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = dev_check.main([])
            self.assertEqual(rc, 2)
            self.assertIn("[FAIL] preflight", err.getvalue())
            self.assertIn("not_venv_interpreter", err.getvalue())


if __name__ == "__main__":
    unittest.main()
